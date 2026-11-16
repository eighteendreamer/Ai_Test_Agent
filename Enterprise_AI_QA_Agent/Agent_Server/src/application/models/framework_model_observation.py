"""One observed official-model scope shared by graph and summary calls."""
from contextlib import asynccontextmanager

from langchain_core.runnables.config import merge_configs

from src.application.model_clients.http_observation import create_observed_http_client, observe_provider_call
from src.application.models.framework_stream_observation import FrameworkStreamObservationCallbacks


@asynccontextmanager
async def observe_framework_model(model, *, logical_call_id, transport):
    # Extracted from FrameworkModelCallMiddleware: this scope observes one
    # physical call. The original policy still owns reservation/send/settlement.
    with observe_provider_call(logical_call_id, transport) as observation:
        callbacks = merge_configs({"callbacks": model.callbacks},
            {"callbacks": [FrameworkStreamObservationCallbacks(observation)]})["callbacks"]
        # A cache hit must not be accounted as a new physical model request.
        model = model.model_copy(update={"cache": False, "callbacks": callbacks})
        http_client = create_observed_http_client(proxy=getattr(model, "anthropic_proxy", None))
        try:
            yield _bind_observed_http_model(model, http_client)
        finally:
            if http_client is not None:
                await http_client.aclose()


def _bind_observed_http_model(model, http_client):
    # Rebind the actual official SDK resource. Changing a model's client
    # option alone does not replace its cached SDK client.
    if http_client is not None and hasattr(model, "http_async_client"):
        from openai import AsyncOpenAI

        # Preserve the pinned model's Pydantic field names and provider settings.
        # Both the root client and chat resource must use the observed transport.
        api_key = model.openai_api_key
        if hasattr(api_key, "get_secret_value"):
            api_key = api_key.get_secret_value()
        root = AsyncOpenAI(
            api_key=api_key,
            organization=model.openai_organization,
            base_url=model.openai_api_base,
            timeout=model.request_timeout,
            default_headers=model.default_headers,
            default_query=model.default_query,
            max_retries=model.max_retries or 0,
            http_client=http_client,
        )
        return model.model_copy(update={"http_async_client": http_client,
            "root_async_client": root, "async_client": root.chat.completions})
    if http_client is not None and hasattr(model, "anthropic_api_key"):
        from anthropic import AsyncAnthropic

        # Pinned ChatAnthropic's cached _async_client uses exactly _client_params
        # (headers/base URL/retries/timeout). The observed HTTP client keeps proxy.
        return model.model_copy(update={"_async_client":
            AsyncAnthropic(**model._client_params, http_client=http_client)})
    if (http_client is not None and model.__class__.__module__.startswith("langchain_google_genai")
            and hasattr(model, "client")):
        return model.model_copy(update={"client": _build_observed_google_client(model, http_client)})
    return model


def _build_observed_google_client(model, http_client):
    """Build the documented google-genai client with its async HTTP client."""
    from google.genai import Client
    from google.genai.types import HttpOptions

    api_key = model.google_api_key
    if hasattr(api_key, "get_secret_value"):
        api_key = api_key.get_secret_value()
    base_url = model.base_url
    if isinstance(base_url, dict):
        base_url = base_url.get("api_endpoint")
    return Client(
        vertexai=model.vertexai,
        api_key=api_key if not model.credentials else None,
        credentials=model.credentials,
        project=model.project,
        location=model.location,
        http_options=HttpOptions(
            base_url=base_url,
            api_version=model.api_version,
            headers=dict(model.additional_headers or {}),
            client_args=model.client_args,
            async_client_args=model.client_args,
            httpx_async_client=http_client,
        ),
    )

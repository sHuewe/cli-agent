from __future__ import annotations

from typing import Any

import httpx

from cli_agent.models.model import (
    CONTEXT_LIMIT_MARGIN,
    ContextLimitReachedError,
    ModelRequestError,
    TokenUsage,
)
from cli_agent.models.model_http import (
    MAX_MODEL_RESPONSE_BYTES,
    ModelResponseTooLargeError,
    read_bounded_json_response,
    is_retryable_model_http_status,
)
from cli_agent.security.network_policy import LOCAL_HOSTS, validate_http_url
from cli_agent.security.tls import TlsTrustRule, create_tls_context

ctx_large = 24576
ctx_small = 8192


class OllamaError(ModelRequestError):
    """Ollama could not provide a usable response."""


class OllamaClient:
    supports_structured_output = True

    @staticmethod
    def _convert_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        converted = []

        for message in messages:
            result = dict(message)
            result.pop("tool_call_id", None)
            if result.get("images"):
                result["images"] = [part["data"] for part in result["images"]]
            converted.append(result)

        return converted

    @staticmethod
    def _token_usage(data: dict[str, Any]) -> TokenUsage | None:
        input_tokens = data.get("prompt_eval_count")
        output_tokens = data.get("eval_count")
        if not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
            return None
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout: float = 120.0,
        context_length: int | None = None,
        allowed_hosts: tuple[str, ...] = LOCAL_HOSTS,
        tls_trust: tuple[TlsTrustRule, ...] = (),
    ) -> None:
        self.base_url = validate_http_url(
            base_url,
            allowed_hosts=allowed_hosts,
            purpose="Ollama-Modell",
        ).rstrip("/")
        self.tls_trust = tls_trust
        self.model = model
        self.timeout = timeout
        self.context_length = context_length
        self.last_usage: TokenUsage | None = None
        self.last_finish_reason: str | None = None
        self.usage_history: list[TokenUsage | None] = []
        self._context_limit_reached = False

    def _context_limit_error(self) -> ContextLimitReachedError:
        usage = self.last_usage
        if usage is None or self.context_length is None:
            return ContextLimitReachedError(
                "The current session's context limit was reached. "
                "No further model requests will be sent. Start "
                "a new session."
            )
        return ContextLimitReachedError(
            "The current session's context limit was reached. "
            f"Input of the last model call: {usage.input_tokens} Tokens; "
            f"configured limit: {self.context_length} Tokens; "
            f"safety margin: {CONTEXT_LIMIT_MARGIN} Tokens. "
            "The model response was discarded. No further "
            "model requests will be sent. Start a new session."
        )

    def _check_context_limit(self) -> None:
        if self._context_limit_reached:
            raise self._context_limit_error()
        if (
            self.context_length is not None
            and self.last_usage is not None
            and self.last_usage.input_tokens + CONTEXT_LIMIT_MARGIN
            >= self.context_length
        ):
            self._context_limit_reached = True
            raise self._context_limit_error()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._check_context_limit()

        payload = {
            "model": self.model,
            "messages": self._convert_messages(messages),
            "tools": tools,
            "stream": False,
            "options": {"num_ctx": ctx_large},
        }
        if response_schema is not None:
            payload["format"] = response_schema
        self.last_usage = None
        self.last_finish_reason = None
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,
                verify=create_tls_context(self.base_url, self.tls_trust),
            ) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/api/chat",
                    json=payload,
                ) as response:
                    response.raise_for_status()
                    data = await read_bounded_json_response(
                        response,
                        max_bytes=MAX_MODEL_RESPONSE_BYTES,
                    )
        except ModelResponseTooLargeError as exc:
            raise OllamaError(
                f"Ollama unter {self.base_url}: {exc}",
                retryable=False,
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            retryable = is_retryable_model_http_status(status)
            raise OllamaError(
                f"Ollama unter {self.base_url} antwortete mit HTTP {status}: {exc}",
                retryable=retryable,
            ) from exc
        except httpx.HTTPError as exc:
            raise OllamaError(
                f"Ollama unter {self.base_url} ist nicht erreichbar: {exc}",
                retryable=True,
            ) from exc

        if not isinstance(data, dict):
            raise OllamaError(
                "Unerwartete Ollama-Antwort: JSON-Root ist kein Objekt.",
                retryable=False,
            )
        self.last_usage = self._token_usage(data)
        reason = data.get("done_reason")
        self.last_finish_reason = reason if isinstance(reason, str) else None
        self.usage_history.append(self.last_usage)
        self._check_context_limit()

        message = data.get("message")
        if not isinstance(message, dict):
            raise OllamaError(
                f"Unerwartete Ollama-Antwort: {data}",
                retryable=False,
            )
        return message

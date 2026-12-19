"""Configuration and context guard of the production native client."""
import pytest

from cli_agent.models.model import ContextLimitReachedError
from cli_agent.native.provider import NativeOpenAIClient

def test_openai_constructor_normalizes_url_and_copies_headers() -> None:
    headers = {"X-Test": "value"}
    client = NativeOpenAIClient(
        base_url="http://localhost:8000/v1/",
        model="m",
        api_key="secret",
        timeout=7.0,
        headers=headers,
    )
    headers["X-Test"] = "changed"

    assert client.base_url == "http://localhost:8000/v1"
    assert client.model == "m"
    assert client.timeout == 7.0
    assert client.headers == {"X-Test": "value"}


def test_openai_context_limit_error_without_usage_uses_generic_message() -> None:
    client = NativeOpenAIClient(
        base_url="http://localhost:8000/v1",
        model="m",
        api_key=None,
        context_length=1000,
    )
    client._context_limit_reached = True

    with pytest.raises(ContextLimitReachedError) as exc_info:
        client._check_context_limit()

    assert "Input des letzten Modellaufrufs" not in str(exc_info.value)

"""Opt-in real-provider acceptance; never contacts an endpoint in default CI.

Only synthetic prompts, a generated test image and test tool results are sent.
The test operator explicitly supplies model, endpoint and optional credentials.
"""
from __future__ import annotations

import json
import os
import struct
import uuid
import zlib
from urllib.parse import urlsplit

import pytest

from cli_agent.models.model_factory import create_model_client
from cli_agent.models.image_input import ImageAttachment, normalize_images, user_message
from cli_agent.security.network_policy import NetworkConfig
from cli_agent.settings.admin_config import ModelCredentialRule
from cli_agent.settings.config import ModelConfig


def live_configuration(provider: str, *, vision=False):
    prefix = "CLI_AGENT_TEST_" + provider.upper()
    model = os.getenv(prefix + ("_VISION_MODEL" if vision else "_MODEL"))
    if not model:
        pytest.skip(f"Set {prefix}_" + ("VISION_MODEL" if vision else "MODEL"))
    url = os.getenv(prefix + "_BASE_URL", "http://localhost:11434/v1" if provider == "ollama" else "")
    if not url or not urlsplit(url).hostname:
        pytest.fail(f"Set {prefix}_BASE_URL to the explicitly authorized endpoint.")
    host = urlsplit(url).hostname.lower().rstrip(".")
    key_env = prefix + "_API_KEY" if os.getenv(prefix + "_API_KEY") else None
    rules = (ModelCredentialRule(provider, host, (key_env,)),) if key_env else ()
    return (ModelConfig(provider=provider, model=model, base_url=url, api_key_env=key_env, timeout=120),
            NetworkConfig(model_allowed_hosts=(host,)), rules)


def live_client(provider: str, *, vision=False):
    config, network, rules = live_configuration(provider, vision=vision)
    return create_model_client(config, network=network, credential_rules=rules)


@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_live_native_tool_roundtrip_and_structured_output(provider):
    client = live_client(provider)
    tool = {"type": "function", "function": {
        "name": "lookup_code", "description": "Retrieve the test code.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }}
    messages = [{"role": "user", "content": "Call lookup_code now. The code is not in this prompt. After the tool result, report its exact value."}]
    first = await client.chat(messages, [tool])
    calls = first.get("tool_calls", [])
    assert len(calls) == 1 and calls[0]["function"]["name"] == "lookup_code", "Expected one real tool call."
    code = "native-" + uuid.uuid4().hex[:12]
    messages.extend([first, {"role": "tool", "tool_call_id": calls[0]["id"], "name": "lookup_code", "content": code}])
    final = await client.chat(messages, [tool])
    assert code in final["content"], "Model did not consume the real tool result."
    assert client.last_usage and client.last_usage.input_tokens > 0
    schema = {"type": "object", "properties": {"value": {"type": "integer"}},
              "required": ["value"], "additionalProperties": False}
    result = await client.chat([{"role": "user", "content": "Return a JSON object with value 7."}],
                               [], response_schema=schema)
    assert json.loads(result["content"]) == {"value": 7}


def red_png():
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    size = 64
    pixels = (b"\x00" + b"\xff\x00\x00" * size) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_live_native_vision(provider):
    client = live_client(provider, vision=True)
    images = normalize_images([ImageAttachment("image/png", red_png())])
    answer = await client.chat([user_message("What single color fills this image? Reply with one English color word.", images)], [])
    assert "red" in answer["content"].lower()

@pytest.mark.parametrize("provider", ["ollama", "openai"])
async def test_live_sdk_workspace_policy_and_native_graph(provider, tmp_path):
    from dataclasses import asdict
    from cli_agent.sdk import AgentBuilder

    config, network, rules = live_configuration(provider)
    code = "native-" + uuid.uuid4().hex[:12]
    (tmp_path / "test.txt").write_text(code, encoding="utf-8")
    builder = (AgentBuilder()
               .with_admin_config(model_allowed_hosts=network.model_allowed_hosts, model_credentials=rules)
               .with_project_config(**asdict(config), workspace=tmp_path, workspace_access="read",
                                    tool_allowlist=["read_file"], max_tool_calls=4,
                                    planning_enabled=True, evidence_enabled=False, sub_runs_enabled=False))
    async with builder.build() as agent:
        result = await agent.ask("Read test.txt using read_file. Report the exact code in that file.")
    assert code in result.answer
    assert (tmp_path / "test.txt").read_text(encoding="utf-8") == code

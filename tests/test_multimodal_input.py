from __future__ import annotations

import base64
import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from cli_agent.interfaces.agent_api import AgentApiService, create_app
from cli_agent.interfaces.ag_ui_protocol import parse_run_input
from cli_agent.interfaces.ag_ui_frontend_tools import history_for_model
from cli_agent.interfaces.session_persistence import SessionPersistence
from cli_agent.models.image_input import (
    ImageAttachment, MAX_IMAGE_BYTES, normalize_images, user_message, validate_history_images,
    redact_image_messages,
)
from cli_agent.native.provider import native_messages
from pydantic_ai.messages import BinaryContent
from cli_agent.platform import os_mcp_server, vision_analysis
from cli_agent.platform.os_operations import Workspace
from cli_agent.runtime.agent import CliAgent
from cli_agent.settings.config import load_config, vision_agent_options, McpServerConfig
from cli_agent.state.product_evidence import ProductEvidenceSession

PNG = b"\x89PNG\r\n\x1a\n" + b"example-image"
JPEG = b"\xff\xd8\xffexample"


def image():
    return ImageAttachment("image/png", PNG)


def image_part():
    return {"type": "image", "source": {"type": "data", "mimeType": "image/png",
                                         "value": base64.b64encode(PNG).decode()}}


def test_vision_configuration_inherits_effective_model_and_can_disable(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[model]\nprovider="openai"\nmodel="main"\nbase_url="http://localhost:9000/v1"\napi_key_env="KEY"\n'
                   '[vision]\nenabled=true\nmodel="vision"\n', encoding="utf-8")
    config = load_config(cfg)
    resolved = vision_agent_options(config)
    assert resolved["vision_enabled"] is True
    assert resolved["vision_model_config"] == replace(config.model, model="vision")
    cfg.write_text('[model]\nmodel="main"\n[vision]\nenabled=true\n', encoding="utf-8")
    config = load_config(cfg)
    override = replace(config, model=replace(config.model, model="cli-override"))
    assert vision_agent_options(override)["vision_model_config"].model == "cli-override"
    cfg.write_text('[vision]\nenabled=false\n', encoding="utf-8")
    monkeypatch.setenv("VISION_MODEL", "legacy")
    assert vision_agent_options(load_config(cfg)) == {
        "vision_enabled": False, "vision_model_config": None,
    }
    monkeypatch.setenv("CLI_AGENT_VISION_CONFIG", "null")
    assert vision_analysis.vision_config_from_environment() is None


@pytest.mark.parametrize("section", [
    "enabled=1", "unknown=true", 'enabled=true\nprovider="wrong"',
    'enabled=true\nprovider="openai"', 'enabled=true\ntimeout=0',
    'enabled=true\napi_key_env="CLI_AGENT_VISION_CONFIG"',
    'enabled=true\napi_key_env="cli_agent_vision_config"',
])
def test_invalid_vision_settings(tmp_path, section):
    path = tmp_path / "config.toml"
    path.write_text("[vision]\n" + section)
    with pytest.raises(ValueError):
        load_config(path)


def test_image_validation_and_provider_conversion():
    attached = normalize_images([image(), ImageAttachment("image/jpeg", JPEG)])
    message = user_message("What?", attached)
    validate_history_images([message], enabled=True)
    original = copy.deepcopy(message)
    native = native_messages([message])[0].parts[0].content
    assert native[0] == "What?"
    assert isinstance(native[1], BinaryContent) and native[1].data == PNG and native[1].media_type == "image/png"
    assert isinstance(native[2], BinaryContent) and native[2].data == JPEG and native[2].media_type == "image/jpeg"
    assert message == original
    assert redact_image_messages(message)["images"][0]["data"] == "[image payload omitted]"
    with pytest.raises(ValueError, match="disabled"):
        validate_history_images([message], enabled=False)
    with pytest.raises(ValueError):
        ImageAttachment("image/jpeg", PNG)
    with pytest.raises(ValueError):
        ImageAttachment("image/png", PNG + b"x" * (4 * 1024 * 1024))
    with pytest.raises(ValueError):
        normalize_images([image()] * 5)
    with pytest.raises(ValueError):
        ImageAttachment.from_message_part({"mime_type": "image/png", "data": "!?!?"})
    with pytest.raises(ValueError):
        ImageAttachment.from_message_part({"mime_type": [], "data": attached[0]["data"]})


def test_history_image_budget():
    large = ImageAttachment("image/png", PNG + b"x" * (3 * 1024 * 1024))
    messages = [user_message("Q", normalize_images([large]))] * 3
    with pytest.raises(ValueError, match="8 MiB"):
        validate_history_images(messages, enabled=True)


class Model:
    model = "fake"
    base_url = "http://localhost:9000"
    context_length = None
    last_usage = None
    last_finish_reason = None
    supports_structured_output = False

    def __init__(self):
        self.calls = []
        self.usage_history = []

    async def chat(self, messages, tools, **kwargs):
        self.calls.append((copy.deepcopy(messages), tools))
        return {"role": "assistant", "content": "answer"}


@pytest.mark.asyncio
async def test_real_agent_image_context_history_reset_and_disable(tmp_path):
    model = Model()
    agent = CliAgent(tmp_path, model, (), vision_enabled=True, evidence_enabled=True)
    async with agent:
        assert await agent.ask("First", images=[image()]) == "answer"
        assert agent.history[0] == user_message("First")
        assert len(model.calls) == 2
        assert model.calls[0][0][-1]["images"] == normalize_images([image()])
        assert model.calls[0][1] == []
        assert not any(m.get("images") for m in model.calls[-1][0])
        assert any("image_extractions" in m.get("content", "") for m in model.calls[-1][0])
        assert await agent.ask("Follow-up") == "answer"
        assert len(model.calls) == 3
        assert not any(m.get("images") for m in model.calls[-1][0])
        assert any("image_extractions" in m.get("content", "") for m in model.calls[-1][0])
        assert "agent__request_image_extraction" in {t["function"]["name"] for t in agent._model_tools()}
        agent.reset_history()
        assert not agent._image_context.images and not agent._image_context.extractions
        assert "agent__request_image_extraction" not in {t["function"]["name"] for t in agent._model_tools()}
        assert await agent.ask("New") == "answer"
        assert not any(m.get("images") for m in model.calls[-1][0])
    disabled = CliAgent(tmp_path, Model(), (), vision_enabled=False)
    async with disabled:
        with pytest.raises(ValueError, match="disabled"):
            await disabled.ask("First", images=[image()])
        assert not disabled.model_client.calls
        assert "agent__request_image_extraction" not in disabled._tool_routes


def test_agui_inline_image_normalization_and_snapshot():
    wire = {"id": "u1", "role": "user",
            "content": [{"type": "text", "text": "Question"}, image_part()]}
    incoming = parse_run_input({"threadId": "thread", "runId": "run", "messages": [wire]})
    assert incoming.prompt == "Question"
    assert incoming.images == (image(),)
    assert history_for_model([wire]) == [user_message("Question", normalize_images([image()]))]
    wire["content"][1]["source"]["value"] = "%%%%"
    with pytest.raises(ValueError):
        parse_run_input({"threadId": "thread", "runId": "run", "messages": [wire]})


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_agui_image_api_and_capability(tmp_path, enabled):
    calls = []

    class Agent:
        vision_enabled = enabled

        def __init__(self):
            self.history = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def ask(self, prompt, *, images=()):
            calls.append((prompt, tuple(images), copy.deepcopy(self.history)))
            return "answer"

    service = AgentApiService(lambda session: Agent(), vision_enabled=enabled)
    headers = {"Authorization": f"Bearer {service.token}", "Accept": "text/event-stream"}
    first = {"id": "u", "role": "user", "content": [
        {"type": "text", "text": "Question"}, image_part()
    ]}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service)),
                                     base_url="http://127.0.0.1", headers=headers) as client:
            response = await client.get("/ag-ui/capabilities")
            assert response.json()["multimodal"]["input"]["image"] is enabled
            response = await client.post("/ag-ui", json={"threadId": "thread", "runId": "one",
                                                           "messages": [first]})
            if not enabled:
                assert response.status_code == 400
                assert not calls
                return
            assert response.status_code == 200 and "RUN_FINISHED" in response.text
            assert calls[0] == ("Question", (image(),), [])
            response = await client.post("/ag-ui", json={"threadId": "thread", "runId": "two",
                "messages": [first, {"id": "a", "role": "assistant", "content": "answer"},
                             {"id": "u2", "role": "user", "content": "Follow-up"}]})
            assert response.status_code == 200 and "RUN_FINISHED" in response.text
            assert calls[1][0:2] == ("Follow-up", ())
            assert calls[1][2][0]["images"] == normalize_images([image()])
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_display_history_preserves_images_at_decoded_budget(tmp_path):
    """Two separately padded 4 MiB attachments fit, including after reload."""
    attachments = (
        ImageAttachment("image/png", PNG.ljust(MAX_IMAGE_BYTES, b"a")),
        ImageAttachment("image/jpeg", JPEG.ljust(MAX_IMAGE_BYTES, b"b")),
    )
    store = SessionPersistence(tmp_path)
    service = AgentApiService(
        lambda session: CliAgent(tmp_path, Model(), (), vision_enabled=True, evidence_enabled=False),
        session_storage=store, vision_enabled=True,
    )
    headers = {"Authorization": f"Bearer {service.token}", "Accept": "text/event-stream"}
    messages = []
    expected = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service)),
            base_url="http://127.0.0.1", headers=headers,
        ) as client:
            for index, attachment in enumerate(attachments):
                prompt = f"Question {index}"
                part = attachment.to_message_part()
                messages.append({"id": f"user-{index}", "role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image", "source": {"type": "data", "mimeType": part["mime_type"],
                                                 "value": part["data"]}},
                ]})
                response = await client.post("/ag-ui", json={
                    "threadId": "thread", "runId": f"run-{index}", "messages": messages,
                })
                assert response.status_code == 200 and "RUN_FINISHED" in response.text
                session = service.sessions[service._agui_threads["thread"]]
                messages = list(session.agui_messages)
                expected.extend([user_message(prompt, [part]),
                                 {"role": "assistant", "content": "answer"}])
        assert session.ui_messages == expected
        saved = store.save(session, "Full image budget")
        restored = await service.restore_saved_session(saved["id"])
        assert restored.ui_messages == expected
        assert restored.agent.history == [{k: v for k, v in m.items() if k != "images"} for m in expected]
        assert list(restored.agent._image_context.images.values()) == normalize_images(attachments)
        assert len(restored.agent._image_context.extractions) == 2
        # The display transcript can outlive a compacted model transcript:
        # only when genuinely above the decoded budget drop old images,
        # retaining the textual conversation and the more recent attachments.
        restored._remember("user", "New question", images=(image(),))
        assert restored.ui_messages[0] == {"role": "user", "content": "Question 0"}
        assert restored.ui_messages[1:4] == expected[1:4]
        assert restored.ui_messages[-1] == user_message("New question", normalize_images([image()]))
        validate_history_images(restored.ui_messages, enabled=True)
    finally:
        await service.shutdown()


@pytest.mark.parametrize("at_history_limit", [False, True])
def test_snapshot_round_trip_images(tmp_path, at_history_limit):
    attachments = [image()] if not at_history_limit else [
        ImageAttachment("image/png", PNG.ljust(MAX_IMAGE_BYTES, b"a")),
        ImageAttachment("image/jpeg", JPEG.ljust(MAX_IMAGE_BYTES, b"b")),
    ]
    parts = normalize_images(attachments)
    message = user_message("Question", parts)
    agui = {"role": "user", "id": "m", "content": [
        {"type": "text", "text": "Question"},
        *({"type": "image", "source": {"type": "data", "mimeType": part["mime_type"],
                                       "value": part["data"]}} for part in parts),
    ]}
    state = ProductEvidenceSession()
    if at_history_limit:
        # A normal persisted source also needs room outside the image budget.
        state.tool_results["call-1"] = {"source_ref": "S1"}
        state.source_payloads["call-1"] = "x" * (16 * 1024 * 1024)
        state.evidences["e1"] = {"id": "e1", "tool_calls": [{"call_id": "call-1"}]}
    session = SimpleNamespace(_busy=False, _closed=False, _pending_interrupt=None,
        agent=SimpleNamespace(history=[message], _evidence_state=state),
        ui_messages=[message], agui_messages=[agui])
    store = SessionPersistence(tmp_path)
    saved = store.save(session, "Images")
    assert store.list()[0]["id"] == saved["id"]
    restored = store.load(saved["id"])
    assert restored["history"] == [message]
    assert restored["ui_messages"] == [message]
    assert restored["agui_messages"] == [agui]
    assert restored["evidence"].source_payloads == state.source_payloads


@pytest.mark.asyncio
async def test_shared_model_tool_and_disabled_registration(tmp_path, monkeypatch):
    (tmp_path / "picture.png").write_bytes(PNG)
    config = McpServerConfig(name="os")
    workspace = Workspace.from_directory(tmp_path, config)
    model = Model()
    vision = vision_analysis.VisionConfig(model)
    result = await vision_analysis.analyze_image(
        workspace, "picture.png", "Question", vision, context="context"
    )
    assert result == "answer"
    messages, tools = model.calls[0]
    assert messages[0]["images"] == normalize_images([image()])
    assert "context" in messages[0]["content"] and tools == []
    class FakeMcp:
        def __init__(self, *args, **kwargs):
            self.tools = {}
        def tool(self):
            def register(fn):
                self.tools[fn.__name__] = fn
                return fn
            return register
    monkeypatch.setattr(os_mcp_server, "FastMCP", FakeMcp)
    assert "analyze_image" not in os_mcp_server.create_server(workspace, config).tools
    tool = os_mcp_server.create_server(workspace, config, vision_config=vision).tools["analyze_image"]
    assert await tool("picture.png", "Question") == "answer"


def test_evidence_image_identity_distinguishes_same_text():
    state = ProductEvidenceSession()
    first = state.user_message_for_model("Describe", images=normalize_images([image()]))
    second = state.user_message_for_model("Describe", images=normalize_images([ImageAttachment("image/jpeg", JPEG)]))
    assert first["content"] != second["content"]
    assert first["images"] == normalize_images([image()])
    assert all(base64.b64encode(PNG).decode() not in source for source in state.source_payloads.values())


@pytest.mark.asyncio
async def test_sdk_native_attachment_forwarding(tmp_path, monkeypatch):
    from cli_agent.sdk import AgentBuilder

    model = Model()
    runtime = CliAgent(tmp_path, model, (), vision_enabled=True)

    def prepare(_options, **kwargs):
        config = kwargs["project_config"]
        assert config.vision.enabled
        assert config.vision.resolve(config.model).model == "main"
        return SimpleNamespace(agent=runtime)

    monkeypatch.setattr("cli_agent.sdk.agent.prepare_agent", prepare)
    async with AgentBuilder().with_project_config(workspace=tmp_path, model="main",
                                                  vision={"enabled": True}).build() as agent:
        result = await agent.ask("Question", images=[image()])
        assert result.answer == "answer"
        assert runtime.history[0] == user_message("Question")
        assert model.calls[0][0][-1]["images"] == normalize_images([image()])
        assert not any(m.get("images") for m in model.calls[-1][0])
        assert any(event.phase == "image_extraction" for event in result.events)


@pytest.mark.asyncio
async def test_validation_receives_cited_image_not_description_alone():
    from evidence_test_support import invoke_evidence
    state = ProductEvidenceSession()
    input_message = state.user_message_for_model("Describe", current=True, images=normalize_images([image()]))
    requests = []

    class Validator:
        async def chat(self, *, messages, tools):
            requests.append(messages)
            return {"content": json.dumps({"status": "supported", "reason": "checked image"})}

    agent = SimpleNamespace(_evidence_validation_enabled=True, model_client=Validator(),
                            _last_working_messages=[input_message])
    args = {"id": "finding", "type": "observation", "statement": "Image finding",
            "source_refs": [state.current_user_source_ref]}
    assert (await invoke_evidence(agent, state, "add_evidence", args))["validation_status"] == "supported"
    assert requests[0][1]["images"] == normalize_images([image()])
    assert json.loads(requests[0][1]["content"])["sources"][0]["attached_image_positions"] == [1]
    agent._last_working_messages = []
    result = await invoke_evidence(agent, state, "update_evidence",
                                   {"id": args["id"], "statement": "New image finding"})
    assert result["status"] == "error"
    assert "image unavailable" in result["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "ollama"])
async def test_live_stdio_vision_tool_is_opt_in(tmp_path, monkeypatch, provider):
    """Actual built-in subprocess and an in-process OpenAI-compatible test endpoint."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from cli_agent.sdk import AgentBuilder

    requests = []
    authorizations = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            authorizations.append(self.headers.get("Authorization"))
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"id": "chatcmpl-vision", "object": "chat.completion", "created": 1700000000,
                               "model": "vision", "choices": [{"index": 0, "message": {"role": "assistant", "content": "vision answer"},
                                             "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (tmp_path / "picture.png").write_bytes(PNG)
    monkeypatch.setenv("VISION_MODEL", "legacy")
    monkeypatch.setenv("SDK_VISION_TEST_KEY", "fake-test-key")
    try:
        for enabled in (False, True):
            async def approve(*_args):
                return True
            builder = AgentBuilder().with_project_config(
                workspace=tmp_path, workspace_access="read", provider="openai", model="main",
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                vision={"enabled": enabled, "model": "specialized", "provider": provider,
                        "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
                        "api_key_env": "SDK_VISION_TEST_KEY"},
            ).with_approval_callback(approve)
            async with builder.build() as agent:
                tools = {tool.name: tool for tool in await agent.list_tools()}
                assert ("os__analyze_image" in tools) is enabled
                if enabled:
                    assert tools["os__analyze_image"].approval_required
                    result = await agent.mcp.call_tool("os__analyze_image", path="picture.png", question="Question")
                    assert not result.is_error
        assert authorizations == ["Bearer fake-test-key"]
        assert len(requests) == 1
        assert requests[0]["model"] == "specialized"
        assert requests[0]["messages"][0]["content"][-1]["image_url"]["url"].startswith("data:image/png;base64,")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "ollama"])
@pytest.mark.parametrize("policy_source", ["python", "file"])
async def test_sdk_vision_uses_effective_remote_admin_policy(tmp_path, monkeypatch, policy_source, provider):
    """The actual OS subprocess must not fall back to the machine admin file."""
    from cli_agent.sdk import AgentBuilder
    from cli_agent.settings.admin_config import ModelCredentialRule

    monkeypatch.setenv("SDK_VISION_TEST_KEY", "fake-test-key")
    builder = AgentBuilder().with_project_config(
        workspace=tmp_path, workspace_access="read", vision={
            "enabled": True, "provider": provider, "model": "vision",
            "base_url": "https://vision.example.invalid/v1", "api_key_env": "SDK_VISION_TEST_KEY",
        },
    )
    if policy_source == "python":
        builder.with_admin_config(
            model_allowed_hosts=["localhost", "vision.example.invalid"],
            model_credentials=[ModelCredentialRule(provider, "vision.example.invalid", ("SDK_VISION_TEST_KEY",))],
        )
    else:
        path = tmp_path / "admin-policy.toml"
        path.write_text(
            '[network]\nmodel_allowed_hosts=["localhost", "vision.example.invalid"]\n'
            f'[[model.credentials]]\nprovider="{provider}"\nhost="vision.example.invalid"\n'
            'allowed_api_key_envs=["SDK_VISION_TEST_KEY"]\n', encoding="utf-8",
        )
        builder.with_admin_config(path=path)
    async with builder.build() as agent:
        # Registration initializes the adapter but makes no external request.
        assert "os__analyze_image" in {tool.name for tool in await agent.list_tools()}


@pytest.mark.parametrize("provider", ["openai", "ollama"])
@pytest.mark.parametrize("allowed_hosts,allowed_credentials,error", [
    (["localhost"], ["CLI_AGENT_VISION_API_KEY"], ValueError),
    (["vision.example.invalid"], ["OTHER_KEY"], PermissionError),
])
def test_subprocess_vision_policy_still_checks_host_and_credential(
    monkeypatch, allowed_hosts, allowed_credentials, error, provider,
):
    monkeypatch.setenv("CLI_AGENT_VISION_API_KEY", "fake-test-key")
    monkeypatch.setenv("CLI_AGENT_VISION_CONFIG", json.dumps({
        "model_config": {
            "provider": provider, "model": "vision",
            "base_url": "https://vision.example.invalid/v1", "api_key_env": "CLI_AGENT_VISION_API_KEY",
        },
        "model_allowed_hosts": allowed_hosts,
        "model_credentials": [{"provider": provider, "host": "vision.example.invalid",
                               "allowed_api_key_envs": allowed_credentials}],
        "tls_trust": [],
    }))
    with pytest.raises(error):
        vision_analysis.vision_config_from_environment()


@pytest.mark.asyncio
async def test_image_extraction_precedes_planning_and_uses_vision_override(tmp_path, monkeypatch):
    from cli_agent.settings.config import ModelConfig

    order = []
    vision = Model()
    vision.model = "vision"
    main = Model()

    async def visual_chat(messages, tools, **kwargs):
        order.append("image_extraction")
        assert tools == []
        assert messages[-1]["images"] == normalize_images([image()])
        assert "Read the error" in messages[-1]["content"]
        return {"role": "assistant", "content": "The screenshot shows ERROR 42."}

    async def text_chat(messages, tools, **kwargs):
        assert not any(m.get("images") for m in messages)
        assert any("ERROR 42" in (m.get("content") or "") for m in messages)
        order.append("planning" if len(order) == 1 else "main")
        return {"role": "assistant", "content": '{"plan": null}' if len(order) == 2 else "answer"}

    vision.chat = visual_chat
    main.chat = text_chat
    config = ModelConfig(model="vision")
    def create(config_arg, **kwargs):
        assert config_arg == config
        return vision
    monkeypatch.setattr("cli_agent.runtime.image_extraction.create_model_client", create)
    async with CliAgent(tmp_path, main, (), planning_enabled=True,
                        vision_enabled=True, vision_model_config=config) as agent:
        assert await agent.ask("Read the error", images=[image()]) == "answer"
        assert order == ["image_extraction", "planning", "main"]
        assert agent._image_context.extractions[0]["model"] == "vision"
        catalog = agent._evidence_state.tool_results
        assert any(v["tool_name"] == "image_extraction" for v in catalog.values())


@pytest.mark.asyncio
async def test_reextraction_and_visual_validation_only_use_cited_image(tmp_path):
    from cli_agent.runtime.image_extraction import image_reference, REQUEST_IMAGE_EXTRACTION
    from evidence_test_support import invoke_evidence

    model = Model()
    async with CliAgent(tmp_path, model, (), vision_enabled=True,
                        evidence_validation_enabled=True) as agent:
        await agent.ask("First", images=[image()])
        other = ImageAttachment("image/jpeg", JPEG)
        await agent.ask("Second", images=[other])
        ref = image_reference(normalize_images([image()])[0])
        session, name, _ = agent._tool_routes[REQUEST_IMAGE_EXTRACTION]
        result = await session.call_tool(name, {"image_ref": ref, "question": "Read the small label"})
        assert not result.isError
        assert model.calls[-1][0][-1]["images"] == normalize_images([image()])
        assert result.structuredContent["source_ref"].startswith("C")
        source_ref = result.structuredContent["source_ref"]
        args = {"id": "finding", "type": "observation", "statement": "Image finding",
                "source_refs": [source_ref]}

        async def validate_chat(messages, tools, **kwargs):
            assert messages[-1]["images"] == normalize_images([image()])
            return {"content": json.dumps({"status": "supported", "reason": "checked image"})}

        model.chat = validate_chat
        assert (await invoke_evidence(agent, agent._evidence_state, "add_evidence", args))["validation_status"] == "supported"
        del agent._image_context.images[ref]
        result = await invoke_evidence(agent, agent._evidence_state, "update_evidence",
                                       {"id": args["id"], "statement": "New image finding"})
        assert result["status"] == "error"
        assert "image unavailable" in result["reason"]
        assert (await session.call_tool(name, {"image_ref": ref, "question": "Read again"})).isError


def test_image_archive_evicts_originals_but_preserves_text_sources():
    from cli_agent.runtime.image_extraction import ImageContext
    archive = ImageContext()
    first = normalize_images([ImageAttachment("image/png", PNG.ljust(MAX_IMAGE_BYTES, b"a"))])
    second = normalize_images([ImageAttachment("image/png", PNG.ljust(MAX_IMAGE_BYTES, b"b"))])
    third = normalize_images([ImageAttachment("image/png", PNG.ljust(MAX_IMAGE_BYTES, b"c"))])
    refs = archive.archive(first)
    archive.remember(refs, "First", "Visible text", "vision")
    archive.archive(second)
    archive.archive(third)
    assert refs[0] not in archive.images
    assert archive.extractions[0]["image_refs"] == refs
    assert ImageContext.from_snapshot(archive.snapshot()).snapshot() == archive.snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("vision_override", [False, True])
async def test_configured_vision_inherits_parent_retry_policy(tmp_path, monkeypatch, vision_override):
    from cli_agent.models.model import ModelRequestError, ModelRetryPolicy, RetryingModelClient, TokenUsage
    from cli_agent.runtime.image_extraction import REQUEST_IMAGE_EXTRACTION, image_reference
    from evidence_test_support import invoke_evidence

    cfg = tmp_path / "config.toml"
    cfg.write_text('[model]\nmodel="main"\n[vision]\nenabled=true\n'
                   + ('model="specialized"\n' if vision_override else ""), encoding="utf-8")
    options = vision_agent_options(load_config(cfg))
    main = Model()
    vision = Model()
    vision.model = options["vision_model_config"].model
    policy = ModelRetryPolicy(max_attempts=2, initial_delay_seconds=0)
    parent = RetryingModelClient(main, policy)
    usage = TokenUsage(10, 5, 15)
    attempts = {"extraction": 0, "validation": 0}

    async def visual_chat(messages, tools, **kwargs):
        assert tools == []
        assert messages[-1]["images"] == normalize_images([image()])
        phase = "validation" if "evidence" in json.loads(messages[-1]["content"]) else "extraction"
        attempts[phase] += 1
        if attempts[phase] % 2:
            raise ModelRequestError("transient", retryable=True)
        vision.usage_history.append(usage)
        if phase == "validation":
            return {"content": json.dumps({"status": "supported", "reason": "checked image"})}
        return {"role": "assistant", "content": "The screenshot shows ERROR 42."}

    vision.chat = visual_chat
    monkeypatch.setattr("cli_agent.runtime.image_extraction.create_model_client", lambda *a, **kw: vision)
    async with CliAgent(tmp_path, parent, (), evidence_validation_enabled=True, **options) as agent:
        assert await agent.ask("Read the error", images=[image()]) == "answer"
        assert attempts == {"extraction": 2, "validation": 0}
        assert isinstance(agent._image_model_client, RetryingModelClient)
        assert agent._image_model_client._policy is policy
        assert parent.usage_history == [usage]

        ref = image_reference(normalize_images([image()])[0])
        session, name, _ = agent._tool_routes[REQUEST_IMAGE_EXTRACTION]
        result = await session.call_tool(name, {"image_ref": ref, "question": "Read the label again"})
        assert not result.isError
        assert attempts == {"extraction": 4, "validation": 0}
        args = {"id": "finding", "type": "observation", "statement": "ERROR 42 is visible.",
                "source_refs": [result.structuredContent["source_ref"]]}
        assert (await invoke_evidence(agent, agent._evidence_state, "add_evidence", args))["validation_status"] == "supported"
        assert attempts == {"extraction": 4, "validation": 2}
        assert len(agent._evidence_validation_runs) == 1
        assert parent.usage_history == [usage, usage, usage]

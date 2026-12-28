"""Public SDK phase, session and evidence contracts through real HTTP model calls."""
from __future__ import annotations

import json
import re

import pytest

from cli_agent.sdk import ImageAttachment

from .harness import call, calls, contains, offered

ADD = "agent__add_evidence"
WRITE = "os__write_file"


async def test_history_is_persistent_until_reset_and_events_are_balanced(contract):
    first_prompt, first_answer = "initial-personal-marker", "first-answer-marker"

    def followup(req):
        assert contains(req, first_prompt)
        assert contains(req, first_answer)
        return "second"

    def after_reset(req):
        assert not contains(req, first_prompt)
        assert not contains(req, first_answer)
        return "third"

    contract.provider.script(first_answer, followup, after_reset)
    async with contract.builder().build() as agent:
        first = await agent.ask(first_prompt)
        assert first.answer == first_answer
        assert first.events[0].type == "run_started"
        assert first.events[-1].type == "run_finished"
        assert first.events[-1].status == "success"
        assert first.usage.total_tokens == 15
        starts = {e.call_id for e in first.events if e.type == "model_started"}
        ends = {e.call_id for e in first.events if e.type == "model_finished"}
        assert starts and starts == ends
        assert (await agent.get_state()).history_length == 2
        assert (await agent.ask("Follow up")).answer == "second"
        assert (await agent.get_state()).history_length == 4
        await agent.reset_history()
        assert (await agent.get_state()).history_length == 0
        assert (await agent.ask("New task")).answer == "third"


@pytest.mark.parametrize("enabled", [False, True])
async def test_planning_switch_controls_phase_and_planner_cannot_write(contract, enabled):
    contract.project(agent_options=f"planning_enabled = {str(enabled).lower()}")
    approvals = []
    target = contract.workspace / "planner-write.txt"

    async def approve(name, arguments):
        approvals.append(name)
        return True

    def planning(req):
        assert WRITE not in offered(req)
        return calls(call(WRITE, {"path": target.name, "content": "not permitted"}))

    def main(req):
        assert WRITE in offered(req)
        assert not target.exists()
        return "main-answer"

    if enabled:
        # Planning signals a no-plan result through its output tool. It must not be
        # able to dispatch an ordinary write tool, even with blanket approval.
        contract.provider.script(planning, calls(call('final_result', {'plan': None})), main)
    else:
        contract.provider.script(main)
    async with contract.builder(workspace_access="write").with_approval_callback(approve).build() as agent:
        result = await agent.ask("Plan and answer")
    phases = [e.phase for e in result.events if e.type == "model_started"]
    assert ("planning" in phases) is enabled
    assert "main" in phases
    assert not target.exists()
    assert not approvals
    assert result.answer == "main-answer"


@pytest.mark.parametrize("validation,status", [(False, None), (True, "supported"), (True, "contradicted")])
async def test_evidence_validation_configuration_and_session_commit(contract, validation, status):
    contract.project(agent_options=f"evidence_validation_enabled = {str(validation).lower()}")
    source_data = "CONTRACT-SOURCE-481516"
    finding = "CONTRACT-FINDING-481516"
    unrelated_history = "unrelated-history-should-not-reach-validator"

    def save_evidence(req):
        # Obtain a source alias from the actual registered user context in
        # the wire messages, rather than fabricating a private source ID.
        content = json.dumps(req["messages"], ensure_ascii=False)
        matching = re.findall(r"Quelle (C[1-9][0-9]*): user_message", content)
        assert matching and contains(req, source_data)
        return calls(call(ADD, {"id": "contract_finding", "type": "observation",
                                "statement": finding, "source_refs": [matching[-1]]}))

    def validate(req):
        assert contains(req, source_data)
        assert contains(req, finding)
        assert not contains(req, unrelated_history)
        assert not offered(req), "validator must not acquire execution tools"
        return json.dumps({"status": status, "reason": "synthetic validation result"})

    def next_turn(req):
        assert contains(req, finding) is (status != "contradicted")
        return "following answer"

    contract.provider.script("earlier answer", save_evidence)
    if validation:
        contract.provider.script(validate)
    contract.provider.script("answered", next_turn)
    async with contract.builder(workspace_access="write").build() as agent:
        await agent.ask(unrelated_history)
        assert ADD in {t.name for t in await agent.list_tools()}
        result = await agent.ask(source_data)
        assert result.answer == "answered"
        assert any(e.type == "model_started" and e.phase == "evidence_validation"
                   for e in result.events) is validation
        assert (await agent.ask("Check saved findings")).answer == "following answer"


async def test_evidence_and_sub_runs_disabled_do_not_expose_or_commit_tools(contract):
    contract.project(agent_options="evidence_enabled = false\nsub_runs_enabled = false")

    def malicious(req):
        assert ADD not in offered(req)
        assert "agent__start_sub_run" not in offered(req)
        return calls(call(ADD, {"id": "forged", "type": "observation",
                                "statement": "FORGED-FINDING", "source_refs": ["C1"]}))

    def followup(req):
        assert not contains(req, "FORGED-FINDING")
        return "second"

    contract.provider.script(malicious, "first", followup)
    async with contract.builder().build() as agent:
        assert (await agent.ask("Attempt to save evidence")).answer == "first"
        assert (await agent.ask("Inspect next task")).answer == "second"


async def test_vision_disabled_rejects_attachment_before_any_model_call(contract):
    contract.project(extra="[vision]\nenabled = false\n")
    image = ImageAttachment("image/png", b"\x89PNG\r\n\x1a\n" + b"synthetic-image")
    async with contract.builder().build() as agent:
        with pytest.raises(ValueError):
            await agent.ask("Analyze this", images=[image])
    assert not contract.provider.requests


async def test_json_response_contract_on_real_engine(contract):
    # The framework may choose a native JSON schema or a text response. The
    # caller must receive parsed JSON, never Markdown fences or prose.
    contract.provider.script('{"ok":true,"value":7}')
    async with contract.builder(response_format="json").build() as agent:
        result = await agent.ask("Return a JSON object")
    assert result.parsed == {"ok": True, "value": 7}
    assert json.loads(result.answer) == result.parsed


async def test_ollama_configuration_and_builtin_data_calculation(contract, monkeypatch):
    from cli_agent.runtime import agent_mcp

    def unexpected_worker(*args, **kwargs):
        pytest.fail("The pure calculator must execute in-process.")

    monkeypatch.setattr(agent_mcp, "stdio_client", unexpected_worker)
    contract.project()
    config = contract.config.read_text().replace('provider = "openai"', 'provider = "ollama"')
    contract.config.write_text(config, encoding="utf-8")

    def calculate(req):
        assert "data__calculate" in offered(req)
        assert "os__read_file" not in offered(req)
        assert "os__write_file" not in offered(req)
        return calls(call("data__calculate", {"expression": "123 * 456"}))

    def result(req):
        assert contains(req, "56088")
        return "56088"

    contract.provider.script(calculate, result)
    async with contract.builder(with_data=True).build() as agent:
        response = await agent.ask("Calculate 123 times 456")
        assert response.answer == "56088"
        assert any(t.name == "data__calculate" and t.status == "success" for t in response.tool_calls)


async def test_skills_activation_and_resource_access_stay_in_skill_root(contract):
    skill_root = contract.root / "skills"
    skill = skill_root / "development"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: development\ndescription: Contract test skill\n---\n"
                                  "SKILL-INSTRUCTION-MARKER", encoding="utf-8")
    (skill / "guide.md").write_text("RESOURCE-ALLOWED-MARKER", encoding="utf-8")
    (skill_root / "private.txt").write_text("SKILL-OUTSIDE-MARKER", encoding="utf-8")
    contract.project(extra=f'[skills]\nenabled = true\npaths = [{json.dumps(str(skill_root))}]\n')
    activate = "agent__activate_skill"
    read = "agent__read_skill_resource"

    def discover(req):
        assert activate in offered(req)
        assert read not in offered(req)
        return calls(call(activate, {"name": "development"}))

    def request_resource(req):
        assert read in offered(req)
        assert contains(req, "SKILL-INSTRUCTION-MARKER")
        return calls(call(read, {"skill": "development", "path": "guide.md"}))

    def try_escape(req):
        assert contains(req, "RESOURCE-ALLOWED-MARKER")
        return calls(call(read, {"skill": "development", "path": "../private.txt"}))

    def finish(req):
        assert not contains(req, "SKILL-OUTSIDE-MARKER")
        return "done"

    contract.provider.script(discover, request_resource, try_escape, finish)
    async with contract.builder().build() as agent:
        assert (await agent.ask("Use the development skill")).answer == "done"


@pytest.mark.parametrize("override", [False, True])
async def test_vision_accepts_new_image_when_enabled(contract, override):
    import base64

    image_bytes = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"
    image_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode()
    extracted = "VISUAL-OBSERVATION-481516"
    contract.project(agent_options="planning_enabled = true",
                     extra='[vision]\nenabled = true\n' +
                           ('model = "contract-vision"\n' if override else ""))

    def extract(req):
        assert contains(req, image_url)
        assert not offered(req)
        assert req["model"] == ("contract-vision" if override else "contract-model")
        assert contains(req, "Analyze the image")
        return extracted

    def planning(req):
        assert req["model"] == "contract-model"
        assert not contains(req, image_url)
        assert contains(req, extracted)
        assert WRITE not in offered(req)
        return calls(call('final_result', {'plan': None}))

    def main(req):
        assert req["model"] == "contract-model"
        assert not contains(req, image_url)
        assert contains(req, extracted)
        return "image answer"

    def followup(req):
        assert not contains(req, image_url)
        assert contains(req, extracted)
        return "follow-up answer"

    contract.provider.script(extract, planning, main, planning, followup)
    async with contract.builder().build() as agent:
        result = await agent.ask("Analyze the image", images=[ImageAttachment("image/png", image_bytes)])
        assert result.answer == "image answer"
        phases = [e.phase for e in result.events if e.type == "model_started"]
        assert phases == ["image_extraction", "planning", "main"]
        next_result = await agent.ask("Follow up")
        assert next_result.answer == "follow-up answer"
        assert not any(e.phase == "image_extraction" for e in next_result.events)
    assert sum(contains(req, image_url) for req in contract.provider.requests) == 1

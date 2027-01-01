import asyncio
import json
from types import SimpleNamespace

import pytest

import cli_agent.platform.execution as execution
import cli_agent.workflows.flow as runner
from cli_agent.workflows.flow_output_validator import (
    prepare_validator_config, validate_answer,
)


def make_flow(root, *, script=None):
    (root / "prompt.md").write_text("Produce JSON.", encoding="utf-8")
    (root / "config.toml").write_text(
        '[model]\nprovider = "ollama"\nmodel = "test"\nbase_url = "http://localhost:11434/v1"\n',
        encoding="utf-8",
    )
    (root / "validator.py").write_text(
        script or (
            "import json, sys\n"
            "data = json.load(sys.stdin)\n"
            "assert data['step_id'] in ('good', 'bad')\n"
            "assert data['inputs'] == {} and data['item'] is None\n"
            "assert data['flow_input'] == {} and data['iteration_id'] is None\n"
            "print(json.dumps({'valid': True} if data['output']['id'] == 'known' "
            "else {'valid': False, 'error': 'Unknown ID'}))\n"
        ),
        encoding="utf-8",
    )
    path = root / "flow.toml"
    path.write_text(
        "version = 1\n" + "".join(
            f'[[steps]]\nid = "{name}"\nconfig = "config.toml"\n'
            'prompt_file = "prompt.md"\nresponse_format = "json"\n'
            f'output = "{name}.json"\n'
            '[steps.output_validator]\npath = "validator.py"\nretries = 2\n'
            for name in ("good", "bad")
        ),
        encoding="utf-8",
    )
    return runner.load_flow(path, workspace=root)


@pytest.mark.asyncio
async def test_resume_rejects_and_regenerates_only_invalid_checkpoint(tmp_path, monkeypatch):
    flow = make_flow(tmp_path)
    good = tmp_path / "good.json"
    bad = tmp_path / "bad.json"
    good.write_text('{ "id": "known" }', encoding="utf-8")
    bad.write_text('{"id":"unknown"}', encoding="utf-8")
    calls = []

    async def fake_run_once(options, *, dependencies=None):
        calls.append(options.output)
        assert not options.output.exists()
        assert options.validation_retries == 2
        assert await options.answer_validator('{"id":"unknown"}') == "Unknown ID"
        answer = '{"id":"known"}'
        assert await options.answer_validator(answer) is None
        options.output.write_text(answer, encoding="utf-8")
        return SimpleNamespace(answer=answer, web_context_statuses=())

    monkeypatch.setattr(runner, "run_once", fake_run_once)
    with pytest.raises(ValueError, match="bad.json.*Unknown ID"):
        await runner.run_flow(flow, workspace=tmp_path)
    assert calls == []
    assert bad.read_text() == '{"id":"unknown"}'
    await runner.run_flow(flow, workspace=tmp_path, delete_invalid_checkpoints=True)
    assert calls == [bad]
    assert good.read_text() == '{ "id": "known" }'
    assert json.loads(bad.read_text()) == {"id": "known"}
    await runner.run_flow(flow, workspace=tmp_path, delete_invalid_checkpoints=True)
    assert calls == [bad]


@pytest.mark.asyncio
@pytest.mark.parametrize("script,match", [
    ("raise RuntimeError('bug')", "exited with code"),
    ("print('{}')", "Invalid output_validator response"),
    ("print('not JSON')", "valid JSON"),
])
async def test_validator_failure_preserves_existing_checkpoint(tmp_path, script, match):
    flow = make_flow(tmp_path, script=script)
    checkpoint = tmp_path / "good.json"
    checkpoint.write_text('{"id":"known"}', encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        await runner.run_flow(flow, workspace=tmp_path, delete_invalid_checkpoints=True)
    assert checkpoint.read_text() == '{"id":"known"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["once", "conversation"])
@pytest.mark.parametrize("accept", [True, False])
async def test_execution_retries_before_writing(tmp_path, monkeypatch, mode, accept):
    answers = iter(['{"id":"bad"}', '{"id":"known"}' if accept else '{"id":"bad"}'])
    prompts = []
    writes = []

    class Agent:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def ask(self, prompt):
            prompts.append(prompt)
            assert not writes
            if prompt == "tokens":
                return "usage"
            if prompt == "context":
                return "context answer"
            return next(answers)

    async def validator(answer):
        assert not writes
        return None if json.loads(answer)["id"] == "known" else "Unknown ID"

    prepared = execution.PreparedAgent(
        agent=Agent(), config=execution.AppConfig(), file_contexts=(),
        output_target=SimpleNamespace(write_text=writes.append),
    )
    monkeypatch.setattr(execution, "prepare_agent", lambda *a, **k: prepared)
    kwargs = dict(workspace=tmp_path, answer_validator=validator, validation_retries=1)
    if mode == "once":
        call = execution.run_once(execution.OneShotRunOptions(prompt="task", **kwargs))
    else:
        call = execution.run_conversation(execution.ConversationRunOptions(
            prompts=("context", "task"), **kwargs,
        ))
    if accept:
        result = await call
        assert writes == [result.answer] == ['{"id":"known"}']
    else:
        with pytest.raises(ValueError, match="Unknown ID"):
            await call
        assert not writes
    assert sum("Unknown ID" in prompt for prompt in prompts) == 1


@pytest.mark.asyncio
async def test_validator_subprocess_receives_task_context(tmp_path):
    (tmp_path / "validator.py").write_text(
        "import json, sys\n"
        "data = json.load(sys.stdin)\n"
        "assert data['inputs']['source']['name'] == 'Prüfung'\n"
        "assert data['item']['id'] == 'a' and data['iteration_id'] == 'a'\n"
        "print(json.dumps({'valid': data['output']['id'] == data['item']['id']}))\n",
        encoding="utf-8",
    )
    config = prepare_validator_config(tmp_path, {"path": "validator.py"})
    assert await validate_answer(
        workspace=tmp_path, config=config, envelope_json=json.dumps({
            "inputs": {"source": {"name": "Prüfung"}}, "item": {"id": "a"},
            "iteration_id": "a", "output": {"id": "a"},
        }),
    ) is None


@pytest.mark.parametrize("config", [
    {"path": "${item.script}"},
    {"path": "validator.py", "retries": -1},
    {"path": "validator.py", "retries": True},
    {"path": "validator.py", "args": ["${item.id}"]},
])
def test_config_rejects_dynamic_or_invalid_values(tmp_path, config):
    (tmp_path / "validator.py").write_text("print('{}')", encoding="utf-8")
    with pytest.raises(ValueError, match="output_validator"):
        prepare_validator_config(tmp_path, config)


def test_validator_source_is_reserved(tmp_path):
    flow = make_flow(tmp_path)
    reserved = runner._reserved_flow_input_paths(flow, workspace=tmp_path)
    assert runner._filesystem_path_key(tmp_path / "validator.py") in reserved


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [False, True])
async def test_native_flow_validation_retries_inside_main_graph(tmp_path, monkeypatch, reject):
    from test_agent import RecordingModel
    from cli_agent.runtime.agent import CliAgent

    exact = '[0.12345678901234567890123456789]'
    model = RecordingModel([{"role": "assistant", "content": value} for value in [
        "not JSON", '{"wrong": 1}', '[0]', ' ```json\n' + exact + '\n``` ',
    ]])
    class Agent(CliAgent):
        async def __aenter__(self):
            self._exit_stack = SimpleNamespace()
            return self

        async def __aexit__(self, *_):
            pass

        async def ask(self, prompt, **kwargs):
            if prompt == "tokens":
                return "usage"
            return await super().ask(prompt, **kwargs)

        async def _run_preparation_phases(self, *args, **kwargs):
            preparations.append(True)
            return await super()._run_preparation_phases(*args, **kwargs)

    preparations, writes, candidates = [], [], []
    schema = {"type": "array", "items": {"type": "number"}}
    agent = Agent(tmp_path, model, (), response_format="json", output_schema=schema)
    async def validator(answer):
        assert not writes
        candidates.append(answer)
        return "Invalid value" if reject or answer == "[0]" else None

    monkeypatch.setattr(execution, "prepare_agent", lambda *a, **k: execution.PreparedAgent(
        agent=agent, config=execution.AppConfig(), file_contexts=(),
        output_target=SimpleNamespace(write_text=writes.append),
    ))
    call = execution.run_once(execution.OneShotRunOptions(
        workspace=tmp_path, prompt="task", response_format="json",
        output_schema=schema, answer_validator=validator, validation_retries=1,
    ))
    if reject:
        with pytest.raises(ValueError, match="Invalid value"):
            await call
        assert writes == []
    else:
        result = await call
        assert result.answer == exact
        assert writes == [exact]
    assert candidates == ["[0]", exact]
    assert len(preparations) == 1
    assert len(model.calls) == 4
    assert "Invalid value" in model.calls[-1][0][-1]["content"]

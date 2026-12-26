"""External orchestration roots and typed root invocation regression tests."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli_agent.workflows.flow as flow_module
from cli_agent.workflows.flow import load_flow, run_flow, validate_flow
from cli_agent.workflows.flow_invocation import load_inputs, validate_inputs


def setup(tmp_path: Path, *, compact: bool = False):
    root, workspace = tmp_path / "flows", tmp_path / "project"
    root.mkdir()
    workspace.mkdir()
    (root / "scripts").mkdir()
    (root / "scripts/work.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "data=json.load(sys.stdin)\n"
        "p=Path('calls'); p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
        "print(json.dumps(data['flow_input']))\n", encoding="utf-8",
    )
    (root / "child.toml").write_text(
        'version = 1\ninputs = ["folder", "value"]\nresult = "steps.work.output"\n'
        + ('[checkpoint]\nretain_intermediate = false\n' if compact else '')
        + '[[steps]]\nid = "work"\noutput = "${input.folder}/result.json"\n'
        '[steps.python_script]\npath = "scripts/work.py"\n', encoding="utf-8",
    )
    (root / "main.toml").write_text(
        'version = 1\ninputs = ["folder", "value"]\n'
        '[[steps]]\nid = "child"\nflow = "child.toml"\n'
        '[steps.input]\nfolder = "${input.folder}"\nvalue = "${input.value}"\n',
        encoding="utf-8",
    )
    return root, workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True])
async def test_external_subflow_script_and_resume(tmp_path, compact):
    root, workspace = setup(tmp_path, compact=compact)
    with pytest.raises(ValueError):
        load_flow(root / "main.toml", workspace=workspace)
    flow = load_flow(Path("main.toml"), workspace=workspace, flow_root=root)
    inputs = {"folder": "state", "value": {"number": 7, "enabled": True}}
    validate_flow(flow, workspace=workspace, flow_input=inputs)
    await run_flow(flow, workspace=workspace, flow_input=inputs)
    await run_flow(flow, workspace=workspace, flow_input=inputs)
    assert (workspace / "calls").read_text() == "x"
    assert json.loads((workspace / "state/result.json").read_text()) == inputs
    assert not (root / "state").exists()
    assert not (root / ".cli-agent").exists()
    assert not (workspace / ".cli-agent/flow-input-checkpoints").exists()
    if compact:
        assert list((workspace / ".cli-agent/flow-checkpoints").glob("*.json"))
    else:
        # Ordinary checkpoints intentionally retain their historical path-based semantics.
        await run_flow(flow, workspace=workspace, flow_input={**inputs, "value": 8})
        assert (workspace / "calls").read_text() == "x"
        assert json.loads((workspace / "state/result.json").read_text()) == inputs
    await run_flow(flow, workspace=workspace, flow_input={"folder": "other", "value": 8})
    assert (workspace / "calls").read_text() == "xx"
    if compact:
        assert len(list((workspace / ".cli-agent/flow-checkpoints").glob("*.json"))) == 2


@pytest.mark.asyncio
async def test_root_inputs_and_output_escape(tmp_path):
    root, workspace = setup(tmp_path)
    flow = load_flow(Path("main.toml"), workspace=workspace, flow_root=root)
    with pytest.raises(ValueError, match="missing"):
        await run_flow(flow, workspace=workspace)
    with pytest.raises(ValueError, match="unknown"):
        await run_flow(flow, workspace=workspace, flow_input={"folder": "x", "value": 1, "extra": 1})
    for path in ("../flows", str(root)):
        with pytest.raises(ValueError):
            await run_flow(flow, workspace=workspace, flow_input={"folder": path, "value": 1})
    assert not (workspace / "calls").exists()


@pytest.mark.asyncio
async def test_external_prompt_schema_and_context(tmp_path, monkeypatch):
    root, workspace = setup(tmp_path)
    (root / "prompt.md").write_text("ROOT {{var:name}}", encoding="utf-8")
    (root / "system.md").write_text("Trusted system", encoding="utf-8")
    (root / "schema.json").write_text('{"type":"object"}', encoding="utf-8")
    (workspace / "prompt.md").write_text("WRONG", encoding="utf-8")
    (workspace / "context.txt").write_text("workspace data", encoding="utf-8")
    (root / "context.txt").write_text("wrong data", encoding="utf-8")
    (root / "model.toml").write_text(
        'version = 1\ninputs = ["name"]\nsystem_prompt_file = "system.md"\n'
        '[[steps]]\nid = "ask"\nprompt_file = "prompt.md"\n'
        'add_file_context = ["context.txt"]\noutput = "answer.json"\n'
        'response_format = "json"\noutput_schema = "schema.json"\n'
        '[steps.vars]\nname = "${input.name}"\n', encoding="utf-8",
    )
    calls = []
    async def fake(options, *, dependencies=None):
        calls.append(options)
        options.output.write_text('{"ok":true}', encoding="utf-8")
        return SimpleNamespace(answer='{"ok":true}', web_context_statuses=())
    monkeypatch.setattr(flow_module, "run_once", fake)
    flow = load_flow(Path("model.toml"), workspace=workspace, flow_root=root)
    await run_flow(flow, workspace=workspace, flow_input={"name": "test"})
    assert calls[0].prompt == "ROOT test"
    assert calls[0].workspace == workspace
    assert calls[0].context_files == (workspace / "context.txt",)
    assert all(path.is_relative_to(workspace) for path in calls[0].mutation_protected_paths)
    assert not (root / "answer.json").exists()


def test_input_file_and_overrides(tmp_path):
    path = tmp_path / "inputs.toml"
    path.write_text('name = "old"\nitems = [1, 2]\n', encoding="utf-8")
    assert validate_inputs(("name", "items"), load_inputs(path, ["name=new"])) == {"name": "new", "items": [1, 2]}
    with pytest.raises(ValueError, match="unique"):
        load_inputs(path, ["name=x", "name=y"])
    path = tmp_path / "inputs.json"
    path.write_text('{"name":1,"name":2}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        load_inputs(path, [])
    with pytest.raises(ValueError):
        validate_inputs(("x",), {"x": float("nan")})


def test_external_flow_symlink_rejected(tmp_path):
    root, workspace = setup(tmp_path)
    link = root / "linked.toml"
    try:
        link.symlink_to(root / "main.toml")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(ValueError, match="symlink"):
        load_flow(Path("linked.toml"), workspace=workspace, flow_root=root)


def test_cli_input_file(tmp_path, monkeypatch):
    root, workspace = setup(tmp_path)
    (workspace / "inputs.json").write_text('{"folder":"state","value":12}', encoding="utf-8")
    monkeypatch.setattr(flow_module.sys, "argv", [
        "cli-agent-flow", "run", "main.toml", "--workspace", str(workspace),
        "--flow-root", str(root), "--input-file", "inputs.json", "--input", "value=override",
    ])
    flow_module.main()
    assert json.loads((workspace / "state/result.json").read_text())["value"] == "override"


@pytest.mark.asyncio
async def test_external_root_reuses_unbound_existing_checkpoint(tmp_path):
    root, workspace = setup(tmp_path)
    output = workspace / "state/result.json"
    output.parent.mkdir()
    output.write_text('{"legacy":true}', encoding="utf-8")
    flow = load_flow(Path("main.toml"), workspace=workspace, flow_root=root)
    await run_flow(flow, workspace=workspace, flow_input={"folder": "state", "value": 7})
    assert not (workspace / "calls").exists()
    assert json.loads(output.read_text()) == {"legacy": True}
    assert not (workspace / ".cli-agent/flow-input-checkpoints").exists()


@pytest.mark.asyncio
async def test_root_defaults_and_sdk_overrides(tmp_path):
    root, workspace = setup(tmp_path)
    path = root / "main.toml"
    path.write_text(path.read_text().replace(
        '[[steps]]', '[input_defaults]\nfolder = "state"\nvalue = { count = 3, enabled = true }\n[[steps]]', 1
    ), encoding="utf-8")
    flow = load_flow(Path("main.toml"), workspace=workspace, flow_root=root)
    validate_flow(flow, workspace=workspace, flow_input={})
    await run_flow(flow, workspace=workspace)
    assert json.loads((workspace / "state/result.json").read_text()) == {
        "folder": "state", "value": {"count": 3, "enabled": True},
    }
    await run_flow(flow, workspace=workspace, flow_input={"folder": "other", "value": None})
    assert json.loads((workspace / "other/result.json").read_text()) == {"folder": "other", "value": None}
    assert flow.input_defaults["value"] == {"count": 3, "enabled": True}


@pytest.mark.parametrize("default_text", [
    'unknown = 1',
    'value = nan',
    'value = 2026-01-01',
])
def test_invalid_root_defaults(tmp_path, default_text):
    root, workspace = setup(tmp_path)
    path = root / "main.toml"
    path.write_text(path.read_text().replace(
        '[[steps]]', '[input_defaults]\n' + default_text + '\n[[steps]]', 1
    ), encoding="utf-8")
    with pytest.raises(ValueError):
        load_flow(Path("main.toml"), workspace=workspace, flow_root=root)


def test_typed_cli_inputs_and_precedence(tmp_path):
    path = tmp_path / "input.toml"
    path.write_text('value = 7\nfolder = "file"\n', encoding="utf-8")
    defaults = {"value": 0, "folder": "default", "other": True}
    supplied = load_inputs(path, ["folder=cli"], ['value={"array":[1,true,null],"text":"a=b"}'])
    assert validate_inputs(tuple(defaults), supplied, defaults=defaults) == {
        "value": {"array": [1, True, None], "text": "a=b"},
        "folder": "cli", "other": True,
    }
    assert load_inputs(None, ["x=true"], ["y=true", "z=12"]) == {"x": "true", "y": True, "z": 12}
    with pytest.raises(ValueError, match="unique"):
        load_inputs(None, ["x=1"], ["x=2"])
    with pytest.raises(ValueError, match="unique"):
        load_inputs(None, [], ["x=1", "x=2"])
    for entry in ["x=oops", "x=NaN", 'x={"a":1,"a":2}']:
        with pytest.raises(ValueError):
            load_inputs(None, [], [entry])


def test_cli_json_without_input_file(tmp_path, monkeypatch):
    root, workspace = setup(tmp_path)
    monkeypatch.setattr(flow_module.sys, "argv", [
        "cli-agent-flow", "run", "main.toml", "--workspace", str(workspace),
        "--flow-root", str(root), "--input", "folder=state",
        "--input-json", 'value=[1,true,{"name":"test"}]',
    ])
    flow_module.main()
    assert json.loads((workspace / "state/result.json").read_text())["value"] == [1, True, {"name": "test"}]


@pytest.mark.asyncio
async def test_concrete_text_output_conflict_fails_before_execution(tmp_path, monkeypatch):
    root, workspace = setup(tmp_path)
    (root / "prompt.md").write_text("Produce text", encoding="utf-8")
    (root / "model.toml").write_text(
        'version = 1\ninputs = ["destination"]\n'
        '[[steps]]\nid = "first"\noutput = "first.json"\n'
        '[steps.python_script]\npath = "scripts/work.py"\n'
        '[[steps]]\nid = "text"\nprompt_file = "prompt.md"\n'
        'output = "${input.destination}"\nresponse_format = "text"\n'
        'overwrite_output = false\n', encoding="utf-8",
    )
    target = workspace / "existing.txt"
    target.write_text("unchanged", encoding="utf-8")
    flow = load_flow(Path("model.toml"), workspace=workspace, flow_root=root)
    inputs = {"destination": "existing.txt"}
    with pytest.raises((ValueError, FileExistsError)):
        validate_flow(flow, workspace=workspace, flow_input=inputs)
    with pytest.raises((ValueError, FileExistsError)):
        await run_flow(flow, workspace=workspace, flow_input=inputs)
    assert not (workspace / "calls").exists()
    assert not (workspace / "first.json").exists()
    assert target.read_text(encoding="utf-8") == "unchanged"
    validate_flow(flow, workspace=workspace, flow_input={"destination": "new/deep.txt"})
    assert not (workspace / "new").exists()

    monkeypatch.setattr(flow_module.sys, "argv", [
        "cli-agent-flow", "validate", "model.toml", "--workspace", str(workspace),
        "--flow-root", str(root), "--input", "destination=existing.txt",
    ])
    with pytest.raises(SystemExit) as exc:
        flow_module.main()
    assert exc.value.code != 0
    assert target.read_text(encoding="utf-8") == "unchanged"


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("existing", [False, True])
async def test_speculative_child_output_checks_wait_for_ancestor_gate(
    tmp_path, monkeypatch, nested, allow, existing,
):
    root, workspace = setup(tmp_path)
    (root / "selector.md").write_text("selector", encoding="utf-8")
    (root / "cached.md").write_text("cached", encoding="utf-8")
    (root / "text.md").write_text("text", encoding="utf-8")
    (root / "child.toml").write_text(
        'version = 1\ninputs = ["destination"]\nresult = "steps.text.output"\n'
        '[[steps]]\nid = "cached"\nprompt_file = "cached.md"\n'
        'response_format = "json"\noutput = "cached.json"\n'
        '[[steps]]\nid = "text"\nprompt_file = "text.md"\n'
        'output = "${input.destination}"\nresponse_format = "text"\n'
        'overwrite_output = false\n', encoding="utf-8",
    )
    if nested:
        (root / "wrapper.toml").write_text(
            'version = 1\ninputs = ["destination"]\nresult = "steps.child.output"\n'
            '[[steps]]\nid = "child"\nflow = "child.toml"\n'
            '[steps.input]\ndestination = "${input.destination}"\n',
            encoding="utf-8",
        )
    child_name = "wrapper.toml" if nested else "child.toml"
    (root / "main.toml").write_text(
        'version = 1\ninputs = ["destination", "items"]\n'
        '[[steps]]\nid = "selector"\nprompt_file = "selector.md"\n'
        'response_format = "json"\n'
        '[[steps]]\nid = "children"\nflow = "' + child_name + '"\n'
        'foreach = "input.items"\n'
        'when = { all = [{ ref = "item.keep", eq = true }, '
        '{ ref = "steps.selector.output.allow", eq = true }] }\n'
        '[steps.input]\ndestination = "${input.destination}"\n',
        encoding="utf-8",
    )
    target = workspace / "existing.txt"
    if existing:
        target.write_text("unchanged", encoding="utf-8")
    cached = workspace / "cached.json"
    cached.write_text('{"ok":true}', encoding="utf-8")
    flow = load_flow(Path("main.toml"), workspace=workspace, flow_root=root)
    inputs = {"destination": "existing.txt", "items": [{"keep": True}]}

    calls = []

    async def fake(options, *, dependencies=None):
        calls.append(options.prompt)
        if options.prompt == "selector":
            answer = json.dumps({"allow": allow})
        else:
            answer = "new text"
            if options.output is not None:
                options.output.write_text(answer, encoding="utf-8")
        return SimpleNamespace(answer=answer, web_context_statuses=())

    monkeypatch.setattr(flow_module, "run_once", fake)
    # No model result is available during validation. A possible future
    # child must not fail validation because its target already exists.
    validate_flow(flow, workspace=workspace, flow_input=inputs)
    assert calls == []
    if allow and existing:
        with pytest.raises((ValueError, FileExistsError)):
            await run_flow(flow, workspace=workspace, flow_input=inputs)
        assert calls == ["selector"]
    else:
        await run_flow(flow, workspace=workspace, flow_input=inputs)
        assert calls == (["selector", "text"] if allow else ["selector"])
    # The speculative child's ordinary checkpoint was retained, including
    # when the child becomes active after the selector returns.
    assert cached.read_text(encoding="utf-8") == '{"ok":true}'
    if existing:
        assert target.read_text(encoding="utf-8") == "unchanged"
    elif allow:
        assert target.read_text(encoding="utf-8") == "new text"
    else:
        assert not target.exists()


@pytest.mark.asyncio
async def test_external_flow_relative_interpreter_uses_definition_root(tmp_path):
    import os
    import venv
    root, workspace = setup(tmp_path)
    exe = '.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python'
    (workspace / exe).parent.mkdir(parents=True)
    (workspace / exe).write_bytes(b'workspace interpreter must not be used')
    venv.EnvBuilder(with_pip=False).create(root / '.venv')
    (root / 'scripts/work.py').write_text('import json, sys\nprint(json.dumps({"prefix": sys.prefix}))\n', encoding='utf-8')
    path = root / 'child.toml'
    path.write_text(path.read_text(encoding='utf-8') + f'interpreter = {json.dumps(exe)}\n', encoding='utf-8')
    flow = load_flow(path, workspace=workspace, flow_root=root)
    await run_flow(flow, workspace=workspace, flow_input={'folder': 'state', 'value': 1})
    assert Path(json.loads((workspace / 'state/result.json').read_text())['prefix']).resolve() == (root / '.venv').resolve()


@pytest.mark.parametrize('kind', ['script', 'validator'])
@pytest.mark.parametrize('selection', ['relative', 'absolute'])
def test_external_flow_rejects_workspace_interpreter(tmp_path, kind, selection):
    from cli_agent.workflows.flow_python_script import prepare_script_config
    from cli_agent.workflows.flow_output_validator import prepare_validator_config
    root, workspace = setup(tmp_path)
    impostor = workspace / 'fake-python'
    impostor.write_bytes(b'not an interpreter')
    prepare = prepare_script_config if kind == 'script' else prepare_validator_config
    interpreter = 'fake-python' if selection == 'relative' else str(impostor)
    with pytest.raises((ValueError, FileNotFoundError)):
        prepare(workspace, {'path': 'scripts/work.py', 'interpreter': interpreter}, flow_root=root)


def test_external_flow_rejects_interpreter_alias_into_workspace(tmp_path):
    from cli_agent.workflows.flow_python_script import prepare_script_config
    root, workspace = setup(tmp_path)
    fake = workspace / 'fake-python'
    fake.write_bytes(b'not an interpreter')
    try:
        (root / 'alias').symlink_to(workspace, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip('symlinks unavailable')
    with pytest.raises(ValueError, match='data workspace'):
        prepare_script_config(workspace, {'path': 'scripts/work.py', 'interpreter': 'alias/fake-python'}, flow_root=root)


@pytest.mark.parametrize('target', ['outside', 'case_variant', 'unc'])
def test_workspace_rejects_outside_path_before_filesystem_probe(tmp_path, monkeypatch, target):
    workspace = tmp_path / 'Workspace'
    workspace.mkdir()
    if target == 'outside':
        rejected = str(tmp_path / 'outside' / 'file.json')
    elif target == 'case_variant':
        rejected = str(tmp_path / 'WORKSPACE' / 'file.json')
    else:
        rejected = r'\\server\share\file.json'
    def no_probe(*args, **kwargs):
        pytest.fail('Rejected path must not reach filesystem probes')
    with monkeypatch.context() as patch:
        patch.setattr(flow_module, 'path_entry_is_symlink_or_reparse', no_probe)
        patch.setattr(flow_module, 'resolve_local_source', no_probe)
        patch.setattr(Path, 'resolve', no_probe)
        with pytest.raises(ValueError):
            flow_module._workspace_path(workspace, rejected, purpose='test', must_exist=False)

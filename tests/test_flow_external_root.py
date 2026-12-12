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
    assert list((workspace / ".cli-agent/flow-input-checkpoints").glob("*.json"))
    if compact:
        assert list((workspace / ".cli-agent/flow-checkpoints").glob("*.json"))
    with pytest.raises(ValueError, match="different flow invocation"):
        await run_flow(flow, workspace=workspace, flow_input={**inputs, "value": 8})
    await run_flow(flow, workspace=workspace, flow_input={"folder": "other", "value": 8})
    assert (workspace / "calls").read_text() == "xx"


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

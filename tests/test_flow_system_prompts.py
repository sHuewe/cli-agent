from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli_agent.workflows.flow as flow_module
from cli_agent.workflows.flow import load_flow, run_flow, validate_flow
from cli_agent.platform.execution import _resolve_base_system_prompt
from cli_agent.runtime.agent import BASE_SYSTEM_PROMPT, CliAgent
from cli_agent.native.provider import NativeOllamaClient


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_nested_flow_and_step_precedence_for_single_and_conversation(tmp_path, monkeypatch):
    for name in ("base", "child", "call", "review", "work"):
        write(tmp_path, name + ".md", name)
    write(tmp_path, "parent.toml", '''
version = 1
system_prompt_file = "base.md"
[[steps]]
id = "normal"
prompt_file = "work.md"
[[steps]]
id = "child"
flow = "child.toml"
system_prompt_file = "call.md"
system_prompt_mode = "append"
[[steps]]
id = "after"
prompt_file = "work.md"
''')
    write(tmp_path, "child.toml", '''
version = 1
result = "steps.verify.output"
system_prompt_file = "child.md"
system_prompt_mode = "append"
[[steps]]
id = "verify"
prompt_file = "work.md"
conversation_items = ["one", "two"]
system_prompt_file = "review.md"
system_prompt_mode = "append"
[[steps]]
id = "replace"
prompt_file = "work.md"
system_prompt_file = "review.md"
''')
    calls = []

    async def fake(options, *, dependencies=None):
        calls.append(options.system_prompt_layers)
        return SimpleNamespace(answer="done", web_context_statuses=())

    monkeypatch.setattr(flow_module, "run_once", fake)
    monkeypatch.setattr(flow_module, "run_conversation", fake)
    asyncio.run(run_flow(load_flow(Path("parent.toml"), workspace=tmp_path), workspace=tmp_path))
    assert calls == [
        (("replace", "base"),),
        (("replace", "base"), ("append", "call"), ("append", "child"), ("append", "review")),
        (("replace", "review"),),
        (("replace", "base"),),
    ]


def test_base_resolution_fallback_append_replace_and_runtime_rules(tmp_path):
    write(tmp_path, ".cli-agent/system.md", "Project base")
    assert _resolve_base_system_prompt(tmp_path, "system.md", None, ()) == "Project base"
    assert _resolve_base_system_prompt(tmp_path, None, None, ()) is None
    assert _resolve_base_system_prompt(tmp_path, None, None, (("append", "Extra"),)) == BASE_SYSTEM_PROMPT + "\n\nExtra"
    assert _resolve_base_system_prompt(tmp_path, "system.md", None, (("append", "Extra"),)) == "Project base\n\nExtra"
    base = _resolve_base_system_prompt(tmp_path, "missing.md", None, (("replace", "Custom"), ("append", "Review")))
    agent = CliAgent(tmp_path, NativeOllamaClient(base_url="http://localhost:11434/v1", model="test", api_key=None), (),
                     system_prompt=base, response_format="json", output_schema={"type":"object"})
    prompt = agent._build_system_prompt()
    assert prompt.startswith("Custom\n\nReview")
    assert "Current local time:" in prompt
    assert "syntactically valid JSON" in prompt
    assert "JSON Schema" in prompt


@pytest.mark.parametrize("setting", [
    'system_prompt_mode = "append"',
    'system_prompt_file = "missing.md"',
    'system_prompt_file = "system.md"\nsystem_prompt_mode = "invalid"',
    'system_prompt_file = "../system.md"',
    'system_prompt_file = "$' + '{item.path}"',
    'system_prompt_file = "{{var:path}}"',
    'system_prompt_file = "C:/system.md"',
    'system_prompt_file = "empty.md"',
    'system_prompt_file = "big.md"',
])
def test_invalid_prompt_declaration(tmp_path, setting):
    write(tmp_path, "system.md", "Trusted")
    write(tmp_path, "empty.md", " ")
    write(tmp_path, "big.md", "x" * (256 * 1024 + 1))
    write(tmp_path, "work.md", "Work")
    write(tmp_path, "flow.toml", "version = 1\n" + setting + '\n[[steps]]\nid = "work"\nprompt_file = "work.md"\n')
    with pytest.raises(ValueError, match="system_prompt"):
        load_flow(Path("flow.toml"), workspace=tmp_path)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "ancestor"])
def test_prompt_rejects_filesystem_indirection(tmp_path, kind):
    write(tmp_path, "original/system.md", "Trusted")
    write(tmp_path, "work.md", "Work")
    try:
        if kind == "symlink":
            (tmp_path / "alias.md").symlink_to(tmp_path / "original/system.md")
            path = "alias.md"
        elif kind == "hardlink":
            os.link(tmp_path / "original/system.md", tmp_path / "alias.md")
            path = "alias.md"
        else:
            (tmp_path / "alias").symlink_to(tmp_path / "original", target_is_directory=True)
            path = "alias/system.md"
    except OSError:
        pytest.skip("Filesystem does not permit links")
    write(tmp_path, "flow.toml", f'version = 1\nsystem_prompt_file = "{path}"\n[[steps]]\nid = "work"\nprompt_file = "work.md"\n')
    with pytest.raises(ValueError, match="system_prompt"):
        load_flow(Path("flow.toml"), workspace=tmp_path)


def test_system_prompt_is_reserved_against_outputs(tmp_path):
    write(tmp_path, "system.md", "Trusted")
    write(tmp_path, "work.md", "Work")
    write(tmp_path, "flow.toml", '''
version = 1
[[steps]]
id = "overwrite"
prompt_file = "work.md"
output = "system.md"
overwrite_output = true
[[steps]]
id = "later"
prompt_file = "work.md"
system_prompt_file = "system.md"
''')
    with pytest.raises(ValueError, match="reserved flow input"):
        validate_flow(load_flow(Path("flow.toml"), workspace=tmp_path), workspace=tmp_path)


def test_deterministic_step_rejects_prompt(tmp_path):
    write(tmp_path, "system.md", "Trusted")
    write(tmp_path, "flow.toml", '''
version = 1
[[steps]]
id = "work"
system_prompt_file = "system.md"
output = "out.json"
[steps.python_script]
path = "script.py"
''')
    with pytest.raises(ValueError, match="Deterministic steps"):
        load_flow(Path("flow.toml"), workspace=tmp_path)


def test_prompt_text_is_literal_and_snapshot_at_load(tmp_path):
    write(tmp_path, "system.md", "Literal {{var:value}} and " + "$" + "{item.value}")
    write(tmp_path, "work.md", "Work")
    write(tmp_path, "flow.toml", '''
version = 1
system_prompt_file = "system.md"
[[steps]]
id = "work"
prompt_file = "work.md"
''')
    flow = load_flow(Path("flow.toml"), workspace=tmp_path)
    write(tmp_path, "system.md", "Changed")
    assert flow.system_prompt.text == "Literal {{var:value}} and " + "$" + "{item.value}"



def test_flow_step_skill_selection_is_explicit_and_local(tmp_path, monkeypatch):
    write(tmp_path, "work.md", "Work")
    write(tmp_path, "parent.toml", '''
version = 1
[[steps]]
id = "normal"
prompt_file = "work.md"
skills = ["development", "review"]
[[steps]]
id = "child"
flow = "child.toml"
[[steps]]
id = "after"
prompt_file = "work.md"
''')
    write(tmp_path, "child.toml", '''
version = 1
result = "steps.verify.output"
[[steps]]
id = "verify"
prompt_file = "work.md"
conversation_items = ["one", "two"]
skills = ["review"]
[[steps]]
id = "plain"
prompt_file = "work.md"
skills = []
''')
    calls = []

    async def fake(options, *, dependencies=None):
        calls.append((options.initial_skills, options.automatic_skills))
        return SimpleNamespace(answer="done", web_context_statuses=())

    monkeypatch.setattr(flow_module, "run_once", fake)
    monkeypatch.setattr(flow_module, "run_conversation", fake)
    flow = load_flow(Path("parent.toml"), workspace=tmp_path)
    assert flow.steps[0].skills == ("development", "review")
    assert flow.steps[2].skills == ()
    asyncio.run(run_flow(flow, workspace=tmp_path))
    assert calls == [
        (("development", "review"), False),
        (("review",), False),
        ((), False),
        ((), False),
    ]


@pytest.mark.parametrize("setting", [
    'skills = "development"', 'skills = ["development", "development"]',
    'skills = ["../development"]', 'skills = ["$' + '{item.name}"]',
    'skills = [1]', 'skills = ["a", "b", "c", "d", "e", "f", "g", "h", "i"]',
])
def test_flow_rejects_invalid_skill_selection(tmp_path, setting):
    write(tmp_path, "work.md", "Work")
    write(tmp_path, "flow.toml",
          'version = 1\n[[steps]]\nid = "work"\nprompt_file = "work.md"\n' + setting + "\n")
    with pytest.raises(ValueError, match="skills"):
        load_flow(Path("flow.toml"), workspace=tmp_path)


def test_subflow_cannot_declare_skills(tmp_path):
    write(tmp_path, "flow.toml",
          'version = 1\n[[steps]]\nid = "child"\nflow = "child.toml"\nskills = ["review"]\n')
    with pytest.raises(ValueError, match="skills"):
        load_flow(Path("flow.toml"), workspace=tmp_path)

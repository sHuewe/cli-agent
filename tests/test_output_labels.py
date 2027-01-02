from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent.context.file_context import prepare_output_target
from cli_agent.platform.execution import ExecutionDependencies, OneShotRunOptions, run_once
from cli_agent.settings.admin_config import AdminConfig, load_admin_config
from cli_agent.settings.config import AppConfig, ModelConfig, load_config
from cli_agent.settings.output_labels import effective_mode, sidecar_path
from cli_agent.workflows.flow import load_flow, run_flow, validate_flow


def configure(target, workspace, *, mode="sidecar", response_format="text", model="model-a",
              protected=(), position="end"):
    target.configure_ai_label(workspace, mode=mode, model=model, provider="openai",
                              response_format=response_format, protected_paths=protected, position=position)
    return target


def check_sidecar(path, model):
    record = json.loads(sidecar_path(path).read_text(encoding="utf-8"))
    assert record["model"] == model
    assert record["provider"] == "openai"
    assert record["ai_generated"] is True
    assert record["content_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "generated_at" in record
    return record


@pytest.mark.parametrize(("filename", "mode", "format_", "inline"), [
    ("report.md", "inline", "text", True),
    ("report.txt", "inline", "text", True),
    ("report.MD", "sidecar", "text", False),
    ("report.json", "inline", "text", False),
    ("report.md", "inline", "json", False),
    ("report.csv", "inline", "text", False),
    ("report.txt", "none", "text", False),
])
def test_output_formats(tmp_path, filename, mode, format_, inline):
    target = prepare_output_target(tmp_path, Path(filename), overwrite=False)
    configure(target, tmp_path, mode=mode, response_format=format_, model="router/model:1")
    answer = '{"count": 42}\r\n'
    target.write_text(answer)
    raw = target.path.read_bytes()
    if inline:
        assert b"AI-generated content" in raw and b"router/model:1" in raw
        assert raw.startswith(answer.encode())
    else:
        assert raw == answer.encode()
    if mode == "none":
        assert not sidecar_path(target.path).exists()
    else:
        check_sidecar(target.path, "router/model:1")


def test_policy_config_and_admin_minimum(tmp_path):
    user, admin = tmp_path / "user.toml", tmp_path / "admin.toml"
    user.write_text('[output]\nai_label = "sidecar"\n', encoding="utf-8")
    admin.write_text('[output]\nminimum_ai_label = "inline"\n', encoding="utf-8")
    cfg, policy = load_config(user), load_admin_config(admin)
    assert cfg.output_ai_label == "sidecar"
    assert policy.minimum_output_ai_label == "inline"
    assert effective_mode(cfg.output_ai_label, policy.minimum_output_ai_label, "none") == "inline"
    assert effective_mode("inline", "sidecar", "none") == "sidecar"
    assert effective_mode("inline", "none", "none") == "none"
    user.write_text('[output]\nai_label = true\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(user)
    admin.write_text('[output]\nminimum_ai_label = "unknown"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_admin_config(admin)


def test_matching_metadata_can_update_but_stale_cannot(tmp_path):
    path = tmp_path / "result.md"
    target = configure(prepare_output_target(tmp_path, path, overwrite=False), tmp_path)
    target.write_text("first")
    target.write_text("second")
    check_sidecar(path, "model-a")
    target = configure(prepare_output_target(tmp_path, path, overwrite=True), tmp_path, model="model-b")
    target.write_text("third")
    check_sidecar(path, "model-b")
    path.write_text("edited", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        configure(prepare_output_target(tmp_path, path, overwrite=True), tmp_path)
    assert path.read_text(encoding="utf-8") == "edited"
    check = json.loads(sidecar_path(path).read_text(encoding="utf-8"))
    assert check["model"] == "model-b"


def test_companion_conflict_is_checked_before_output_write(tmp_path):
    path = tmp_path / "result.json"
    companion = sidecar_path(path)
    companion.write_text("unrelated", encoding="utf-8")
    with pytest.raises(ValueError):
        configure(prepare_output_target(tmp_path, path, overwrite=True), tmp_path)
    assert not path.exists()
    assert companion.read_text(encoding="utf-8") == "unrelated"
    with pytest.raises(ValueError, match="protected input"):
        configure(prepare_output_target(tmp_path, path, overwrite=False), tmp_path,
                  protected=(companion,))


def test_sidecar_symlink_rejected(tmp_path):
    path = tmp_path / "result.json"
    source = tmp_path / "source.txt"
    source.write_text("unchanged", encoding="utf-8")
    try:
        sidecar_path(path).symlink_to(source)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(ValueError):
        configure(prepare_output_target(tmp_path, path, overwrite=True), tmp_path)
    assert not path.exists() and source.read_text(encoding="utf-8") == "unchanged"


def dependencies(calls, *, mode="none", minimum="none"):
    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def ask(self, prompt):
            if prompt == "tokens":
                return "usage"
            calls.append(prompt)
            return '{"count":42}'

    return ExecutionDependencies(
        load_config=lambda _: AppConfig(output_ai_label=mode,
            model=ModelConfig(provider="openai", model="default-model")),
        load_admin_config=lambda: AdminConfig(minimum_output_ai_label=minimum),
        configure_logging=lambda _: None,
        create_model_client=lambda *_args, **_kwargs: SimpleNamespace(),
        agent_type=FakeAgent,
    )


def test_execution_uses_effective_model_and_keeps_answer_unchanged(tmp_path):
    result = asyncio.run(run_once(OneShotRunOptions(
        workspace=tmp_path, prompt="generate", output=Path("result.md"),
        model="override/model", ai_label="none", response_format="json",
    ), dependencies=dependencies([], minimum="inline")))
    output = tmp_path / "result.md"
    assert result.answer == '{"count":42}'
    assert output.read_text(encoding="utf-8") == result.answer
    check_sidecar(output, "override/model")


def flow_source(tmp_path, *, compact=False):
    (tmp_path / "prompt.md").write_text("generate", encoding="utf-8")
    source = tmp_path / "flow.toml"
    source.write_text(
        'version = 1\nresult = "steps.report.output"\n'
        + ('[checkpoint]\nretain_intermediate = false\n' if compact else '')
        + '[[steps]]\nid = "work"\nprompt_file = "prompt.md"\n'
        'model = "first-model"\noutput = "work.json"\nresponse_format = "json"\nai_label = "sidecar"\n'
        '[[steps]]\nid = "report"\nprompt_file = "prompt.md"\n'
        'model = "final-model"\noutput = "report.json"\nresponse_format = "json"\nai_label = "inline"\n',
        encoding="utf-8",
    )
    return source


@pytest.mark.parametrize("compact", [False, True])
def test_flow_labels_checkpoint_reuse_and_compaction(tmp_path, compact):
    source = flow_source(tmp_path, compact=compact)
    calls = []
    deps = dependencies(calls)
    flow = load_flow(source, workspace=tmp_path)
    asyncio.run(run_flow(flow, workspace=tmp_path, dependencies=deps))
    output, intermediate = tmp_path / "report.json", tmp_path / "work.json"
    assert len(calls) == 2 and json.loads(output.read_text()) == {"count": 42}
    before = sidecar_path(output).read_bytes()
    check_sidecar(output, "final-model")
    if compact:
        assert not intermediate.exists() and not sidecar_path(intermediate).exists()
    else:
        check_sidecar(intermediate, "first-model")
    asyncio.run(run_flow(flow, workspace=tmp_path, dependencies=deps))
    assert len(calls) == 2
    assert sidecar_path(output).read_bytes() == before


def test_flow_reserved_metadata_input_fails_before_model(tmp_path):
    source = flow_source(tmp_path)
    (tmp_path / "work.json.ai-meta.json").write_text("input", encoding="utf-8")
    source.write_text(source.read_text().replace(
        'model = "final-model"', 'add_file_context = ["work.json.ai-meta.json"]\nmodel = "final-model"'),
        encoding="utf-8")
    calls = []
    with pytest.raises(ValueError, match="reserved flow input"):
        asyncio.run(run_flow(load_flow(source, workspace=tmp_path), workspace=tmp_path,
                             dependencies=dependencies(calls)))
    assert not calls and not (tmp_path / "work.json").exists()


def test_flow_direct_metadata_output_is_reserved(tmp_path):
    source = flow_source(tmp_path)
    source.write_text(source.read_text().replace('output = "report.json"', 'output = "work.json.ai-meta.json"'),
                      encoding="utf-8")
    deps = dependencies([])
    with pytest.raises(ValueError, match="reserved"):
        flow = load_flow(source, workspace=tmp_path)
        validate_flow(flow, workspace=tmp_path, config_loader=deps.load_config,
                      admin_config_loader=deps.load_admin_config)


def test_compact_inline_text_artifact_and_label_are_reused(tmp_path):
    source = flow_source(tmp_path, compact=True)
    source.write_text(source.read_text().replace(
        'output = "report.json"\nresponse_format = "json"',
        'output = "report.md"\nresponse_format = "text"'), encoding="utf-8")
    calls = []
    deps = dependencies(calls)
    flow = load_flow(source, workspace=tmp_path)
    asyncio.run(run_flow(flow, workspace=tmp_path, dependencies=deps))
    output = tmp_path / "report.md"
    before = sidecar_path(output).read_bytes()
    assert "AI-generated content" in output.read_text(encoding="utf-8")
    check_sidecar(output, "final-model")
    asyncio.run(run_flow(flow, workspace=tmp_path, dependencies=deps))
    assert len(calls) == 2 and sidecar_path(output).read_bytes() == before


def test_dynamic_known_output_metadata_conflict_preflights_before_other_steps(tmp_path):
    source = flow_source(tmp_path)
    source.write_text(source.read_text().replace(
        'version = 1\n', 'version = 1\ninputs = ["dest"]\n').replace(
        'output = "report.json"', 'output = "' + '$' + '{input.dest}.json"'),
        encoding="utf-8")
    sidecar_path(tmp_path / "result.json").write_text("unrelated", encoding="utf-8")
    calls = []
    with pytest.raises(ValueError):
        asyncio.run(run_flow(load_flow(source, workspace=tmp_path), workspace=tmp_path,
                             dependencies=dependencies(calls), flow_input={"dest": "result"}))
    assert not calls and not (tmp_path / "work.json").exists()


def test_inline_escapes_markup_in_configured_model_id(tmp_path):
    model = "model" + chr(96) + "<tag>"
    target = configure(prepare_output_target(tmp_path, Path("report.md"), overwrite=False),
                       tmp_path, mode="inline", model=model)
    target.write_text("answer")
    text = target.path.read_text(encoding="utf-8")
    assert "<tag>" not in text and "model%60%3Ctag%3E" in text
    check_sidecar(target.path, model)


def test_restrictive_admin_default_and_position_default(tmp_path):
    missing = tmp_path / "missing.toml"
    assert AdminConfig().minimum_output_ai_label == "inline"
    assert load_admin_config(missing).minimum_output_ai_label == "inline"
    admin = tmp_path / "admin.toml"
    admin.write_text("[network]\n", encoding="utf-8")
    assert load_admin_config(admin).minimum_output_ai_label == "inline"
    admin.write_text('[output]\nminimum_ai_label = "none"\n', encoding="utf-8")
    assert load_admin_config(admin).minimum_output_ai_label == "none"
    assert AppConfig().output_ai_label_position == "end"


@pytest.mark.parametrize("position", ["start", "end"])
def test_markdown_frontmatter_preserved_and_hash_matches(tmp_path, position):
    text = '\ufeff---\ntitle: example\n---\n# Example\n\nBody\n'
    output = tmp_path / "concept.md"
    target = configure(
        prepare_output_target(tmp_path, output, overwrite=False), tmp_path,
        mode="inline", position=position,
    )
    target.write_text(text)
    raw = output.read_text(encoding="utf-8")
    assert raw.startswith('\ufeff---\ntitle: example\n---\n')
    assert raw.count("AI-generated content") == 1
    if position == "end":
        assert raw.startswith(text)
        assert raw.index("# Example") < raw.index("AI-generated content")
    else:
        assert raw.index("AI-generated content") < raw.index("# Example")
    check_sidecar(output, "model-a")


def test_position_user_project_and_invalid_values(tmp_path):
    from cli_agent.settings.output_labels import effective_position

    user = tmp_path / "config.toml"
    user.write_text('[output]\nai_label_position = "start"\n', encoding="utf-8")
    assert load_config(user).output_ai_label_position == "start"
    project = tmp_path / ".cli-agent"
    project.mkdir()
    (project / "project.toml").write_text('[output]\nai_label_position = "end"\n', encoding="utf-8")
    assert load_config(user, workspace=tmp_path).output_ai_label_position == "end"
    assert effective_position("end", "start") == "start"
    with pytest.raises(ValueError):
        effective_position("end", "invalid")
    user.write_text('[output]\nai_label_position = "invalid"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(user)


@pytest.mark.parametrize("position", [None, "start", "end"])
def test_explicit_output_position_with_enforced_inline(tmp_path, position):
    result = asyncio.run(run_once(OneShotRunOptions(
        workspace=tmp_path, prompt="generate", output=Path("result.md"),
        ai_label="none", ai_label_position=position,
    ), dependencies=dependencies([], minimum="inline")))
    output = tmp_path / "result.md"
    text = output.read_text(encoding="utf-8")
    assert result.answer == '{"count":42}'
    if position == "start":
        assert text.startswith("> **AI-generated content**")
    else:
        assert text.startswith(result.answer)
    check_sidecar(output, "default-model")


def test_flow_position_override_with_admin_minimum(tmp_path):
    source = flow_source(tmp_path)
    source.write_text(source.read_text().replace(
        'output = "report.json"\nresponse_format = "json"\nai_label = "inline"',
        'output = "report.md"\nresponse_format = "text"\nai_label = "none"\nai_label_position = "start"'),
        encoding="utf-8")
    deps = dependencies([], minimum="inline")
    flow = load_flow(source, workspace=tmp_path)
    asyncio.run(run_flow(flow, workspace=tmp_path, dependencies=deps))
    output = tmp_path / "report.md"
    assert output.read_text(encoding="utf-8").startswith("> **AI-generated content**")
    check_sidecar(output, "final-model")


def test_documented_admin_output_policy_is_valid(tmp_path):
    doc = Path(__file__).resolve().parents[1] / "docs" / "security" / "output-labels.md"
    example = doc.read_text(encoding="utf-8").split("Administrator TOML:", 1)[1]
    toml = example.split("```toml", 1)[1].split("```", 1)[0]
    admin = tmp_path / "admin.toml"
    admin.write_text(toml, encoding="utf-8")
    assert load_admin_config(admin).minimum_output_ai_label == "inline"

"""Native sandbox Flow steps, context snapshots, and content-addressed checkpoints."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli_agent.platform.execution import ExecutionDependencies
from cli_agent.sandbox.runtime import ExecutionResult, SandboxRuntime
from cli_agent.settings.admin_config import AdminConfig
from cli_agent.settings.config import AppConfig, SkillsConfig
from cli_agent.settings.sandbox_config import RuntimeConfig, SandboxConfig
from cli_agent.workflows.flow import load_flow, run_flow, validate_flow


FLOW = '''
version = 1

[[steps]]
id = "inventory"
output = "results/inventory.json"
overwrite_output = true
[steps.skill_context_inventory]
skill = "example"
collection = "histories"
shared_context_files = ["ratings"]

[[steps]]
id = "analyze"
foreach = "steps.inventory.output.items"
iteration_id = "${item.id}"
output = "results/players/${item.id}-${item.fingerprint}.json"
[steps.skill_script]
skill = "example"
script = "scripts/run.py"
args = ["--player-id=${item.stem}"]
result_file = "result.json"
[[steps.skill_script.inputs]]
name = "matches.csv"
context_file = "${item.name}"
[[steps.skill_script.inputs]]
name = "ratings.csv"
context_file = "ratings"

[[steps]]
id = "compare"
output = "results/comparison.json"
overwrite_output = true
[steps.skill_script]
skill = "example"
script = "scripts/run.py"
args = ["compare"]
[[steps.skill_script.inputs]]
name = "analyses.json"
text = "${steps.analyze.output}"
'''


def setup(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    skill = root / "example"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: example\ndescription: Example.\n---\nUse scripts/run.py.", encoding="utf-8")
    (skill / "scripts" / "run.py").write_text("print('unused fake backend')", encoding="utf-8")
    workspace = tmp_path / "workspace"
    histories = workspace / ".cli-agent" / "context" / "histories"
    histories.mkdir(parents=True)
    (histories / "player-001.csv").write_text("first-private-data", encoding="utf-8")
    (histories / "player-002.csv").write_text("second-private-data", encoding="utf-8")
    ratings = histories.parent / "ratings.csv"
    ratings.write_text("shared-ratings", encoding="utf-8")
    monkeypatch.setattr("cli_agent.runtime.skills.application_directory", lambda: tmp_path / "app")
    cfg = AppConfig(skills=SkillsConfig(True, (root,), context_files={
        "example": {"ratings": {"path": "ratings.csv", "mode": "resource"}}},
        context_collections={"example": {"histories": {"directory": "histories", "extensions": [".csv"]}}}))
    policy = SandboxConfig(True, (RuntimeConfig("python", "sha256:" + "a"*64),),
                           (("example", "python"),), network_enabled_skills=("example",))
    deps = ExecutionDependencies(load_config=lambda path: cfg,
                                 load_admin_config=lambda: AdminConfig(sandbox=policy))
    (workspace / "flow.toml").write_text(FLOW, encoding="utf-8")
    return workspace, histories, ratings, deps


@pytest.mark.asyncio
async def test_native_skill_flow_is_offline_and_resumes_unchanged_players(tmp_path, monkeypatch):
    workspace, histories, ratings, deps = setup(tmp_path, monkeypatch)
    calls = []

    async def execute(self, runtime, argv, files):
        assert not runtime.network_enabled
        assert "skill/scripts/run.py" in files
        if argv[-1] == "compare":
            aggregate = json.loads(files["input/analyses.json"])
            assert len(aggregate["iterations"]) == 2
            calls.append("compare")
            return ExecutionResult(0, json.dumps({"count": len(aggregate["iterations"])}), "", {})
        assert set(k for k in files if k.startswith("input/")) == {"input/matches.csv", "input/ratings.csv"}
        identity = argv[-1].split("=", 1)[1]
        calls.append(identity)
        value = {"player_id": identity, "size": len(files["input/matches.csv"])}
        return ExecutionResult(0, "", "", {"result.json": json.dumps(value).encode("utf-8")})

    monkeypatch.setattr(SandboxRuntime, "execute", execute)
    flow = load_flow(Path("flow.toml"), workspace=workspace)
    await run_flow(flow, workspace=workspace, dependencies=deps)
    assert sorted(calls) == ["compare", "player-001", "player-002"]
    raw = (workspace / "results/inventory.json").read_text(encoding="utf-8")
    assert "first-private-data" not in raw
    assert len(list((workspace / "results/players").glob("*.json"))) == 2
    calls.clear()
    await run_flow(flow, workspace=workspace, dependencies=deps)
    assert calls == ["compare"]
    calls.clear()
    (histories / "player-001.csv").write_text("changed-private-data", encoding="utf-8")
    await run_flow(flow, workspace=workspace, dependencies=deps)
    assert calls == ["player-001", "compare"]
    calls.clear()
    ratings.write_text("changed-shared-ratings", encoding="utf-8")
    await run_flow(flow, workspace=workspace, dependencies=deps)
    assert sorted(calls) == ["compare", "player-001", "player-002"]


@pytest.mark.parametrize("old,new", [
    ('script = "scripts/run.py"', 'script = "../run.py"'),
    ('"--player-id=${item.stem}"', '"${item.stem}"'),
    ('context_file = "${item.name}"', 'workspace_path = "private.csv"'),
    ('overwrite_output = true\n[steps.skill_context_inventory]', 'overwrite_output = false\n[steps.skill_context_inventory]'),
])
def test_native_skill_step_rejects_invalid_contracts(tmp_path, monkeypatch, old, new):
    workspace, _, _, _ = setup(tmp_path, monkeypatch)
    (workspace / "flow.toml").write_text(FLOW.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        load_flow(Path("flow.toml"), workspace=workspace)


@pytest.mark.asyncio
async def test_native_skill_text_output_and_handoff(tmp_path, monkeypatch):
    workspace, _, _, deps = setup(tmp_path, monkeypatch)
    (workspace / "flow.toml").write_text("""
version = 1
[[steps]]
id = "report"
output = "results/tables.md"
response_format = "text"
overwrite_output = true
[steps.skill_script]
skill = "example"
script = "scripts/run.py"
args = ["report"]
result_file = "tables.md"

[[steps]]
id = "assemble"
output = "results/report.md"
response_format = "text"
overwrite_output = true
[steps.skill_script]
skill = "example"
script = "scripts/run.py"
args = ["assemble"]
[[steps.skill_script.inputs]]
name = "tables.md"
text = "${steps.report.output}"
""", encoding="utf-8")
    markdown = "# Results\n\n| A | B |\n|---|---|\n| 1 | 2 |\n"

    async def execute(self, runtime, argv, files):
        assert not runtime.network_enabled
        if argv[-1] == "report":
            return ExecutionResult(0, "", "", {"tables.md": markdown.encode("utf-8")})
        assert files["input/tables.md"].decode("utf-8") == markdown
        return ExecutionResult(0, markdown + "\n## Interpretation\n", "", {})

    monkeypatch.setattr(SandboxRuntime, "execute", execute)
    flow = load_flow(Path("flow.toml"), workspace=workspace)
    validate_flow(flow, workspace=workspace, config_loader=deps.load_config,
                  admin_config_loader=deps.load_admin_config)
    await run_flow(flow, workspace=workspace, dependencies=deps)
    assert (workspace / "results/tables.md").read_text(encoding="utf-8") == markdown
    assert (workspace / "results/report.md").read_text(encoding="utf-8") == markdown + "\n## Interpretation\n"


@pytest.mark.parametrize("kind", ["skill_context_inventory", "python_script"])
def test_non_script_deterministic_steps_still_reject_text(tmp_path, monkeypatch, kind):
    workspace, _, _, _ = setup(tmp_path, monkeypatch)
    if kind == "skill_context_inventory":
        source = FLOW.replace('id = "inventory"\n', 'id = "inventory"\nresponse_format = "text"\n')
    else:
        (workspace / "run.py").write_text("print('{}')", encoding="utf-8")
        source = '''version = 1
[[steps]]
id = "python"
output = "results/test.txt"
response_format = "text"
[steps.python_script]
path = "run.py"
'''
    (workspace / "flow.toml").write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match="require response_format=json"):
        load_flow(Path("flow.toml"), workspace=workspace)


@pytest.mark.asyncio
@pytest.mark.parametrize("preapprove", [False, True])
async def test_network_native_skill_step_requires_approval(tmp_path, monkeypatch, preapprove):
    workspace, _, _, deps = setup(tmp_path, monkeypatch)
    approvals = 'approve_tools = ["skill__example__execute_script"]\n' if preapprove else ""
    (workspace / "flow.toml").write_text(
        'version = 1\n[[steps]]\nid = "online"\noutput = "results/online.json"\n'
        + approvals + '[steps.skill_script]\nskill = "example"\nscript = "scripts/run.py"\nnetwork = true\n',
        encoding="utf-8")
    calls = []
    async def execute(self, runtime, argv, files):
        assert runtime.network_enabled
        calls.append(argv)
        return ExecutionResult(0, "{}", "", {})
    monkeypatch.setattr(SandboxRuntime, "execute", execute)
    flow = load_flow(Path("flow.toml"), workspace=workspace)
    if preapprove:
        await run_flow(flow, workspace=workspace, dependencies=deps)
        assert len(calls) == 1
    else:
        with pytest.raises((ValueError, RuntimeError), match="not approved"):
            await run_flow(flow, workspace=workspace, dependencies=deps)
        assert not calls

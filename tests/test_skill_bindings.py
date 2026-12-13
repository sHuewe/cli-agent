from copy import deepcopy
import math

import pytest

from cli_agent.settings.config import load_config
from cli_agent.settings.skill_bindings import (
    SkillToolBinding, binding_name, merge_skill_tools, validate_skill_tools,
)
from cli_agent.runtime.skills import SkillManager
from cli_agent.interfaces.ag_ui_frontend_tools import normalize_frontend_tools


def sample():
    return {"table-tennis": {"search_club": {
        "script": "scripts/tt.py",
        "description": "Search club",
        "args": ["search-club"],
        "parameters": {
            "name": {"type": "string", "flag": "--name", "required": True, "min_length": 1},
            "page": {"type": "integer", "flag": "--page", "default": 1,
                     "minimum": 1, "maximum": 10},
        },
    }}}


def build(raw=None, config=None):
    raw = validate_skill_tools(sample() if raw is None else raw)
    return SkillToolBinding.from_config("table-tennis", "search_club",
                                        raw["table-tennis"]["search_club"], config or {})


def test_schema_and_mapping():
    binding = build()
    assert binding.name == "skill__table_tennis__search_club"
    schema = binding.tool()["function"]["parameters"]
    assert schema["required"] == ["name"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["page"]["type"] == "integer"
    assert schema["properties"]["page"]["maximum"] == 10
    assert binding.script_arguments({"name": "FC Pech"}) == {
        "skill": "table-tennis", "script": "scripts/tt.py",
        "args": ["search-club", "--name", "FC Pech", "--page", "1"], "inputs": [],
    }
    assert binding.script_arguments({"name": "FC Pech", "page": 2.0})["args"][-1] == "2"


@pytest.mark.parametrize("arguments", [
    {}, {"name": 123}, {"name": ""}, {"name": "x", "page": True},
    {"name": "x", "page": 11}, {"name": "x", "page": 1.5},
    {"name": "x", "args": ["--output", "other"]}, {"name": "--help"},
    {"name": "abc\x00def"}, {"name": "x", "page": math.nan},
    {"name": "x", "script": "scripts/other.py"},
])
def test_bad_calls_rejected(arguments):
    with pytest.raises(ValueError):
        build().script_arguments(arguments)


def test_arrays_booleans_enums_and_inputs():
    raw = sample()
    raw["table-tennis"]["search_club"]["parameters"] = {
        "ratings": {"type": "array", "items": "integer", "min_items": 2,
                    "max_items": 2, "flag": "--ratings", "required": True},
        "teams": {"type": "array", "items": "string", "mode": "repeat", "flag": "--team"},
        "verbose": {"type": "boolean", "flag": "--verbose"},
        "enabled": {"type": "boolean", "mode": "value", "flag": "--enabled", "default": False},
        "kind": {"type": "string", "enum": ["ttr", "qttr"], "flag": "--kind"},
        "matches": {"type": "context_file", "filename": "matches.csv", "flag": "--matches-file"},
        "previous": {"type": "artifact", "filename": "input.json", "flag": "--input"},
    }
    binding = build(raw)
    result = binding.script_arguments({"ratings": [1200, 1300], "teams": ["12", "34"],
                                       "verbose": True, "kind": "ttr", "matches": "histories/01.csv",
                                       "previous": "artifact-ref"})
    assert result["args"] == ["search-club", "--ratings", "1200", "1300",
                              "--team", "12", "--team", "34", "--verbose", "--enabled", "false",
                              "--kind", "ttr", "--matches-file", "/work/input/matches.csv",
                              "--input", "/work/input/input.json"]
    assert result["inputs"] == [{"name": "matches.csv", "context_file": "histories/01.csv"},
                                {"name": "input.json", "artifact": "artifact-ref"}]
    assert "--verbose" not in binding.script_arguments({"ratings": [1, 2], "verbose": False})["args"]
    for arguments in ({"ratings": [1]}, {"ratings": [1, 2], "teams": ["--help"]},
                      {"ratings": [1, 2], "kind": "invalid"}):
        with pytest.raises(ValueError):
            binding.script_arguments(arguments)


@pytest.mark.parametrize("script", ["tt.py", "/scripts/tt.py", "scripts/../tt.py",
                                     "scripts\\tt.py", "scripts/.hidden.py", "scripts/a:stream"])
def test_script_path_rejected(script):
    raw = sample()
    raw["table-tennis"]["search_club"]["script"] = script
    with pytest.raises(ValueError):
        validate_skill_tools(raw)


@pytest.mark.parametrize("parameter", [
    {"type": "string", "flag": "--name", "unknown": True},
    {"type": "array", "items": "object", "flag": "--team"},
    {"type": "integer", "flag": "--page", "default": "1"},
    {"type": "integer", "flag": "--page", "minimum": 5, "maximum": 1},
    {"type": "context_file", "flag": "--input", "filename": "../outside"},
    {"type": "string", "flag": "not-an-option"},
    {"type": "string", "flag": "--name", "enum": [42]},
    {"type": "array", "items": "integer", "flag": "--array", "max_items": 65},
    {"type": "string", "flag": "--name", "max_length": 5000},
])
def test_invalid_parameter_config(parameter):
    raw = sample()
    raw["table-tennis"]["search_club"]["parameters"] = {"x": parameter}
    with pytest.raises(ValueError):
        validate_skill_tools(raw)


@pytest.mark.parametrize("parameter,field", [
    ({"type": "string", "flag": "--name", "default": "--help"}, "default"),
    ({"type": "string", "flag": "--name", "default": "bad\x00value"}, "default"),
    ({"type": "string", "flag": "--name", "enum": ["valid", "--help"]}, "enum member"),
    ({"type": "string", "flag": "--name", "enum": ["bad\x00value"]}, "enum member"),
    ({"type": "array", "items": "string", "flag": "--team",
      "default": ["valid", "--help"]}, "default"),
    ({"type": "array", "items": "string", "flag": "--team", "mode": "repeat",
      "default": ["bad\x00value"]}, "default"),
    ({"type": "context_file", "flag": "--input", "filename": "source.csv",
      "default": " "}, "default"),
    ({"type": "artifact", "flag": "--input", "filename": "source.csv",
      "default": "bad\x00ref"}, "default"),
])
def test_configured_values_must_be_mappable(parameter, field):
    raw = sample()
    raw["table-tennis"]["search_club"]["parameters"] = {"x": parameter}
    with pytest.raises(ValueError, match=f"invalid {field} for CLI argument mapping"):
        validate_skill_tools(raw)


def test_valid_configured_values_use_runtime_mapping():
    raw = sample()
    raw["table-tennis"]["search_club"]["parameters"] = {
        "name": {"type": "string", "flag": "--name",
                 "enum": ["FC Pech", "FC Other"], "default": "FC Pech"},
        "numbers": {"type": "array", "items": "integer", "flag": "--numbers",
                    "default": [-1, 2.0]},
        "teams": {"type": "array", "items": "string", "flag": "--team",
                  "mode": "repeat", "default": ["A B", "C D"]},
        "source": {"type": "context_file", "flag": "--input", "filename": "source.csv",
                   "default": "histories/player.csv"},
    }
    binding = build(raw)
    result = binding.script_arguments({})
    assert result["args"] == ["search-club", "--name", "FC Pech", "--numbers", "-1", "2",
                              "--team", "A B", "--team", "C D", "--input", "/work/input/source.csv"]
    assert result["inputs"] == [{"name": "source.csv", "context_file": "histories/player.csv"}]
    assert binding.script_arguments({"name": "FC Other"})["args"][2] == "FC Other"


@pytest.mark.parametrize("project", [False, True])
def test_load_config_rejects_unmappable_default(tmp_path, project):
    config = tmp_path / "config.toml"
    workspace = tmp_path / "workspace"
    folder = workspace / ".cli-agent"
    folder.mkdir(parents=True)
    config.write_text("[skills]\nenabled = true\n", encoding="utf-8")
    binding = """
[skills.tools.table-tennis.search_club]
description = "Search club"
script = "scripts/tt.py"
args = ["search-club"]
[skills.tools.table-tennis.search_club.parameters.name]
type = "string"
flag = "--name"
default = "--help"
"""
    if project:
        (folder / "project.toml").write_text(binding, encoding="utf-8")
    else:
        config.write_text(config.read_text(encoding="utf-8") + binding, encoding="utf-8")
    with pytest.raises(ValueError, match="invalid default for CLI argument mapping"):
        load_config(config, workspace=workspace)


def test_fixed_references_and_argument_limit():
    raw = sample()
    entry = raw["table-tennis"]["search_club"]
    entry["args"] = ["search-club", "--club-number", "${config.club.number}"]
    config = {"club": {"number": "22610"}}
    binding = build(raw, config)
    config["club"]["number"] = "99999"
    assert binding.script_arguments({"name": "Pech"})["args"][:3] == [
        "search-club", "--club-number", "22610"]
    for config in ({}, {"club": {"number": "--help"}}, {"club": {"number": ["22610"]}}):
        with pytest.raises(ValueError):
            build(raw, config)
    for args in (["${config.club.number}"], ["--club=${config.club.number}"],
                 ["search-club", "${config.club.number}"]):
        entry["args"] = args
        with pytest.raises(ValueError):
            build(raw, {"club": {"number": "22610"}})
    entry["args"] = ["fixed"] * 64
    with pytest.raises(ValueError):
        build(raw).script_arguments({"name": "Pech"})


def test_duplicate_options_files_and_names():
    raw = sample()
    entry = raw["table-tennis"]["search_club"]
    entry["args"] = ["search-club", "--name", "fixed"]
    with pytest.raises(ValueError):
        validate_skill_tools(raw)
    entry["args"] = []
    entry["parameters"] = {
        "one": {"type": "context_file", "filename": "x.csv", "flag": "--one"},
        "two": {"type": "artifact", "filename": "X.csv", "flag": "--two"},
    }
    with pytest.raises(ValueError):
        validate_skill_tools(raw)
    with pytest.raises(ValueError):
        binding_name("table-tennis", "bad__name")
    with pytest.raises(ValueError):
        binding_name("table-tennis", "a" * 64)
    with pytest.raises(ValueError):
        merge_skill_tools(sample(), sample())


def test_user_project_configuration_merge(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("""
[skills]
enabled = true
disabled_tools = ["skill__table_tennis__old"]
[skills.tools.table-tennis.search_club]
description = "Search"
script = "scripts/tt.py"
args = ["search-club"]
[skills.tools.table-tennis.search_club.parameters.name]
type = "string"
flag = "--name"
required = true
""", encoding="utf-8")
    workspace = tmp_path / "workspace"
    folder = workspace / ".cli-agent"
    folder.mkdir(parents=True)
    project = folder / "project.toml"
    project.write_text("""
[skills]
disabled_tools = ["skill__table_tennis__search_club"]
[skills.tools.table-tennis.schedule]
description = "Schedule"
script = "scripts/tt.py"
args = ["club-schedule"]
""", encoding="utf-8")
    settings = load_config(config, workspace=workspace).skills
    assert set(settings.tools["table-tennis"]) == {"search_club", "schedule"}
    assert settings.disabled_tools == ("skill__table_tennis__old", "skill__table_tennis__search_club")
    assert set(load_config(config).skills.tools["table-tennis"]) == {"search_club"}
    project.write_text("""
[skills.tools.table-tennis.search_club]
description = "Shadow"
script = "scripts/other.py"
""", encoding="utf-8")
    with pytest.raises(ValueError, match="redefine"):
        load_config(config, workspace=workspace)


def test_binding_lifecycle(tmp_path):
    root, workspace = tmp_path / "skills", tmp_path / "workspace"
    workspace.mkdir()
    for name in ("table-tennis", "other"):
        path = root / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Skill.\n---\nRules.", encoding="utf-8")
    raw = sample()
    raw["other"] = deepcopy(raw["table-tennis"])
    manager = SkillManager((root,), workspace, tools=raw)
    assert not manager.tool_bindings()
    manager.initialize(("other",))
    manager.activate("table-tennis")
    assert {b.name for b in manager.tool_bindings()} == {
        "skill__table_tennis__search_club", "skill__other__search_club"}
    child = manager.delegated(("table-tennis",))
    assert [b.name for b in child.tool_bindings()] == ["skill__table_tennis__search_club"]
    assert not manager.delegated(()).tool_bindings()
    manager.reset()
    assert [b.name for b in manager.tool_bindings()] == ["skill__other__search_club"]
    restricted = SkillManager((root,), workspace, tools=raw, disabled=("other",),
                              disabled_tools=("skill__table_tennis__search_club",))
    restricted.activate("table-tennis")
    assert not restricted.tool_bindings()


def test_frontend_cannot_shadow_binding_namespace():
    with pytest.raises(ValueError, match="colliding"):
        normalize_frontend_tools([{"name": "skill__pdf__render", "description": "Shadow"}],
                                 server_names=set())


def test_reserved_script_tool_name_and_modes():
    from cli_agent.settings.skill_bindings import (
        script_tool_name, validate_script_execution, merge_script_execution,
    )
    assert script_tool_name("table-tennis") == "skill__table_tennis__execute_script"
    assert len(script_tool_name("a" * 64)) <= 64
    assert script_tool_name("a" * 64) != script_tool_name("a" * 63 + "b")
    raw = sample()
    raw["table-tennis"]["execute_script"] = raw["table-tennis"].pop("search_club")
    with pytest.raises(ValueError, match="reserved"):
        validate_skill_tools(raw)
    for mode in ("generic_only", "both", "bindings_only"):
        entry = {"table-tennis": {"mode": mode}}
        assert validate_script_execution(entry) == entry
        assert merge_script_execution({}, entry) == entry
    with pytest.raises(ValueError):
        validate_script_execution({"table-tennis": {"mode": "other"}})
    with pytest.raises(ValueError, match="restrictive"):
        merge_script_execution({"table-tennis": {"mode": "bindings_only"}},
                               {"table-tennis": {"mode": "both"}})


def test_project_execution_mode_loads_and_cannot_broaden_global(tmp_path):
    config = tmp_path / "config.toml"
    workspace = tmp_path / "workspace"
    folder = workspace / ".cli-agent"
    folder.mkdir(parents=True)
    project = folder / "project.toml"
    config.write_text("[skills]\nenabled = true\n", encoding="utf-8")
    project.write_text('[skills.script_execution.table-tennis]\nmode = "bindings_only"\n', encoding="utf-8")
    assert load_config(config, workspace=workspace).skills.script_execution == {
        "table-tennis": {"mode": "bindings_only"}}
    config.write_text('[skills]\nenabled = true\n[skills.script_execution.table-tennis]\nmode = "generic_only"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="restrictive"):
        load_config(config, workspace=workspace)

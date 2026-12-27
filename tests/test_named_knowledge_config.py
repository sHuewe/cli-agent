"""Validate named definitions without widening executable/credential grants."""
import pytest

from cli_agent.settings.config import load_config
from cli_agent.runtime.generic_knowledge import SourceRegistry


@pytest.mark.parametrize("names", ['["not-defined"]', '["os", "os"]', '[1]', '"os"'])
def test_reject_invalid_knowledge_server_selection(tmp_path, names):
    path = tmp_path / "config.toml"
    path.write_text(f"[knowledge]\nmcp_servers = {names}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path)


def test_empty_selection_still_validates_limits(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[knowledge]\nmcp_servers = []\nmax_tool_calls = 0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="max_tool_calls"):
        load_config(path)


def test_independent_named_builtin_options(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('''
[knowledge]
mcp_servers = ["docs", "manual"]
[[mcp_servers]]
name = "docs"
builtin = "okf"
[mcp_servers.config]
repository = "docs"
[[mcp_servers]]
name = "manual"
builtin = "okf"
main_enabled = true
[mcp_servers.config]
repository = "manual"
''', encoding="utf-8")
    config = load_config(path)
    assert config.knowledge.mcp_servers == ("docs", "manual")
    assert [s.config["repository"] for s in config.mcp_servers] == ["docs", "manual"]
    assert [s.main_enabled for s in config.mcp_servers] == [False, True]


@pytest.mark.parametrize("extra", ['command = "evil"', 'transport = "stdio"', 'builtin = "unknown"'])
def test_no_arbitrary_builtin_launch_configuration(tmp_path, extra):
    p = tmp_path / "config.toml"
    builtin = 'builtin = "okf"\n' if not extra.startswith("builtin") else ""
    p.write_text(f'[[mcp_servers]]\nname = "docs"\n{builtin}{extra}\n'
                 '[mcp_servers.config]\nrepository = "docs"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(p)


def test_registry_only_selects_delivered_successful_results():
    registry = SourceRegistry(70)
    assert "K1" in registry.project("docs__read", "fact", success=True)
    registry.project("docs__read", "error", success=False)
    assert "budget reached" in registry.project("docs__read", "x" * 100, success=True)
    with pytest.raises(ValueError, match="issued"):
        registry.select({"source_refs": ["K2"]})
    with pytest.raises(ValueError, match="unique"):
        registry.select({"source_refs": ["K1", "K1"]})
    assert registry.assemble(registry.select({"source_refs": ["K1"]}))["content"][0]["content"] == "fact"

"""Host source selection independent of the source backend."""
import json
import pytest
from cli_agent.runtime.generic_knowledge import SourceRegistry
from cli_agent.native.phase_contracts import KnowledgeOutput
from cli_agent.settings.config import AppConfig, KnowledgeConfig, OkfConfig, VectorKnowledgeConfig, knowledge_agent_options


def test_select_only_successfully_delivered_sources():
    registry = SourceRegistry(1000)
    assert registry.project("docs__read", "denied", success=False) == "denied"
    assert json.loads(registry.project("docs__read", "actual text", success=True))["source_ref"] == "K1"
    for refs in (["K2"], ["K1", "K1"], ["forged"]):
        with pytest.raises(ValueError):
            registry.select({"source_refs": refs})
    result = registry.assemble(registry.select({"source_refs": ["K1"], "summary": "model claim"}))
    assert result["content"][0]["content"] == "actual text"
    assert result["summary"] == "model claim"
    assert result["content"][0]["tool"] == "docs__read"


def test_context_budget_cannot_register_overflow_or_later_results():
    registry = SourceRegistry(100)
    registry.project("docs__read", "fact", success=True)
    registry.project("other__read", "a" * 100, success=True)
    registry.project("other__read", "another fact", success=True)
    assert registry.limited
    assert list(registry.sources) == ["K1"]
    assert registry.assemble(registry.select({"source_refs": []}))["retrieval_incomplete"]


def test_native_sdk_legacy_selection_contract_remains_accepted():
    registry = SourceRegistry(1000)
    registry.project("docs__read", "fact", success=True)
    result = registry.select(KnowledgeOutput(found_content=True, selected_okf_tokens=["K1"]))
    assert result.source_refs == ["K1"]


@pytest.mark.parametrize("config", [
    AppConfig(okf=OkfConfig(repository="docs")),
    AppConfig(knowledge_vector=VectorKnowledgeConfig(mode="chroma")),
])
def test_legacy_config_fails_at_runtime_boundary(config):
    with pytest.raises(ValueError, match="migrate to named"):
        knowledge_agent_options(config)


def test_named_config_and_default_budget():
    cfg = KnowledgeConfig(("docs",))
    assert cfg.max_tool_calls == 25
    assert knowledge_agent_options(AppConfig(knowledge=cfg))["knowledge_config"] == cfg

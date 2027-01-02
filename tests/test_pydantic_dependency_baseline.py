"""Guard the narrow Pydantic AI dependency selection on future lock updates."""
from pathlib import Path
import tomllib


def test_pydantic_core_uses_only_required_extras():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    direct = project["project"]["dependencies"]
    assert "pydantic-ai-slim[openai,mcp]==2.82.0" in direct
    assert "pydantic-ai-harness==0.82.0" in direct
    packages = {package["name"] for package in lock["package"]}
    assert {"pydantic-ai-slim", "pydantic-ai-harness", "openai", "mcp"} <= packages
    assert not packages.intersection({
        "pydantic-ai", "anthropic", "google-genai", "pydantic-evals",
        "logfire", "logfire-sdk", "logfire-cli",
    })
    # cli-agent's own optional gRPC exporter is independent of Logfire.
    assert "opentelemetry-exporter-otlp-proto-grpc" in packages

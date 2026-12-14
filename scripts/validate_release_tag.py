"""Fail closed unless a stable or release-candidate Git tag matches all package version metadata."""
from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path


def validate_release_tag(root: Path, tag: str) -> None:
    match = re.fullmatch(
        r"v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:\.rc\.([1-9][0-9]*))?",
        tag,
    )
    if match is None:
        raise ValueError("Release tag must be vMAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH.rc.N.")
    # PyPI/PEP 440 uses the canonical spelling 1.2.3rcN.
    version = match[1] + (f"rc{match[2]}" if match[2] is not None else "")
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["name"] != "shuewe-cli-agent":
        raise ValueError("Unexpected PyPI distribution name.")
    if project["version"] != version:
        raise ValueError("Git tag does not match pyproject.toml version.")
    module = ast.parse((root / "src/cli_agent/__init__.py").read_text(encoding="utf-8"))
    assignments = [
        node.value for node in module.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
    ]
    if len(assignments) != 1 or ast.literal_eval(assignments[0]) != version:
        raise ValueError("Git tag does not match cli_agent.__version__.")
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    local = [package for package in lock["package"] if package.get("source") == {"editable": "."}]
    if len(local) != 1 or local[0].get("name") != project["name"] or local[0].get("version") != version:
        raise ValueError("uv.lock root package does not match release metadata.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: validate_release_tag.py vMAJOR.MINOR.PATCH[.rc.N]")
    try:
        validate_release_tag(Path(__file__).resolve().parents[1], sys.argv[1])
    except (ValueError, KeyError, OSError, SyntaxError) as exc:
        sys.exit(str(exc))

"""Fail closed unless a stable or pre-release Git tag matches all package version metadata."""
from __future__ import annotations

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path


def is_prerelease_tag(tag: str) -> bool:
    """Validate canonical release tag syntax, independently of metadata."""
    match = re.fullmatch(
        r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:(a|b|rc)(?:0|[1-9][0-9]*))?",
        tag,
    )
    if match is None:
        raise ValueError("Release tag must be vMAJOR.MINOR.PATCH optionally followed by aN, bN or rcN.")
    return match[1] is not None


def validate_release_tag(root: Path, tag: str) -> bool:
    """Validate metadata; return True for a pre-release, False for a stable release."""
    prerelease = is_prerelease_tag(tag)
    version = tag[1:]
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
    return prerelease


def validate_release_source(root: Path, tag: str) -> None:
    """Require main ancestry only for validated stable versions."""
    if not validate_release_tag(root, tag):
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main"],
            cwd=root,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError("Stable releases must use a commit reachable from main.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: validate_release_tag.py vMAJOR.MINOR.PATCH[aN|bN|rcN]")
    try:
        validate_release_source(Path(__file__).resolve().parents[1], sys.argv[1])
    except (ValueError, KeyError, OSError, SyntaxError) as exc:
        sys.exit(str(exc))

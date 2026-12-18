"""Synchronize release metadata without committing, tagging or publishing."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from validate_release_tag import is_prerelease_tag, validate_release_tag


def bump_version(root: Path, version: str) -> None:
    tag = f"v{version}"
    is_prerelease_tag(tag)
    project_path = root / "pyproject.toml"
    module_path = root / "src/cli_agent/__init__.py"
    lock_path = root / "uv.lock"
    snapshots = {
        path: path.read_bytes() for path in (project_path, module_path, lock_path)
    }
    project = tomllib.loads(snapshots[project_path].decode("utf-8"))["project"]
    if project["name"] != "shuewe-cli-agent":
        raise ValueError("Unexpected PyPI distribution name.")

    module = snapshots[module_path].decode("utf-8")
    updated_module, count = re.subn(
        r"""(?m)^(__version__[ \t]*=[ \t]*)["'][^"'\r\n]*["']""",
        lambda match: f'{match[1]}"{version}"',
        module,
    )
    if count != 1:
        raise ValueError("Expected exactly one __version__ assignment.")

    # Use the same interpreter as the script (works without uv on PATH).
    uv = [sys.executable, "-m", "uv"]
    try:
        # Let uv edit project metadata and regenerate its own lockfile.
        # Do not synchronize or install the project's virtual environment.
        subprocess.run([*uv, "version", "--no-sync", version], cwd=root, check=True)
        module_path.write_bytes(updated_module.encode("utf-8"))
        subprocess.run([*uv, "lock"], cwd=root, check=True)
        subprocess.run([*uv, "lock", "--check"], cwd=root, check=True)
        validate_release_tag(root, tag)
    except (Exception, KeyboardInterrupt):
        # Restore the original contents if uv or validation fails. This
        # preserves any version edits already present before invocation.
        for path, data in snapshots.items():
            if not path.exists() or path.read_bytes() != data:
                path.write_bytes(data)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="Canonical version, e.g. 1.1.0rc4 or 1.1.0 (without v)")
    args = parser.parse_args()
    try:
        bump_version(Path(__file__).resolve().parents[1], args.version)
    except (OSError, ValueError, KeyError, SyntaxError, subprocess.CalledProcessError) as exc:
        parser.exit(
            1,
            f"Version update failed: {exc}\n"
            "Install the CI-pinned uv in this Python environment if missing.\n",
        )
    print(f"Version {args.version} verified in pyproject.toml, __init__.py and uv.lock.")
    print("Review and commit the changes before creating the release tag.")


if __name__ == "__main__":
    main()

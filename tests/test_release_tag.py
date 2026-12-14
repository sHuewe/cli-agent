from pathlib import Path
import runpy
import subprocess
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
validator = runpy.run_path(str(ROOT / "scripts/validate_release_tag.py"))
validate = validator["validate_release_tag"]
validate_source = validator["validate_release_source"]


def fixture_project(root, *, name="shuewe-cli-agent", version="2.3.4",
                    module_version="2.3.4", lock_version="2.3.4", lock_name="shuewe-cli-agent"):
    (root / "src/cli_agent").mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8")
    (root / "src/cli_agent/__init__.py").write_text(f'__version__ = "{module_version}"\n', encoding="utf-8")
    (root / "uv.lock").write_text(f'[[package]]\nname = "{lock_name}"\nversion = "{lock_version}"\nsource = {{ editable = "." }}\n', encoding="utf-8")


def test_matching_release_tag(tmp_path):
    fixture_project(tmp_path)
    assert validate(tmp_path, "v2.3.4") is False


@pytest.mark.parametrize("tag", ["2.3.4", "v2.3", "v02.3.4", "v2.3.4rc1", "v2.3.5", "v2.3.4\n"])
def test_invalid_or_mismatched_release_tag(tmp_path, tag):
    fixture_project(tmp_path)
    with pytest.raises(ValueError):
        validate(tmp_path, tag)


@pytest.mark.parametrize("overrides", [
    {"name": "cli-agent"}, {"version": "2.3.5"}, {"module_version": "2.3.5"},
    {"lock_version": "2.3.5"}, {"lock_name": "cli-agent"},
])
def test_inconsistent_release_metadata(tmp_path, overrides):
    fixture_project(tmp_path, **overrides)
    with pytest.raises(ValueError):
        validate(tmp_path, "v2.3.4")


@pytest.mark.parametrize("suffix", ["a", "b", "rc"])
@pytest.mark.parametrize("number", [0, 1, 2, 10])
def test_matching_prerelease_tag(tmp_path, suffix, number):
    version = f"2.3.4{suffix}{number}"
    fixture_project(tmp_path, version=version, module_version=version, lock_version=version)
    assert validate(tmp_path, f"v{version}") is True


@pytest.mark.parametrize("tag", ["v2.3.4", "v2.3.4rc2", "v2.3.4rc0", "v2.3.4a1", "v2.3.4b1",
                                  "v2.3.4rc01", "v2.3.4rc-1", "v2.3.4.rc.1",
                                  "2.3.4rc1", "v2.3.4rc1\n"])
def test_release_candidate_rejects_mismatched_or_invalid_tag(tmp_path, tag):
    fixture_project(tmp_path, version="2.3.4rc1", module_version="2.3.4rc1",
                    lock_version="2.3.4rc1")
    with pytest.raises(ValueError):
        validate(tmp_path, tag)


def test_release_candidate_tag_cannot_publish_stable_version(tmp_path):
    fixture_project(tmp_path)
    with pytest.raises(ValueError):
        validate(tmp_path, "v2.3.4rc1")


@pytest.mark.parametrize("suffix", ["a1", "b1", "rc1"])
def test_prerelease_does_not_require_main_ancestry(tmp_path, suffix):
    version = f"2.3.4{suffix}"
    fixture_project(tmp_path, version=version, module_version=version, lock_version=version)
    with patch.object(subprocess, "run") as git:
        validate_source(tmp_path, f"v{version}")
        git.assert_not_called()


@pytest.mark.parametrize("returncode", [0, 1, 128])
def test_stable_release_requires_main_ancestry(tmp_path, returncode):
    fixture_project(tmp_path)
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], returncode)) as git:
        if returncode == 0:
            validate_source(tmp_path, "v2.3.4")
        else:
            with pytest.raises(ValueError, match="reachable from main"):
                validate_source(tmp_path, "v2.3.4")
        git.assert_called_once_with(
            ["git", "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main"],
            cwd=tmp_path, check=False,
        )


def test_prerelease_does_not_bypass_metadata_validation(tmp_path):
    fixture_project(tmp_path)
    with patch.object(subprocess, "run") as git:
        with pytest.raises(ValueError, match="does not match"):
            validate_source(tmp_path, "v2.3.4a1")
        git.assert_not_called()

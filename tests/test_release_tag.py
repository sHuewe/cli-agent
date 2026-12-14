from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[1]
validate = runpy.run_path(str(ROOT / "scripts/validate_release_tag.py"))["validate_release_tag"]


def fixture_project(root, *, name="shuewe-cli-agent", version="2.3.4",
                    module_version="2.3.4", lock_version="2.3.4", lock_name="shuewe-cli-agent"):
    (root / "src/cli_agent").mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "{version}"\n', encoding="utf-8")
    (root / "src/cli_agent/__init__.py").write_text(f'__version__ = "{module_version}"\n', encoding="utf-8")
    (root / "uv.lock").write_text(f'[[package]]\nname = "{lock_name}"\nversion = "{lock_version}"\nsource = {{ editable = "." }}\n', encoding="utf-8")


def test_matching_release_tag(tmp_path):
    fixture_project(tmp_path)
    validate(tmp_path, "v2.3.4")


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


@pytest.mark.parametrize("number", [1, 2, 10])
def test_matching_release_candidate_tag(tmp_path, number):
    version = f"2.3.4rc{number}"
    fixture_project(tmp_path, version=version, module_version=version, lock_version=version)
    validate(tmp_path, f"v2.3.4rc{number}")


@pytest.mark.parametrize("tag", ["v2.3.4", "v2.3.4rc2", "v2.3.4rc0",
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

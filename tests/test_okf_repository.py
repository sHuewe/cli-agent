from __future__ import annotations

from datetime import date
import os
from pathlib import Path

import pytest

from cli_agent.okf_mcp_server.repository import OkfRepository
from cli_agent.okf_mcp_server.repository_support import (
    OkfRepositoryError,
    RepositoryMetadataMixin,
)
from cli_agent.okf_mcp_server.workspace import WorkspacePathError, WorkspaceRoot


def _concept(*, title: str = "Example", extra: str = "") -> str:
    return (
        "---\n"
        "type: concept\n"
        f"title: {title}\n"
        f"{extra}"
        "---\n"
        "Body\n"
    )


def test_workspace_rejects_unsafe_paths(tmp_path: Path) -> None:
    workspace = WorkspaceRoot.from_directory(tmp_path)
    for path in ("../outside.md", "/tmp/outside.md", "C:\\outside.md", ""):
        with pytest.raises(WorkspacePathError):
            workspace.resolve(path)


@pytest.mark.parametrize("must_exist", [True, False])
def test_workspace_rejects_symlink_escape(tmp_path: Path, must_exist: bool) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf-8")
    link = tmp_path / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available in this test environment")

    workspace = WorkspaceRoot.from_directory(tmp_path)
    if os.name == "nt":
        # Windows must reject the link itself before resolving its target;
        # following the link to determine containment could trigger remote I/O.
        with pytest.raises(WorkspacePathError, match="Path could not be resolved") as error:
            workspace.resolve("escape/secret.md", must_exist=must_exist)
        assert isinstance(error.value.__cause__, ValueError)
        assert "reparse points" in str(error.value.__cause__)
    else:
        with pytest.raises(WorkspacePathError, match="outside the"):
            workspace.resolve("escape/secret.md", must_exist=must_exist)


def test_repository_validates_limits_and_directory(tmp_path: Path) -> None:
    with pytest.raises(OkfRepositoryError, match="max_read_bytes"):
        OkfRepository.from_directory(tmp_path, max_read_bytes=0)
    with pytest.raises(OkfRepositoryError, match="max_index_entries"):
        OkfRepository.from_directory(tmp_path, max_index_entries=0)
    with pytest.raises(OkfRepositoryError):
        OkfRepository.from_directory(tmp_path / "missing")


def test_markdown_link_scanner_handles_malformed_input_without_rescanning() -> None:
    malformed = "[" * 100_000
    assert list(RepositoryMetadataMixin._iter_markdown_links(malformed)) == []


def test_markdown_link_scanner_preserves_inner_valid_link() -> None:
    content = "[broken [Concept](concept.md)"
    assert list(RepositoryMetadataMixin._iter_markdown_links(content)) == [
        ("Concept", "concept.md")
    ]


def test_index_md_is_used_and_only_internal_safe_links_are_exposed(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "nested.md").write_text(_concept(title="Nested"), encoding="utf-8")
    (tmp_path / "concept.md").write_text(_concept(), encoding="utf-8")
    (tmp_path / "index.md").write_text(
        "[Concept](concept.md)\n"
        "[Docs](docs)\n"
        "[Missing](missing.md)\n"
        "[External](https://example.org/x.md)\n"
        "[Escape](../outside.md)\n"
        "[Anchor](#section)\n",
        encoding="utf-8",
    )

    result = OkfRepository.from_directory(tmp_path).knowledge_index()

    assert result["source"] == "index.md"
    links = {link["label"]: link for link in result["internal_links"]}
    assert set(links) == {"Concept", "Docs", "Missing"}
    assert links["Concept"] == {
        "label": "Concept",
        "path": "concept.md",
        "kind": "document",
        "exists": True,
        "next_tool": "knowledge_read",
    }
    assert links["Docs"]["next_tool"] == "knowledge_index"
    assert links["Missing"]["exists"] is False


def test_synthesized_subdirectory_index_classifies_entries_and_respects_limit(
    tmp_path: Path,
) -> None:
    area = tmp_path / "area"
    area.mkdir()
    (area / "a-dir").mkdir()
    (area / "b.md").write_text(_concept(title="B"), encoding="utf-8")
    (area / "c.md").write_text("no frontmatter", encoding="utf-8")
    (area / "ignored.txt").write_text("ignored", encoding="utf-8")
    (tmp_path / "index.md").write_text("[Area](area)\n", encoding="utf-8")

    repository = OkfRepository.from_directory(tmp_path, max_index_entries=2)
    result = repository.knowledge_index("area")

    assert result["source"] == "synthesized"
    assert [entry["path"] for entry in result["entries"]] == ["area/a-dir", "area/b.md"]
    assert result["entries"][0]["next_tool"] == "knowledge_index"
    assert result["entries"][1]["title"] == "B"
    assert result["warnings"] == [
        "Index inspection was truncated after 2 candidates."
    ]


def test_synthesized_index_bounds_invalid_markdown_inspection(tmp_path: Path) -> None:
    area = tmp_path / "area"
    area.mkdir()
    for number in range(5):
        (area / f"{number:02d}-invalid.md").write_text(
            "plain markdown",
            encoding="utf-8",
        )
    (area / "99-valid.md").write_text(
        _concept(title="Late Valid"),
        encoding="utf-8",
    )
    (tmp_path / "index.md").write_text("[Area](area)\n", encoding="utf-8")

    repository = OkfRepository.from_directory(tmp_path, max_index_entries=3)
    result = repository.knowledge_index("area")

    assert result["entries"] == []
    assert result["warnings"] == [
        "Index inspection was truncated after 3 candidates."
    ]


def test_repository_requires_index_md_directly_in_configured_root(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "index.md").write_text("[Deep](deep.md)\n", encoding="utf-8")
    (nested / "deep.md").write_text(_concept(title="Deep"), encoding="utf-8")

    with pytest.raises(OkfRepositoryError, match="The configured path is not a valid OKF repository: An index\\.md must exist a"):
        OkfRepository.from_directory(tmp_path)


def test_root_index_does_not_expose_non_okf_markdown(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("confidential notes", encoding="utf-8")
    (tmp_path / "index.md").write_text("[Notes](notes.md)\n", encoding="utf-8")

    repository = OkfRepository.from_directory(tmp_path)
    index = repository.knowledge_index()

    assert index["source"] == "index.md"
    assert index["internal_links"] == []
    with pytest.raises(OkfRepositoryError, match="knowledge_read refuses nonconforming Markdown; OKF concepts require valid Y"):
        repository.knowledge_read("notes.md")


def test_non_conforming_markdown_is_hidden_inside_valid_okf_root(tmp_path: Path) -> None:
    (tmp_path / "valid.md").write_text(_concept(title="Valid"), encoding="utf-8")
    (tmp_path / "private-notes.md").write_text("confidential notes", encoding="utf-8")
    (tmp_path / "index.md").write_text(
        "[Valid](valid.md)\n[Private](private-notes.md)\n",
        encoding="utf-8",
    )
    repository = OkfRepository.from_directory(tmp_path)

    index = repository.knowledge_index()
    assert [link["path"] for link in index["internal_links"]] == ["valid.md"]

    with pytest.raises(OkfRepositoryError, match="knowledge_read refuses nonconforming Markdown; OKF concepts require valid Y"):
        repository.knowledge_read("private-notes.md")


def test_unlinked_unrelated_directory_is_not_discovered_from_root_index(
    tmp_path: Path,
) -> None:
    (tmp_path / "valid.md").write_text(_concept(title="Valid"), encoding="utf-8")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "notes.md").write_text("confidential notes", encoding="utf-8")
    (tmp_path / "index.md").write_text("[Valid](valid.md)\n", encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path)

    index = repository.knowledge_index()
    assert [link["path"] for link in index["internal_links"]] == ["valid.md"]


def test_read_rejects_non_markdown_and_oversized_file(tmp_path: Path) -> None:
    (tmp_path / "valid.md").write_text(_concept(title="V"), encoding="utf-8")
    (tmp_path / "index.md").write_text("[Valid](valid.md)\n", encoding="utf-8")
    (tmp_path / "data.txt").write_text("text", encoding="utf-8")
    (tmp_path / "large.md").write_text("x" * 101, encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path, max_read_bytes=100)

    with pytest.raises(OkfRepositoryError, match="Markdown"):
        repository.knowledge_read("data.txt")
    with pytest.raises(OkfRepositoryError, match="exceeds"):
        repository.knowledge_read("large.md")


def test_read_rejects_invalid_utf8(tmp_path: Path) -> None:
    (tmp_path / "valid.md").write_text(_concept(title="Valid"), encoding="utf-8")
    (tmp_path / "index.md").write_text("[Valid](valid.md)\n", encoding="utf-8")
    (tmp_path / "invalid.md").write_bytes(b"\xff\xfe")
    repository = OkfRepository.from_directory(tmp_path)

    with pytest.raises(OkfRepositoryError, match="UTF-8"):
        repository.knowledge_read("invalid.md")


def test_frontmatter_rejects_aliases_and_missing_type() -> None:
    with pytest.raises(OkfRepositoryError, match="aliases"):
        RepositoryMetadataMixin._parse_frontmatter(
            "---\ntype: concept\na: &x value\nb: *x\n---\n"
        )
    with pytest.raises(OkfRepositoryError, match="'type'"):
        RepositoryMetadataMixin._parse_frontmatter("---\ntitle: Missing type\n---\n")


def test_concept_summary_normalizes_metadata() -> None:
    summary = RepositoryMetadataMixin._concept_summary(
        "area/example.md",
        {
            "type": "concept",
            "description": "x" * 600,
            "tags": list(range(30)),
            "stale_after": date(2000, 1, 1),
            "verified": [{"by": "machine:test"}, {"by": "human:alice"}],
        },
    )

    assert summary["title"] == "example"
    assert len(summary["description"]) == 500
    assert summary["description"].endswith("...")
    assert len(summary["tags"]) == 20
    assert summary["stale_after"] == "2000-01-01"
    assert summary["is_stale"] is True
    assert summary["trust_tier"] == "human-reviewed"


def test_json_safe_converts_dates_tuples_and_unknown_objects() -> None:
    value = RepositoryMetadataMixin._json_safe(
        {"when": date(2026, 9, 12), "values": (1, object())}
    )
    assert value["when"] == "2026-09-12"
    assert value["values"][0] == 1
    assert isinstance(value["values"][1], str)


def test_explicit_index_bounds_and_deduplicates_link_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "concept.md"
    target.write_text(_concept(title="Concept"), encoding="utf-8")
    (tmp_path / "index.md").write_text(
        "\n".join(
            [
                "[One](concept.md)",
                "[Two](concept.md)",
                "[Three](concept.md)",
                "[Four](concept.md)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    repository = OkfRepository.from_directory(tmp_path, max_index_entries=3)

    calls: list[Path] = []
    original = OkfRepository._is_okf_document

    def counting_is_okf_document(self: OkfRepository, path: Path) -> bool:
        calls.append(path)
        return original(self, path)

    monkeypatch.setattr(
        OkfRepository,
        "_is_okf_document",
        counting_is_okf_document,
    )

    result = repository.knowledge_index()

    assert [link["label"] for link in result["internal_links"]] == [
        "One",
        "Two",
        "Three",
    ]
    assert result["content"] is None
    assert result["warnings"] == [
        "Index contains more than 3 internal links. "
        "The full index content is hidden so that only actually offered "
        "follow-up paths remain visible."
    ]
    assert calls == [target.resolve()]


def test_knowledge_index_rejects_file_path(tmp_path: Path) -> None:
    (tmp_path / "index.md").write_text("[Concept](concept.md)\n", encoding="utf-8")
    (tmp_path / "concept.md").write_text(_concept(), encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path)

    with pytest.raises(OkfRepositoryError, match="not an OKF directory"):
        repository.knowledge_index("concept.md")


def test_knowledge_read_classifies_index_and_log(tmp_path: Path) -> None:
    (tmp_path / "index.md").write_text("[Log](log.md)\n", encoding="utf-8")
    (tmp_path / "log.md").write_text("Operational notes", encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path)

    root = repository.knowledge_read("index.md")
    log = repository.knowledge_read("log.md")

    assert root["kind"] == "index"
    assert root["summary"] is None
    assert log["kind"] == "log"
    assert log["summary"] is None


def test_knowledge_read_rejects_missing_file(tmp_path: Path) -> None:
    (tmp_path / "index.md").write_text("Root", encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path)

    with pytest.raises(OkfRepositoryError, match="Path could not be resolved: 'missing\\.md"):
        repository.knowledge_read("missing.md")


def test_repository_rejects_hardlinked_root_index(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    source.write_text("Root", encoding="utf-8")
    root_index = tmp_path / "index.md"
    try:
        root_index.hardlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks are not available in this test environment")

    with pytest.raises(OkfRepositoryError, match="multiple hardlinks"):
        OkfRepository.from_directory(tmp_path)


def test_knowledge_read_rejects_hardlinked_concept(tmp_path: Path) -> None:
    (tmp_path / "index.md").write_text("[Concept](concept.md)\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(_concept(), encoding="utf-8")
    concept = tmp_path / "concept.md"
    try:
        concept.hardlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks are not available in this test environment")

    repository = OkfRepository.from_directory(tmp_path)

    with pytest.raises(OkfRepositoryError, match="multiple hardlinks"):
        repository.knowledge_read("concept.md")


def test_synthesized_index_skips_symlink_escape_with_warning(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside-okf"
    outside.mkdir()
    (outside / "secret.md").write_text(_concept(title="Secret"), encoding="utf-8")

    area = tmp_path / "area"
    area.mkdir()
    link = area / "escape.md"
    try:
        link.symlink_to(outside / "secret.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available in this test environment")

    (tmp_path / "index.md").write_text("[Area](area)\n", encoding="utf-8")
    repository = OkfRepository.from_directory(tmp_path)
    result = repository.knowledge_index("area")

    assert result["entries"] == []
    assert result["warnings"] == [
        "Unsafe or escaping link was omitted."
    ]


def test_knowledge_read_reports_truncated_internal_links(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text(_concept(title="A"), encoding="utf-8")
    (tmp_path / "b.md").write_text(_concept(title="B"), encoding="utf-8")
    (tmp_path / "concept.md").write_text(
        _concept(title="Main")
        + "[A](a.md)\n"
        + "[B](b.md)\n",
        encoding="utf-8",
    )
    (tmp_path / "index.md").write_text("[Main](concept.md)\n", encoding="utf-8")
    repository = OkfRepository.from_directory(
        tmp_path,
        max_index_entries=1,
    )

    result = repository.knowledge_read("concept.md")

    assert len(result["internal_links"]) == 1
    assert result["warning"] == "Internal links were limited to 1 entries."


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX symlink swap")
def test_discovery_rejects_replaced_symlink_before_read(tmp_path, monkeypatch):
    import cli_agent.security.filesystem_security as security
    (tmp_path / "index.md").write_text("[Concept](concept.md)", encoding="utf-8")
    concept = tmp_path / "concept.md"
    concept.write_text(_concept(), encoding="utf-8")
    outside = tmp_path.parent / "secret-swapped-okf.md"
    outside.write_text(_concept(title="SECRET"), encoding="utf-8")
    original_open = security.os.open

    def swapped_open(path, flags, *args, **kwargs):
        if path == "concept.md" and "dir_fd" in kwargs:
            concept.unlink()
            concept.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(security.os, "open", swapped_open)
    repository = OkfRepository.from_directory(tmp_path)
    # Discovery must not read the secret even when path is swapped after resolve.
    assert repository.knowledge_index()["internal_links"] == []


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows junction-specific regression")
def test_okf_read_rejects_junction_parent(tmp_path: Path):
    import subprocess
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text(_concept(title="Private"), encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    (root / "index.md").write_text("Root", encoding="utf-8")
    junction = root / "linked"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, check=False,
    )
    if result.returncode:
        pytest.skip("Cannot create test junction")
    repository = OkfRepository.from_directory(root)
    with pytest.raises(OkfRepositoryError):
        repository.knowledge_read("linked/secret.md")


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows pinned handle write-sharing regression")
def test_windows_pinned_directory_denies_concurrent_write_handle(tmp_path: Path, monkeypatch):
    import ctypes
    from ctypes import wintypes
    import cli_agent.security.filesystem_security as security
    root = tmp_path / "okf"
    root.mkdir()
    (root / "index.md").write_text("Root", encoding="utf-8")
    directory = root / "nested"
    directory.mkdir()
    (directory / "concept.md").write_text(_concept(), encoding="utf-8")

    original_open = security.os.open
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    observed = []

    def checked_read(fd, length):
        handle = create(
            str(directory), 0x40000000, 0x1 | 0x2 | 0x4,
            None, 3, 0x02000000, None,
        )
        if handle == ctypes.c_void_p(-1).value:
            observed.append(ctypes.get_last_error())
        else:
            kernel32.CloseHandle(handle)
            observed.append(0)
        return original_read(fd, length)

    original_read = security.os.read
    monkeypatch.setattr(security.os, "read", checked_read)
    assert b"type: concept" in security.read_bounded_regular_file(root, "nested/concept.md", max_bytes=4096)
    assert observed
    assert all(code in (5, 32) for code in observed), observed  # ACCESS_DENIED / SHARING_VIOLATION


def test_explicit_nested_index_links_offer_directory_navigation(tmp_path: Path) -> None:
    area = tmp_path / "area"
    nested = area / "nested"
    nested.mkdir(parents=True)
    (tmp_path / "index.md").write_text(
        "[Area](area/index.md)\\n[Missing](area/missing/index.md)".replace("\\n", "\n"),
        encoding="utf-8",
    )
    (area / "index.md").write_text("[Nested](nested/index.md)", encoding="utf-8")
    (nested / "index.md").write_text("[Concept](a.md)", encoding="utf-8")
    (nested / "a.md").write_text(_concept(), encoding="utf-8")
    repo = OkfRepository.from_directory(tmp_path)
    root = {item["label"]: item for item in repo.knowledge_index()["internal_links"]}
    assert root["Area"]["path"] == "area"
    assert root["Area"]["next_tool"] == "knowledge_index"
    assert root["Missing"]["exists"] is False
    link = repo.knowledge_index("area")["internal_links"][0]
    assert (link["path"], link["next_tool"]) == ("area/nested", "knowledge_index")
    concept = repo.knowledge_index("area/nested")["internal_links"][0]
    assert (concept["path"], concept["next_tool"]) == ("area/nested/a.md", "knowledge_read")

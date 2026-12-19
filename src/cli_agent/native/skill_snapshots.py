"""Use Harness Skills on the product's already authorized immutable snapshots.

The native loader does not traverse the host skill roots or see context files,
bindings, or scripts. Those are governed by SkillManager and the sandbox.
"""
from __future__ import annotations

from pathlib import PurePosixPath

from pydantic_ai.workspaces import FileEntry, WorkspaceReadOnlyError
from pydantic_ai_harness.skills import Skills


class SkillSnapshotWorkspace:
    ref = None

    def __init__(self, active):
        self.files = {f"/skills/{name}/SKILL.md": content.encode("utf-8")
                      for name, content in active.items()}
        self.dirs = {"/skills", *(str(PurePosixPath(path).parent) for path in self.files)}

    async def working_dir(self):
        return "/skills"

    async def realpath(self, path):
        return path

    async def stat(self, path):
        if path not in self.files and path not in self.dirs:
            raise FileNotFoundError(path)
        directory = path in self.dirs
        return FileEntry(name=PurePosixPath(path).name, path=path, is_dir=directory,
                         size=None if directory else len(self.files[path]))

    async def exists(self, path):
        return path in self.files or path in self.dirs

    async def list_dir(self, path):
        if path not in self.dirs:
            raise FileNotFoundError(path)
        return [await self.stat(child) for child in sorted(self.files.keys() | self.dirs)
                if str(PurePosixPath(child).parent) == path]

    async def read_bytes(self, path):
        try:
            return self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def write_bytes(self, path, data):
        raise WorkspaceReadOnlyError("Skill snapshots are read-only.")

    async def make_dir(self, path):
        raise WorkspaceReadOnlyError("Skill snapshots are read-only.")

    async def remove(self, path):
        raise WorkspaceReadOnlyError("Skill snapshots are read-only.")


async def render_active_skills(active):
    if not active:
        return {}
    workspace = SkillSnapshotWorkspace(active)
    catalog = await Skills("/skills", include=tuple(active), workspace=workspace,
                           read_files=False, missing_directories="error").load()
    if {s.name for s in catalog.skills} != set(active):
        raise ValueError("An active skill could not be loaded by Harness.")
    return {s.name: s.render() for s in catalog.skills}

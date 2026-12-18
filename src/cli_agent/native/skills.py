"""Native Skills with controlled runtime bindings.

This module uses the Harness ``Skills`` capability for skill discovery
and activation where compatible. Skill selection per configuration,
project, flow and sub-run, resource limits and function-like skill tool
bindings are preserved. Script and generated-code execution remain gated
by the existing administrative runtime approval; no native host execution
is enabled.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pydantic_ai_harness.skills import Skills


@dataclass
class SkillSelection:
    """Explicit skill allowlist for one configuration, project, flow or sub-run.

    An empty include list means no skills are activated. Unknown names are
    rejected when the catalog is known.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    max_resources: int = 16
    runtime_approved: bool = False

    def __post_init__(self) -> None:
        if self.max_resources < 0:
            raise ValueError("max_resources must be non-negative.")
        if len(self.include) > self.max_resources:
            raise ValueError(
                f"Selection exceeds resource limit ({self.max_resources})."
            )


@dataclass
class SkillBinding:
    """Function-like binding to an authorized skill script.

    The binding describes only a fixed script and argv construction. The
    sandbox remains the authority; this object never executes on the host.
    """

    skill: str
    tool: str
    script: str
    runtime_approved: bool = False

    def __post_init__(self) -> None:
        if not self.runtime_approved:
            raise ValueError(
                f"Skill binding {self.skill}/{self.tool} requires administrative "
                "runtime approval; host execution is not permitted."
            )
        if not self.script or self.script.startswith("/") or ".." in self.script:
            raise ValueError("Skill script must be a safe relative path.")


class NativeSkills:
    """Workspace-scoped skill catalog with controlled activation.

    Parameters
    ----------
    directories:
        Skill library directories (containing ``SKILL.md`` children).
    selection:
        Explicit allowlist and resource limit for this context.
    bindings:
        Optional function-like script bindings. All must be runtime-approved.
    """

    def __init__(
        self,
        directories: list[Path | str],
        *,
        selection: SkillSelection | None = None,
        bindings: list[SkillBinding] | None = None,
    ) -> None:
        self.selection = selection or SkillSelection()
        self.bindings = list(bindings or [])
        # Reject any binding that is not runtime-approved (already enforced
        # by SkillBinding.__post_init__, but re-check for clarity).
        for binding in self.bindings:
            if not binding.runtime_approved:
                raise ValueError("Unapproved skill binding rejected.")
        # Enforce the combined resource limit at construction time.
        combined = len(self.selection.include) + len(self.bindings)
        if combined > self.selection.max_resources:
            raise ValueError(
                f"Selection plus bindings exceeds resource limit "
                f"({combined} > {self.selection.max_resources})."
            )
        # Preserve an explicit empty allowlist. Passing None removes the
        # Harness include filter and permits discovery of unselected skills.
        # An empty tuple keeps the filter active and activates nothing.
        include = self.selection.include if self.selection.include else ()
        self._skills = Skills(
            directories=[Path(d) for d in directories],
            include=include,
            exclude=self.selection.exclude or None,
            unknown_names="error",
            missing_directories="skip",
        )

    @property
    def activated(self) -> tuple[str, ...]:
        """Return the explicitly activated skill names."""
        return self.selection.include

    def resource_count(self) -> int:
        """Return the number of activated skills plus bindings."""
        return len(self.selection.include) + len(self.bindings)

    def within_limit(self) -> bool:
        """Return whether the current selection respects the resource limit."""
        return self.resource_count() <= self.selection.max_resources

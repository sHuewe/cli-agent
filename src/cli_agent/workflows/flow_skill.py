"""Native deterministic Flow access to explicitly configured skill contexts and scripts.

No model client, workspace OS capability, shell or model-selected runtime is used.
The run-scoped session freezes the installed skill and context snapshots.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from cli_agent.runtime.skills import SkillManager
from cli_agent.runtime.sandbox_tools import EXECUTE_SKILL_SCRIPT, SandboxTools, snapshot_skill
from cli_agent.sandbox.runtime import safe_relative_path, SandboxError
from cli_agent.security.mcp_result_artifacts import McpResultArtifacts
from cli_agent.settings.config import load_config, validate_skill_names
from cli_agent.settings.project_config import read_project_overrides


def _static_skill(value):
    validate_skill_names([value], field="skill step skill")
    return value


def _safe_path(value):
    try:
        return safe_relative_path(value)
    except SandboxError as exc:
        raise ValueError("Skill step requires a safe relative path.") from exc


def validate_inventory(spec):
    if (not isinstance(spec, dict) or set(spec) - {"skill", "collection", "shared_context_files"}
            or not {"skill", "collection"} <= set(spec)):
        raise ValueError("skill_context_inventory requires skill and collection.")
    _static_skill(spec["skill"])
    if not isinstance(spec["collection"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", spec["collection"]):
        raise ValueError("skill_context_inventory collection must be a static configured label.")
    shared = spec.get("shared_context_files", [])
    if (not isinstance(shared, list) or len(shared) > 16 or
            any(not isinstance(s, str) or not s or "${" in s for s in shared)
            or len(set(shared)) != len(shared)):
        raise ValueError("skill_context_inventory shared_context_files must be unique static labels.")
    return dict(spec)


def validate_script(spec):
    if (not isinstance(spec, dict) or set(spec) - {"skill", "script", "args", "inputs", "result_file", "network"}
            or not {"skill", "script"} <= set(spec)):
        raise ValueError("skill_script requires skill and script.")
    _static_skill(spec["skill"])
    script = _safe_path(spec["script"])
    if not script.startswith("scripts/") or "${" in script:
        raise ValueError("skill_script.script must be a static installed scripts/... path.")
    args = spec.get("args", [])
    if not isinstance(args, list) or len(args) > 64 or any(
        not isinstance(v, str) or len(v) > 4096 or "\x00" in v for v in args
    ):
        raise ValueError("skill_script.args must be a list of at most 64 strings.")
    # Dynamic values are single attached option values, never commands or flags.
    for arg in args:
        if "${" in arg and not re.fullmatch(r"--[a-zA-Z0-9_-]+=\$\{(?:item\.[a-zA-Z0-9_.-]+|input\.[a-zA-Z0-9_.-]+|iteration\.id)\}", arg):
            raise ValueError("Dynamic skill_script arguments must use --option=${item.field} or an input/iteration value.")
    inputs = spec.get("inputs", [])
    if not isinstance(inputs, list) or len(inputs) > 64:
        raise ValueError("skill_script.inputs must be a list of at most 64 objects.")
    names = set()
    for item in inputs:
        if (not isinstance(item, dict) or "name" not in item or len(item) != 2 or
                set(item) - {"name", "context_file", "text", "json_input"}):
            raise ValueError("Skill script inputs require name and exactly one of context_file, text, json_input.")
        name = _safe_path(item["name"])
        if name in names:
            raise ValueError("Duplicate skill script input name.")
        names.add(name)
        source = next(k for k in item if k != "name")
        if not isinstance(item[source], str):
            raise ValueError("Skill script input source must be a string.")
    if "result_file" in spec:
        _safe_path(spec["result_file"])
    if type(spec.get("network", False)) is not bool:
        raise ValueError("skill_script.network must be boolean.")
    return dict(spec)


@dataclass
class FlowSkillSession:
    manager: SkillManager
    policy: Any
    files: dict[str, bytes]
    skill: str
    fingerprint: str
    session_approved_tools: set[str] = field(default_factory=set)

    def validate_script(self, spec):
        if self.policy.skill_runtime(self.skill) is None:
            raise ValueError("No administrator-approved sandbox runtime for the selected Flow skill.")
        if spec.get("network", False) and not self.policy.skill_runtime(self.skill).network_enabled:
            raise ValueError("Flow skill network access is not administrator-authorized.")
        if "skill/" + spec["script"] not in self.files:
            raise ValueError("Unknown installed Flow skill script.")
        for entry in spec.get("inputs", []):
            label = entry.get("context_file")
            if label is not None and "${" not in label:
                self.manager.context_content(self.skill, label)

    def inventory(self, spec, *, flow_fingerprint):
        collection = spec["collection"]
        if collection not in self.manager._context_collections.get(self.skill, {}):
            raise ValueError("Unknown configured skill context collection.")
        common = hashlib.sha256()
        common.update(self.fingerprint.encode("ascii"))
        common.update(flow_fingerprint.encode("ascii"))
        for label in sorted(spec.get("shared_context_files", [])):
            common.update(json.dumps(label).encode("utf-8"))
            common.update(hashlib.sha256(self.manager.context_content(self.skill, label).encode("utf-8")).digest())
        items = []
        prefix = collection + "/"
        for label, meta in sorted(self.manager.context_catalog(self.skill).items()):
            if not label.startswith(prefix):
                continue
            filename = label[len(prefix):]
            content = self.manager.context_content(self.skill, label).encode("utf-8")
            digest = hashlib.sha256(content).hexdigest()
            identity = hashlib.sha256(label.encode("utf-8")).hexdigest()
            fingerprint = common.copy()
            fingerprint.update(identity.encode("ascii"))
            fingerprint.update(digest.encode("ascii"))
            items.append({"id": identity[:32], "name": label, "filename": filename,
                          "stem": Path(filename).stem, "size_bytes": meta["size_bytes"],
                          "sha256": digest, "fingerprint": fingerprint.hexdigest()})
        return {"skill": self.skill, "collection": collection, "items": items}

    async def execute(self, spec, *, workspace, args, inputs, approval_callback=None):
        self.validate_script(spec)
        # Native steps are offline by default even if the skill has an
        # administrator grant. Explicit network=true can only retain that grant.
        policy = self.policy if spec.get("network", False) else replace(
            self.policy, network_enabled_skills=())
        store = McpResultArtifacts(workspace, ())
        # Native Flow calls are host-defined, not model-facing tools; retain
        # the same approval path for the effective online runtime.
        from cli_agent.runtime.agent import CliAgent
        agent = SimpleNamespace(_skills=self.manager, _result_artifacts=store, workspace_access="none",
                                approval_callback=approval_callback, _session_approved_tools=self.session_approved_tools)
        agent._approve_tool_call = lambda name, arguments: CliAgent._approve_tool_call(agent, name, arguments)
        try:
            tools = SandboxTools(policy, allow_interpreter=False)
            result = json.loads(await tools.call(agent, EXECUTE_SKILL_SCRIPT, {
                "skill": self.skill, "script": spec["script"], "args": args,
                "inputs": inputs,
            }, skill_snapshot=self.files))
            if result["exit_code"] != 0:
                # The script may include user data in stderr; do not dump it in
                # generic Flow errors. Callers can inspect inputs separately.
                raise ValueError(f"Flow skill script failed with exit code {result['exit_code']}.")
            if "result_file" in spec:
                matches = [item for item in result["artifacts"] if item["name"] == spec["result_file"]]
                if len(matches) != 1:
                    raise ValueError("Flow skill script did not produce its declared result_file.")
                return store.read_registered(matches[0]["artifact"]).decode("utf-8")
            return result["stdout"]
        finally:
            store.cleanup()


def create_session(workspace, config_path, skill, *, config_loader, admin_loader):
    config = (load_config(config_path, workspace=workspace)
              if read_project_overrides(workspace) else config_loader(config_path))
    settings = config.skills
    if not settings.enabled:
        raise ValueError("Agent Skills are not enabled in the effective configuration.")
    manager = SkillManager(settings.paths, workspace, disabled=settings.disabled,
                           selected=(skill,), config=settings.config,
                           context_files=settings.context_files,
                           context_collections=settings.context_collections)
    manager.initialize((skill,))
    files = snapshot_skill(manager.catalog[skill].root)
    policy = admin_loader().sandbox
    fingerprint = hashlib.sha256()
    for name, data in sorted(files.items()):
        fingerprint.update(json.dumps(name).encode("utf-8"))
        fingerprint.update(hashlib.sha256(data).digest())
    fingerprint.update(repr(policy.skill_runtime(skill)).encode("utf-8"))
    return FlowSkillSession(manager, policy, files, skill, fingerprint.hexdigest())

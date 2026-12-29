"""Trusted product source metadata and original user-message registration."""
from __future__ import annotations

import copy
from typing import Any


def product_result_metadata(
    *, artifact_metadata: dict[str, Any] | None = None,
    sandbox_artifacts: list[dict[str, Any]] | None = None,
    sandbox_exit_code: int | None = None,
) -> dict[str, Any]:
    """Project only artifact metadata verified by the product effect boundary."""
    source: dict[str, Any] = {}
    if artifact_metadata is not None:
        # Only the result-artifact store's own successful output may supply
        # this metadata. In particular, never trust a path from raw MCP text.
        workspace_path = artifact_metadata.get("workspace_path")
        if isinstance(workspace_path, str):
            source["workspace_path"] = workspace_path
        records_path = artifact_metadata.get("records_path")
        if isinstance(records_path, str) and "workspace_path" in source:
            source["records_path"] = records_path
        record_sets = artifact_metadata.get("record_sets")
        if isinstance(record_sets, list) and "workspace_path" in source:
            source["record_sets"] = copy.deepcopy(record_sets)
    if artifact_metadata is not None:
        for field in ("operation", "export_format"):
            value = artifact_metadata.get(field)
            if isinstance(value, str):
                source[field] = value[:80]
        rows = artifact_metadata.get("row_count")
        if type(rows) is int and rows >= 0:
            source["row_count"] = rows
        columns = artifact_metadata.get("columns")
        if isinstance(columns, list):
            source["columns"] = [v for v in columns[:24] if isinstance(v, str)]
    # Separate trusted internal channel: never accept sandbox references from raw MCP metadata.
    if sandbox_artifacts:
        source["sandbox_artifacts"] = copy.deepcopy(sandbox_artifacts)
    if type(sandbox_exit_code) is int:
        source["sandbox_exit_code"] = sandbox_exit_code
    return source


class ProductSourceRegistry:
    def register_result(
        self,
        call_id: str | None,
        *,
        tool_name: str,
        artifact_metadata: dict[str, Any] | None = None,
        sandbox_artifacts: list[dict[str, Any]] | None = None,
        sandbox_exit_code: int | None = None,
        content: str | None = None,
        parent_source_refs: list[str] | None = None,
        operation_parameters: dict[str, Any] | None = None,
        lineage_complete: bool = True,
        metadata_only: bool = False,
    ) -> str | None:
        source = product_result_metadata(
            artifact_metadata=artifact_metadata, sandbox_artifacts=sandbox_artifacts,
            sandbox_exit_code=sandbox_exit_code,
        )
        if metadata_only is True:
            source["metadata_only"] = True
        if parent_source_refs is not None or operation_parameters is not None or not lineage_complete:
            source.update(parent_source_refs=parent_source_refs if parent_source_refs is not None else [],
                          operation_parameters=operation_parameters if operation_parameters is not None else {},
                          lineage_complete=lineage_complete)
        ref = self._register_result(call_id, tool_name=tool_name, content=content,
                                    metadata=source)
        return ref
    def user_message_for_model(self, content: str, *, current: bool = False, images: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Register actual user input; leave stored dialogue and its role intact."""
        from cli_agent.models.image_input import image_digest, user_message
        source = {"text": content, "image_digests": [image_digest(part) for part in images]} if images else content
        ref = self.register_context("user_message", "user_message", source)
        if current:
            self.current_user_source_ref = ref
        return user_message(f"[Quelle {ref}: user_message]\n{content}" if ref is not None else content, images)

    @staticmethod
    def expire_artifact_source(source):
        if "workspace_path" in source or "sandbox_artifacts" in source:
            for key in ("workspace_path", "records_path", "record_sets", "sandbox_artifacts"):
                source.pop(key, None)
            source["artifact_expired"] = True

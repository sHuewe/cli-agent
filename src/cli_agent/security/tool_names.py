"""Product-owned tool namespaces reserved in every untrusted catalogue."""

# Reserve namespaces, not just currently enabled tools: the same spelling must
# never be interpreted as a different execution origin by the product dispatcher.
RESERVED_INTERNAL_TOOL_PREFIXES = ("agent__", "a2a__", "skill__", "knowledge_reentry__")


def is_reserved_internal_tool_name(name: str) -> bool:
    return name.startswith(RESERVED_INTERNAL_TOOL_PREFIXES)

"""Offline knowledge indexing command.

Usage: cli-agent-knowledge index --config path/to/config.toml
"""
from __future__ import annotations

import argparse
import asyncio

from cli_agent.settings.admin_config import load_admin_config
from cli_agent.settings.config import default_config_file, load_config
from cli_agent.context.knowledge_vector import build_index, db_path, source_root


async def _run_index(config_file):
    config = load_config(config_file)
    if config.knowledge_vector is None:
        raise ValueError("[knowledge.vector] ist nicht konfiguriert.")
    admin = load_admin_config()
    vector = config.knowledge_vector
    root = source_root(
        vector,
        okf_root=(
            source_root_placeholder(config.okf.repository, config_file)
            if config.okf is not None else None
        ),
        config_file=config_file,
    )
    db = db_path(vector, config_file=config_file)
    if db.is_relative_to(root):
        raise ValueError("Knowledge index must be outside the source directory.")
    count = await build_index(
        vector, root=root, path=db,
        network=admin.network, credential_rules=admin.model_credentials,
        okf_max_read_bytes=config.okf.max_read_bytes,
    )
    print(f"Knowledge-Index aktualisiert: {count} Quelldokumente; Datenbank: {db}")


def source_root_placeholder(path: str, config_file):
    from cli_agent.security.local_sources import resolve_knowledge_path
    return resolve_knowledge_path(path, config_file=config_file, workspace=config_file.parent)


def main() -> None:
    parser = argparse.ArgumentParser(prog="cli-agent-knowledge")
    parser.add_argument("command", choices=["index"])
    parser.add_argument("--config", type=__import__("pathlib").Path, default=None)
    args = parser.parse_args()
    path = args.config or default_config_file()
    asyncio.run(_run_index(path.expanduser().resolve()))


if __name__ == "__main__":
    main()

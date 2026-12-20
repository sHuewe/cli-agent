"""Fresh-process probe installed before importing cli-agent/Pydantic AI.

CPython socket audit events are a regression sensor, not an OS egress sandbox.
The parent separately checks the actual loopback wire requests.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit


def main():
    provider, url, root_arg = sys.argv[1:]
    root = Path(root_arg)
    endpoint = urlsplit(url)
    allowed = (endpoint.hostname, endpoint.port)
    observed = []
    unexpected = []

    # Initialize the event loop first (Windows uses a loopback socketpair).
    # All project/dependency imports occur after the guard is installed.
    # Use the selector loop on both platforms so outgoing socket.connect
    # calls produce CPython audit events (Windows ConnectEx is not covered).
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.get_loop()

        def audit(event, args):
            if event == "socket.connect":
                address = args[1]
                target = tuple(address[:2]) if isinstance(address, tuple) else address
                observed.append(target)
                if target != allowed:
                    unexpected.append((event, target))
                    raise PermissionError("Unexpected outgoing connection in provider probe")
            elif event == "socket.getaddrinfo":
                host, port = args[:2]
                if host not in ("127.0.0.1", b"127.0.0.1") or str(port) != str(allowed[1]):
                    unexpected.append((event, str(host), str(port)))
                    raise PermissionError("Unexpected resolver request in provider probe")

        sys.addaudithook(audit)

        async def exercise():
            from cli_agent.models.model_factory import create_model_client
            from cli_agent.models.model import ModelRequestError, ModelRetryPolicy, RetryingModelClient
            from cli_agent.settings.config import ModelConfig
            from cli_agent.security.network_policy import NetworkConfig
            from cli_agent.platform.vision_analysis import analyze_image, vision_config_from_model
            from cli_agent.platform.os_operations import Workspace, WorkspaceOptions
            from cli_agent.models.image_input import ImageAttachment
            from cli_agent.sdk import AgentBuilder

            config = ModelConfig(provider=provider, model="contract", base_url=url)
            raw = create_model_client(config)
            retry = RetryingModelClient(raw, ModelRetryPolicy(max_attempts=2, initial_delay_seconds=0, max_delay_seconds=0))
            messages = [{"role": "user", "content": "PROBE-PROMPT"}]
            if (await retry.chat(messages, []))["content"] != "done":
                raise RuntimeError("Retry did not complete")
            try:
                await raw.chat(messages, [])
            except ModelRequestError:
                pass  # redirected response must fail
            else:
                raise RuntimeError("Redirect was accepted")
            capped = create_model_client(config, max_response_bytes=128)
            try:
                await capped.chat(messages, [])
            except ModelRequestError as exc:
                if "byte limit" not in str(exc):
                    raise
            else:
                raise RuntimeError("Oversized response was accepted")

            png = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"
            (root / "image.png").write_bytes(png)
            workspace = Workspace.from_directory(root, WorkspaceOptions(writable=False))
            vision = vision_config_from_model(config, network=NetworkConfig())
            if await analyze_image(workspace, "image.png", "PROBE-VISION", vision) != "done":
                raise RuntimeError("Workspace Vision failed")

            admin = root / "admin.toml"
            admin.write_text("", encoding="utf-8")
            builder = AgentBuilder().with_admin_config(path=admin).with_project_config(
                workspace=root, provider=provider, model="contract", base_url=url,
                vision={"enabled": True},
            )
            async with builder.build() as agent:
                result = await agent.ask("PROBE-ATTACHMENT", images=[ImageAttachment("image/png", png)])
                if result.answer != "done":
                    raise RuntimeError("Attachment extraction failed")

        try:
            runner.run(exercise())
        finally:
            print(json.dumps({"connections": observed, "unexpected": unexpected}))
        if unexpected or not observed:
            raise RuntimeError("Provider probe connection contract failed")


if __name__ == "__main__":
    main()

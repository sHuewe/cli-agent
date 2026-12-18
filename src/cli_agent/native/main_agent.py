"""Native Main Agent facade for session lifecycle.

This module replaces the custom main loop with native Pydantic AI Agent
runs while preserving the session concepts that CLI, SDK and API expect:
history, reset, streaming, cancellation, usage and structured output.

The facade is intentionally thin. It does not re-implement the agent loop;
it only maps cli-agent session operations onto native Agent.run /
run_stream / message_history and exposes the resulting events.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage


class NativeMainAgent:
    """Session-scoped facade over a native Pydantic AI Agent.

    Parameters
    ----------
    agent:
        A fully configured native Agent (model, instructions, toolsets).
    session_id:
        Identifier used for correlation in events and logs.
    """

    def __init__(self, agent: Agent[Any, Any], *, session_id: str = "session") -> None:
        self._agent = agent
        self.session_id = session_id
        self._history: list[ModelMessage] = []
        self._usage: dict[str, int] = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        self._cancelled = False

    @property
    def history(self) -> list[ModelMessage]:
        """Return a copy of the current message history."""
        return list(self._history)

    @property
    def usage(self) -> dict[str, int]:
        """Return accumulated usage counters for this session."""
        return dict(self._usage)

    def reset(self) -> None:
        """Clear history and usage. Does not recreate the underlying agent."""
        self._history.clear()
        self._usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        self._cancelled = False

    def cancel(self) -> None:
        """Request cancellation of the current run.

        The flag is checked before starting a new run. In-flight native runs
        honour the cancellation_token when one is supplied by the caller.
        """
        self._cancelled = True

    async def run(
        self,
        prompt: str,
        *,
        output_type: type | None = None,
        cancellation_token: Any | None = None,
    ) -> Any:
        """Execute one turn and append the resulting messages to history.

        Returns the native AgentRunResult. Raises RuntimeError when the
        session has been cancelled and not yet reset.
        """
        if self._cancelled:
            raise RuntimeError(f"Session {self.session_id!r} is cancelled; call reset() to continue.")

        result = await self._agent.run(
            prompt,
            message_history=self._history or None,
            output_type=output_type,
            cancellation_token=cancellation_token,
        )
        # Native result exposes new_messages() / all_messages().
        new_messages = getattr(result, "new_messages", lambda: [])()
        self._history.extend(new_messages)
        self._accumulate_usage(result)
        return result

    async def run_stream(
        self,
        prompt: str,
        *,
        output_type: type | None = None,
        cancellation_token: Any | None = None,
    ) -> AsyncIterator[Any]:
        """Stream one turn and append the resulting messages when complete.

        Yields the native streamed events. History is updated after the
        stream is exhausted.
        """
        if self._cancelled:
            raise RuntimeError(f"Session {self.session_id!r} is cancelled; call reset() to continue.")

        async with self._agent.run_stream(
            prompt,
            message_history=self._history or None,
            output_type=output_type,
            cancellation_token=cancellation_token,
        ) as stream:
            # StreamedRunResult exposes stream_text / stream_output, not itself.
            async for chunk in stream.stream_text(delta=True):
                yield chunk
            new_messages = getattr(stream, "new_messages", lambda: [])()
            self._history.extend(new_messages)
            self._accumulate_usage(stream)

    def _accumulate_usage(self, result: Any) -> None:
        """Update session counters from a native result or stream."""
        self._usage["requests"] += 1
        usage = getattr(result, "usage", None)
        if usage is None:
            return
        # pydantic-ai Usage has input_tokens / output_tokens (or similar).
        self._usage["input_tokens"] += int(getattr(usage, "input_tokens", 0) or 0)
        self._usage["output_tokens"] += int(getattr(usage, "output_tokens", 0) or 0)

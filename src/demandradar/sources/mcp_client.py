"""Synchronous MCP client over stdio or streamable HTTP.

The official SDK is async. This wrapper runs it on one background thread that owns
the connection for its whole life, so callers use a plain blocking `call_tool`.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from contextlib import AsyncExitStack
from typing import Any, Protocol

from ..core.config import McpConfig


class ToolCaller(Protocol):
    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


class McpToolError(RuntimeError):
    """The server answered, but reported the tool call as an error."""


def decode_result(result: Any) -> Any:
    """Turn a CallToolResult into plain data: structured content, else JSON text, else text."""
    if getattr(result, "is_error", False):
        text = " ".join(getattr(c, "text", "") for c in result.content) or "tool error"
        raise McpToolError(text)
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        return structured
    text = "\n".join(c.text for c in result.content if getattr(c, "text", None) is not None)
    try:
        return json.loads(text)
    except ValueError:
        return text


class McpClient:
    def __init__(self, cfg: McpConfig, *, timeout: float = 120.0):
        if not (cfg.command or cfg.url):
            raise ValueError("McpConfig needs a command or a url")
        self.cfg = cfg
        self.timeout = timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session: Any = None
        self._stop: asyncio.Event | None = None
        self._started = threading.Event()
        self._error: BaseException | None = None

    # -- lifecycle --

    def start(self) -> "McpClient":
        if self._thread is not None:
            return self
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="mcp-client", daemon=True)
        self._thread.start()
        if not self._started.wait(self.timeout):
            self.close()
            raise TimeoutError("MCP server did not start in time")
        if self._error is not None:
            err, self._error = self._error, None
            self.close()
            raise RuntimeError(f"could not connect to MCP server: {err}") from err
        return self

    def close(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        if self._stop is not None:
            loop.call_soon_threadsafe(self._stop.set)
        thread.join(timeout=15)
        self._loop = self._thread = self._session = self._stop = None
        self._started.clear()

    def __enter__(self) -> "McpClient":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _run(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    async def _main(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self._stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                if self.cfg.url:
                    from mcp.client.streamable_http import streamable_http_client

                    streams = await stack.enter_async_context(streamable_http_client(self.cfg.url))
                else:
                    env = {k: os.environ[k] for k in self.cfg.env_passthrough if k in os.environ}
                    params = StdioServerParameters(
                        command=shutil.which(self.cfg.command) or self.cfg.command,
                        args=list(self.cfg.args),
                        env=env or None,
                    )
                    streams = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
                await session.initialize()
                self._session = session
                self._started.set()
                await self._stop.wait()
        except BaseException as exc:  # reported to start() if still starting
            if not self._started.is_set():
                self._error = exc
        finally:
            self._started.set()

    # -- calls --

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if self._session is None or self._loop is None:
            raise RuntimeError("McpClient is not started")
        fut = asyncio.run_coroutine_threadsafe(self._session.call_tool(name, arguments), self._loop)
        return decode_result(fut.result(self.timeout))

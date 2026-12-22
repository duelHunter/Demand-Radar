"""A tiny real MCP server over stdio, used to test McpClient end to end."""

import os

from mcp.server.mcpserver import MCPServer

server = MCPServer("echo")


@server.tool()
def add(a: int, b: int) -> int:
    return a + b


@server.tool()
def listing(q: str) -> dict:
    return {"q": q, "posts": [{"id": "abc", "title": "hello", "author": "spez"}]}


@server.tool()
def boom() -> str:
    raise ValueError("nope")


@server.tool()
def getenv(name: str) -> str:
    return os.environ.get(name, "")


if __name__ == "__main__":
    server.run("stdio")

import sys
from pathlib import Path

import pytest

from demandradar.core.config import McpConfig
from demandradar.sources.mcp_client import McpClient, McpToolError

SERVER = str(Path(__file__).parent / "fixtures" / "echo_server.py")


@pytest.fixture(scope="module")
def client():
    with McpClient(McpConfig(command=sys.executable, args=(SERVER,), env_passthrough=("DR_TEST_KEY",)),
                   timeout=60) as c:
        yield c


def test_scalar_result(client):
    assert client.call_tool("add", {"a": 2, "b": 3}) == 5


def test_structured_result_is_plain_data(client):
    out = client.call_tool("listing", {"q": "x"})
    assert out["q"] == "x" and out["posts"][0]["id"] == "abc"


def test_tool_error_raises(client):
    with pytest.raises(McpToolError):
        client.call_tool("boom", {})


def test_repeated_calls_reuse_one_connection(client):
    assert [client.call_tool("add", {"a": i, "b": 1}) for i in range(5)] == [1, 2, 3, 4, 5]


def test_env_passthrough_forwards_only_named_vars(monkeypatch):
    monkeypatch.setenv("DR_TEST_KEY", "secret-value")
    monkeypatch.setenv("DR_OTHER", "nope")
    with McpClient(McpConfig(command=sys.executable, args=(SERVER,), env_passthrough=("DR_TEST_KEY",)),
                   timeout=60) as c:
        assert c.call_tool("getenv", {"name": "DR_TEST_KEY"}) == "secret-value"
        assert c.call_tool("getenv", {"name": "DR_OTHER"}) == ""


def test_not_started_raises():
    with pytest.raises(RuntimeError):
        McpClient(McpConfig(command="x")).call_tool("add", {})


def test_config_needs_command_or_url():
    with pytest.raises(ValueError):
        McpClient(McpConfig())


def test_bad_command_fails_to_start():
    with pytest.raises(RuntimeError):
        McpClient(McpConfig(command="definitely-not-a-real-command-xyz"), timeout=20).start()


def test_close_is_idempotent():
    c = McpClient(McpConfig(command=sys.executable, args=(SERVER,)), timeout=60).start()
    c.close()
    c.close()

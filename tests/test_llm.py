import json
import subprocess

import pytest

from demandradar.core.budget import Budget, BudgetExceeded
from demandradar.llm.client import (
    ClaudeCodeLLM, FakeLLM, LLMError, MeteredLLM, parse_claude_output, prompt_hash,
)

SCHEMA = {"type": "object", "properties": {"kind": {"type": "string"}}, "required": ["kind"]}
GOOD = json.dumps({
    "is_error": False, "result": "{}", "structured_output": {"kind": "explicit_demand"},
    "total_cost_usd": 0.0004,
    "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1397, "cache_read_input_tokens": 3,
              "output_tokens": 245},
})


def proc(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


# --- parsing the real output shape ---

def test_parse_success_counts_all_input_tokens():
    r = parse_claude_output(GOOD, 0, "", "m")
    assert r.data == {"kind": "explicit_demand"} and r.model == "m"
    assert r.input_tokens == 2 + 1397 + 3 and r.output_tokens == 245 and r.cost_usd == 0.0004


@pytest.mark.parametrize("stdout,code", [
    ("not json", 0),
    (json.dumps({"is_error": True, "result": "rate limited"}), 0),
    (json.dumps({"is_error": False, "result": "hi"}), 0),          # no structured_output
    (GOOD, 1),                                                     # non-zero exit
])
def test_parse_failures_raise(stdout, code):
    with pytest.raises(LLMError):
        parse_claude_output(stdout, code, "", "m")


# --- ClaudeCodeLLM command line (runner is faked, claude is not executed) ---

def make_llm(runner):
    return ClaudeCodeLLM(binary="claude", runner=runner)


def test_command_is_isolated_and_prompt_goes_via_stdin():
    seen = {}

    def runner(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return proc(GOOD)

    out = make_llm(runner).complete_json(stage="extract", model="claude-haiku-5-5",
                                         system="sys", prompt="the prompt", schema=SCHEMA)
    cmd, kw = seen["cmd"], seen["kw"]
    assert out.data["kind"] == "explicit_demand"
    assert kw["input"] == "the prompt" and "the prompt" not in cmd
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5-5"
    assert cmd[cmd.index("--system-prompt") + 1] == "sys"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == SCHEMA
    assert cmd[cmd.index("--tools") + 1] == ""                  # no tools at all
    for flag in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
        assert flag in cmd
    assert cmd[cmd.index("--setting-sources") + 1] == ""        # no user or project settings
    assert kw["cwd"] and "Demand-Radar" not in kw["cwd"]        # neutral dir, no CLAUDE.md leak


def test_timeout_and_missing_binary_become_llmerror():
    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(LLMError, match="timed out"):
        make_llm(slow).complete_json(stage="s", model="m", system="", prompt="p", schema=SCHEMA)

    def missing(cmd, **kw):
        raise FileNotFoundError("nope")

    with pytest.raises(LLMError, match="could not run"):
        make_llm(missing).complete_json(stage="s", model="m", system="", prompt="p", schema=SCHEMA)


def test_no_claude_installed(monkeypatch):
    monkeypatch.setattr("demandradar.llm.client.shutil.which", lambda _: None)
    with pytest.raises(LLMError, match="not found"):
        ClaudeCodeLLM()


# --- fake ---

def test_fake_llm_forms():
    assert FakeLLM({"a": 1}).complete_json(stage="s", model="m", system="", prompt="p", schema={}).data == {"a": 1}
    seq = FakeLLM([{"n": 1}, {"n": 2}])
    got = [seq.complete_json(stage="s", model="m", system="", prompt="p", schema={}).data["n"] for _ in range(3)]
    assert got == [1, 2, 2]
    echo = FakeLLM(lambda p: {"echo": p})
    assert echo.complete_json(stage="s", model="m", system="", prompt="hey", schema={}).data == {"echo": "hey"}
    with pytest.raises(LLMError):
        FakeLLM(LLMError("bad")).complete_json(stage="s", model="m", system="", prompt="p", schema={})


# --- metering ---

def test_metered_logs_call_and_charges_budget(conn):
    budget = Budget(max_input_tokens=1000)
    llm = MeteredLLM(FakeLLM({"ok": True}, input_tokens=40, output_tokens=7), conn, budget)
    llm.complete_json(stage="extract", model="m1", system="s", prompt="p", schema=SCHEMA)
    row = conn.execute("SELECT * FROM llm_calls").fetchone()
    assert (row["stage"], row["model"], row["input_tokens"], row["output_tokens"]) == ("extract", "m1", 40, 7)
    assert row["prompt_hash"] == prompt_hash("m1", "s", "p", SCHEMA)
    assert (budget.input_tokens, budget.output_tokens) == (40, 7)


def test_metered_stops_when_budget_reached_without_calling(conn):
    budget = Budget(max_input_tokens=50)
    inner = FakeLLM({"ok": True}, input_tokens=60)
    llm = MeteredLLM(inner, conn, budget)
    llm.complete_json(stage="s", model="m", system="", prompt="p", schema={})   # overshoots, allowed
    with pytest.raises(BudgetExceeded):
        llm.complete_json(stage="s", model="m", system="", prompt="p", schema={})
    assert len(inner.calls) == 1


def test_failed_call_is_not_logged_or_charged(conn):
    budget = Budget()
    llm = MeteredLLM(FakeLLM(LLMError("bad")), conn, budget)
    with pytest.raises(LLMError):
        llm.complete_json(stage="s", model="m", system="", prompt="p", schema={})
    assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 0
    assert budget.input_tokens == 0


def test_prompt_hash_changes_with_any_input():
    base = prompt_hash("m", "s", "p", SCHEMA)
    assert base == prompt_hash("m", "s", "p", SCHEMA)
    assert len({base, prompt_hash("m2", "s", "p", SCHEMA), prompt_hash("m", "s2", "p", SCHEMA),
                prompt_hash("m", "s", "p2", SCHEMA), prompt_hash("m", "s", "p", {})}) == 5

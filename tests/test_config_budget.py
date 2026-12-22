import pytest

from demandradar.core.budget import Budget, BudgetExceeded
from demandradar.core.config import BudgetConfig, Config, ConfigError, from_dict, load_config


# --- config ---

def test_defaults():
    cfg = load_config()
    assert cfg.lens == "chrome_extension" and cfg.mcp == {}
    assert cfg.models.extract.startswith("claude-")


def test_load_toml_overrides(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text(
        'db_path = "x.db"\n'
        "[models]\nscorer = \"claude-opus-5-5\"\n"
        "[budget]\nmax_mcp_calls = 5\n"
        "[mcp.reddit]\ncommand = \"reddit-mcp\"\nargs = [\"--stdio\"]\n"
    )
    cfg = load_config(f)
    assert cfg.db_path == "x.db"
    assert cfg.models.scorer == "claude-opus-5-5"
    assert cfg.models.extract == Config().models.extract  # untouched defaults remain
    assert cfg.budget.max_mcp_calls == 5
    assert cfg.mcp["reddit"].command == "reddit-mcp" and cfg.mcp["reddit"].args == ("--stdio",)


@pytest.mark.parametrize("data", [
    {"bogus": 1},
    {"models": {"nope": "x"}},
    {"mcp": {"r": {"colour": "red"}}},
    {"mcp": {"r": {"command": "a", "url": "http://b"}}},
])
def test_bad_config_rejected(data):
    with pytest.raises(ConfigError):
        from_dict(data)


def test_config_hash_stable_and_sensitive():
    assert Config().hash() == Config().hash()
    assert from_dict({"budget": {"max_mcp_calls": 1}}).hash() != Config().hash()
    assert from_dict({"mcp": {"r": {"command": "x", "args": ["a"]}}}).hash()  # tuples hash fine


# --- budget ---

def test_mcp_cap_denies_without_counting():
    b = Budget(max_mcp_calls=2)
    b.spend_mcp_call(); b.spend_mcp_call()
    with pytest.raises(BudgetExceeded) as e:
        b.spend_mcp_call()
    assert e.value.resource == "mcp_calls" and b.mcp_calls == 2


def test_token_cap_stops_next_call_not_current():
    b = Budget(max_input_tokens=100)
    b.ensure_tokens()
    b.record_tokens(150, 10)          # overshoot is recorded, not raised
    with pytest.raises(BudgetExceeded) as e:
        b.ensure_tokens()
    assert e.value.resource == "input_tokens"


def test_output_cap():
    b = Budget(max_output_tokens=5)
    b.record_tokens(0, 5)
    with pytest.raises(BudgetExceeded):
        b.ensure_tokens()


def test_unlimited_budget_never_raises():
    b = Budget()
    for _ in range(1000):
        b.spend_mcp_call()
    b.record_tokens(10**9, 10**9)
    b.ensure_tokens()


def test_budget_from_config():
    b = Budget.from_config(BudgetConfig(max_mcp_calls=1, max_input_tokens=None, max_output_tokens=3))
    assert (b.max_mcp_calls, b.max_input_tokens, b.max_output_tokens) == (1, None, 3)


def test_env_passthrough_in_config():
    cfg = from_dict({"mcp": {"r": {"command": "npx", "args": ["-y", "x"], "env_passthrough": ["KEY"]}}})
    assert cfg.mcp["r"].env_passthrough == ("KEY",)
    assert cfg.hash()

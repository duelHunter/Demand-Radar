"""The whole pipeline offline, the report, and the command line."""

import re

import pytest

from demandradar import cli
from demandradar.core import db
from demandradar.core.budget import Budget
from demandradar.core.config import Config, from_dict, load_config
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM, find_claude
from demandradar.pipeline import run_stages, write_report
from demandradar.render.report import link, md, render_report
from demandradar.sources.base import CommentData, ItemData, Thread
from demandradar.sources.fake import FakeSource

LENS = load_lens("lenses", "chrome_extension")


def threads():
    out = [Thread(ItemData("fake", f"x{n}", url=f"https://example.com/{n}", title=f"Is there a tab exporter? {n}",
                           body="I copy tabs by hand", author_hash=f"a{n}", community="chrome", engagement=1),
                  (CommentData(f"c{n}", None, f"b{n}", "I'd pay $5 for that, thanks u/some_person"),))
           for n in range(3)]
    out.append(Thread(ItemData("fake", "ad", title="I built a tab extension", body="TabTool does tab export",
                               author_hash="v", community="chrome")))
    return out


def answer(prompt):
    """Plays the model for every stage, based on what the prompt shows."""
    if prompt.startswith("ROUND"):
        labels = re.findall(r"^(T\d+)", prompt, re.M)
        return {"queries": [] if labels else [{"query": "tab", "community": ""}], "read": labels, "stop": bool(labels)}
    if prompt.startswith("Source:"):
        def c(source, quote, kind, role):
            return {"source": source, "quote": quote, "kind": kind, "speaker_role": role, "buyer_type": "individual"}
        if "TabTool" in prompt:
            return {"claims": [c("post", "TabTool does tab export", "competitor_mention", "vendor")]}
        comment = re.search(r"\[(c\d+)\]", prompt).group(1)
        return {"claims": [c("title", "Is there a tab exporter?", "explicit_demand", "asker"),
                           c(comment, "I'd pay $5 for that, thanks u/some_person", "wtp_direct", "commenter"),
                           c("post", "I made this quote up", "explicit_demand", "asker")]}
    ids = [int(i) for i in re.findall(r"^claim (\d+)", prompt, re.M)]
    new = "NOT ALLOWED" not in prompt
    return {"new_ideas": [{"key": "N1", "title": "Tab | exporter", "problem": "Copying tabs by hand"}] if new else [],
            "assignments": [{"claim": i, "idea": "N1" if new else "I1"} for i in ids]}


def run_all(conn, llm, source, run_id=None, budget=None):
    run_id = run_id or db.start_run(conn, "t", "h")
    lines = []
    ok = run_stages(conn, MeteredLLM(llm, conn, budget or Budget()), source, Config(), LENS, run_id, lines.append)
    return run_id, ok, "\n".join(lines)


def test_end_to_end_offline(conn, tmp_path):
    _, ok, _ = run_all(conn, FakeLLM(answer), FakeSource(threads()))
    assert ok
    text = write_report(conn, LENS, tmp_path / "out").read_text(encoding="utf-8")
    assert "Tab \\| exporter" in text and "Validation: Moderate | Payment: proven" in text
    assert "3 independent discussion(s): 3 thread(s), 6 known author(s)" in text
    assert "title only" in text and "[fake / chrome: Is there a tab exporter? 0](https://example.com/0)" in text
    assert "TabTool does tab export" in text and "1 promotional or bot post(s)" in text
    assert "made this quote up" not in text and "some_person" not in text
    assert "provisional" in text and "Incomplete run" not in text


def test_rerun_costs_nothing(conn):
    run_all(conn, FakeLLM(answer), FakeSource(threads()))
    again = FakeLLM(answer)
    run_all(conn, again, None)
    assert not again.calls


def test_failure_then_resume_completes(conn):
    flaky = FakeLLM(lambda p: LLMError("overloaded") if p.startswith("Source:") and "exporter? 1" in p
                    else answer(p))
    run_id, ok, _ = run_all(conn, flaky, FakeSource(threads()))
    assert not ok and "did not finish: extract." in render_report(conn, LENS.rubric)
    _, ok, _ = run_all(conn, FakeLLM(answer), None, run_id=run_id)
    assert ok and "Incomplete run" not in render_report(conn, LENS.rubric)


def test_failed_cluster_batch_leaves_no_stale_marker(conn):
    bad = FakeLLM(lambda p: LLMError("x") if p.startswith("EXISTING") else answer(p))
    run_id, ok, _ = run_all(conn, bad, FakeSource(threads()))
    assert not ok
    _, ok, _ = run_all(conn, FakeLLM(answer), None, run_id=run_id)
    assert ok and "Incomplete run" not in render_report(conn, LENS.rubric)


def test_budget_stop_is_reported(conn):
    _, ok, said = run_all(conn, FakeLLM(answer, input_tokens=100), FakeSource(threads()),
                          budget=Budget(max_input_tokens=250))
    assert not ok and "Stopped by the budget" in said
    assert "did not finish: extract, cluster." in render_report(conn, LENS.rubric)


def test_empty_database_renders(conn):
    text = render_report(conn, LENS.rubric, generated_at="2026-12-28T10:00:00+00:00")
    assert "No ideas yet." in text and "2026-12-28 10:00 UTC" in text


# --- untrusted text and privacy ---

@pytest.mark.parametrize("raw,safe", [
    ("a\n\n# big\n| x |", "a \\# big \\| x \\|"),
    ("<script>x</script>", "\\<script\\>x\\</script\\>"),
    ("![x](http://e)", "!\\[x\\](http://e)"),
    ("ask u/Some-One or /u/other_1", "ask \\[user\\] or \\[user\\]"),
    ("see https://www.reddit.com/user/bob/", "see \\[user\\]/"),
    ("menu/item stays", "menu/item stays"),
])
def test_md_neutralises_text(raw, safe):
    assert md(raw) == safe


def test_links_only_for_safe_public_urls():
    assert link("t", "https://e.com/a_(b) c") == "[t](https://e.com/a_%28b%29%20c)"
    for bad in ("javascript:alert(1)", None, "", "http://[bad", "https://www.reddit.com/user/bob/comments/1",
                "https://www.reddit.com/r/u_bob/comments/1"):
        assert link("t", bad) == "t"


def test_profile_community_is_masked(seed, conn):
    item = seed.item("p", body="q", author="z")
    conn.execute("UPDATE items SET community = 'u_bob', url = 'https://www.reddit.com/r/u_bob/comments/1'")
    seed.link(seed.idea(), seed.claim(item))
    assert "bob" not in render_report(conn, LENS.rubric)


# --- command line ---

@pytest.fixture
def project(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f"db_path = '{(tmp_path / 'x.db').as_posix()}'\noutput_dir = '{(tmp_path / 'out').as_posix()}'\n")
    return tmp_path, ["--config", str(cfg)]


def test_example_config_is_valid():
    cfg = load_config("demandradar.example.toml")
    assert cfg.mcp["reddit"].command == "npx" and cfg.budget.max_mcp_calls == 100


def test_commands_without_a_database(project, capsys):
    tmp, base = project
    for command in ("rerank", "render", "resume"):
        assert cli.main([*base, command]) == 2
        assert "demandradar run" in capsys.readouterr().err
    assert not (tmp / "x.db").exists()


def test_run_without_reddit_config_records_nothing(project, capsys, monkeypatch):
    tmp, base = project
    monkeypatch.setattr(cli, "ClaudeCodeLLM", lambda **kw: FakeLLM(answer))
    assert cli.main([*base, "run"]) == 2
    assert "[mcp.reddit]" in capsys.readouterr().err and not (tmp / "x.db").exists()


def test_run_no_collect_then_rerank_render_resume(project, capsys, monkeypatch):
    from demandradar.sources.ingest import save_thread
    tmp, base = project
    monkeypatch.setattr(cli, "ClaudeCodeLLM", lambda **kw: FakeLLM(answer))
    conn = db.connect(tmp / "x.db")
    for t in threads()[:3]:
        save_thread(conn, t)
    conn.close()
    assert cli.main([*base, "run", "--no-collect"]) == 0
    assert (tmp / "out" / "demand-radar-report.md").is_file()
    assert cli.main([*base, "rerank"]) == 0
    assert "Tab | exporter" in capsys.readouterr().out
    assert cli.main([*base, "render", "--out", str(tmp / "other")]) == 0
    assert (tmp / "other" / "demand-radar-report.md").is_file()
    assert cli.main([*base, "resume"]) == 0                     # needs no source: collecting was never asked for
    assert "Resuming run 1" in capsys.readouterr().out
    assert cli.main([*base, "resume", "--run", "9"]) == 2


def test_find_claude(tmp_path):
    assert find_claude(None) is None
    exe = tmp_path / "ext-1.0" / "claude.exe"
    exe.parent.mkdir()
    exe.write_text("")
    assert find_claude(str(tmp_path / "ext-*" / "claude.exe")) == str(exe)
    with pytest.raises(LLMError, match="matches no file"):
        find_claude(str(tmp_path / "none-*"))


def test_new_config_sections():
    cfg = from_dict({"collect": {"max_rounds": 2}, "llm": {"timeout": 5}})
    assert cfg.collect.max_rounds == 2 and cfg.llm.timeout == 5

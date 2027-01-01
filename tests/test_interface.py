"""The service behind the interface, and the local web server."""

import json
import os
import re
import shutil
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

from demandradar.core import db
from demandradar.core.budget import Budget, BudgetExceeded, StopRequested
from demandradar.core.config import ConfigError
from demandradar.llm.client import FakeLLM, LLMError
from demandradar.render.pdf import PdfError
from demandradar.server import Server
from demandradar.service import SETTINGS_FILE, Service, UserError
from demandradar.sources.fake import FakeSource
from test_pipeline import answer, threads

KEY = "REDDITAPIS_KEY"


@pytest.fixture
def root(tmp_path, monkeypatch):
    shutil.copytree("lenses", tmp_path / "lenses")
    shutil.copy("demandradar.example.toml", tmp_path)
    monkeypatch.setenv(KEY, "k")
    return tmp_path


def make(root, llm=None, source=None, source_error=None):
    opened = []

    @contextmanager
    def open_source(cfg, conn, budget, refresh):
        if source_error:
            raise source_error
        opened.append(refresh)
        yield source or FakeSource(threads())

    service = Service(root, open_llm=lambda cfg: llm or FakeLLM(answer), open_source=open_source)
    service.opened = opened
    return service


def finish(service):
    service.job.thread.join(timeout=20)
    assert not service.job.running
    return service.job


# --- jobs ---

def test_run_then_results_idea_and_report(root):
    s = make(root)
    s.start("run")
    job = finish(s)
    assert job.complete and job.error is None and job.run_id == 1
    state = s.state()
    assert state["counts"] == {"discussions": 4, "quotes": 7, "ideas": 1} and state["run"]["unfinished"] == []
    idea = s.results()["ideas"][0]
    assert idea["title"] == "Tab | exporter" and idea["payment"] == "proven" and idea["discussions"] == 3
    full = s.idea(idea["id"])
    assert len(full["evidence"]["demand"]) == 3 and len(full["evidence"]["tools"]) == 1
    [point] = full["review"]["advocate"]["points"]
    assert point["claim_ids"][0] in {q["claim_id"] for q in full["evidence"]["demand"]} and not full["provisional"]
    assert "some_person" not in json.dumps(full) and "[user]" in json.dumps(full)
    assert s.report().startswith("# Demand Radar report") and (root / "reports" / "demand-radar-report.md").is_file()


def test_reading_before_any_run_creates_nothing(root):
    s = make(root)
    assert s.results()["ideas"] == [] and s.state()["run"] is None
    with pytest.raises(UserError):
        s.report()
    assert not (root / "demandradar.db").exists()


def test_only_one_job_at_a_time_and_stop_then_continue(root):
    gate, entered = threading.Event(), threading.Event()

    def slow(prompt):
        entered.set()
        gate.wait(10)
        return answer(prompt)

    s = make(root, FakeLLM(slow))
    s.start("run")
    assert entered.wait(5)
    with pytest.raises(UserError, match="already running"):
        s.start("run")
    s.stop()
    assert s.job.view()["stopping"]
    gate.set()
    job = finish(s)
    assert not job.complete and job.error is None and job.view()["stopped"]
    assert "collect" in s.state()["run"]["unfinished"]
    s.start("resume")
    assert finish(s).complete and s.job.run_id == 1 and s.state()["counts"]["ideas"] == 1
    with pytest.raises(UserError, match="nothing to continue"):
        s.start("resume")


def test_stored_discussions_need_no_reddit(root):
    s = make(root, source_error=UserError("must not connect"))
    with pytest.raises(UserError, match="no stored discussions"):
        s.start("run", collect=False)
    from demandradar.sources.ingest import save_thread
    conn = db.connect(root / "demandradar.db")
    for t in threads()[:3]:
        save_thread(conn, t)
    conn.close()
    s.start("run", collect=False)
    assert finish(s).complete


def test_continue_without_reddit_when_the_run_never_used_it(root):
    from demandradar.sources.ingest import save_thread
    conn = db.connect(root / "demandradar.db")
    for t in threads()[:3]:
        save_thread(conn, t)
    conn.close()
    s = make(root, FakeLLM(lambda p: LLMError("busy") if p.startswith("EXISTING") else answer(p)))
    s.start("run", collect=False)
    assert not finish(s).complete and s.state()["run"]["unfinished"] == ["cluster", "review"]
    again = make(root, source_error=UserError("must not connect"))
    again.start("resume")
    assert finish(again).complete


def test_payment_check_still_happens_after_an_early_failure(root):
    """With no ideas yet there is nothing to check, which must not count as checked."""
    def no_payment(prompt):
        data = answer(prompt) if not prompt.startswith("IDEA:") else {"queries": [{"query": "zzz", "community": ""}]}
        if "claims" in data:
            data["claims"] = [c for c in data["claims"] if c["kind"] != "wtp_direct"]
        return data

    s = make(root, FakeLLM(lambda p: LLMError("busy") if p.startswith("EXISTING") else no_payment(p)))
    s.start("run")
    assert not finish(s).complete and s.state()["run"]["unfinished"] == ["cluster", "validate", "review"]
    again = make(root, FakeLLM(no_payment))
    again.start("resume")
    assert finish(again).complete and "1 targeted search" in again.results()["ideas"][0]["payment_search"]


@pytest.mark.parametrize("error,shown", [
    (UserError("Could not connect to Reddit: no npx"), "Could not connect to Reddit: no npx"),
    (ZeroDivisionError("oops"), "Unexpected problem: oops"),
])
def test_failed_start_is_shown_and_records_no_run(root, error, shown):
    s = make(root, source_error=error)
    s.start("run")
    assert finish(s).error == shown and s.state()["run"] is None


def test_refresh_is_passed_on(root):
    s = make(root)
    s.start("run", refresh=True)
    finish(s)
    assert s.opened == [True]


def test_stop_blocks_both_kinds_of_calls():
    b = Budget()
    b.stop()
    for call in (b.spend_mcp_call, b.ensure_tokens):
        with pytest.raises(StopRequested, match="stopped by you") as e:
            call()
        assert isinstance(e.value, BudgetExceeded)
    assert b.mcp_calls == 0


# --- settings ---

def test_limits_are_saved_and_checked(root):
    s = make(root)
    s.save_limits({"max_threads": 10, "max_ideas": 0, "max_reviews": 3})
    assert make(root).state()["limits"] == {"max_threads": 10, "max_ideas": 0, "max_reviews": 3}
    for bad in ({"max_threads": 0}, {"max_mcp_calls": 5}, {"max_threads": "5"}, {"max_ideas": True}, {"db_path": 1}):
        with pytest.raises(UserError):
            s.save_limits(bad)
    assert s.config().collect.max_threads == 10


def test_call_limit_saved_by_an_older_version_is_ignored(root):
    (root / "demandradar.settings.json").write_text('{"max_mcp_calls": 1, "max_threads": 7}')
    cfg = make(root).config()
    assert cfg.budget.max_mcp_calls is None and cfg.collect.max_threads == 7


def test_own_config_wins_over_example(root):
    (root / "demandradar.toml").write_text("[budget]\nmax_mcp_calls = 7\n")
    assert make(root).config().budget.max_mcp_calls == 7


def test_weights_rerank_persist_and_reset(root):
    s = make(root)
    s.save_limits({"max_reviews": 0})
    s.start("run")
    finish(s)
    before = s.results()
    assert before["ideas"][0]["score"] == 80
    s.save_weights({"willingness_to_pay": 0})
    after = make(root).results()
    assert after["weights"]["willingness_to_pay"] == 0 and after["ideas"][0]["score"] == 60
    assert after["default_weights"] == before["weights"]
    for bad in ({"nope": 1}, {"severity": 51}, {"severity": "x"}, {"severity": True}):
        with pytest.raises(UserError):
            s.save_weights(bad)
    with pytest.raises(ConfigError):
        s.save_weights({"repeated_demand": 0})
    assert s.results()["weights"]["willingness_to_pay"] == 0       # a rejected change alters nothing
    s.save_weights(None)
    assert s.results()["weights"] == before["weights"]


def test_damaged_settings_are_reported(root):
    (root / SETTINGS_FILE).write_text("{")
    with pytest.raises(ConfigError, match="damaged"):
        make(root).state()


def test_key_stays_in_memory(root, monkeypatch):
    monkeypatch.delenv(KEY)
    s = make(root)
    assert not s.state()["setup"]["key_set"]
    with pytest.raises(UserError):
        s.set_key("  ")
    s.set_key(" secret-123 ")
    assert os.environ[KEY] == "secret-123" and s.state()["setup"]["key_set"]
    assert "secret-123" not in json.dumps(s.state())
    assert not any("secret-123" in p.read_text(errors="ignore") for p in root.rglob("*") if p.is_file())


def test_setup_reports_missing_programs(root, monkeypatch):
    monkeypatch.setattr("demandradar.service.shutil.which", lambda name: None)
    monkeypatch.setattr("demandradar.service.find_claude", lambda path: None)
    setup = make(root).state()["setup"]
    assert (setup["claude"], setup["command"], setup["command_found"]) == (False, "npx", False)


# --- server ---

@pytest.fixture
def web(root):
    service = make(root)
    server = Server(service, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(path, body=None, headers=None, raw=None):
        send = {"Content-Type": "application/json", "X-Demand-Radar": "1"} if body is not None or raw else {}
        send.update(headers or {})
        data = raw if raw else None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(server.url.rstrip("/") + path, data=data,
                                         headers={k: v for k, v in send.items() if v is not None})
        try:
            with urllib.request.urlopen(request, timeout=10) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    call.service, call.server = service, server
    yield call
    server.shutdown()
    server.server_close()


def test_pages_and_security_headers(web):
    for path, text in (("/", b"Demand Radar"), ("/app.js", b"use strict"), ("/style.css", b":root")):
        status, body, headers = web(path)
        assert status == 200 and text in body
        assert "default-src 'none'" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
    for path in ("/nope", "/../pyproject.toml", "/api/nope", "/web/index.html"):
        assert web(path)[0] == 404


def test_full_flow_over_http(web):
    status, body, _ = web("/api/start", {"mode": "run", "limits": {"max_threads": 12}})
    assert status == 200 and json.loads(body)["limits"]["max_threads"] == 12
    finish(web.service)
    ideas = json.loads(web("/api/results")[1])["ideas"]
    assert json.loads(web(f"/api/idea?id={ideas[0]['id']}")[1])["title"] == "Tab | exporter"
    assert json.loads(web("/api/weights", {"weights": {"severity": 5}})[1])["weights"]["severity"] == 5
    assert json.loads(web("/api/weights", {"weights": None})[1])["weights"]["severity"] == 20
    status, body, headers = web("/api/report")
    assert body.startswith(b"# Demand Radar report") and "attachment" in headers["Content-Disposition"]
    assert web("/api/stop", {})[0] == 200


def test_pdf_download(web, monkeypatch):
    assert web("/api/report.pdf", {})[0] == 400                                            # nothing to export yet
    web("/api/start", {"mode": "run"})
    finish(web.service)
    monkeypatch.setattr("demandradar.service.to_pdf", lambda text: b"%PDF " + text[:20].encode())
    status, body, headers = web("/api/report.pdf", {})
    assert status == 200 and body == b"%PDF # Demand Radar repor" and headers["Content-Type"] == "application/pdf"
    assert web("/api/report.pdf")[0] == 404                                                # a plain link cannot start it
    assert web("/api/report.pdf", {}, headers={"X-Demand-Radar": None})[0] == 403
    def broken(text):
        raise PdfError("No browser.")
    monkeypatch.setattr("demandradar.service.to_pdf", broken)
    status, body, _ = web("/api/report.pdf", {})
    assert status == 400 and json.loads(body)["error"] == "No browser."


def test_other_sites_are_refused(web):
    port = web.server.server_address[1]
    assert web("/api/state", headers={"Host": "evil.example"})[0] == 403                  # DNS rebinding
    assert web("/api/state", headers={"Origin": "https://evil.example"})[0] == 403
    assert web("/api/stop", {}, headers={"X-Demand-Radar": None})[0] == 403                # cross-site form
    assert web("/api/state", headers={"Origin": f"http://localhost:{port}", "Host": f"localhost:{port}"})[0] == 200
    assert web.server.server_address[0] == "127.0.0.1"


def test_bad_requests_get_clear_errors(web):
    cases = [web("/api/start", {"mode": "dance"}), web("/api/start", {"mode": "resume"}), web("/api/idea?id=x"),
             web("/api/idea?id=99"), web("/api/weights", {"weights": 3}), web("/api/stop", raw=b"[1]"),
             web("/api/stop", raw=b"{"), web("/api/stop", raw=b" " * 70_000), web("/api/report")]
    for status, body, _ in cases:
        assert status == 400 and json.loads(body)["error"]


def test_unexpected_error_hides_details(web, monkeypatch):
    monkeypatch.setattr(web.service, "state", lambda: 1 / 0)
    status, body, _ = web("/api/state")
    assert status == 500 and b"division" not in body


def test_second_copy_cannot_take_the_port(web):
    with pytest.raises(OSError):
        Server(web.service, web.server.server_address[1])


# --- researching one idea ---

def focused(prompt):
    if "TASK: SEARCH" in prompt:
        return {"queries": [{"query": "nothing like it", "community": ""}]}
    return answer(prompt)


def test_research_one_idea(root, monkeypatch):
    s = make(root, FakeLLM(focused))
    with pytest.raises(UserError, match="no longer exists"):
        s.start("idea", idea_id=1)
    s.start("run")
    finish(s)
    idea = s.results()["ideas"][0]["id"]
    for bad in (None, 99, "1", True):
        with pytest.raises(UserError, match="no longer exists"):
            s.start("idea", idea_id=bad)
    s.start("idea", idea_id=idea)
    job = finish(s)
    run = s.state()["run"]
    assert job.complete and run["id"] == 2 and run["idea"] == idea and run["unfinished"] == []
    assert [x["name"] for x in run["stages"]] == ["focus", "extract", "cluster", "review"]
    assert "3 independent discussions now, 3 before" in job.view()["lines"][-1] and job.view()["idea"] == idea
    monkeypatch.delenv(KEY)
    with pytest.raises(UserError, match="key"):
        s.start("idea", idea_id=idea)


def test_continue_an_interrupted_idea_run(root):
    def failing(prompt):
        if "TASK: SEARCH" in prompt:
            raise LLMError("busy")
        return answer(prompt)

    s = make(root, FakeLLM(failing))
    s.start("run")
    finish(s)
    s.start("idea", idea_id=1)
    assert not finish(s).complete and "focus" in s.state()["run"]["unfinished"]
    s.open_llm = lambda cfg: FakeLLM(focused)
    s.start("resume")
    job = finish(s)
    assert job.complete and job.run_id == 2 and job.idea_id == 1


def test_research_one_idea_over_http(web):
    web("/api/start", {"mode": "run"})
    finish(web.service)
    web.service.open_llm = lambda cfg: FakeLLM(focused)
    assert web("/api/start", {"mode": "idea", "idea": 99})[0] == 400
    assert web("/api/start", {"mode": "idea", "idea": 1})[0] == 200
    assert finish(web.service).complete and web.service.state()["run"]["idea"] == 1


# --- briefs ---

def briefing(prompt):
    if not prompt.startswith("BRIEF"):
        return answer(prompt)
    first = int(re.search(r"^C(\d+) \[", prompt, re.M).group(1))
    part = {"text": "People copy tabs by hand.", "claims": [first]}
    return {"problem": part, "who": part, "competitors": [], "first_version": [part, part], "leave_out": [], "risk": part,
            "payment_test": {"steps": "Ask ten people.", "pass_mark": "Three pay."}}


def test_brief_over_http(web, monkeypatch):
    web.service.open_llm = lambda cfg: FakeLLM(briefing)
    monkeypatch.setattr("demandradar.service.to_pdf", lambda text, **kw: b"%PDF " + text[:7].encode() + kw["title"].encode())
    web("/api/start", {"mode": "run"})
    finish(web.service)
    monkeypatch.delenv(KEY)                                                       # a brief needs no Reddit
    assert web("/api/brief.pdf", {"idea": 1})[0] == 400 and web("/api/start", {"mode": "brief", "idea": 9})[0] == 400
    assert web("/api/start", {"mode": "brief", "idea": 1})[0] == 200
    job = finish(web.service)
    assert job.complete and "is ready" in job.view()["lines"][-1]
    assert web.service.state()["run"]["id"] == 1                                  # not recorded as a run
    brief = json.loads(web("/api/idea?id=1")[1])["brief"]
    assert brief["current"] and "version" not in brief
    assert web("/api/brief.pdf", {"idea": 1})[1] == b"%PDF # Tab \\Demand Radar brief"
    assert web("/api/brief.pdf", {"idea": 1}, headers={"X-Demand-Radar": None})[0] == 403


def test_a_bad_brief_is_explained_and_nothing_is_stored(root):
    s = make(root, FakeLLM(lambda p: {} if p.startswith("BRIEF") else answer(p)))
    s.start("run")
    finish(s)
    s.start("brief", idea_id=1)
    job = finish(s)
    assert not job.complete and "could not be written" in job.error and s.idea(1)["brief"] is None


# --- merging and reviewing one idea ---

def two_ideas(service):
    """After a run, a second idea about the same thing with one quote of its own."""
    service.start("run")
    finish(service)
    with service._reading(service.config()) as conn:
        conn.execute("INSERT INTO ideas (id, run_id, title, problem) VALUES (2, 1, 'Tab saver by u/someone', 'p')")
        conn.execute("INSERT INTO claims (item_id, quote, kind, extractor_version) SELECT id, 'I copy tabs by hand',"
                     " 'implicit_demand', 'v' FROM items WHERE external_id = 'x0'")
        conn.execute("INSERT INTO idea_claims (idea_id, claim_id, stance) SELECT 2, MAX(id), 'supports' FROM claims")
        conn.commit()


def test_merge_review_again_and_undo_over_http(web, monkeypatch):
    two_ideas(web.service)
    monkeypatch.delenv(KEY)                                                       # none of this needs Reddit
    get = lambda i=1: json.loads(web(f"/api/idea?id={i}")[1])
    assert get()["review_current"] and get()["merged"] == [] and not get(2)["review_current"]
    status, body, _ = web("/api/merge", {"keep": 1, "drop": 2})
    assert status == 200 and [i["id"] for i in json.loads(body)["ideas"]] == [1]
    assert get()["merged"] == ["Tab saver by [user]"] and not get()["review_current"]
    assert web("/api/start", {"mode": "review", "idea": 1})[0] == 200
    job = finish(web.service)
    assert job.complete and "is now number 1, with a score of" in job.view()["lines"][-1] and get()["review_current"]
    assert web.service.state()["run"]["id"] == 1                                  # not recorded as a run
    status, body, _ = web("/api/unmerge", {"keep": 1})
    assert status == 200 and {i["id"] for i in json.loads(body)["ideas"]} == {1, 2} and get()["merged"] == []


def test_bad_merges_are_refused(web):
    assert web("/api/merge", {"keep": 1, "drop": 2})[0] == 400                    # nothing stored yet
    two_ideas(web.service)
    for body in ({}, {"keep": 1, "drop": 1}, {"keep": 1, "drop": 9}, {"keep": True, "drop": 2}, {"keep": "1", "drop": 2}):
        assert web("/api/merge", body)[0] == 400
    assert web("/api/unmerge", {"keep": 1})[0] == 400
    assert web("/api/merge", {"keep": 1, "drop": 2}, headers={"X-Demand-Radar": None})[0] == 403
    web.service.job.running = True
    assert b"finished" in web("/api/merge", {"keep": 1, "drop": 2})[1]
    web.service.job.running = False
    assert len(web.service.results()["ideas"]) == 2


def test_a_failed_review_is_explained(root):
    def failing(prompt):
        if prompt.startswith("REVIEW"):
            raise LLMError("busy")
        return answer(prompt)
    s = make(root)
    two_ideas(s)
    s.open_llm = lambda cfg: FakeLLM(failing)
    s.start("review", idea_id=2)
    assert finish(s).error == "The review failed. Try again." and s.idea(2)["review"] is None

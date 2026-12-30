"""The one-page brief: the rules on its content, when it is out of date, and how it is printed."""

import copy
import re

import pytest

from conftest import checked
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM
from demandradar.render.brief import idea_brief, render_brief
from demandradar.render.pdf import _PAGE, find_browser, to_html, to_pdf
from demandradar.sources.flagging import classify
from demandradar.stages.brief import current_version, write_brief
from demandradar.stages.score import rank_ideas

LENS = load_lens("lenses", "chrome_extension")


def good(problem, tool):
    def said(text, *claims):
        return {"text": text, "claims": list(claims)}
    return {"problem": said(f"People lose tabs (C{problem}).", problem), "who": said("Heavy browser users.", problem),
            "competitors": [{"name": "OneTab", **said("Loses tabs.", tool)}],
            "first_version": [said("Save tabs.", problem), said("Restore tabs.", problem)],
            "leave_out": ["Sync"], "risk": said("Crowded market.", tool),
            "payment_test": {"steps": "Ask ten people.", "pass_mark": "Three pay."}}


@pytest.fixture
def idea(seed):
    idea = seed.idea("Tab | saver")
    seed.problem = seed.claim(seed.item("a", author="a"), quote="I lose tabs, u/some_person")
    seed.tool = seed.claim(seed.item("b", author="b"), kind="competitor_mention", quote="OneTab crashed again")
    for c in (seed.problem, seed.tool):
        seed.link(idea, c)
    seed.conn.commit()
    return idea


def write(conn, llm):
    return write_brief(conn, llm, rank_ideas(conn, LENS.rubric)[0], lens=LENS, model="m")


def test_written_once_until_the_evidence_or_review_changes(conn, seed, idea):
    llm = FakeLLM(good(seed.problem, seed.tool))
    assert write(conn, llm) and not write(conn, llm) and len(llm.calls) == 1
    scored = rank_ideas(conn, LENS.rubric)[0]
    brief = idea_brief(conn, idea)
    assert brief["problem"] == {"text": "People lose tabs.", "claims": [seed.problem]}       # no labels in the prose
    assert brief["version"] == current_version(conn, scored, LENS)
    conn.execute("INSERT INTO reviews (idea_id, agent, argument, cited_claim_ids, verdict) VALUES (?, 'skeptic',"
                 " 'Crowded.', ?, 'No.')", (idea, f"[{seed.tool}, 9999]"))
    assert brief["version"] != current_version(conn, scored, LENS)
    assert write(conn, llm) and f"- Crowded. (C{seed.tool})" in llm.calls[-1]["prompt"]


def broken(seed, change):
    data = copy.deepcopy(good(seed.problem, seed.tool))
    change(data)
    return data


@pytest.mark.parametrize("change", [
    lambda d: d["problem"].update(claims=[]),
    lambda d: d["risk"].update(claims=[9999]),
    lambda d: d["who"].update(text="See C9999."),
    lambda d: d["who"].update(text="x" * 421),
    lambda d: d["competitors"][0].update(name="Invented Pro"),
    lambda d: d.update(first_version=[]),
    lambda d: d.pop("payment_test"),
    lambda d: d["payment_test"].update(pass_mark=""),
])
def test_an_answer_that_breaks_a_rule_is_redone_once(conn, seed, idea, change):
    bad = broken(seed, change)
    llm = FakeLLM([bad, good(seed.problem, seed.tool)])
    assert write(conn, llm) and "previous answer was rejected" in llm.calls[1]["prompt"]
    kept = idea_brief(conn, idea)
    seed.link(idea, seed.claim(seed.item("c", author="c"), quote="more"))
    conn.commit()
    with pytest.raises(ValueError):
        write(conn, FakeLLM(bad))
    assert idea_brief(conn, idea) == kept                                       # the older brief stays


def test_an_idea_without_quotes_has_nothing_to_write_from(conn, seed):
    seed.idea("empty")
    llm = FakeLLM({})
    with pytest.raises(ValueError, match="no quotes"):
        write(conn, llm)
    assert not llm.calls


def test_markdown(conn, seed, idea):
    conn.execute("UPDATE items SET url = 'https://example.com/' || external_id, title = 'Post ' || external_id")
    write(conn, FakeLLM(good(seed.problem, seed.tool)))
    text = render_brief(conn, rank_ideas(conn, LENS.rubric)[0], 1, idea_brief(conn, idea))
    assert "# Tab \\| saver" in text and "some_person" not in text and "\"I lose tabs, [user]\"" in text.replace("\\", "")
    assert "People lose tabs. ([1](https://example.com/a))" in text
    assert "- **OneTab:** Loses tabs. ([2](https://example.com/b))" in text and "1. Save tabs." in text
    assert "not judged" in text and "nothing found, and not searched for yet" in text
    assert re.search(r"1\. \[reddit: Post a\]\(.*?\)\n2\. \[reddit: Post b\]", text)


def test_a_removed_quote_is_no_longer_cited(conn, seed, idea):
    write(conn, FakeLLM(good(seed.problem, seed.tool)))
    conn.execute("DELETE FROM claims WHERE id = ?", (seed.tool,))
    brief = idea_brief(conn, idea)
    assert brief["risk"]["claims"] == [] and render_brief(conn, rank_ideas(conn, LENS.rubric)[0], 1, brief)


def test_compact_page_and_title():
    page = to_html("# x", "Demand Radar brief", 8.5)
    assert "<body class=compact>" in page and "font-size: 8.5pt" in page and "<title>Demand Radar brief</title>" in page
    assert "<body>" in to_html("# x")


@pytest.mark.skipif(find_browser() is None, reason="needs Edge or Chrome")
def test_a_long_brief_is_printed_smaller_until_it_fits():
    text = "# Brief\n\n" + "\n\n".join(["## Part\n\n" + "Some words here. " * 22] * 11)
    data = to_pdf(text, one_page=True)
    assert len(_PAGE.findall(data)) == 1 < len(_PAGE.findall(to_pdf(text)))


@pytest.mark.parametrize("title, vendor", [
    ("My second Chrome extension: a web highlighter that keeps highlights", True),
    ("I stopped adding features and shipped a local-first Chrome extension for notes", True),
    ("My Chrome extension keeps crashing, is there another one?", False),
    ("I wish someone built an extension for this", False),
    ("Best extension for highlighting?", False),
])
def test_seller_titles(title, vendor):
    assert (classify(LENS.ignore, title=title, text="", author_hash=None) == "vendor") is vendor

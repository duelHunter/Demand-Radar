import re
import subprocess

import pytest

from demandradar.core.lens import load_lens
from demandradar.render import pdf
from demandradar.render.pdf import PdfError, find_browser, to_html, to_pdf
from demandradar.render.report import render_report


def body(markdown):
    return to_html(markdown).split("<body>")[1].split("</body>")[0]


def test_blocks():
    assert body('<a id="x"></a>\n\n## Hi\n\n**Label**\n\n- a\n- b\n\n1. c') == \
        '<h2 id="x">Hi</h2><p class="label"><strong>Label</strong></p><ul><li>a</li><li>b</li></ul><ol><li>c</li></ol>'
    assert body("| A | N |\n|---|---:|\n| [x](#i) | 82.5\\* |") == \
        ('<table><thead><tr><th>A</th><th class=n>N</th></tr></thead><tbody><tr><td><a href="#i">x</a></td>'
         "<td class=n>82.5*</td></tr></tbody></table>")


def test_strangers_text_stays_text(seed, conn):
    nasty = '<script>x</script> **b** `c` | [l](http://e.com) & "q" \\ \x00\x01\ue03c'
    item = seed.item("a", body=nasty, author="z")
    conn.execute("UPDATE items SET title = '<img src=x> | ](http://e.com)'")
    seed.link(seed.idea(), seed.claim(item, quote=nasty))
    out = body(render_report(conn, load_lens("lenses", "chrome_extension").rubric))
    assert "<script" not in out and "<img" not in out and "http://e.com\"" not in out
    assert "&lt;script&gt;x&lt;/script&gt; **b** `c` | [l](http://e.com) &amp;" in out


def test_every_internal_link_has_a_target(seed, conn):
    seed.link(seed.idea(), seed.claim(seed.item("a", body="q", author="z")))
    out = body(render_report(conn, load_lens("lenses", "chrome_extension").rubric))
    targets = set(re.findall(r'id="([^"]+)"', out))
    links = set(re.findall(r'href="#([^"]+)"', out))
    assert links and links <= targets


def test_clear_errors(monkeypatch):
    monkeypatch.setattr(pdf, "find_browser", lambda: None)
    with pytest.raises(PdfError, match="needs Microsoft Edge"):
        to_pdf("# x")
    monkeypatch.setattr(pdf, "find_browser", lambda: "browser")
    monkeypatch.setattr(pdf.subprocess, "run", lambda *a, **k: None)          # wrote no file
    with pytest.raises(PdfError, match="could not make"):
        to_pdf("# x")
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("browser", 1)
    monkeypatch.setattr(pdf.subprocess, "run", slow)
    with pytest.raises(PdfError, match="could not make"):
        to_pdf("# x")


@pytest.mark.skipif(find_browser() is None, reason="no Edge or Chrome")
def test_real_browser_makes_a_pdf():
    data = to_pdf("# Demand Radar report\n\nHello")
    assert data.startswith(b"%PDF") and b"%%EOF" in data[-32:]

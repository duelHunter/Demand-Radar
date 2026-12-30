"""The report as a PDF, printed by the Edge or Chrome already on the computer.

The PDF is made from the Markdown report, so both always say the same. `to_html` understands only
the Markdown that report.py writes; anything else, including quoted strangers' text, stays text.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

TIMEOUT = 120.0
TITLE = "Demand Radar report"
_ESCAPED = 0xE000            # \x is held as one private character, so it cannot act as Markdown
_ANCHOR = re.compile(r'<a id="([a-z0-9-]+)"></a>')
_HEADING = re.compile(r"(#{1,3}) (.*)")
_ITEM = re.compile(r"(-|\d+\.) (.*)")
_LINK = re.compile(r"\[([^\[\]]*)\]\(([^()\s]+)\)")

STYLE = """
@page { size: A4; margin: 17mm 16mm 18mm;
  @bottom-left { content: "TITLE"; font: 8pt "Segoe UI", sans-serif; color: #666; }
  @bottom-right { content: counter(page) " / " counter(pages); font: 8pt "Segoe UI", sans-serif; color: #666; } }
body { margin: 0; color: #191919; font: 9.5pt/1.45 "Segoe UI", system-ui, sans-serif; overflow-wrap: anywhere; }
h1 { font-size: 22pt; margin: 0 0 2mm; } h2 { font-size: 15pt; margin: 9mm 0 3mm; padding-bottom: 1.5mm; border-bottom: 1px solid #c2c2c2; }
h3 { font-size: 12pt; margin: 8mm 0 2mm; } h1, h2, h3, .label { break-after: avoid; }
#ranking, #ideas, #final-analysis, #evidence-index { break-before: page; margin-top: 0; }
p { margin: 0 0 2.5mm; orphans: 3; widows: 3; } ul, ol { margin: 0 0 3.5mm; padding-left: 5mm; } li { margin-bottom: 1.2mm; break-inside: avoid; }
a { color: #2370cd; text-decoration: none; } code { font: 7.5pt Consolas, monospace; color: #666; }
.compact { font-size: FONTpt; line-height: 1.36; } .compact h1 { font-size: 1.7em; } .compact h2 { font-size: 1.12em; margin: 1em 0 .3em; padding: 0; border: 0; color: #2370cd; }
.compact p, .compact ul, .compact ol, .compact table { margin-bottom: .5em; } .compact li { margin-bottom: .25em; } .compact table { font-size: .92em; }
table { width: 100%; border-collapse: collapse; margin: 0 0 4mm; font-size: 8.5pt; overflow-wrap: normal; }
th, td { padding: 1.4mm 2mm; border-bottom: 1px solid #e7e7e7; text-align: left; vertical-align: top; }
th { border-color: #c2c2c2; } .n { text-align: right; } tr { break-inside: avoid; } thead { display: table-header-group; }
"""


# A one-page document is printed smaller until it fits. Below the last size it would be hard to read.
COMPACT_SIZES = (9.5, 9.0, 8.5, 8.0)
_PAGE = re.compile(rb"/Type\s*/Page\b")


class PdfError(RuntimeError):
    pass


def _inline(value: str) -> str:
    out = _LINK.sub(r'<a href="\2">\1</a>', html.escape(value))
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    # Held characters go back last, when nothing can take them for Markdown any more.
    return re.sub("[\ue000-\ue07f]", lambda m: html.escape(chr(ord(m[0]) - _ESCAPED)), out)


def _table(rows: list[str]) -> str:
    cells = [[c.strip() for c in row.strip().strip("|").split("|")] for row in rows]
    number = [c.endswith(":") for c in cells[1]]

    def row(tag: str, values: list[str]) -> str:
        return "<tr>" + "".join(f"<{tag}{' class=n' if right else ''}>{_inline(v)}</{tag}>"
                                for v, right in zip(values, number)) + "</tr>"

    return (f"<table><thead>{row('th', cells[0])}</thead><tbody>"
            + "".join(row("td", r) for r in cells[2:]) + "</tbody></table>")


def to_html(markdown: str, title: str = TITLE, compact: float | None = None) -> str:
    """The report as one self-contained page that loads nothing and runs no scripts."""
    clean = re.sub("[\0-\x08\x0b-\x1f\ue000-\ue07f]", "", markdown)
    lines = re.sub(r"\\([!-/:-@\[-`{-~])", lambda m: chr(_ESCAPED + ord(m[1])), clean).split("\n")
    out: list[str] = []
    anchor = ""
    at = 0
    while at < len(lines):
        line = lines[at]
        at += 1
        if not line.strip():
            continue
        if m := _ANCHOR.fullmatch(line):
            anchor = f' id="{m[1]}"'
        elif m := _HEADING.fullmatch(line):
            level = len(m[1])
            out.append(f"<h{level}{anchor}>{_inline(m[2])}</h{level}>")
            anchor = ""
        elif line.startswith("|"):
            start = at - 1
            while at < len(lines) and lines[at].startswith("|"):
                at += 1
            out.append(_table(lines[start:at]))
        elif m := _ITEM.fullmatch(line):
            tag, items = "ul" if m[1] == "-" else "ol", [m[2]]
            while at < len(lines) and (m := _ITEM.fullmatch(lines[at])):
                items.append(m[2])
                at += 1
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + f"</{tag}>")
        else:
            label = ' class="label"' if re.fullmatch(r"\*\*[^*]+\*\*", line) else ""
            out.append(f"<p{label}>{_inline(line)}</p>")
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            f"<title>{title}</title><style>{STYLE.replace('TITLE', title).replace('FONT', str(compact or 9.5))}</style>"
            f"</head><body{' class=compact' if compact else ''}>{''.join(out)}</body></html>")


def find_browser() -> str | None:
    """Edge comes with Windows; Chrome works the same way."""
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        for name in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            path = Path(os.environ.get(base) or "-", name)
            if path.is_file():
                return str(path)
    return next(filter(None, map(shutil.which, ("msedge", "microsoft-edge", "google-chrome", "chromium"))), None)


def to_pdf(markdown: str, title: str = TITLE, one_page: bool = False) -> bytes:
    """`title` is our own text, never a stranger's. With `one_page`, smaller print is tried until it fits."""
    if not one_page:
        return _print(to_html(markdown, title))
    for size in COMPACT_SIZES:
        data = _print(to_html(markdown, title, size))
        if len(_PAGE.findall(data)) <= 1:
            break
    return data


def _print(page_html: str) -> bytes:
    browser = find_browser()
    if browser is None:
        raise PdfError("Making a PDF needs Microsoft Edge or Google Chrome, and neither was found.")
    # A profile of its own keeps this apart from any browser window that is already open.
    with tempfile.TemporaryDirectory(prefix="demandradar-", ignore_cleanup_errors=True) as folder:
        page, pdf = Path(folder, "report.html"), Path(folder, "report.pdf")
        page.write_text(page_html, encoding="utf-8")
        try:
            subprocess.run(
                [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
                 "--disable-background-networking", f"--user-data-dir={Path(folder, 'profile')}",
                 "--no-pdf-header-footer", "--generate-pdf-document-outline", f"--print-to-pdf={pdf}", page.as_uri()],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PdfError("The browser could not make the PDF. Try again.") from exc
        data = pdf.read_bytes() if pdf.is_file() else b""
    if not data.startswith(b"%PDF"):
        raise PdfError("The browser could not make the PDF. Try again.")
    return data

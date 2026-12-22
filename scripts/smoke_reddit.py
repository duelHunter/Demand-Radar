"""Optional live check of the Reddit source against a real MCP server. Never run by default.

Usage (the key is read from the environment, never from a file):
    set REDDITAPIS_KEY=...            (PowerShell: $env:REDDITAPIS_KEY = "...")
    python scripts/smoke_reddit.py [--out raw_samples.json] [query]

Makes 2 paid calls (one search, one thread read), prints what the parser extracted, and
optionally saves the RAW responses so the parser's assumptions can be checked or the
test fixtures replaced with real samples. Raw samples contain usernames: do not commit them.
"""

import argparse
import json
import sys

from demandradar.core import db
from demandradar.core.budget import Budget
from demandradar.core.config import McpConfig
from demandradar.sources.mcp_client import McpClient
from demandradar.sources.reddit import RedditSource


class Recorder:
    """Wraps a ToolCaller and keeps the raw responses."""

    def __init__(self, inner):
        self.inner, self.raw = inner, {}

    def call_tool(self, name, arguments):
        out = self.inner.call_tool(name, arguments)
        self.raw[name] = out
        return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?", default="is there a chrome extension that")
    ap.add_argument("--out", help="write raw responses (contain usernames) to this file")
    args = ap.parse_args()

    cfg = McpConfig(command="npx", args=("-y", "redditapis-mcp@latest"), env_passthrough=("REDDITAPIS_KEY",))
    conn = db.connect(":memory:")
    with McpClient(cfg, timeout=180) as client:
        rec = Recorder(client)
        src = RedditSource.create(conn, rec, Budget(max_mcp_calls=2))
        result = src.search(args.query, limit=5)
        print(f"search: {len(result.items)} items, after={result.after!r}")
        for item in result.items:
            print(f"  {item.external_id}  r/{item.community}  comments={item.engagement}  {item.title!r}")
        if not result.items:
            print("no items parsed: check the raw sample with --out")
        else:
            thread = src.fetch_thread(result.items[0].external_id, limit=20)
            print(f"thread {thread.item.external_id}: {len(thread.comments)} comments")
            for c in thread.comments[:5]:
                print(f"  {c.external_id} parent={c.parent_external_id} score={c.score} {c.body[:70]!r}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(rec.raw, fh, indent=2)
        print(f"raw responses saved to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

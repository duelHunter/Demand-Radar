"""Command line: demandradar run | resume | rerank | render"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from pathlib import Path

from .core import db
from .core.budget import Budget
from .core.config import Config, ConfigError, load_config
from .core.lens import Lens, load_lens
from .llm.client import ClaudeCodeLLM, LLMError, MeteredLLM, find_claude
from .pipeline import run_stages, write_report
from .sources.mcp_client import McpClient
from .sources.reddit import RedditSource
from .stages.score import rank_ideas

DEFAULT_CONFIG = "demandradar.toml"


class CliError(RuntimeError):
    """A problem the user can fix; shown without a traceback."""


def _config(path: str | None) -> Config:
    if path is None and Path(DEFAULT_CONFIG).is_file():
        path = DEFAULT_CONFIG
    return load_config(path)


def _open_existing(cfg: Config) -> sqlite3.Connection:
    if not Path(cfg.db_path).is_file():
        raise CliError(f"no database at {cfg.db_path}; use `demandradar run` first")
    return db.connect(cfg.db_path)


def _execute(cfg: Config, lens: Lens, *, resume: int | None, collect: bool, refresh: bool) -> None:
    """Run the pipeline. Everything that can fail on setup is checked before a run is recorded."""
    claude = ClaudeCodeLLM(binary=find_claude(cfg.llm.claude_binary), timeout=cfg.llm.timeout)
    client = None
    if collect:
        if "reddit" not in cfg.mcp:
            raise CliError(f"no [mcp.reddit] section in the config; copy demandradar.example.toml to {DEFAULT_CONFIG},"
                           " or use --no-collect to work on discussions already stored")
        try:
            client = McpClient(cfg.mcp["reddit"]).start()
        except (RuntimeError, TimeoutError, ValueError) as exc:
            raise CliError(f"could not start the Reddit MCP server: {exc}") from exc
    try:
        conn = db.connect(cfg.db_path)
        try:
            run_id = resume or db.start_run(conn, cfg.lens, cfg.hash())
            print(f"{'Resuming run' if resume else 'Run'} {run_id}")
            budget = Budget.from_config(cfg.budget)
            source = RedditSource.create(conn, client, budget, cfg.cache, refresh=refresh) if client else None
            complete = run_stages(conn, MeteredLLM(claude, conn, budget), source, cfg, lens, run_id)
            print(f"Report: {write_report(conn, lens, cfg.output_dir)}")
            print(f"Used {budget.mcp_calls} source calls, {budget.input_tokens} input and"
                  f" {budget.output_tokens} output tokens.")
            if not complete:
                print("Some work was not finished. Run `demandradar resume` to continue.")
        finally:
            conn.close()
    finally:
        if client:
            client.close()


def cmd_run(args: argparse.Namespace, cfg: Config, lens: Lens) -> None:
    _execute(cfg, lens, resume=None, collect=not args.no_collect, refresh=args.refresh)


def cmd_resume(args: argparse.Namespace, cfg: Config, lens: Lens) -> None:
    conn = _open_existing(cfg)
    try:
        row = conn.execute("SELECT id, lens FROM runs WHERE id = COALESCE(?, (SELECT MAX(id) FROM runs))",
                           (args.run,)).fetchone()
        if row is None:
            raise CliError("no such run to resume")
        if row["lens"] != cfg.lens:
            raise CliError(f"run {row['id']} used lens {row['lens']!r}, but the config says {cfg.lens!r}")
        # A run started with --no-collect has no such row and stays that way.
        collect = conn.execute(
            "SELECT 1 FROM work_items WHERE run_id = ? AND stage = 'pipeline' AND key = 'collect'"
            " AND status != 'done'",
            (row["id"],)).fetchone() is not None
    finally:
        conn.close()
    _execute(cfg, lens, resume=row["id"], collect=collect, refresh=False)


def cmd_rerank(args: argparse.Namespace, cfg: Config, lens: Lens) -> None:
    conn = _open_existing(cfg)
    try:
        ranked = rank_ideas(conn, lens.rubric)
    finally:
        conn.close()
    if not ranked:
        print("No ideas yet.")
        return
    print(f"{'#':>3} {'ID':>4} {'Score':>6}  {'Validation':<10} {'Payment':<9} Idea")
    for n, s in enumerate(ranked, 1):
        score = f"{s.total:g}{'*' if s.provisional else ''}"
        print(f"{n:>3} {s.idea_id:>4} {score:>6}  {s.validation:<10} {s.payment_status:<9} {s.title}")
    if any(s.provisional for s in ranked):
        print("* provisional: some criteria have not been judged yet")


def cmd_render(args: argparse.Namespace, cfg: Config, lens: Lens) -> None:
    conn = _open_existing(cfg)
    try:
        print(f"Report: {write_report(conn, lens, args.out or cfg.output_dir)}")
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="demandradar", description="Find and rank product ideas from public discussions.")
    ap.add_argument("--config", help=f"TOML config file (default: {DEFAULT_CONFIG} if it exists)")
    ap.add_argument("-v", "--verbose", action="store_true", help="show details such as rejected quotes")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("run", help="collect, extract, group and report")
    p.add_argument("--no-collect", action="store_true", help="only process discussions already stored")
    p.add_argument("--refresh", action="store_true", help="ignore cached source responses")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("resume", help="continue a run: only failed and missing work, with a fresh budget")
    p.add_argument("--run", type=int, help="run id (default: the latest)")
    p.set_defaults(func=cmd_resume)
    p = sub.add_parser("rerank", help="print the ranking with the current rubric; no LLM calls")
    p.set_defaults(func=cmd_rerank)
    p = sub.add_parser("render", help="write the report again; no LLM calls")
    p.add_argument("--out", help="output folder")
    p.set_defaults(func=cmd_render)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")   # emoji in titles must not crash a Windows console
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.ERROR, format="%(levelname)s %(message)s")
    try:
        cfg = _config(args.config)
        args.func(args, cfg, load_lens(cfg.lenses_dir, cfg.lens))
    except (CliError, ConfigError, LLMError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run `demandradar resume` to continue.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

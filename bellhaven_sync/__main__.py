"""Command line entry point.

    python -m bellhaven_sync run             scrape, match, refresh the review queue (what the schedule calls)
    python -m bellhaven_sync run --dry-run   same, but print the result without touching the queue
    python -m bellhaven_sync serve           start the review app on http://127.0.0.1:8000
    python -m bellhaven_sync status          show the queue and the last run

`run` never writes to the CRM. Only an approval in the review app does.
"""

from __future__ import annotations

import argparse
import sys

from .config import Config
from .pipeline import run_pipeline
from .store import Store


def _cmd_run(args, config: Config) -> int:
    store = Store(config.db_path)
    result = run_pipeline(config, store, trigger=args.trigger, dry_run=args.dry_run)
    print(result.summary() if not args.dry_run or not result.ok else _dry_summary(result))
    return 0 if result.ok else 1


def _dry_summary(result) -> str:
    lines = [f"dry run: {len(result.drafts)} changes would be proposed (queue not touched)"]
    for draft in sorted(result.drafts, key=lambda d: (d.kind, d.title)):
        lines.append(f"  [{draft.kind:<20}] {draft.confidence:.2f}  {draft.title}")
    lines += [f"  warning: {w}" for w in result.stats.get("warnings", [])]
    return "\n".join(lines)


def _cmd_status(args, config: Config) -> int:
    store = Store(config.db_path)
    counts = store.counts()
    print("queue:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty")
    last = store.last_run()
    if last:
        print(f"last run: #{last['id']} {last['status']} at {last['started_at']} ({last.get('trigger')})")
        if last.get("error"):
            print("  error:", last["error"])
    else:
        print("last run: none yet")
    return 0


def _cmd_serve(args, config: Config) -> int:
    from .webapp import serve
    serve(config, host=args.host, port=args.port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bellhaven_sync", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="scrape, match and refresh the review queue")
    run.add_argument("--dry-run", action="store_true", help="print what would be proposed; store nothing")
    run.add_argument("--trigger", default="cli", help="label recorded with the run (cli, schedule, ...)")
    run.set_defaults(func=_cmd_run)
    serve_cmd = sub.add_parser("serve", help="start the local review app")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.set_defaults(func=_cmd_serve)
    status = sub.add_parser("status", help="show queue counts and the last run")
    status.set_defaults(func=_cmd_status)
    args = parser.parse_args(argv)
    return args.func(args, Config.from_env())


if __name__ == "__main__":
    sys.exit(main())

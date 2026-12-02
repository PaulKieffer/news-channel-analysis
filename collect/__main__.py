"""Command line for data collection.

    python -m collect check                          show the channels behind the handles
    python -m collect --only "WION" fetch --since 2024-11-01 --until 2026-11-01
                                                     videos of a range (per channel or all);
                                                     run the same command again to continue
    python -m collect snapshot                       optional: refresh views/likes/comments of
                                                     collected videos (e.g. to track view curves)
    python -m collect summary                        overview of the database
"""

import argparse
import sys
import tomllib
from datetime import date
from pathlib import Path

from . import db
from .api import ApiError, QuotaExceeded, YouTubeAPI, load_api_key
from .fetch import Budgeted, CallBudgetReached, check_channels, check_until, fetch, snapshot

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "youtube.sqlite"


def load_channels(path: Path, only: list[str] | None) -> list[dict]:
    channels = tomllib.loads(path.read_text())["channel"]
    if only:
        wanted = {n.strip().lower() for n in only}
        channels = [c for c in channels if c["name"].lower() in wanted]
        missing = wanted - {c["name"].lower() for c in channels}
        if missing:
            raise SystemExit(f"Unknown channels: {', '.join(sorted(missing))}")
    return channels


def summary(con) -> None:
    print(f"{'Channel':<20} {'queued':>8} {'pending':>8} {'done':>8} {'unavail.':>8}  "
          f"{'oldest':<10}  {'newest':<10}")
    for name, queued, pending, done, unavail, oldest, newest in con.execute(
        """
        SELECT c.name, COUNT(q.video_id),
               SUM(q.status='pending'), SUM(q.status='done'), SUM(q.status='unavailable'),
               MIN(q.published_at), MAX(q.published_at)
        FROM channels c LEFT JOIN video_queue q USING (channel_id)
        GROUP BY c.channel_id ORDER BY c.name
        """
    ):
        print(f"{name:<20} {queued:>8} {pending or 0:>8} {done or 0:>8} {unavail or 0:>8}  "
              f"{(oldest or '')[:10]:<10}  {(newest or '')[:10]:<10}")
    print()
    for run_id, kind, started, finished, since, until, n_stats in con.execute(
        """
        SELECT r.run_id, r.kind, r.started_at, r.finished_at, r.since, r.until,
               (SELECT COUNT(*) FROM video_stats s WHERE s.run_id = r.run_id)
        FROM runs r ORDER BY r.run_id
        """
    ):
        state = f"finished {finished}" if finished else "unfinished"
        rng = f"{(since or 'all')[:10]} to {(until or 'all')[:10]}"
        print(f"Run {run_id:>3} {kind:<8} {started}  range {rng}  {n_stats} video stats  ({state})")
    for name, run_id, oldest in con.execute(
        """
        SELECT c.name, p.run_id, p.oldest_seen FROM playlist_log p
        JOIN channels c USING (channel_id) WHERE p.reached_end = 1
        """
    ):
        print(f"WARNING run {run_id}, {name}: playlist ended at {oldest}, before start of range")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="collect", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--channels-file", type=Path, default=ROOT / "channels.toml")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--only", help="comma-separated channel names from channels.toml")
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("check", help="show channels behind handles/IDs (writes nothing)")
    pc.add_argument("--recent", type=int, default=10, help="number of recent uploads (max. 50)")

    pf = sub.add_parser("fetch", help="fetch metadata and text of a time range (resumable)")
    pf.add_argument("--since", type=date.fromisoformat, required=True, help="first day (UTC), inclusive")
    pf.add_argument("--until", type=date.fromisoformat, required=True, help="last day (UTC), exclusive")
    pf.add_argument("--max-calls", type=int, help="stop cleanly after this many API calls")
    pf.add_argument("--note", help="note stored with the run")

    ps = sub.add_parser("snapshot", help="views/likes/comments for all collected videos")
    ps.add_argument("--since", type=date.fromisoformat, help="only videos published from this day")
    ps.add_argument("--until", type=date.fromisoformat, help="only videos published before this day")
    ps.add_argument("--resume", type=int, metavar="RUN_ID", help="continue an unfinished snapshot run")
    ps.add_argument("--max-calls", type=int, help="stop cleanly after this many API calls")
    ps.add_argument("--note", help="note stored with the run")

    sub.add_parser("summary", help="overview of the database")

    args = p.parse_args(argv)
    only = args.only.split(",") if args.only else None

    if args.cmd == "summary":
        summary(db.connect(args.db))
        return 0

    api = YouTubeAPI(load_api_key(ROOT))
    try:
        if args.cmd == "check":
            check_channels(api, load_channels(args.channels_file, only),
                           recent=min(args.recent, 50))
            print(f"\nAPI calls: {api.calls}")
            return 0

        if args.cmd == "fetch":
            channels = load_channels(args.channels_file, only)
            if args.since >= args.until:
                raise SystemExit("--since must be before --until.")
            unverified = [c["name"] for c in channels if not c.get("channel_id")]
            if unverified:
                raise SystemExit(
                    "No verified channel_id in channels.toml: " + ", ".join(unverified)
                    + "\nRun `check` first and fill in the IDs (or restrict with --only).")
            hint = check_until(args.until)
            if hint:
                print(hint, file=sys.stderr)
            fetch(Budgeted(api, args.max_calls), db.connect(args.db), channels,
                  args.since, args.until, note=args.note)
            return 0

        if args.cmd == "snapshot":
            if only:
                raise SystemExit("snapshot always covers all channels; --only is not supported.")
            if args.resume is not None and (args.since or args.until):
                raise SystemExit("--resume uses the range of the original run; "
                                 "don't pass --since/--until.")
            snapshot(Budgeted(api, args.max_calls), db.connect(args.db), args.since, args.until,
                     resume_run=args.resume, note=args.note)
            return 0
    except (QuotaExceeded, CallBudgetReached) as e:
        if args.cmd == "fetch":
            what = "Run the same command again (after the quota reset at midnight Pacific Time) to continue."
        else:
            what = ("Continue with `snapshot --resume <run_id>` (see `summary`). "
                    "Numbers from different days are not fully comparable.")
        print(f"\n{e} Data fetched so far is saved. {what}", file=sys.stderr)
        return 2
    except ApiError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

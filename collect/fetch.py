"""Check channels, fetch the videos of a time range, take a statistics snapshot."""

import re
import sys
from datetime import date, datetime, timedelta, timezone

from . import db

CHANNEL_PARTS = "snippet,contentDetails,statistics"
VIDEO_PARTS = "snippet,contentDetails,statistics,liveStreamingDetails"
BATCH = 50

_DURATION_RE = re.compile(
    r"^P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?)?$"
)


class CallBudgetReached(RuntimeError):
    """Raised when the --max-calls limit of a run is reached."""


class Budgeted:
    """Wraps an API object and stops cleanly before more than `max_calls` calls."""

    def __init__(self, api, max_calls: int | None):
        self._api = api
        self.max_calls = max_calls

    @property
    def calls(self) -> int:
        return self._api.calls

    def get(self, resource: str, **params) -> dict:
        if self.max_calls is not None and self._api.calls >= self.max_calls:
            raise CallBudgetReached(f"Call limit of {self.max_calls} reached.")
        return self._api.get(resource, **params)


def parse_duration(iso: str | None) -> int | None:
    """ISO 8601 duration such as PT1H2M3S in seconds. None if missing or unknown format."""
    if not iso:
        return None
    m = _DURATION_RE.match(iso)
    if not m:
        return None
    d, h, mi, s = (int(m.group(g) or 0) for g in "dhms")
    return ((d * 24 + h) * 60 + mi) * 60 + s


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _batches(items: list, size: int = BATCH):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ---------------------------------------------------------------- check

def check_channels(api, channels: list[dict], recent: int = 10, out=sys.stdout) -> None:
    """Show which channel is behind each handle/ID, plus its most recent uploads."""
    for cfg in channels:
        print("=" * 78, file=out)
        lookup = {"id": cfg["channel_id"]} if cfg.get("channel_id") else {"forHandle": cfg["handle"]}
        print(f"{cfg['name']}  ({'id=' + cfg['channel_id'] if cfg.get('channel_id') else cfg['handle']})",
              file=out)
        resp = api.get("channels", part=CHANNEL_PARTS, **lookup)
        items = resp.get("items") or []
        if not items:
            print("  -> no channel found", file=out)
            continue
        ch = items[0]
        sn, st = ch["snippet"], ch.get("statistics", {})
        print(f"  channel_id:  {ch['id']}", file=out)
        print(f"  title:       {sn.get('title')}   customUrl: {sn.get('customUrl')}", file=out)
        print(f"  country:     {sn.get('country')}   created: {sn.get('publishedAt', '')[:10]}", file=out)
        print(f"  subscribers: {st.get('subscriberCount')}   videos: {st.get('videoCount')}", file=out)
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        pl = api.get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=recent)
        ids = [it["contentDetails"]["videoId"] for it in pl.get("items", [])]
        if not ids:
            print("  (no uploads)", file=out)
            continue
        vids = api.get("videos", part="snippet,contentDetails", id=",".join(ids)).get("items", [])
        print(f"  Last {len(vids)} uploads (date | duration | live | audio language | title):", file=out)
        for v in vids:
            vs = v["snippet"]
            dur = parse_duration(v["contentDetails"].get("duration"))
            dur_txt = f"{dur // 60}:{dur % 60:02d}" if dur is not None else "?"
            print(f"    {vs['publishedAt'][:16]} | {dur_txt:>7} | {vs.get('liveBroadcastContent'):8} | "
                  f"{vs.get('defaultAudioLanguage') or '-':6} | {vs['title'][:70]}", file=out)


# ---------------------------------------------------------------- fetch

def collect_playlist_ids(api, playlist_id: str, since: datetime,
                         until: datetime) -> tuple[list[tuple[str, str]], dict]:
    """Walk the uploads playlist (newest first) and collect (video_id, published_at)
    with since <= published < until.

    The playlist order is not strictly guaranteed, so we only stop once an
    entire page contains nothing but videos older than `since`.
    """
    found: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    log = {"pages": 0, "items_seen": 0, "items_in_range": 0, "items_skipped": 0,
           "newest_seen": None, "oldest_seen": None, "reached_end": False}
    token = None
    while True:
        resp = api.get("playlistItems", part="contentDetails", playlistId=playlist_id,
                       maxResults=BATCH, pageToken=token)
        log["pages"] += 1
        page_items = resp.get("items", [])
        page_has_recent = False
        for it in page_items:
            cd = it.get("contentDetails", {})
            log["items_seen"] += 1
            published = cd.get("videoPublishedAt")
            if not published:
                log["items_skipped"] += 1
                continue
            ts = parse_ts(published)
            if log["newest_seen"] is None or published > log["newest_seen"]:
                log["newest_seen"] = published
            if log["oldest_seen"] is None or published < log["oldest_seen"]:
                log["oldest_seen"] = published
            if ts >= since:
                page_has_recent = True
                if ts < until and cd["videoId"] not in seen_ids:
                    seen_ids.add(cd["videoId"])
                    found.append((cd["videoId"], published))
        token = resp.get("nextPageToken")
        if not token:
            # End of playlist. If the oldest video is still inside the range,
            # something is probably missing (channel younger than the range, or playlist truncated).
            log["reached_end"] = log["oldest_seen"] is None or parse_ts(log["oldest_seen"]) >= since
            break
        if page_items and not page_has_recent:
            break
    log["items_in_range"] = len(found)
    return found, log


def fetch(api, con, channels: list[dict], since: date, until: date,
          note: str | None = None, region: str = "US", out=sys.stdout) -> int:
    """Fetch metadata and text for all videos of the given channels in [since, until).

    Phase 1 walks the uploads playlists and queues the video IDs, phase 2 fetches
    the details of all queued videos. Work already done in earlier runs for the
    same range is skipped, so an interrupted fetch (quota, --max-calls, network)
    continues when the same command is run again. Returns the run_id.
    Raises QuotaExceeded / CallBudgetReached; the run then stays unfinished.
    """
    since_dt, until_dt = day_start(since), day_start(until)
    s, u = since_dt.isoformat(), until_dt.isoformat()
    run_id = db.start_run(con, "fetch", now_utc(), s, u, note)
    print(f"Fetch run {run_id}: {since} to {until} (exclusive), {len(channels)} channels", file=out)

    cats = api.get("videoCategories", part="snippet", regionCode=region)
    db.upsert_categories(con, cats.get("items", []), region)

    # Phase 1: walk playlists
    print("Phase 1: uploads playlists", file=out)
    for cfg in channels:
        cid = cfg["channel_id"]
        if db.walk_done(con, cid, s, u):
            print(f"  {cfg['name']:<20} already walked", file=out)
            continue
        items = api.get("channels", part=CHANNEL_PARTS, id=cid).get("items") or []
        if not items:
            print(f"  {cfg['name']:<20} channel {cid} not found, skipped", file=out)
            continue
        ch = items[0]
        db.upsert_channel(con, cfg, ch)
        db.insert_channel_stats(con, ch, run_id, now_utc())
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        found, log = collect_playlist_ids(api, uploads, since_dt, until_dt)
        db.queue_videos(con, cid, found, run_id)
        db.log_playlist(con, run_id, cid, log)
        db.set_walk_done(con, cid, s, u, run_id, now_utc())
        con.commit()
        warn = "  WARNING: playlist ended before start of range" if log["reached_end"] else ""
        print(f"  {cfg['name']:<20} {len(found):>7} videos in range "
              f"({log['pages']} pages, {log['items_skipped']} without date){warn}", file=out)

    # Phase 2: video details
    pending = {cfg["channel_id"]: db.pending_videos(con, cfg["channel_id"], s, u)
               for cfg in channels}
    total = sum(len(v) for v in pending.values())
    print(f"Phase 2: details for {total} videos (≈ {-(-total // BATCH)} API calls)", file=out)
    for cfg in channels:
        ids = pending[cfg["channel_id"]]
        if not ids:
            continue
        done = unavailable = 0
        for batch in _batches(ids):
            vids = api.get("videos", part=VIDEO_PARTS, id=",".join(batch)).get("items", [])
            fetched_at = now_utc()
            returned = set()
            for v in vids:
                db.upsert_video(con, v, run_id,
                                parse_duration(v.get("contentDetails", {}).get("duration")))
                db.insert_video_stats(con, v, run_id, fetched_at)
                returned.add(v["id"])
            missing = [vid for vid in batch if vid not in returned]
            db.mark_queue(con, returned, "done", run_id)
            db.mark_queue(con, missing, "unavailable", run_id)
            con.commit()
            done += len(returned)
            unavailable += len(missing)
        print(f"  {cfg['name']:<20} {done:>7} stored, {unavailable} no longer available", file=out)

    db.finish_run(con, run_id, now_utc())
    print(f"Done. API calls in this run (≈ quota units): {api.calls}", file=out)
    return run_id


# ---------------------------------------------------------------- snapshot

def snapshot(api, con, since: date | None = None, until: date | None = None,
             resume_run: int | None = None, note: str | None = None, out=sys.stdout) -> int:
    """Fetch views/likes/comments for all collected videos (optionally only those
    published in [since, until)) and current channel statistics, in one run.

    With `resume_run`, an interrupted snapshot run is continued. Note that the
    numbers are only comparable if the whole snapshot happens on one day.
    """
    if resume_run is not None:
        row = con.execute("SELECT kind, since, until, finished_at FROM runs WHERE run_id=?",
                          (resume_run,)).fetchone()
        if row is None or row[0] != "snapshot":
            raise SystemExit(f"Run {resume_run} is not a snapshot run.")
        if row[3] is not None:
            raise SystemExit(f"Snapshot run {resume_run} is already finished.")
        run_id, s, u = resume_run, row[1], row[2]
    else:
        s = day_start(since).isoformat() if since else None
        u = day_start(until).isoformat() if until else None
        run_id = db.start_run(con, "snapshot", now_utc(), s, u, note)

    pending_meta = con.execute(
        "SELECT COUNT(*) FROM video_queue WHERE status='pending'").fetchone()[0]
    if pending_meta:
        print(f"WARNING: {pending_meta} queued videos have no details yet (fetch not complete); "
              "they are not part of this snapshot.", file=out)

    # Channel statistics
    channel_ids = [r[0] for r in con.execute(
        """SELECT channel_id FROM channels c WHERE NOT EXISTS
           (SELECT 1 FROM channel_stats s WHERE s.channel_id=c.channel_id AND s.run_id=?)""",
        (run_id,))]
    for batch in _batches(channel_ids):
        items = api.get("channels", part="statistics", id=",".join(batch)).get("items", [])
        fetched_at = now_utc()
        for ch in items:
            db.insert_channel_stats(con, ch, run_id, fetched_at)
        con.commit()

    todo = db.snapshot_todo(con, run_id, s, u)
    print(f"Snapshot run {run_id}: statistics for {len(todo)} videos "
          f"(≈ {-(-len(todo) // BATCH)} API calls)", file=out)
    unavailable = 0
    for batch in _batches(todo):
        vids = api.get("videos", part="statistics", id=",".join(batch)).get("items", [])
        fetched_at = now_utc()
        returned = set()
        for v in vids:
            db.insert_video_stats(con, v, run_id, fetched_at)
            returned.add(v["id"])
        for vid in batch:
            if vid not in returned:
                db.insert_unavailable(con, vid, run_id, fetched_at)
                unavailable += 1
        con.commit()

    finished = now_utc()
    db.finish_run(con, run_id, finished)
    started = con.execute("SELECT started_at FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
    print(f"Done. {unavailable} videos no longer available. API calls: {api.calls}", file=out)
    if started[:10] != finished[:10]:
        print(f"WARNING: snapshot started {started[:10]} and finished {finished[:10]} (UTC); "
              "numbers are not all from the same day.", file=out)
    return run_id


def check_until(until: date, today: date | None = None, min_age_days: int = 7) -> str | None:
    today = today or datetime.now(timezone.utc).date()
    if until > today - timedelta(days=min_age_days):
        return (f"Note: --until {until} is less than {min_age_days} days ago; "
                "view counts of the most recent videos are still rising.")
    return None

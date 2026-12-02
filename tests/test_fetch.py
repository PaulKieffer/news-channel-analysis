"""Tests with simulated API responses (no network, no API key needed).

    python3 -m unittest discover tests
"""

import io
import unittest
from datetime import date, datetime, timedelta, timezone

from collect import db
from collect.api import QuotaExceeded
from collect.fetch import (Budgeted, CallBudgetReached, collect_playlist_ids, fetch,
                           parse_duration, snapshot)

CHANNEL_ID = "UC_test"
PLAYLIST_ID = "UU_test"


class FakeAPI:
    """Simulates channels/playlistItems/videos/videoCategories."""

    def __init__(self, uploads, deleted=(), page_size=50, quota=None):
        self.uploads = uploads            # list of (video_id, publishedAt|None), newest first
        self.deleted = set(deleted)       # in the playlist, but not returned by videos.list
        self.page_size = page_size
        self.quota = quota                # raise QuotaExceeded after this many calls
        self.calls = 0
        self.views = 100
        self.log = []                     # (resource, params) of every call

    def get(self, resource, **params):
        if self.quota is not None and self.calls >= self.quota:
            raise QuotaExceeded("quota")
        self.calls += 1
        self.log.append((resource, params))
        if resource == "videoCategories":
            return {"items": [{"id": "25", "snippet": {"title": "News & Politics"}}]}
        if resource == "channels":
            return {"items": [{
                "id": CHANNEL_ID,
                "snippet": {"title": "Test News", "publishedAt": "2010-01-01T00:00:00Z"},
                "contentDetails": {"relatedPlaylists": {"uploads": PLAYLIST_ID}},
                "statistics": {"subscriberCount": "1000", "videoCount": "500", "viewCount": "9"},
            }]}
        if resource == "playlistItems":
            start = int(params.get("pageToken") or 0)
            page = self.uploads[start:start + self.page_size]
            items = []
            for vid, ts in page:
                cd = {"videoId": vid}
                if ts:
                    cd["videoPublishedAt"] = ts
                items.append({"contentDetails": cd})
            resp = {"items": items}
            if start + self.page_size < len(self.uploads):
                resp["nextPageToken"] = str(start + self.page_size)
            return resp
        if resource == "videos":
            dates = dict(self.uploads)
            items = []
            for vid in params["id"].split(","):
                if vid in self.deleted:
                    continue
                items.append({
                    "id": vid,
                    "snippet": {"channelId": CHANNEL_ID, "publishedAt": dates[vid],
                                "title": f"Title {vid}", "description": "Desc",
                                "categoryId": "25", "liveBroadcastContent": "none",
                                "tags": ["news"] if vid.endswith("0") else None},
                    "contentDetails": {"duration": "PT2M5S"},
                    "statistics": {"viewCount": str(self.views), "commentCount": "3"},
                })
            return {"items": items}
        raise AssertionError(resource)


def make_uploads(n, newest=datetime(2026, 11, 20, tzinfo=timezone.utc), step_hours=6):
    out = []
    for i in range(n):
        ts = (newest - timedelta(hours=step_hours * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out.append((f"v{i:04d}", ts))
    return out


class DurationTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_duration("PT2M5S"), 125)
        self.assertEqual(parse_duration("PT1H"), 3600)
        self.assertEqual(parse_duration("P1DT1S"), 86401)
        self.assertEqual(parse_duration("P0D"), 0)
        self.assertIsNone(parse_duration(None))
        self.assertIsNone(parse_duration("garbage"))


class PlaylistTest(unittest.TestCase):
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    until = datetime(2026, 11, 15, tzinfo=timezone.utc)

    def expected(self, uploads):
        return [(v, ts) for v, ts in uploads
                if ts and self.since <= datetime.fromisoformat(ts.replace("Z", "+00:00")) < self.until]

    def test_range_and_stop(self):
        uploads = make_uploads(1000)  # reaches far back before `since`
        found, log = collect_playlist_ids(FakeAPI(uploads), PLAYLIST_ID, self.since, self.until)
        self.assertEqual(found, self.expected(uploads))
        self.assertFalse(log["reached_end"])
        self.assertLess(log["pages"], 20)  # stops early instead of reading everything

    def test_out_of_order_item_on_next_page_is_kept(self):
        uploads = make_uploads(1000)
        exp = self.expected(uploads)
        # A video inside the range only shows up after the first "too old" position
        uploads.insert(uploads.index(exp[-1]) + 5, ("late", "2026-11-05T12:00:00Z"))
        found, _ = collect_playlist_ids(FakeAPI(uploads), PLAYLIST_ID, self.since, self.until)
        self.assertIn("late", [v for v, _ in found])

    def test_missing_dates_skipped(self):
        uploads = make_uploads(100)
        uploads.insert(3, ("private", None))
        found, log = collect_playlist_ids(FakeAPI(uploads), PLAYLIST_ID, self.since, self.until)
        self.assertNotIn("private", [v for v, _ in found])
        self.assertEqual(log["items_skipped"], 1)

    def test_reached_end_flag(self):
        uploads = make_uploads(30)  # 30 * 6h = 7.5 days, does not reach `since`
        _, log = collect_playlist_ids(FakeAPI(uploads), PLAYLIST_ID, self.since, self.until)
        self.assertTrue(log["reached_end"])


CFG = [{"name": "Test News", "handle": "@test", "country": "X", "channel_id": CHANNEL_ID}]
SINCE, UNTIL = date(2026, 11, 1), date(2026, 11, 15)
IN_RANGE = 14 * 4  # make_uploads: 4 videos per day


def count(con, sql, *args):
    return con.execute(sql, args).fetchone()[0]


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.con = db.connect(":memory:")
        self.out = io.StringIO()

    def test_fetch_stores_videos_and_marks_unavailable(self):
        api = FakeAPI(make_uploads(400), deleted={"v0030"})
        run = fetch(api, self.con, CFG, SINCE, UNTIL, out=self.out)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM videos"), IN_RANGE - 1)
        self.assertEqual(count(self.con, "SELECT status FROM video_queue WHERE video_id='v0030'"),
                         "unavailable")
        dur, tags = self.con.execute(
            "SELECT duration_s, tags_json FROM videos WHERE video_id='v0040'").fetchone()
        self.assertEqual((dur, tags), (125, '["news"]'))
        self.assertIsNone(count(self.con, "SELECT like_count FROM video_stats WHERE video_id='v0040'"))
        self.assertIsNotNone(count(self.con, "SELECT finished_at FROM runs WHERE run_id=?", run))
        self.assertIn("1 no longer available", self.out.getvalue())

    def test_rerun_after_completion_does_no_work(self):
        api = FakeAPI(make_uploads(400))
        fetch(api, self.con, CFG, SINCE, UNTIL, out=self.out)
        calls = api.calls
        fetch(api, self.con, CFG, SINCE, UNTIL, out=self.out)
        self.assertEqual(api.calls - calls, 1)  # only videoCategories
        self.assertIn("already walked", self.out.getvalue())

    def test_quota_interrupt_and_resume(self):
        uploads = make_uploads(400)
        # categories + channel + 3 playlist pages + first details batch, then quota
        api = FakeAPI(uploads, quota=6)
        with self.assertRaises(QuotaExceeded):
            fetch(api, self.con, CFG, SINCE, UNTIL, out=self.out)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM videos"), 50)
        self.assertIsNone(count(self.con, "SELECT finished_at FROM runs"))

        api.quota = None  # next day
        before = len(api.log)
        fetch(api, self.con, CFG, SINCE, UNTIL, out=self.out)
        resumed = [r for r, _ in api.log[before:]]
        self.assertNotIn("playlistItems", resumed)       # walk is not repeated
        self.assertEqual(resumed.count("videos"), 1)     # only the remaining 6 videos
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM videos"), IN_RANGE)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM video_queue WHERE status='pending'"), 0)

    def test_call_budget_stops_cleanly(self):
        api = FakeAPI(make_uploads(400))
        with self.assertRaises(CallBudgetReached):
            fetch(Budgeted(api, 3), self.con, CFG, SINCE, UNTIL, out=self.out)
        self.assertEqual(api.calls, 3)


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.con = db.connect(":memory:")
        self.out = io.StringIO()
        self.api = FakeAPI(make_uploads(400))
        fetch(self.api, self.con, CFG, SINCE, UNTIL, out=self.out)

    def test_snapshot_stores_new_stats_for_all_videos(self):
        self.api.views = 250
        self.api.deleted = {"v0040"}
        run = snapshot(self.api, self.con, out=self.out)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM video_stats WHERE run_id=?", run),
                         IN_RANGE)
        self.assertEqual(count(self.con,
                               "SELECT view_count FROM video_stats WHERE run_id=? AND video_id='v0041'",
                               run), 250)
        self.assertEqual(count(self.con,
                               "SELECT available FROM video_stats WHERE run_id=? AND video_id='v0040'",
                               run), 0)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM channel_stats WHERE run_id=?", run), 1)

    def test_snapshot_range_filter(self):
        run = snapshot(self.api, self.con, since=date(2026, 11, 10), until=UNTIL, out=self.out)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM video_stats WHERE run_id=?", run),
                         5 * 4)

    def test_snapshot_resume(self):
        self.api.quota = self.api.calls + 2  # channel stats + one batch
        with self.assertRaises(QuotaExceeded):
            snapshot(self.api, self.con, out=self.out)
        run = count(self.con, "SELECT MAX(run_id) FROM runs WHERE kind='snapshot'")
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM video_stats WHERE run_id=?", run), 50)
        self.api.quota = None
        snapshot(self.api, self.con, resume_run=run, out=self.out)
        self.assertEqual(count(self.con, "SELECT COUNT(*) FROM video_stats WHERE run_id=?", run),
                         IN_RANGE)
        self.assertIsNotNone(count(self.con, "SELECT finished_at FROM runs WHERE run_id=?", run))


class SchemaTest(unittest.TestCase):
    def test_old_schema_is_rejected(self):
        import tempfile, sqlite3, os
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.sqlite")
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY)")
            con.commit(); con.close()
            with self.assertRaises(SystemExit):
                db.connect(path)


if __name__ == "__main__":
    unittest.main()

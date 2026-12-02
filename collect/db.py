"""SQLite schema and write helpers.

Collection happens in two steps:

1. `fetch` (may span several days because of the API quota):
   walks each channel's uploads playlist for a time range, queues the video IDs
   (`video_queue`) and then fetches metadata and text for every queued video.
   Interrupted runs continue where they stopped when the same command is run again.
2. `snapshot` (one day): fetches views/likes/comments for all collected videos
   at once, so that the numbers are comparable across channels.

Tables:
- runs:           one row per run; kind = 'fetch' or 'snapshot'
- channels:       master data per channel (latest state)
- channel_stats:  subscribers/videos/views per channel and run
- fetch_progress: per channel and time range, whether the playlist walk is complete
- video_queue:    video IDs found in the playlists; status pending/done/unavailable
- videos:         metadata and text per video (latest state) + raw JSON
- video_stats:    views/likes/comments per video and run
                  (the snapshot run is the reference; fetch runs store them too)
- categories:     YouTube categories (ID -> name)
- playlist_log:   per channel and run, how far back the uploads playlist reached
                  (shows whether YouTube truncates the playlist before the start of the range)
"""

import json
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('fetch', 'snapshot')),
    started_at   TEXT NOT NULL,
    finished_at  TEXT,                      -- NULL = interrupted / not finished yet
    since        TEXT,                      -- time range (published_at), inclusive
    until        TEXT,                      -- exclusive
    note         TEXT
);

CREATE TABLE IF NOT EXISTS channels (
    channel_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,      -- name from channels.toml
    handle              TEXT,
    country             TEXT,               -- country from channels.toml
    title               TEXT,               -- title according to YouTube
    custom_url          TEXT,
    description         TEXT,
    published_at        TEXT,               -- channel created
    yt_country          TEXT,               -- country according to YouTube (unreliable)
    uploads_playlist_id TEXT,
    raw_json            TEXT
);

CREATE TABLE IF NOT EXISTS channel_stats (
    channel_id        TEXT NOT NULL REFERENCES channels(channel_id),
    run_id            INTEGER NOT NULL REFERENCES runs(run_id),
    fetched_at        TEXT NOT NULL,
    subscriber_count  INTEGER,
    video_count       INTEGER,
    view_count        INTEGER,
    PRIMARY KEY (channel_id, run_id)
);

CREATE TABLE IF NOT EXISTS fetch_progress (
    channel_id         TEXT NOT NULL REFERENCES channels(channel_id),
    since              TEXT NOT NULL,
    until              TEXT NOT NULL,
    walk_run_id        INTEGER NOT NULL REFERENCES runs(run_id),
    walk_completed_at  TEXT NOT NULL,
    PRIMARY KEY (channel_id, since, until)
);

CREATE TABLE IF NOT EXISTS video_queue (
    video_id        TEXT PRIMARY KEY,
    channel_id      TEXT NOT NULL REFERENCES channels(channel_id),
    published_at    TEXT NOT NULL,          -- from the playlist (videoPublishedAt)
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'done', 'unavailable')),
    queued_run_id   INTEGER NOT NULL REFERENCES runs(run_id),
    done_run_id     INTEGER REFERENCES runs(run_id)
);
CREATE INDEX IF NOT EXISTS idx_queue_channel ON video_queue(channel_id, status, published_at);

CREATE TABLE IF NOT EXISTS videos (
    video_id                TEXT PRIMARY KEY,
    channel_id              TEXT NOT NULL REFERENCES channels(channel_id),
    published_at            TEXT NOT NULL,
    title                   TEXT,
    description             TEXT,
    tags_json               TEXT,           -- JSON list, NULL if no tags
    category_id             TEXT,
    duration_iso            TEXT,
    duration_s              INTEGER,
    live_broadcast_content  TEXT,           -- none / live / upcoming
    scheduled_start         TEXT,           -- set for (former) livestreams/premieres
    actual_start            TEXT,
    actual_end              TEXT,
    default_language        TEXT,
    default_audio_language  TEXT,
    first_run_id            INTEGER NOT NULL,
    last_run_id             INTEGER NOT NULL,
    raw_json                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_videos_channel_date ON videos(channel_id, published_at);

CREATE TABLE IF NOT EXISTS video_stats (
    video_id       TEXT NOT NULL REFERENCES videos(video_id),
    run_id         INTEGER NOT NULL REFERENCES runs(run_id),
    fetched_at     TEXT NOT NULL,
    available      INTEGER NOT NULL DEFAULT 1,  -- 0 = no longer returned by the API
    view_count     INTEGER,
    like_count     INTEGER,                 -- NULL if hidden
    comment_count  INTEGER,                 -- NULL if comments are disabled
    PRIMARY KEY (video_id, run_id)
);

CREATE TABLE IF NOT EXISTS categories (
    category_id  TEXT NOT NULL,
    region       TEXT NOT NULL,
    title        TEXT,
    PRIMARY KEY (category_id, region)
);

CREATE TABLE IF NOT EXISTS playlist_log (
    run_id          INTEGER NOT NULL REFERENCES runs(run_id),
    channel_id      TEXT NOT NULL REFERENCES channels(channel_id),
    pages           INTEGER NOT NULL,
    items_seen      INTEGER NOT NULL,
    items_in_range  INTEGER NOT NULL,
    items_skipped   INTEGER NOT NULL,       -- no publish date (private/deleted)
    newest_seen     TEXT,
    oldest_seen     TEXT,
    reached_end     INTEGER NOT NULL,       -- 1 = playlist ended before `since` was reached
    PRIMARY KEY (run_id, channel_id)
);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys = ON")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    has_tables = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()
    if has_tables and version != SCHEMA_VERSION:
        con.close()
        raise SystemExit(
            f"{path} uses an older schema (version {version}, expected {SCHEMA_VERSION}). "
            "Delete it or use another --db.")
    con.executescript(SCHEMA)
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return con


# ---------------------------------------------------------------- runs

def start_run(con, kind: str, started_at: str, since: str | None, until: str | None,
              note: str | None) -> int:
    cur = con.execute(
        "INSERT INTO runs (kind, started_at, since, until, note) VALUES (?, ?, ?, ?, ?)",
        (kind, started_at, since, until, note),
    )
    con.commit()
    return cur.lastrowid


def finish_run(con, run_id: int, finished_at: str) -> None:
    con.execute("UPDATE runs SET finished_at = ? WHERE run_id = ?", (finished_at, run_id))
    con.commit()


# ---------------------------------------------------------------- channels

def _int(value):
    return int(value) if value is not None else None


def upsert_channel(con, cfg: dict, item: dict) -> None:
    sn = item.get("snippet", {})
    uploads = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    con.execute(
        """
        INSERT INTO channels (channel_id, name, handle, country, title, custom_url, description,
                              published_at, yt_country, uploads_playlist_id, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET
            name=excluded.name, handle=excluded.handle, country=excluded.country,
            title=excluded.title, custom_url=excluded.custom_url,
            description=excluded.description, published_at=excluded.published_at,
            yt_country=excluded.yt_country, uploads_playlist_id=excluded.uploads_playlist_id,
            raw_json=excluded.raw_json
        """,
        (
            item["id"], cfg["name"], cfg.get("handle"), cfg.get("country"),
            sn.get("title"), sn.get("customUrl"), sn.get("description"),
            sn.get("publishedAt"), sn.get("country"), uploads,
            json.dumps(item, ensure_ascii=False),
        ),
    )


def insert_channel_stats(con, item: dict, run_id: int, fetched_at: str) -> None:
    st = item.get("statistics", {})
    con.execute(
        """
        INSERT OR REPLACE INTO channel_stats
            (channel_id, run_id, fetched_at, subscriber_count, video_count, view_count)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            item["id"], run_id, fetched_at,
            None if st.get("hiddenSubscriberCount") else _int(st.get("subscriberCount")),
            _int(st.get("videoCount")), _int(st.get("viewCount")),
        ),
    )


# ---------------------------------------------------------------- progress and queue

def walk_done(con, channel_id: str, since: str, until: str) -> bool:
    return con.execute(
        "SELECT 1 FROM fetch_progress WHERE channel_id=? AND since=? AND until=?",
        (channel_id, since, until),
    ).fetchone() is not None


def set_walk_done(con, channel_id: str, since: str, until: str, run_id: int, at: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO fetch_progress VALUES (?, ?, ?, ?, ?)",
        (channel_id, since, until, run_id, at),
    )


def queue_videos(con, channel_id: str, items: list[tuple[str, str]], run_id: int) -> None:
    """items: (video_id, published_at). Already queued videos keep their status."""
    con.executemany(
        """
        INSERT OR IGNORE INTO video_queue (video_id, channel_id, published_at, queued_run_id)
        VALUES (?, ?, ?, ?)
        """,
        [(vid, channel_id, published, run_id) for vid, published in items],
    )


def pending_videos(con, channel_id: str, since: str, until: str) -> list[str]:
    rows = con.execute(
        """
        SELECT video_id FROM video_queue
        WHERE channel_id=? AND status='pending' AND published_at >= ? AND published_at < ?
        ORDER BY published_at DESC
        """,
        (channel_id, _z(since), _z(until)),
    ).fetchall()
    return [r[0] for r in rows]


def mark_queue(con, video_ids, status: str, run_id: int) -> None:
    con.executemany(
        "UPDATE video_queue SET status=?, done_run_id=? WHERE video_id=?",
        [(status, run_id, vid) for vid in video_ids],
    )


def _z(iso: str) -> str:
    """'2026-01-01T00:00:00+00:00' -> '2026-01-01T00:00:00Z' (format used by YouTube),
    so that string comparison with published_at works."""
    return iso.replace("+00:00", "Z")


# ---------------------------------------------------------------- videos

def upsert_video(con, item: dict, run_id: int, duration_s: int | None) -> None:
    sn = item.get("snippet", {})
    cd = item.get("contentDetails", {})
    live = item.get("liveStreamingDetails", {})
    tags = sn.get("tags")
    con.execute(
        """
        INSERT INTO videos (video_id, channel_id, published_at, title, description, tags_json,
                            category_id, duration_iso, duration_s, live_broadcast_content,
                            scheduled_start, actual_start, actual_end,
                            default_language, default_audio_language,
                            first_run_id, last_run_id, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            channel_id=excluded.channel_id, published_at=excluded.published_at,
            title=excluded.title, description=excluded.description,
            tags_json=excluded.tags_json, category_id=excluded.category_id,
            duration_iso=excluded.duration_iso, duration_s=excluded.duration_s,
            live_broadcast_content=excluded.live_broadcast_content,
            scheduled_start=excluded.scheduled_start, actual_start=excluded.actual_start,
            actual_end=excluded.actual_end, default_language=excluded.default_language,
            default_audio_language=excluded.default_audio_language,
            last_run_id=excluded.last_run_id, raw_json=excluded.raw_json
        """,
        (
            item["id"], sn.get("channelId"), sn.get("publishedAt"), sn.get("title"),
            sn.get("description"),
            json.dumps(tags, ensure_ascii=False) if tags is not None else None,
            sn.get("categoryId"), cd.get("duration"), duration_s,
            sn.get("liveBroadcastContent"),
            live.get("scheduledStartTime"), live.get("actualStartTime"), live.get("actualEndTime"),
            sn.get("defaultLanguage"), sn.get("defaultAudioLanguage"),
            run_id, run_id, json.dumps(item, ensure_ascii=False),
        ),
    )


def insert_video_stats(con, item: dict, run_id: int, fetched_at: str) -> None:
    st = item.get("statistics", {})
    con.execute(
        """
        INSERT OR REPLACE INTO video_stats
            (video_id, run_id, fetched_at, available, view_count, like_count, comment_count)
        VALUES (?, ?, ?, 1, ?, ?, ?)
        """,
        (
            item["id"], run_id, fetched_at,
            _int(st.get("viewCount")), _int(st.get("likeCount")), _int(st.get("commentCount")),
        ),
    )


def insert_unavailable(con, video_id: str, run_id: int, fetched_at: str) -> None:
    con.execute(
        """
        INSERT OR REPLACE INTO video_stats (video_id, run_id, fetched_at, available)
        VALUES (?, ?, ?, 0)
        """,
        (video_id, run_id, fetched_at),
    )


def snapshot_todo(con, run_id: int, since: str | None, until: str | None) -> list[str]:
    """Videos in the range that have no stats row for this snapshot run yet."""
    rows = con.execute(
        """
        SELECT v.video_id FROM videos v
        WHERE (? IS NULL OR v.published_at >= ?) AND (? IS NULL OR v.published_at < ?)
          AND NOT EXISTS (SELECT 1 FROM video_stats s
                          WHERE s.video_id = v.video_id AND s.run_id = ?)
        ORDER BY v.channel_id, v.published_at
        """,
        (since, since and _z(since), until, until and _z(until), run_id),
    ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------- misc

def upsert_categories(con, items: list[dict], region: str) -> None:
    con.executemany(
        "INSERT OR REPLACE INTO categories (category_id, region, title) VALUES (?, ?, ?)",
        [(it["id"], region, it.get("snippet", {}).get("title")) for it in items],
    )
    con.commit()


def log_playlist(con, run_id: int, channel_id: str, log: dict) -> None:
    con.execute(
        """
        INSERT OR REPLACE INTO playlist_log
            (run_id, channel_id, pages, items_seen, items_in_range, items_skipped,
             newest_seen, oldest_seen, reached_end)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id, channel_id, log["pages"], log["items_seen"], log["items_in_range"],
            log["items_skipped"], log["newest_seen"], log["oldest_seen"], int(log["reached_end"]),
        ),
    )

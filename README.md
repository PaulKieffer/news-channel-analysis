# Analysing News Outlets on YouTube

Comparing the topic selection of nine English-language news channels on YouTube.

## Data collection

Requires Python ≥ 3.11 and `google-api-python-client` (see `requirements.txt`); run the commands
from the project folder inside the activated `.venv`. Data is stored in `data/youtube.sqlite`
(not part of the repo).

1. Create an API key for the YouTube Data API v3 and add it to `.env` (template: `.env.example`).
2. Check the channels:
   ```
   python -m collect check
   ```
   Shows the channel found for each handle in `channels.toml` and its most recent uploads.
   After checking, enter the `channel_id` in `channels.toml`.
3. Fetch videos of a time range (`--until` is exclusive, days in UTC), per channel or all at once:
   ```
   python -m collect --only "WION" fetch --since 2024-11-01 --until 2026-11-01
   ```
   Phase 1 walks the channel's uploads playlist and queues all video IDs in the range,
   phase 2 fetches title, full description, tags, category, duration, livestream details
   and views/likes/comments. If a run stops (quota, `--max-calls`, network), running the
   same command again continues where it stopped; finished parts are not fetched again.
4. Overview (progress per channel, runs, warnings):
   ```
   python -m collect summary
   ```
5. Optional: refresh views/likes/comments of already collected videos, e.g. to track how
   view counts develop over time:
   ```
   python -m collect snapshot --since 2026-10-01 --until 2026-11-01
   ```
   An interrupted snapshot continues with `snapshot --resume <run_id>`.

Each fetch or snapshot is a separate `run`. Videos are stored once; views/likes/comments are
stored per run (`video_stats`, with the exact fetch time). `playlist_log` shows whether a
channel's uploads playlist ended before the start of the range.

Quota: each API call costs 1 unit; per 50 videos one `playlistItems` and one `videos` call.
The default daily limit is 10,000 units and resets at midnight Pacific Time.

Tests (no network, no key): `python -m unittest discover tests`

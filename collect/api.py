"""Thin layer over google-api-python-client for the YouTube Data API v3.

The rest of the code only calls `YouTubeAPI.get(resource, **params)`. This keeps
fetch.py independent of the library and easy to replace in tests.
"""

import os
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded"}


class QuotaExceeded(RuntimeError):
    pass


class ApiError(RuntimeError):
    pass


def load_api_key(project_root: Path) -> str:
    """Read the key from the YOUTUBE_API_KEY environment variable or from .env."""
    key = os.environ.get("YOUTUBE_API_KEY")
    if key:
        return key.strip()
    env_file = project_root / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("YOUTUBE_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
                if key:
                    return key
    raise SystemExit("No API key: set YOUTUBE_API_KEY or add it to .env.")


class YouTubeAPI:
    """Each list call costs 1 quota unit (default daily limit: 10,000).

    Retries on 5xx, 429 and rate-limit 403 are handled by the library
    (`execute(num_retries=...)`, with exponential backoff).
    """

    def __init__(self, api_key: str | None = None, max_retries: int = 5, http=None):
        # static_discovery: the discovery document ships with the library, no extra request.
        # `http` is for tests only (HttpMockSequence); no key needed then.
        kwargs = {"http": http} if http is not None else {"developerKey": api_key}
        self._service = build("youtube", "v3", static_discovery=True,
                              cache_discovery=False, **kwargs)
        self.max_retries = max_retries
        self.calls = 0

    def get(self, resource: str, **params) -> dict:
        query = {k: v for k, v in params.items() if v is not None}
        request = getattr(self._service, resource)().list(**query)
        try:
            return request.execute(num_retries=self.max_retries)
        except HttpError as e:
            reason = _reason(e)
            if reason in QUOTA_REASONS:
                raise QuotaExceeded(f"Quota exceeded ({resource}).") from None
            # The request URL contains the key, so don't print str(e).
            raise ApiError(f"HTTP {e.status_code} on {resource}: {reason}") from None
        finally:
            self.calls += 1


def _reason(e: HttpError) -> str | None:
    details = getattr(e, "error_details", None)
    if isinstance(details, list) and details and isinstance(details[0], dict):
        return details[0].get("reason")
    return e._get_reason() if hasattr(e, "_get_reason") else None

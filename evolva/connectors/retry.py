"""Shared retry helpers for HTTP target connectors.

The connectors retry transient upstream failures; this module keeps the
backoff policy in one place so ``http_json`` (JSON and SSE paths) and
``http_openai`` behave the same and honour ``Retry-After``.
"""

from __future__ import annotations

import email.utils
import time
from datetime import datetime, timezone

RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_BACKOFF_CAP_S = 4.0
DEFAULT_MAX_SLEEP_S = 30.0


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header into seconds.

    Supports both delta-seconds (integer or decimal) and HTTP-date forms.
    Invalid or negative values return ``None`` so callers fall back to
    exponential backoff.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        return seconds if seconds >= 0 else None
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())


def retry_after_from_error(exc: BaseException) -> float | None:
    """Read ``Retry-After`` from an ``HTTPError`` (or any object with headers)."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("Retry-After")
    except AttributeError:
        return None
    return parse_retry_after(value)


def retry_delay(
    attempt: int,
    retry_after: float | None = None,
    *,
    backoff_cap: float = DEFAULT_BACKOFF_CAP_S,
    max_sleep: float = DEFAULT_MAX_SLEEP_S,
) -> float:
    """Seconds to sleep before the next attempt (always bounded)."""
    if retry_after is not None:
        delay = float(retry_after)
    else:
        delay = min(2 ** max(0, int(attempt)), backoff_cap)
    return min(max(0.0, delay), max_sleep)


def sleep_before_retry(
    attempt: int,
    retry_after: float | None = None,
    *,
    backoff_cap: float = DEFAULT_BACKOFF_CAP_S,
    max_sleep: float = DEFAULT_MAX_SLEEP_S,
) -> None:
    time.sleep(retry_delay(attempt, retry_after, backoff_cap=backoff_cap, max_sleep=max_sleep))

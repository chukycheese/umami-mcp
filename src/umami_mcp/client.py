"""Async HTTP client for the Umami analytics API.

Works against self-hosted Umami (v2 and v3).  The client speaks the REST API
documented at https://umami.is/docs/api and normalises the few response shapes
that changed between v2 and v3, so the MCP tools return the same structure for
either version.

Authentication:

* ``UMAMI_API_TOKEN``  - long-lived API key (``umami_...``) or a JWT.
* ``UMAMI_USERNAME`` + ``UMAMI_PASSWORD`` - exchanged for a JWT through
  ``POST /api/auth/login``.  The token is cached and refreshed automatically
  once when a request comes back ``401``.
"""

from __future__ import annotations

import asyncio
import html
import math
import os
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from typing import Any, Mapping
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

DEFAULT_DAYS = 7
SUPPORTED_UNITS = ("minute", "hour", "day", "month", "year")

# Umami v3 renamed the "url" metric dimension to "path"; v2 only knows "url".
METRIC_ALIASES = {"url": "path"}

_WEBSITE_FIELDS = ("id", "name", "domain", "shareId", "createdAt", "teamId")


class UmamiError(RuntimeError):
    """An error returned by the Umami API or raised by this client."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.url = url

    def __str__(self) -> str:  # pragma: no cover - trivial
        detail = ""
        if self.status_code is not None:
            detail = f" (HTTP {self.status_code}"
            if self.code:
                detail += f", {self.code}"
            detail += ")"
        return f"{self.message}{detail}"


class UmamiConfigError(UmamiError):
    """Configuration (environment variables) is missing or invalid."""


# --------------------------------------------------------------------------- #
# Time range helpers
# --------------------------------------------------------------------------- #


def resolve_timezone(name: str | None) -> Any:
    """Return a tzinfo for ``name``, falling back to UTC when unset."""
    if not name:
        return dt_timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise UmamiConfigError(
            f"Unknown UMAMI_TIMEZONE {name!r}. Use an IANA name such as 'Asia/Seoul'."
        ) from exc


def tz_key(tz: Any) -> str:
    """Return an IANA timezone key to send as Umami's ``timezone`` parameter."""
    key = getattr(tz, "key", None)
    if isinstance(key, str) and key:
        return key
    return "UTC"


def parse_moment(value: str | int | float | datetime, *, tz: Any, end_of_day: bool = False) -> datetime:
    """Parse an ISO date/datetime or an epoch-millisecond value into a datetime.

    A bare date (``2026-11-01``) means the start of that day, or the end of that
    day when ``end_of_day`` is true (so ``end_at="2026-11-01"`` includes the day).
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, bool):
        raise UmamiError(
            f"Invalid date {value!r}; expected YYYY-MM-DD, an ISO 8601 datetime, or epoch milliseconds."
        )
    elif isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            raise UmamiError(
                f"Invalid date {value!r}; expected a finite epoch-millisecond number."
            )
        try:
            return datetime.fromtimestamp(number / 1000, tz=tz)
        except (OverflowError, OSError, ValueError) as exc:
            raise UmamiError(f"Date {value!r} is out of range.") from exc
    else:
        text = str(value).strip()
        if not text:
            raise UmamiError("Empty date value; use an ISO date such as 2026-11-01 or epoch milliseconds.")
        if text.lstrip("-").isdigit():
            return datetime.fromtimestamp(int(text) / 1000, tz=tz)
        if len(text) == 10:
            try:
                day = date.fromisoformat(text)
            except ValueError as exc:
                raise UmamiError(f"Invalid date {value!r}; expected YYYY-MM-DD.") from exc
            end = time(23, 59, 59, 999000) if end_of_day else time(0, 0)
            return datetime.combine(day, end, tzinfo=tz)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise UmamiError(
                f"Invalid date {value!r}; expected YYYY-MM-DD, an ISO 8601 datetime, or epoch milliseconds."
            ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def resolve_range(
    start_at: str | int | float | None = None,
    end_at: str | int | float | None = None,
    days: int | None = DEFAULT_DAYS,
    *,
    tz: Any = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Resolve a date range to Umami's ``startAt``/``endAt`` epoch milliseconds.

    With neither bound, the range is the last ``days`` days ending now.  With
    only ``start_at``, it runs until now.  With only ``end_at``, it starts
    ``days`` before that moment.
    """
    zone = tz or resolve_timezone(None)
    if now is None:
        now = datetime.now(zone)
    if days is not None and days <= 0:
        raise UmamiError("days must be a positive number of days.")

    end_dt = parse_moment(end_at, tz=zone, end_of_day=True) if end_at is not None else now
    if start_at is not None:
        start_dt = parse_moment(start_at, tz=zone)
    else:
        span = days if days is not None else DEFAULT_DAYS
        start_dt = end_dt - timedelta(days=span)
    if start_dt >= end_dt:
        raise UmamiError(
            f"start_at ({start_dt.isoformat()}) must be before end_at ({end_dt.isoformat()})."
        )
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _validate_timeout(timeout: float) -> float:
    """Reject timeouts that httpx cannot turn into a sane request deadline."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise UmamiConfigError(f"UMAMI_TIMEOUT must be a number of seconds (got {timeout!r}).")
    if not math.isfinite(timeout) or timeout <= 0:
        raise UmamiConfigError(
            f"UMAMI_TIMEOUT must be a positive, finite number of seconds (got {timeout!r})."
        )
    return float(timeout)


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            cleaned[key] = "true" if value else "false"
        else:
            cleaned[key] = value
    return cleaned


# --------------------------------------------------------------------------- #
# Response normalisation
# --------------------------------------------------------------------------- #


def _as_rows(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, Mapping):
        rows = data.get("data", [])
    else:
        rows = data or []
    return [row for row in rows if isinstance(row, Mapping)]


def normalise_stats(data: Any) -> dict[str, Any]:
    """Return flat totals plus a comparison block for both v2 and v3 responses."""
    data = data if isinstance(data, Mapping) else {}
    comparison_raw = data.get("comparison") if isinstance(data.get("comparison"), Mapping) else {}
    values: dict[str, float] = {}
    comparison: dict[str, float] = {}
    for key in ("visitors", "pageviews", "visits", "bounces", "totaltime"):
        raw = data.get(key)
        if isinstance(raw, Mapping):  # Umami v2: {"value": n, "prev": n}
            values[key] = _number(raw.get("value"))
            comparison[key] = _number(raw.get("prev"))
        else:
            values[key] = _number(raw)
            comparison[key] = _number(comparison_raw.get(key))
    return {**values, "comparison": comparison}


def _number(value: Any) -> Any:
    if value is None:
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0
    return int(number) if number.is_integer() else number


def _series_points(items: Any) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, Mapping) and "x" in item:
            points.append({"x": item.get("x"), "y": _number(item.get("y"))})
    return points


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class UmamiClient:
    """Thin async wrapper around the Umami REST API."""

    def __init__(
        self,
        base_url: str,
        *,
        api_token: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timezone: str | None = None,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        url = (base_url or "").strip().rstrip("/")
        if not url:
            raise UmamiConfigError(
                "UMAMI_URL is required, for example https://umami.example.com"
            )
        if not url.startswith(("http://", "https://")):
            raise UmamiConfigError(f"UMAMI_URL must start with http:// or https:// (got {base_url!r}).")
        token = (api_token or "").strip() or None
        if not token and not (username and password):
            raise UmamiConfigError(
                "Set UMAMI_API_TOKEN, or both UMAMI_USERNAME and UMAMI_PASSWORD."
            )
        timeout = _validate_timeout(timeout)
        self.base_url = url
        self.api_token = token
        self.username = username or None
        self.password = password or None
        self.timezone = (timezone or "").strip() or None
        self.tz = resolve_timezone(self.timezone)
        self.timezone_key = tz_key(self.tz)
        self._token: str | None = self.api_token
        self._lock: asyncio.Lock | None = None
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            transport=transport,
            headers={
                "Accept": "application/json",
                "User-Agent": "umami-mcp",
            },
        )

    # -- construction ------------------------------------------------------ #

    @classmethod
    def from_env(cls) -> "UmamiClient":
        url = os.environ.get("UMAMI_URL", "")
        api_token = (os.environ.get("UMAMI_API_TOKEN") or "").strip() or None
        username = os.environ.get("UMAMI_USERNAME") or None
        password = os.environ.get("UMAMI_PASSWORD") or None
        timezone = os.environ.get("UMAMI_TIMEZONE") or None
        raw_timeout = os.environ.get("UMAMI_TIMEOUT", "30")
        try:
            timeout = float(raw_timeout)
        except ValueError as exc:
            raise UmamiConfigError(f"UMAMI_TIMEOUT must be a number of seconds (got {raw_timeout!r}).") from exc
        if not url:
            raise UmamiConfigError(
                "UMAMI_URL is required, for example https://umami.example.com"
            )
        if not api_token and not (username and password):
            raise UmamiConfigError(
                "Set UMAMI_API_TOKEN, or both UMAMI_USERNAME and UMAMI_PASSWORD."
            )
        return cls(
            url,
            api_token=api_token,
            username=username,
            password=password,
            timezone=timezone,
            timeout=timeout,
        )

    # -- lifecycle --------------------------------------------------------- #

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "UmamiClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()

    # -- auth / transport -------------------------------------------------- #

    async def _ensure_token(self, *, force: bool = False) -> None:
        if self._token and not force:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._token and not force:
                return
            await self._login()

    async def _login(self) -> None:
        if not (self.username and self.password):
            raise UmamiConfigError(
                "The session expired and no username/password are configured. "
                "Set UMAMI_API_TOKEN, or both UMAMI_USERNAME and UMAMI_PASSWORD."
            )
        response = await self._client.post(
            f"{self.base_url}/api/auth/login",
            json={"username": self.username, "password": self.password},
        )
        data = self._decode(response)
        if isinstance(data, Mapping) and data.get("requiresTwoFactor"):
            raise UmamiError(
                "This Umami account requires two-factor authentication. "
                "Create an API key in Umami under Settings -> API keys and use UMAMI_API_TOKEN instead."
            )
        token = data.get("token") if isinstance(data, Mapping) else None
        if not token:
            raise UmamiError("Umami login did not return a token.")
        self._token = token

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        authenticated: bool = True,
        retry_on_401: bool = True,
    ) -> Any:
        """Call the API and return decoded JSON, re-logging in once on 401."""
        attempts = 2 if (authenticated and retry_on_401 and not self.api_token) else 1
        for attempt in range(attempts):
            headers: dict[str, str] = {}
            sent_token: str | None = None
            if authenticated:
                # No `force` on a retry: the token is either cleared (so
                # _ensure_token logs in again) or another concurrent request
                # already refreshed it (so we reuse the fresh JWT).
                await self._ensure_token()
                sent_token = self._token
                headers["Authorization"] = f"Bearer {sent_token}"
            response = await self._client.request(
                method,
                f"{self.base_url}{path}",
                params=_clean_params(params),
                json=json,
                headers=headers,
            )
            if response.status_code == 401 and attempt + 1 < attempts:
                # Concurrent 401s race here: only drop the cached token if it
                # is still the one this request sent, so we never wipe a JWT
                # that another request just refreshed.  The check and the
                # clear run without an await in between, so asyncio makes
                # them atomic and no extra lock is needed.
                if self._token == sent_token:
                    self._token = None
                continue
            return self._decode(response)
        raise UmamiError("Umami API authentication failed.")  # pragma: no cover

    @staticmethod
    def _decode(response: httpx.Response) -> Any:
        if response.is_success:
            if response.status_code == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                return response.text
        message = f"Umami API request failed with HTTP {response.status_code}"
        code = None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, Mapping):
            error = payload.get("error")
            if isinstance(error, Mapping):
                code = error.get("code")
                detail = error.get("message")
                if detail:
                    message = str(detail)
            elif payload.get("message"):
                message = str(payload["message"])
        raise UmamiError(
            message,
            status_code=response.status_code,
            code=code,
            url=str(response.request.url),
        )

    # -- websites ---------------------------------------------------------- #

    async def list_websites(self) -> list[dict[str, Any]]:
        """Return every website, following Umami v3's pagination."""
        rows: list[dict[str, Any]] = []
        page_size = 100
        for page in range(1, 21):
            data = await self.request(
                "GET", "/api/websites", params={"page": page, "pageSize": page_size}
            )
            page_rows = _as_rows(data)
            rows.extend(page_rows)
            if not isinstance(data, Mapping):  # Umami v2 returns a bare array
                break
            count = data.get("count")
            if not page_rows:
                break
            if isinstance(count, (int, float)) and not isinstance(count, bool) and len(rows) >= count:
                break
            if len(page_rows) < page_size:
                # A short page means the server is out of rows even when the
                # response omits `count`; don't request another (empty) page.
                break
        return [
            {key: row.get(key) for key in _WEBSITE_FIELDS if key in row}
            for row in rows
        ]

    def tracking_snippet(self, website_id: str) -> str:
        src = html.escape(self.base_url, quote=True)
        site_id = html.escape(str(website_id), quote=True)
        return (
            f'<script defer src="{src}/script.js" '
            f'data-website-id="{site_id}"></script>'
        )

    async def create_website(self, name: str, domain: str) -> dict[str, Any]:
        name = (name or "").strip()
        domain = (domain or "").strip()
        if not name or not domain:
            raise UmamiError("Both name and domain are required to create a website.")
        data = await self.request("POST", "/api/websites", json={"name": name, "domain": domain})
        data = data if isinstance(data, Mapping) else {}
        website_id = data.get("id") or data.get("websiteId")
        if not website_id:
            raise UmamiError("Umami did not return an id for the new website.")
        share_id = data.get("shareId")
        result: dict[str, Any] = {
            "websiteId": website_id,
            "name": data.get("name", name),
            "domain": data.get("domain", domain),
            "shareId": share_id,
            "shareUrl": f"{self.base_url}/share/{share_id}" if share_id else None,
            "script": self.tracking_snippet(str(website_id)),
        }
        return result

    # -- analytics --------------------------------------------------------- #

    def _range_params(
        self,
        start_at: str | int | float | None,
        end_at: str | int | float | None,
        days: int,
    ) -> dict[str, Any]:
        start_ms, end_ms = resolve_range(start_at, end_at, days, tz=self.tz)
        return {"startAt": start_ms, "endAt": end_ms}

    def _site_path(self, website_id: Any, action: str) -> str:
        """Build an /api/websites/{id}/{action} path with an encoded id."""
        return f"/api/websites/{quote(str(website_id), safe='')}/{action}"

    async def get_active_visitors(self, website_id: str) -> int:
        data = await self.request("GET", self._site_path(website_id, "active"))
        if isinstance(data, Mapping):
            return int(_number(data.get("visitors")))
        return int(_number(data))

    async def get_stats(
        self,
        website_id: str,
        *,
        start_at: str | int | float | None = None,
        end_at: str | int | float | None = None,
        days: int = DEFAULT_DAYS,
    ) -> dict[str, Any]:
        data = await self.request(
            "GET",
            self._site_path(website_id, "stats"),
            params=self._range_params(start_at, end_at, days),
        )
        return normalise_stats(data)

    async def get_pageviews(
        self,
        website_id: str,
        *,
        start_at: str | int | float | None = None,
        end_at: str | int | float | None = None,
        days: int = DEFAULT_DAYS,
        unit: str = "day",
    ) -> dict[str, Any]:
        if unit not in SUPPORTED_UNITS:
            raise UmamiError(f"unit must be one of {', '.join(SUPPORTED_UNITS)} (got {unit!r}).")
        params = self._range_params(start_at, end_at, days)
        params.update({"unit": unit, "timezone": self.timezone_key})
        data = await self.request("GET", self._site_path(website_id, "pageviews"), params=params)
        data = data if isinstance(data, Mapping) else {}
        return {
            "unit": unit,
            "pageviews": _series_points(data.get("pageviews")),
            "sessions": _series_points(data.get("sessions")),
        }

    async def get_metrics(
        self,
        website_id: str,
        *,
        metric_type: str = "url",
        start_at: str | int | float | None = None,
        end_at: str | int | float | None = None,
        days: int = DEFAULT_DAYS,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        metric = (metric_type or "url").strip()
        params = self._range_params(start_at, end_at, days)
        params.update({"type": METRIC_ALIASES.get(metric, metric), "limit": limit})
        try:
            data = await self.request("GET", self._site_path(website_id, "metrics"), params=params)
        except UmamiError as exc:
            # Umami v2 does not know "path": retry with the caller's own value.
            if exc.status_code == 400 and params["type"] != metric:
                params["type"] = metric
                data = await self.request("GET", self._site_path(website_id, "metrics"), params=params)
            else:
                raise
        rows = data if isinstance(data, list) else _as_rows(data)
        result = []
        for row in rows:
            if not isinstance(row, Mapping) or "x" not in row:
                continue
            item = {"x": row.get("x"), "y": _number(row.get("y"))}
            if row.get("t") is not None:
                item["t"] = row.get("t")
            result.append(item)
        return result

    async def get_events(
        self,
        website_id: str,
        *,
        start_at: str | int | float | None = None,
        end_at: str | int | float | None = None,
        days: int = DEFAULT_DAYS,
    ) -> dict[str, Any]:
        params = self._range_params(start_at, end_at, days)
        params["timezone"] = self.timezone_key
        try:
            # Umami v3: aggregated custom-event series.
            data = await self.request(
                "GET", self._site_path(website_id, "events/series"), params=params
            )
            source = "series"
        except UmamiError as exc:
            if exc.status_code not in (400, 404):
                raise
            # Umami v2: /events already returns the aggregated series.
            data = await self.request("GET", self._site_path(website_id, "events"), params=params)
            source = "events"

        totals: Counter[str] = Counter()
        series: list[dict[str, Any]] = []
        truncated = False
        if isinstance(data, Mapping) and isinstance(data.get("data"), list):
            # Raw event rows (newer /events, `str`/`bytes` no longer match):
            # count them by event name, following pagination so `totalEvents`
            # is not silently limited to the first page.
            rows: Any = data["data"]
            if source == "events":
                rows, truncated = await self._collect_raw_events(
                    self._site_path(website_id, "events"), params, data
                )
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                name = row.get("eventName")
                if not name:
                    continue
                count = _number(row.get("eventCount")) or 1
                totals[str(name)] += count
                series.append({"event": name, "t": row.get("createdAt"), "count": count})
        else:
            for point in data or []:
                if not isinstance(point, Mapping):
                    continue
                name = point.get("x")
                if name in (None, ""):
                    continue
                count = _number(point.get("y"))
                totals[str(name)] += count
                series.append({"event": name, "t": point.get("t"), "count": count})

        result = {
            "totalEvents": sum(totals.values()),
            "events": [{"name": name, "count": count} for name, count in totals.most_common()],
            "series": series,
        }
        if truncated:
            # The page cap stopped collection early; say so instead of
            # quietly reporting a partial total.
            result["truncated"] = True
        return result

    async def _collect_raw_events(
        self, path: str, params: dict[str, Any], first: Mapping[str, Any]
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """Follow `{data: [...], count: N}` event pages, starting with ``first``.

        Returns the collected rows and whether the page cap stopped collection
        before the server's ``count`` (or an empty page) signalled the end.
        """
        raw_first = first.get("data") or []
        rows: list[Mapping[str, Any]] = [
            row for row in raw_first if isinstance(row, Mapping)
        ]
        if not rows:
            return rows, False
        count = first.get("count")
        total = (
            count
            if isinstance(count, (int, float)) and not isinstance(count, bool)
            else None
        )
        if total is not None and len(rows) >= total:
            return rows, False

        raw_page_size = first.get("pageSize")
        if (
            isinstance(raw_page_size, int)
            and not isinstance(raw_page_size, bool)
            and raw_page_size > 0
        ):
            page_size = raw_page_size
        else:
            page_size = len(raw_first)

        if len(rows) < page_size:
            return rows, False

        max_pages = 20
        collected = len(rows)
        for page in range(2, max_pages + 1):
            page_data = await self.request(
                "GET", path, params={**params, "page": page, "pageSize": page_size}
            )
            page_rows = _as_rows(page_data)
            rows.extend(page_rows)
            collected += len(page_rows)
            if len(page_rows) < page_size:
                # Short or empty page: the server is out of rows.
                break
            if total is not None and collected >= total:
                break
        else:
            return rows, True
        return rows, False

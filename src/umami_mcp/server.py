"""Umami MCP server.

Exposes a self-hosted Umami instance as MCP tools over stdio.  Configuration is
read from the environment; see ``.env.example`` and the README.
"""

from __future__ import annotations

import logging
from functools import wraps
from typing import Any, Awaitable, Callable, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .client import DEFAULT_DAYS, UmamiClient, UmamiError

INSTRUCTIONS = """\
Tools for a self-hosted Umami analytics instance.

Start with `list_websites` to find the website id, then query its analytics:
`get_stats` for totals, `get_pageviews` for the time series, `get_metrics` for
top pages/referrers/devices/countries, `get_events` for custom events, and
`get_active_visitors` for the live visitor count.  `create_website` registers a
new site and returns the tracking <script> snippet.

Date arguments accept either ISO values (`2026-11-01` or
`2026-11-01T09:00:00+09:00`) or epoch milliseconds.  When you pass only
`days`, the range is the last N days ending now.  A bare `end_at` date includes
that whole day.
"""

mcp = MCPServer(
    "umami",
    title="Umami Analytics",
    version=__version__,
    instructions=INSTRUCTIONS,
)

_client: UmamiClient | None = None

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def _translate_errors(func: F) -> F:
    """Surface Umami/config errors to the model as a readable tool error."""

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await func(*args, **kwargs)
        except UmamiError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper  # type: ignore[return-value]


def get_client() -> UmamiClient:
    """Return the shared client, creating it from the environment on first use."""
    global _client
    if _client is None:
        _client = UmamiClient.from_env()
    return _client


@mcp.tool()
@_translate_errors
async def list_websites() -> list[dict[str, Any]]:
    """List the websites tracked by this Umami instance.

    Returns each website's id, name, domain, shareId and creation date.  Use the
    id as `website_id` in the other tools.
    """
    return await get_client().list_websites()


@mcp.tool()
@_translate_errors
async def create_website(name: str, domain: str) -> dict[str, Any]:
    """Register a new website in Umami and return its tracking snippet.

    Args:
        name: Display name for the site, for example "kult-archive".
        domain: Bare domain without a scheme or path, for example
            "kult-archive.pages.dev" or "example.com".

    Returns the new `websiteId`, a `shareId`/`shareUrl` when Umami created one,
    and a ready-to-paste `script` tag pointing at this Umami instance.
    """
    return await get_client().create_website(name, domain)


@mcp.tool()
@_translate_errors
async def get_active_visitors(website_id: str) -> int:
    """Return the number of visitors active on the website right now."""
    return await get_client().get_active_visitors(website_id)


@mcp.tool()
@_translate_errors
async def get_stats(
    website_id: str,
    start_at: str | None = None,
    end_at: str | None = None,
    days: int = DEFAULT_DAYS,
) -> dict[str, Any]:
    """Return summary totals for a date range.

    Args:
        website_id: Website id from `list_websites`.
        start_at: Range start as an ISO date/datetime or epoch milliseconds.
            Defaults to `days` before `end_at`.
        end_at: Range end; defaults to now.  A bare date includes that whole day.
        days: Length of the default range when `start_at` is omitted.

    Returns visitors, pageviews, visits, bounces, totaltime (seconds) and the
    same figures for the comparison period.
    """
    return await get_client().get_stats(website_id, start_at=start_at, end_at=end_at, days=days)


@mcp.tool()
@_translate_errors
async def get_pageviews(
    website_id: str,
    start_at: str | None = None,
    end_at: str | None = None,
    days: int = DEFAULT_DAYS,
    unit: str = "day",
) -> dict[str, Any]:
    """Return pageviews and sessions as a time series.

    Args:
        website_id: Website id from `list_websites`.
        start_at: Range start (ISO date/datetime or epoch milliseconds).
        end_at: Range end; defaults to now.
        days: Length of the default range when `start_at` is omitted.
        unit: Bucket size: minute, hour, day, month or year.

    Returns `{"unit": ..., "pageviews": [{"x": bucket, "y": count}, ...],
    "sessions": [...]}`.
    """
    return await get_client().get_pageviews(
        website_id, start_at=start_at, end_at=end_at, days=days, unit=unit
    )


@mcp.tool()
@_translate_errors
async def get_metrics(
    website_id: str,
    metric_type: str = "url",
    start_at: str | None = None,
    end_at: str | None = None,
    days: int = DEFAULT_DAYS,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return the top values of one dimension, ranked by count.

    Args:
        website_id: Website id from `list_websites`.
        metric_type: Dimension to rank: url (default; "path" on newer Umami),
            entry, exit, title, referrer, domain, channel, event, tag, browser,
            os, device, screen, language, country, region, city, utmSource,
            utmMedium, utmCampaign.
        start_at: Range start (ISO date/datetime or epoch milliseconds).
        end_at: Range end; defaults to now.
        days: Length of the default range when `start_at` is omitted.
        limit: Maximum number of rows.

    Returns rows of `{"x": value, "y": count}` ordered by count, descending.
    """
    return await get_client().get_metrics(
        website_id,
        metric_type=metric_type,
        start_at=start_at,
        end_at=end_at,
        days=days,
        limit=limit,
    )


@mcp.tool()
@_translate_errors
async def get_events(
    website_id: str,
    start_at: str | None = None,
    end_at: str | None = None,
    days: int = DEFAULT_DAYS,
) -> dict[str, Any]:
    """Return custom events aggregated by name for a date range.

    Args:
        website_id: Website id from `list_websites`.
        start_at: Range start (ISO date/datetime or epoch milliseconds).
        end_at: Range end; defaults to now.
        days: Length of the default range when `start_at` is omitted.

    Returns `totalEvents`, `events` (`[{"name": ..., "count": ...}]`, most
    frequent first) and the per-bucket `series`.
    """
    return await get_client().get_events(website_id, start_at=start_at, end_at=end_at, days=days)


def main() -> None:
    """Entry point: run the server over stdio."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

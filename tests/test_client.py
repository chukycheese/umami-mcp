"""Unit tests for the Umami API client (no network access)."""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx
import pytest

from umami_mcp.client import (
    UmamiClient,
    UmamiConfigError,
    UmamiError,
    normalise_stats,
    parse_moment,
    resolve_range,
    tz_key,
)

BASE = "https://umami.test"


def make_client(handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> tuple[UmamiClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = UmamiClient(BASE, transport=httpx.MockTransport(recording), **kwargs)
    return client, seen


def auth_header(request: httpx.Request) -> str | None:
    return request.headers.get("authorization")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


async def test_base_url_is_normalised() -> None:
    client = UmamiClient("https://umami.test///", api_token="token")
    try:
        assert client.base_url == "https://umami.test"
        assert client.tracking_snippet("abc") == (
            '<script defer src="https://umami.test/script.js" data-website-id="abc"></script>'
        )
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "args",
    [
        {"base_url": ""},
        {"base_url": "umami.test"},
        {"base_url": BASE},  # no credentials
        {"base_url": BASE, "username": "admin"},  # password missing
    ],
)
def test_invalid_configuration_is_rejected(args: dict[str, Any]) -> None:
    with pytest.raises(UmamiConfigError):
        UmamiClient(**args)


async def test_from_env_reads_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UMAMI_URL", "https://umami.test/")
    monkeypatch.setenv("UMAMI_USERNAME", "admin")
    monkeypatch.setenv("UMAMI_PASSWORD", "secret")
    monkeypatch.setenv("UMAMI_TIMEZONE", "Asia/Seoul")
    monkeypatch.setenv("UMAMI_TIMEOUT", "12")
    monkeypatch.delenv("UMAMI_API_TOKEN", raising=False)
    client = UmamiClient.from_env()
    try:
        assert client.base_url == "https://umami.test"
        assert client.username == "admin"
        assert client.timezone == "Asia/Seoul"
    finally:
        await client.aclose()


async def test_from_env_requires_url_and_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UMAMI_URL", raising=False)
    monkeypatch.delenv("UMAMI_API_TOKEN", raising=False)
    monkeypatch.delenv("UMAMI_USERNAME", raising=False)
    monkeypatch.delenv("UMAMI_PASSWORD", raising=False)
    with pytest.raises(UmamiConfigError):
        UmamiClient.from_env()

    monkeypatch.setenv("UMAMI_URL", BASE)
    with pytest.raises(UmamiConfigError):
        UmamiClient.from_env()


# --------------------------------------------------------------------------- #
# Authentication
# --------------------------------------------------------------------------- #


async def test_login_then_list_websites() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            assert request.method == "POST"
            assert json.loads(request.content) == {"username": "admin", "password": "secret"}
            return httpx.Response(200, json={"token": "jwt-1", "user": {"id": "u1"}})
        if request.url.path == "/api/websites":
            assert auth_header(request) == "Bearer jwt-1"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "w1",
                            "name": "kult-archive",
                            "domain": "kult.example",
                            "shareId": "share-1",
                            "createdAt": "2026-11-01T00:00:00Z",
                            "userId": "u1",
                            "resetAt": None,
                        }
                    ],
                    "count": 1,
                    "page": 1,
                    "pageSize": 10,
                },
            )
        raise AssertionError(f"unexpected request {request.url}")

    client, seen = make_client(handler, username="admin", password="secret")
    try:
        websites = await client.list_websites()
    finally:
        await client.aclose()

    assert websites == [
        {
            "id": "w1",
            "name": "kult-archive",
            "domain": "kult.example",
            "shareId": "share-1",
            "createdAt": "2026-11-01T00:00:00Z",
        }
    ]
    assert [r.url.path for r in seen] == ["/api/auth/login", "/api/websites"]


async def test_list_websites_accepts_plain_array() -> None:
    """Umami v2 answers GET /api/websites with a bare array."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"id": "w1", "name": "a", "domain": "a.example"}])

    client, _ = make_client(handler, api_token="key")
    try:
        assert await client.list_websites() == [{"id": "w1", "name": "a", "domain": "a.example"}]
    finally:
        await client.aclose()


async def test_list_websites_follows_pagination() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        pages.append(page)
        if page == 1:
            rows = [{"id": f"w{i}", "name": "n", "domain": "d.example"} for i in range(100)]
        else:
            rows = [{"id": f"w{i}", "name": "n", "domain": "d.example"} for i in range(100, 130)]
        return httpx.Response(200, json={"data": rows, "count": 130, "page": page, "pageSize": 100})

    client, _ = make_client(handler, api_token="key")
    try:
        websites = await client.list_websites()
    finally:
        await client.aclose()

    assert pages == [1, 2]
    assert len(websites) == 130


async def test_relogin_once_after_401() -> None:
    logins: list[str] = []
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            token = f"jwt-{len(logins) + 1}"
            logins.append(token)
            return httpx.Response(200, json={"token": token})
        calls.append(auth_header(request))
        if auth_header(request) == "Bearer jwt-1":
            return httpx.Response(401, json={"error": {"message": "Expired.", "code": "unauthorized", "status": 401}})
        return httpx.Response(200, json={"data": [], "count": 0, "page": 1, "pageSize": 10})

    client, _ = make_client(handler, username="admin", password="secret")
    try:
        assert await client.list_websites() == []
    finally:
        await client.aclose()

    assert logins == ["jwt-1", "jwt-2"]
    assert calls == ["Bearer jwt-1", "Bearer jwt-2"]


async def test_api_token_is_used_without_login() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path != "/api/auth/login"
        assert auth_header(request) == "Bearer umami_key"
        return httpx.Response(200, json={"visitors": 3})

    client, seen = make_client(handler, api_token="umami_key")
    try:
        assert await client.get_active_visitors("w1") == 3
    finally:
        await client.aclose()
    assert len(seen) == 1


async def test_api_token_401_is_not_retried() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid token.", "code": "unauthorized", "status": 401}})

    client, seen = make_client(handler, api_token="bad")
    try:
        with pytest.raises(UmamiError) as excinfo:
            await client.get_active_visitors("w1")
    finally:
        await client.aclose()

    assert excinfo.value.status_code == 401
    assert "Invalid token." in str(excinfo.value)
    assert len(seen) == 1


# --------------------------------------------------------------------------- #
# Websites
# --------------------------------------------------------------------------- #


async def test_create_website_returns_snippet() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/websites"
        assert json.loads(request.content) == {"name": "play-lounge", "domain": "play.example"}
        return httpx.Response(
            200,
            json={
                "id": "0b7c9b4e-1f5e-4c43-a1f1-5a2f5f9d4a11",
                "name": "play-lounge",
                "domain": "play.example",
                "shareId": "sh4re",
            },
        )

    client, _ = make_client(handler, api_token="key")
    try:
        created = await client.create_website("play-lounge", "play.example")
    finally:
        await client.aclose()

    wid = "0b7c9b4e-1f5e-4c43-a1f1-5a2f5f9d4a11"
    assert created["websiteId"] == wid
    assert created["shareId"] == "sh4re"
    assert created["shareUrl"] == f"{BASE}/share/sh4re"
    assert created["script"] == (
        f'<script defer src="{BASE}/script.js" data-website-id="{wid}"></script>'
    )


async def test_create_website_validates_input() -> None:
    client = UmamiClient(BASE, api_token="key")
    try:
        with pytest.raises(UmamiError):
            await client.create_website(" ", "example.com")
    finally:
        await client.aclose()


# --------------------------------------------------------------------------- #
# Analytics
# --------------------------------------------------------------------------- #


async def test_stats_v3_shape() -> None:
    payload = {
        "visitors": 120,
        "pageviews": 340,
        "visits": 150,
        "bounces": 30,
        "totaltime": 4800,
        "comparison": {"visitors": 100, "pageviews": 300, "visits": 130, "bounces": 25, "totaltime": 4000},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/websites/w1/stats"
        assert request.url.params["startAt"].isdigit()
        assert request.url.params["endAt"].isdigit()
        return httpx.Response(200, json=payload)

    client, _ = make_client(handler, api_token="key")
    try:
        stats = await client.get_stats("w1", days=7)
    finally:
        await client.aclose()

    assert stats == {
        "visitors": 120,
        "pageviews": 340,
        "visits": 150,
        "bounces": 30,
        "totaltime": 4800,
        "comparison": {"visitors": 100, "pageviews": 300, "visits": 130, "bounces": 25, "totaltime": 4000},
    }


def test_normalise_stats_handles_v2_shape() -> None:
    stats = normalise_stats(
        {
            "visitors": {"value": 12, "prev": 10},
            "pageviews": {"value": 30, "prev": 25},
            "visits": {"value": 15, "prev": 12},
            "bounces": {"value": 3, "prev": 2},
            "totaltime": {"value": 400, "prev": 300},
        }
    )
    assert stats["visitors"] == 12
    assert stats["comparison"]["visitors"] == 10
    assert stats["totaltime"] == 400


async def test_pageviews_passes_unit_and_timezone() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["unit"] == "hour"
        assert request.url.params["timezone"] == "Asia/Seoul"
        return httpx.Response(
            200,
            json={
                "pageviews": [{"x": "2026-11-29 09:00:00", "y": 4}],
                "sessions": [{"x": "2026-11-29 09:00:00", "y": 2}],
            },
        )

    client, _ = make_client(handler, api_token="key", timezone="Asia/Seoul")
    try:
        series = await client.get_pageviews("w1", days=1, unit="hour")
    finally:
        await client.aclose()

    assert series == {
        "unit": "hour",
        "pageviews": [{"x": "2026-11-29 09:00:00", "y": 4}],
        "sessions": [{"x": "2026-11-29 09:00:00", "y": 2}],
    }


async def test_pageviews_rejects_unknown_unit() -> None:
    client = UmamiClient(BASE, api_token="key")
    try:
        with pytest.raises(UmamiError):
            await client.get_pageviews("w1", unit="week")
    finally:
        await client.aclose()


async def test_metrics_uses_path_on_v3() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["type"] == "path"
        assert request.url.params["limit"] == "5"
        return httpx.Response(
            200,
            json=[{"x": "/", "y": 100, "t": None}, {"x": "/about", "y": 20}],
        )

    client, _ = make_client(handler, api_token="key")
    try:
        rows = await client.get_metrics("w1", metric_type="url", limit=5)
    finally:
        await client.aclose()

    assert rows == [{"x": "/", "y": 100.0}, {"x": "/about", "y": 20.0}]


async def test_metrics_falls_back_to_url_on_v2() -> None:
    types: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        metric = request.url.params["type"]
        types.append(metric)
        if metric == "path":
            return httpx.Response(400, json={"error": {"message": "Invalid metric type.", "code": "bad-request", "status": 400}})
        return httpx.Response(200, json=[{"x": "/", "y": 7}])

    client, _ = make_client(handler, api_token="key")
    try:
        rows = await client.get_metrics("w1", metric_type="url")
    finally:
        await client.aclose()

    assert types == ["path", "url"]
    assert rows == [{"x": "/", "y": 7.0}]


async def test_events_are_aggregated_from_series() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/websites/w1/events/series"
        return httpx.Response(
            200,
            json=[
                {"x": "signup", "t": "2026-11-28", "y": 3},
                {"x": "signup", "t": "2026-11-29", "y": 2},
                {"x": "download", "t": "2026-11-29", "y": 5},
            ],
        )

    client, _ = make_client(handler, api_token="key")
    try:
        events = await client.get_events("w1", days=2)
    finally:
        await client.aclose()

    assert events["totalEvents"] == 10
    assert events["events"] == [{"name": "signup", "count": 5.0}, {"name": "download", "count": 5.0}]
    assert len(events["series"]) == 3


async def test_events_fall_back_to_v2_endpoint() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/events/series"):
            return httpx.Response(404, json={"error": {"message": "Not found.", "code": "not-found", "status": 404}})
        return httpx.Response(200, json=[{"x": "signup", "t": "2026-11-29", "y": 4}])

    client, _ = make_client(handler, api_token="key")
    try:
        events = await client.get_events("w1")
    finally:
        await client.aclose()

    assert paths == ["/api/websites/w1/events/series", "/api/websites/w1/events"]
    assert events["events"] == [{"name": "signup", "count": 4.0}]


async def test_api_error_message_is_preserved() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"code": "not-found", "message": "Website not found.", "status": 404}},
        )

    client, _ = make_client(handler, api_token="key")
    try:
        with pytest.raises(UmamiError) as excinfo:
            await client.get_stats("missing")
    finally:
        await client.aclose()

    error = excinfo.value
    assert error.status_code == 404
    assert error.code == "not-found"
    assert str(error) == "Website not found. (HTTP 404, not-found)"


# --------------------------------------------------------------------------- #
# Date ranges
# --------------------------------------------------------------------------- #


def test_resolve_range_defaults_to_last_days() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    start, end = resolve_range(days=7, tz=timezone.utc, now=now)
    assert end == int(now.timestamp() * 1000)
    assert start == int(datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)


def test_resolve_range_bare_end_date_includes_whole_day() -> None:
    start, end = resolve_range("2026-11-01", "2026-11-03", tz=timezone.utc)
    assert start == int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp() * 1000)
    assert end == int(datetime(2026, 11, 3, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)


def test_resolve_range_accepts_epoch_milliseconds() -> None:
    start, end = resolve_range(1700000000000, 1700086400000, tz=timezone.utc)
    assert (start, end) == (1700000000000, 1700086400000)


def test_resolve_range_rejects_reversed_range() -> None:
    with pytest.raises(UmamiError):
        resolve_range("2026-11-10", "2026-11-01", tz=timezone.utc)


def test_resolve_range_rejects_bad_date() -> None:
    with pytest.raises(UmamiError):
        resolve_range("yesterday", None, tz=timezone.utc)


# --------------------------------------------------------------------------- #
# U-1: input validation, HTML escaping, URL path encoding
# --------------------------------------------------------------------------- #


def test_whitespace_only_api_token_is_rejected() -> None:
    with pytest.raises(UmamiConfigError):
        UmamiClient(BASE, api_token="   ")


async def test_whitespace_api_token_falls_back_to_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank token is normalised away so username/password auth takes over."""
    client = UmamiClient(BASE, api_token="  ", username="admin", password="secret")
    try:
        assert client.api_token is None
        assert client.username == "admin"
    finally:
        await client.aclose()


async def test_from_env_rejects_whitespace_only_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UMAMI_URL", BASE)
    monkeypatch.setenv("UMAMI_API_TOKEN", "   ")
    monkeypatch.delenv("UMAMI_USERNAME", raising=False)
    monkeypatch.delenv("UMAMI_PASSWORD", raising=False)
    with pytest.raises(UmamiConfigError):
        UmamiClient.from_env()


async def test_from_env_strips_token_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UMAMI_URL", BASE)
    monkeypatch.setenv("UMAMI_API_TOKEN", "  umami_key  ")
    client = UmamiClient.from_env()
    try:
        assert client.api_token == "umami_key"
    finally:
        await client.aclose()


@pytest.mark.parametrize("bad", [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True])
def test_timeout_rejects_non_positive_or_non_finite(bad: Any) -> None:
    with pytest.raises(UmamiConfigError):
        UmamiClient(BASE, api_token="key", timeout=bad)


@pytest.mark.parametrize("raw", ["0", "-3", "nan", "inf", "-inf", "nope"])
async def test_from_env_rejects_invalid_timeout(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("UMAMI_URL", BASE)
    monkeypatch.setenv("UMAMI_API_TOKEN", "key")
    monkeypatch.setenv("UMAMI_TIMEOUT", raw)
    with pytest.raises(UmamiConfigError):
        UmamiClient.from_env()


def test_parse_moment_accepts_float_epoch_milliseconds() -> None:
    expected = datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert parse_moment(1735689600000, tz=timezone.utc) == expected
    assert parse_moment(1735689600000.0, tz=timezone.utc) == expected
    assert parse_moment(1735689600500.0, tz=timezone.utc) == datetime(
        2025, 1, 1, 0, 0, 0, 500000, tzinfo=timezone.utc
    )


def test_resolve_range_accepts_float_epoch_milliseconds() -> None:
    start, end = resolve_range(1735689600000.0, 1735776000000.0, tz=timezone.utc)
    assert (start, end) == (1735689600000, 1735776000000)


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), float("-inf")])
def test_parse_moment_rejects_bool_and_non_finite(bad: Any) -> None:
    with pytest.raises(UmamiError):
        parse_moment(bad, tz=timezone.utc)


def test_parse_moment_rejects_out_of_range_epoch() -> None:
    with pytest.raises(UmamiError):
        parse_moment(1.0e250, tz=timezone.utc)


async def test_tracking_snippet_escapes_double_quotes() -> None:
    client = UmamiClient(BASE, api_token="key")
    try:
        snippet = client.tracking_snippet('x" onclick="alert(1)')
        assert 'data-website-id="x&quot; onclick=&quot;alert(1)"' in snippet
        assert 'onclick="alert' not in snippet
    finally:
        await client.aclose()


async def test_tracking_snippet_escapes_angle_brackets() -> None:
    client = UmamiClient(BASE, api_token="key")
    try:
        snippet = client.tracking_snippet('"><script>alert(1)</script>')
        assert "<script>alert" not in snippet
        assert "&lt;script&gt;" in snippet
    finally:
        await client.aclose()


async def test_tracking_snippet_escapes_base_url_quotes() -> None:
    client = UmamiClient('https://umami.test/" onload="x', api_token="key")
    try:
        snippet = client.tracking_snippet("abc")
        assert 'onload="x' not in snippet
    finally:
        await client.aclose()


async def test_site_path_url_encodes_website_id() -> None:
    client = UmamiClient(BASE, api_token="key")
    try:
        assert client._site_path("a/b c", "active") == "/api/websites/a%2Fb%20c/active"
        assert client._site_path("../admin", "stats") == "/api/websites/..%2Fadmin/stats"
    finally:
        await client.aclose()


async def test_website_id_is_encoded_on_the_wire() -> None:
    seen_paths: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path)
        if request.url.path.endswith("/active"):
            return httpx.Response(200, json={"visitors": 3})
        if request.url.path.endswith("/stats"):
            return httpx.Response(200, json={"visitors": 1})
        if request.url.path.endswith("/pageviews"):
            return httpx.Response(200, json={"pageviews": [], "sessions": []})
        if request.url.path.endswith("/metrics"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/events/series"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected path {request.url.path}")

    client, _ = make_client(handler, api_token="key")
    try:
        assert await client.get_active_visitors("a/b c") == 3
        await client.get_stats("../admin")
        await client.get_pageviews("a/b c")
        await client.get_metrics("a/b c")
        await client.get_events("a/b c")
    finally:
        await client.aclose()

    assert any(b"/api/websites/a%2Fb%20c/active" in p for p in seen_paths)
    assert any(b"/api/websites/..%2Fadmin/stats" in p for p in seen_paths)
    assert any(b"/api/websites/a%2Fb%20c/pageviews" in p for p in seen_paths)
    assert any(b"/api/websites/a%2Fb%20c/metrics" in p for p in seen_paths)
    assert any(b"/api/websites/a%2Fb%20c/events/series" in p for p in seen_paths)


# --------------------------------------------------------------------------- #
# U-2: concurrent 401 re-login race & pagination fixes
# --------------------------------------------------------------------------- #


async def test_concurrent_401_relogin_does_not_wipe_refreshed_token() -> None:
    logins = 0
    seen_auths: list[str | None] = []
    first_round_entered = 0
    both_sent_first_token = asyncio.Event()

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal logins, first_round_entered
        if request.url.path == "/api/auth/login":
            logins += 1
            return httpx.Response(200, json={"token": f"jwt-{logins}"})
        auth = auth_header(request)
        seen_auths.append(auth)
        if auth == "Bearer jwt-1":
            first_round_entered += 1
            if first_round_entered == 2:
                both_sent_first_token.set()
            await both_sent_first_token.wait()
            return httpx.Response(401, json={"error": {"message": "Expired"}})
        assert auth == "Bearer jwt-2"
        return httpx.Response(200, json={"visitors": 5})

    class AsyncMockTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await async_handler(request)

    client = UmamiClient(
        BASE,
        username="admin",
        password="secret",
        transport=AsyncMockTransport(),
    )
    try:
        # Seed initial jwt-1 so both concurrent calls start with the expired token.
        await client._ensure_token()
        r1, r2 = await asyncio.gather(
            client.get_active_visitors("w1"),
            client.get_active_visitors("w2"),
        )
    finally:
        await client.aclose()

    assert (r1, r2) == (5, 5)
    assert logins == 2  # initial login + single shared re-login
    assert client._token == "jwt-2"
    assert seen_auths.count("Bearer jwt-1") == 2
    assert seen_auths.count("Bearer jwt-2") == 2


async def test_list_websites_stops_early_on_short_page_without_count() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        pages.append(page)
        rows = [{"id": "w1", "name": "a", "domain": "a.example"}]
        return httpx.Response(200, json={"data": rows, "page": page, "pageSize": 100})

    client, _ = make_client(handler, api_token="key")
    try:
        websites = await client.list_websites()
    finally:
        await client.aclose()

    assert pages == [1]
    assert websites == [{"id": "w1", "name": "a", "domain": "a.example"}]


async def test_get_events_ignores_string_data_container() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/series"):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        return httpx.Response(200, json={"data": "not-a-list"})

    client, _ = make_client(handler, api_token="key")
    try:
        events = await client.get_events("w1")
    finally:
        await client.aclose()

    assert events == {"totalEvents": 0, "events": [], "series": []}


async def test_get_events_paginates_raw_events_until_count() -> None:
    pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/series"):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        page = request.url.params.get("page")
        pages.append(page)
        if page is None:
            rows = [{"eventName": "signup", "createdAt": f"t{i}"} for i in range(20)]
            return httpx.Response(200, json={"data": rows, "count": 45})
        if page == "2":
            assert request.url.params.get("pageSize") == "20"
            rows = [{"eventName": "signup", "createdAt": f"t{i}"} for i in range(20, 40)]
            return httpx.Response(200, json={"data": rows, "count": 45, "page": 2, "pageSize": 20})
        assert page == "3"
        assert request.url.params.get("pageSize") == "20"
        rows = [{"eventName": "purchase", "createdAt": f"t{i}"} for i in range(40, 45)]
        return httpx.Response(200, json={"data": rows, "count": 45, "page": 3, "pageSize": 20})

    client, _ = make_client(handler, api_token="key")
    try:
        events = await client.get_events("w1")
    finally:
        await client.aclose()

    assert pages == [None, "2", "3"]
    assert events["totalEvents"] == 45
    assert events["events"] == [{"name": "signup", "count": 40}, {"name": "purchase", "count": 5}]
    assert "truncated" not in events


async def test_get_events_marks_truncated_when_page_cap_reached() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/series"):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        page = int(request.url.params.get("page", "1"))
        rows = [{"eventName": "click", "createdAt": f"p{page}-{i}"} for i in range(10)]
        return httpx.Response(200, json={"data": rows, "count": 500, "page": page, "pageSize": 10})

    client, _ = make_client(handler, api_token="key")
    try:
        events = await client.get_events("w1")
    finally:
        await client.aclose()

    assert events["totalEvents"] == 200
    assert events["truncated"] is True


# --------------------------------------------------------------------------- #
# U-3: UMAMI_TIMEZONE fallback consistency
# --------------------------------------------------------------------------- #


def test_tz_key_returns_iana_key_or_utc() -> None:
    assert tz_key(ZoneInfo("Asia/Seoul")) == "Asia/Seoul"
    assert tz_key(timezone.utc) == "UTC"
    assert tz_key(timezone(timedelta(hours=9), "KST")) == "UTC"
    assert tz_key(None) == "UTC"


async def test_unset_timezone_falls_back_consistently_to_utc() -> None:
    seen_timezones: list[str | None] = []
    seen_ranges: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timezones.append(request.url.params.get("timezone"))
        seen_ranges.append((request.url.params["startAt"], request.url.params["endAt"]))
        if request.url.path.endswith("/pageviews"):
            return httpx.Response(200, json={"pageviews": [], "sessions": []})
        return httpx.Response(200, json=[])

    client, _ = make_client(handler, api_token="key")
    try:
        assert client.timezone is None
        assert client.tz == timezone.utc
        assert client.timezone_key == "UTC"
        await client.get_pageviews("w1", start_at="2026-11-01", end_at="2026-11-01")
        await client.get_events("w1", start_at="2026-11-01", end_at="2026-11-01")
    finally:
        await client.aclose()

    assert seen_timezones == ["UTC", "UTC"]
    expected_start = str(int(datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000))
    expected_end = str(int(datetime(2026, 11, 1, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000))
    assert seen_ranges == [(expected_start, expected_end), (expected_start, expected_end)]

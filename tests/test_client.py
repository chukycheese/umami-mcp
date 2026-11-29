"""Unit tests for the Umami API client (no network access)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
import pytest

from umami_mcp.client import (
    UmamiClient,
    UmamiConfigError,
    UmamiError,
    normalise_stats,
    resolve_range,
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

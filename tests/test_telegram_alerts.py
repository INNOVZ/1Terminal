"""Unit, integration, security (token redaction), and bottleneck tests for Telegram alerts."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from algotrader.api import portal
from algotrader.application.telegram_alerts import (
    RadarAndWatchlistState,
    TelegramAlertService,
    build_status_digest_message,
    destination_key_for,
    min_spacing_seconds_for,
)
from algotrader.config import Settings
from algotrader.infrastructure.telegram_alerts import TelegramAlertStore

SECRET_TOKEN = "987654321:SUPER_SECRET_BOT_TOKEN_XYZ"


def _make_settings(
    db_path: Path,
    *,
    enabled: bool = True,
    token: str = SECRET_TOKEN,
    chat_id: str = "123456789",
    thread_id: int | None = None,
    include_pbu_active: bool = False,
    include_pbu_staged: bool = False,
    operator_token: str = "op-secret-token-with-at-least-32-chars!!",
) -> Settings:
    return Settings(
        state_db_path=db_path,
        operator_token=SecretStr(operator_token),
        telegram_alerts_enabled=enabled,
        telegram_bot_token=SecretStr(token),
        telegram_chat_id=chat_id,
        telegram_message_thread_id=thread_id,
        telegram_include_pbu_active=include_pbu_active,
        telegram_include_pbu_staged=include_pbu_staged,
        telegram_app_base_url="https://alfaterminal.online",
    )


def _mock_client(
    handler: Any,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_telegram_settings_validation() -> None:
    s = Settings(
        telegram_message_thread_id="",  # type: ignore[arg-type]
        telegram_app_base_url="https://alfaterminal.online/",
    )
    assert s.telegram_message_thread_id is None
    assert s.telegram_app_base_url == "https://alfaterminal.online"

    local = Settings(telegram_app_base_url="http://localhost:3000/")
    assert local.telegram_app_base_url == "http://localhost:3000"

    with pytest.raises(ValueError, match="https://"):
        Settings(telegram_app_base_url="http://evil.example.com")

    with pytest.raises(ValueError, match="credentials"):
        Settings(telegram_app_base_url="https://user:pass@alfaterminal.online")


@pytest.mark.asyncio
async def test_outbox_atomicity_preserves_added_then_removed_across_restart(
    tmp_path: Path,
) -> None:
    db = tmp_path / "telegram_outbox.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sent_bodies: list[dict[str, Any]] = []
    msg_counter = 100

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        nonlocal msg_counter
        msg_counter += 1
        sent_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": msg_counter}})

    current_opps: list[dict[str, Any]] = [{"symbol": "BTCUSDT", "direction": "long", "score": 82}]

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState(
            radar_status="current",
            is_manual_scanning=False,
            opportunities=list(current_opps),
            watchlist_payload=None,
        )

    store1 = TelegramAlertStore(db)
    settings = _make_settings(db)
    svc1 = TelegramAlertService(
        settings,
        store1,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    # 1. First boot seeds silently (0 outbox rows, 0 sends).
    svc1.notify_radar_and_watchlist()
    await svc1._evaluate_dirty_feeds()
    assert store1.list_outbox(svc1.destination_key) == []

    # 2. ETHUSDT added, then ETHUSDT removed BEFORE any HTTP drain (simulates outage/restart).
    now += timedelta(minutes=1)
    current_opps.append(
        {
            "symbol": "ETHUSDT",
            "direction": "long",
            "setup_label": "VCP_COMPRESSION_LONG",
            "score": 88.4,
            "suggested_entry": 3100.5,
            "suggested_stop": 2950.0,
            "suggested_targets": [3400.0],
        }
    )
    svc1.notify_radar()
    await svc1._evaluate_dirty_feeds()

    now += timedelta(minutes=1)
    current_opps[:] = [{"symbol": "BTCUSDT", "direction": "long", "score": 82}]
    svc1.notify_radar()
    await svc1._evaluate_dirty_feeds()

    pending_before_restart = store1.list_outbox(svc1.destination_key, status="pending")
    assert [m.event_type for m in pending_before_restart] == ["added", "removed"]
    await svc1.stop()

    # 3. Fresh store + service after simulated container restart drains BOTH transitions and records message_id.
    store2 = TelegramAlertStore(db)
    svc2 = TelegramAlertService(
        settings,
        store2,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )
    now += timedelta(seconds=5)
    delivered = await svc2.drain_due_outbox()
    assert delivered == 1  # spacing 1.1s pauses before 2nd send without sleeping inside _send_lock
    now += timedelta(seconds=2)
    delivered += await svc2.drain_due_outbox()
    assert delivered == 2
    assert len(sent_bodies) == 2
    assert "ETHUSDT · LONG" in sent_bodies[0]["text"]
    assert "5/5 Live Radar" in sent_bodies[0]["text"]
    assert "VCP Compression Long" in sent_bodies[0]["text"]
    assert sent_bodies[0]["reply_markup"]["inline_keyboard"][0][0]["url"] == (
        "https://alfaterminal.online/?symbol=ETHUSDT"
    )
    assert "ETHUSDT · LONG" in sent_bodies[1]["text"]
    assert "Removed" in sent_bodies[1]["text"]

    sent_rows = store2.list_outbox(svc2.destination_key, status="sent")
    assert [r.telegram_message_id for r in sent_rows] == [101, 102]
    await svc2.stop()


@pytest.mark.asyncio
async def test_destination_scoping_prevents_cross_chat_replay(tmp_path: Path) -> None:
    db = tmp_path / "telegram_dest.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sent_chats: list[tuple[str, int | None]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_chats.append((str(body["chat_id"]), body.get("message_thread_id")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 55}})

    opps = [{"symbol": "BTCUSDT", "direction": "long"}]

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState(
            radar_status="current",
            is_manual_scanning=False,
            opportunities=list(opps),
            watchlist_payload=None,
        )

    store = TelegramAlertStore(db)
    svc_a = TelegramAlertService(
        _make_settings(db, chat_id="11111"),
        store,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )
    svc_a.notify_radar()
    await svc_a._evaluate_dirty_feeds()
    opps.append({"symbol": "SOLUSDT", "direction": "long"})
    svc_a.notify_radar()
    await svc_a._evaluate_dirty_feeds()
    assert len(store.list_outbox(destination_key_for("11111", None), status="pending")) == 1

    # Switch to a different group + topic: must seed silently and NEVER drain Chat A's pending outbox!
    svc_b = TelegramAlertService(
        _make_settings(db, chat_id="-10022222", thread_id=42),
        store,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )
    svc_b.notify_radar()
    delivered_b = await svc_b.process_once()
    assert delivered_b == 0
    assert sent_chats == []
    assert store.list_outbox(destination_key_for("-10022222", 42), status="pending") == []

    # Subsequent change on Chat B sends with Chat B's chat_id & thread_id only.
    opps.append({"symbol": "AVAXUSDT", "direction": "long"})
    svc_b.notify_radar()
    now += timedelta(seconds=5)
    delivered_b2 = await svc_b.process_once()
    assert delivered_b2 == 1
    assert sent_chats == [("-10022222", 42)]


@pytest.mark.asyncio
async def test_watchlist_graduation_suppression_outcome_enrichment_burst_and_html_escape(
    tmp_path: Path,
) -> None:
    db = tmp_path / "telegram_wl.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sent: list[dict[str, Any]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})

    state_holder: dict[str, Any] = {
        "status": "current",
        "manual": False,
        "opps": [],
        "wl": {
            "watchlist": [
                {
                    "episode_id": "ep-grad",
                    "symbol": "SOLUSDT",
                    "direction": "long",
                    "setup_label": "COIL_<script>&1",
                    "score": 81.0,
                    "entry_price": 150.0,
                    "stop_price": 140.0,
                    "target_1": 175.0,
                },
                {
                    "episode_id": "ep-hit",
                    "symbol": "LINKUSDT",
                    "direction": "long",
                    "setup_label": "VCP",
                    "score": 77.0,
                },
            ],
            "resolved": [],
        },
    }

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState(
            radar_status=state_holder["status"],
            is_manual_scanning=state_holder["manual"],
            opportunities=state_holder["opps"],
            watchlist_payload=state_holder["wl"],
        )

    svc = TelegramAlertService(
        _make_settings(db),
        TelegramAlertStore(db),
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    # Seed silently
    svc.notify_radar_and_watchlist()
    assert await svc.process_once() == 0

    # Degraded Radar holds both Radar & Watchlist (zero alerts)
    state_holder["status"] = "scan_failed"
    state_holder["wl"] = {"watchlist": [], "resolved": []}
    svc.notify_radar_and_watchlist()
    assert await svc.process_once() == 0

    # Recover: SOLUSDT graduates from Watchlist -> Radar; LINKUSDT hits TARGET_REACHED; ADAUSDT added with HTML chars
    now += timedelta(minutes=1)
    state_holder["status"] = "current"
    state_holder["opps"] = [
        {"symbol": "SOLUSDT", "direction": "long", "setup_label": "BREAKOUT_<test>&1", "score": 90.0}
    ]
    state_holder["wl"] = {
        "watchlist": [
            {
                "episode_id": "ep-ada",
                "symbol": "ADAUSDT",
                "direction": "long",
                "setup_label": "BASE_<tag>&co",
                "score": 79.5,
            }
        ],
        "resolved": [
            {
                "episode_id": "ep-hit",
                "symbol": "LINKUSDT",
                "direction": "long",
                "status": "TARGET_REACHED",
                "resolved_return_pct": 8.45,
            }
        ],
    }
    svc.notify_radar_and_watchlist()
    delivered = 0
    for _ in range(3):
        delivered += await svc.process_once()
        now += timedelta(seconds=2)
    assert delivered == 3
    # 1: Radar SOLUSDT added (escaped HTML + inline chart button)
    assert "SOLUSDT · LONG" in sent[0]["text"]
    assert "5/5 Live Radar" in sent[0]["text"]
    assert "&lt;test&gt;&amp;1" in sent[0]["text"]
    assert sent[0]["reply_markup"]["inline_keyboard"][0][0]["url"].endswith("/?symbol=SOLUSDT")
    # 2: Watchlist ADAUSDT added (exact watchlistEpisode button + escaped HTML)
    assert "ADAUSDT · LONG" in sent[1]["text"]
    assert "48h Watchlist" in sent[1]["text"]
    assert "?watchlistEpisode=ep-ada" in sent[1]["reply_markup"]["inline_keyboard"][0][0]["url"]
    assert "&lt;tag&gt;&amp;co" in sent[1]["text"]
    # 3: Watchlist LINKUSDT removed with TARGET REACHED (+8.45%); SOLUSDT removal SUPPRESSED!
    assert "LINKUSDT · LONG" in sent[2]["text"]
    assert "TARGET REACHED" in sent[2]["text"]
    assert "+8.45%" in sent[2]["text"]
    assert not any("SOLUSDT" in msg["text"] and "48h Watchlist" in msg["text"] for msg in sent)

    # Burst >3 Radar additions coalesce into 1 summary message
    now += timedelta(minutes=1)
    state_holder["opps"] = [
        {"symbol": s, "direction": "long"}
        for s in ("SOLUSDT", "AAVEUSDT", "ARBUSDT", "AVAXUSDT", "DOGEUSDT")
    ]
    svc.notify_radar()
    assert await svc.process_once() == 1
    assert "+4 Added · 5/5 Live Radar" in sent[-1]["text"]
    assert "AAVEUSDT" in sent[-1]["text"] and "DOGEUSDT" in sent[-1]["text"]


@pytest.mark.asyncio
async def test_pbu_shadow_research_label_stage_keying_and_disabled_reset(tmp_path: Path) -> None:
    db = tmp_path / "telegram_pbu.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sent: list[dict[str, Any]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})

    pbu_payload: dict[str, Any] = {
        "enabled": True,
        "policy_version": "pbu-v4.1",
        "latest_cycle": {"status": "ok", "policy_version": "pbu-v4.1", "evaluated_at": now.isoformat()},
        "active": [],
        "resolved": [],
        "early_watch": [],
        "staging": [],
        "watchlist_stages": [
            {
                "symbol": "MEMEUSDT",
                "stage": "early_watch",
                "observed_at": (now - timedelta(minutes=5)).isoformat(),
                "expires_at": (now + timedelta(minutes=60)).isoformat(),
            }
        ],
    }

    async def _pbu_provider() -> dict[str, Any]:
        return pbu_payload

    svc = TelegramAlertService(
        _make_settings(db, include_pbu_active=True, include_pbu_staged=True),
        TelegramAlertStore(db),
        pbu_provider=_pbu_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    # Seed silently
    svc.notify_pbu()
    assert await svc.process_once() == 0

    # MEMEUSDT promotes early_watch -> exhaustion_staging: ZERO alerts!
    now += timedelta(minutes=5)
    pbu_payload["watchlist_stages"] = [
        {
            "symbol": "MEMEUSDT",
            "stage": "exhaustion_staging",
            "observed_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(minutes=60)).isoformat(),
        }
    ]
    svc.notify_pbu()
    assert await svc.process_once() == 0

    # MEMEUSDT graduates from staged -> active: ONLY 1 active [Shadow Research] alert (no staged removal!)
    now += timedelta(minutes=5)
    pbu_payload["watchlist_stages"] = []
    pbu_payload["active"] = [
        {
            "episode_id": "pbu-ep-1",
            "symbol": "MEMEUSDT",
            "direction": "short",
            "shadow_only": True,
            "state": "watching",
            "track": "fast_blowoff_failure",
            "entry_price": 0.42,
            "stop_price": 0.48,
            "target_price": 0.31,
        }
    ]
    svc.notify_pbu()
    assert await svc.process_once() == 1
    assert "Shadow Research" in sent[-1]["text"]
    assert "MEMEUSDT · SHORT" in sent[-1]["text"]
    assert "?pbuEpisode=pbu-ep-1" in sent[-1]["reply_markup"]["inline_keyboard"][0][0]["url"]
    assert not any("PBU Staged" in msg["text"] for msg in sent)

    # PBU disabled clears baselines silently -> re-enabling re-baselines silently with 0 alerts
    now += timedelta(minutes=5)
    pbu_payload["enabled"] = False
    svc.notify_pbu()
    assert await svc.process_once() == 0
    pbu_payload["enabled"] = True
    svc.notify_pbu()
    assert await svc.process_once() == 0


@pytest.mark.asyncio
async def test_per_destination_rate_limit_and_persisted_full_retry_after(tmp_path: Path) -> None:
    assert min_spacing_seconds_for("12345") == pytest.approx(1.1)
    assert min_spacing_seconds_for("-100999") == pytest.approx(3.1)

    db = tmp_path / "telegram_rl.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    slept: list[float] = []
    call_count = 0

    def _rl_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Return retry_after > 15s (45s) — must honor FULL 45s and persist!
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 45}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

    async def _fake_sleep(secs: float) -> None:
        nonlocal now
        slept.append(secs)
        now += timedelta(seconds=secs)

    opps = [{"symbol": "BTCUSDT", "direction": "long"}]

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState("current", False, list(opps), None)

    store = TelegramAlertStore(db)
    settings = _make_settings(db, chat_id="-100999")
    svc = TelegramAlertService(
        settings,
        store,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_rl_transport),
        now_fn=lambda: now,
        sleep_fn=_fake_sleep,
    )
    svc.notify_radar()
    await svc.process_once()
    opps.append({"symbol": "ETHUSDT", "direction": "long"})
    svc.notify_radar()
    assert await svc.process_once() == 0  # hit 429

    # Persisted next_eligible_send_at must be >= now + 45s (full retry_after, NOT truncated to 15s!)
    persisted = store.get_next_eligible_send_at(svc.destination_key)
    assert persisted is not None
    assert (persisted - now).total_seconds() >= 44.5

    # Restarted service's send_test_message shares the same rate limiter and returns fixed error_code="rate_limited"
    svc_restarted = TelegramAlertService(
        settings,
        TelegramAlertStore(db),
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_rl_transport),
        now_fn=lambda: now,
        sleep_fn=_fake_sleep,
    )
    test_res = await svc_restarted.send_test_message()
    assert test_res.ok is False
    assert test_res.error_code == "rate_limited"
    assert call_count == 1  # did NOT bypass rate limiter

    # Once 45s passes, restarted service delivers the pending outbox message cleanly
    now += timedelta(seconds=46)
    assert await svc_restarted.drain_due_outbox() == 1
    assert call_count == 2


@pytest.mark.asyncio
async def test_token_redacted_across_success_timeout_429_401_and_500_logs_and_responses(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "telegram_redact.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    httpcore_h11_logger = logging.getLogger("httpcore.http11")
    httpcore_conn_logger = logging.getLogger("httpcore.connection")

    outcomes = ["ok", "timeout", "429", "401", "500"]
    idx = 0

    def _transport(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        mode = outcomes[idx]
        idx += 1
        # Simulate httpx INFO + httpcore.* child-logger DEBUG output containing the full URL with bot token!
        httpx_logger.info('HTTP Request: %s %s "HTTP/1.1 200 OK"', request.method, request.url)
        httpcore_logger.debug("send_request_headers url=%s", str(request.url))
        httpcore_h11_logger.debug("send_request_headers.started request=%s", str(request.url))
        httpcore_conn_logger.debug("handle_async_request.started request=%s", str(request.url))
        if mode == "ok":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if mode == "timeout":
            raise httpx.ReadTimeout(f"timed out requesting {request.url}")
        if mode == "429":
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 20}})
        if mode == "401":
            return httpx.Response(401, json={"ok": False, "description": f"Unauthorized {SECRET_TOKEN}"})
        return httpx.Response(500, json={"ok": False, "description": f"Internal error {SECRET_TOKEN}"})

    caplog.set_level(logging.DEBUG)
    svc = TelegramAlertService(
        _make_settings(db),
        TelegramAlertStore(db),
        http_client=_mock_client(_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    results = []
    for _ in outcomes:
        res = await svc.send_test_message()
        results.append(res)
        now += timedelta(seconds=60)  # advance past cooldown & backoff

    assert results[0].ok is True and results[0].error_code is None
    assert results[1].ok is False and results[1].error_code == "timeout"
    assert results[2].ok is False and results[2].error_code == "rate_limited"
    assert results[3].ok is False and results[3].error_code == "unauthorized_bot_token"
    assert results[4].ok is False and results[4].error_code == "server_error"

    # Secret token MUST NOT appear in ANY log record or any response payload!
    for record in caplog.records:
        assert SECRET_TOKEN not in record.getMessage()
        assert SECRET_TOKEN not in str(record.msg)
        assert SECRET_TOKEN not in str(record.args)
    for res in results:
        assert SECRET_TOKEN not in repr(res)


@pytest.mark.asyncio
async def test_bottleneck_slow_telegram_never_blocks_producer_signals_or_pbu_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "telegram_bottleneck.sqlite3"

    async def _slow_send(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1.5)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    svc = TelegramAlertService(
        _make_settings(db),
        TelegramAlertStore(db),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_slow_send)),
    )
    svc.start()
    try:
        t0 = time.perf_counter()
        svc.notify_radar_and_watchlist()
        svc.notify_watchlist()
        svc.notify_pbu()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 10.0, f"Producer signals must stay <10ms, took {elapsed_ms:.2f}ms"
    finally:
        await svc.stop()

    # Verify _run_pbu_watch_cycle signals notify_pbu WITHOUT calling service.snapshot()
    snapshot_called = False
    pbu_signaled = False

    class _FakePbuService:
        async def run_cycle(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "ok"}

        def snapshot(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal snapshot_called
            snapshot_called = True
            return {}

    class _FakeRuntime:
        settings = Settings(state_db_path=db, post_blowoff_unwind_watch_enabled=True)
        futures_market = object()

    async def _fake_runtime() -> Any:
        return _FakeRuntime()

    monkeypatch.setattr(portal, "get_portal_runtime", _fake_runtime)
    monkeypatch.setattr(portal, "_get_pbu_watch_service", lambda _rt=None: _FakePbuService())

    def _record_signal() -> None:
        nonlocal pbu_signaled
        pbu_signaled = True

    monkeypatch.setattr(portal, "_signal_telegram_pbu", _record_signal)
    result = await portal._run_pbu_watch_cycle()
    assert result["status"] == "ok"
    assert pbu_signaled is True
    assert snapshot_called is False


@pytest.mark.asyncio
async def test_operator_telegram_test_endpoint_enforces_auth_and_returns_fixed_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "telegram_endpoint.sqlite3"
    op_token = "op-secret-token-with-at-least-32-chars!!"
    monkeypatch.setenv("ATLAS_OPERATOR_TOKEN", op_token)
    settings = _make_settings(db, operator_token=op_token)

    class _FakeRuntime:
        def __init__(self) -> None:
            self.settings = settings

    svc = TelegramAlertService(
        settings,
        TelegramAlertStore(db),
        http_client=_mock_client(
            lambda _req: httpx.Response(200, json={"ok": True, "result": {"message_id": 999}})
        ),
    )
    monkeypatch.setattr(portal, "_shared_runtime", _FakeRuntime())
    monkeypatch.setattr(portal, "_telegram_alert_service", svc)

    # Missing/wrong auth rejected with 401
    with pytest.raises(HTTPException) as exc_info:
        await portal.trigger_telegram_test_alert(authorization=None)
    assert exc_info.value.status_code == 401

    # Valid operator auth succeeds
    ok_resp = await portal.trigger_telegram_test_alert(authorization=f"Bearer {op_token}")
    assert ok_resp == {"ok": True, "configured": True, "message_id": 999, "error_code": None}

    # Immediate repeat hits 10s cooldown with fixed error code
    cool_resp = await portal.trigger_telegram_test_alert(authorization=f"Bearer {op_token}")
    assert cool_resp == {
        "ok": False,
        "configured": True,
        "message_id": None,
        "error_code": "rate_limited",
    }


@pytest.mark.asyncio
async def test_auto_watchlist_independent_refresh_signals_worker_and_permanent_4xx_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "telegram_aw_hook.sqlite3"
    wl_signals = 0

    class _FakeAutoWatch:
        def __init__(self, fail: bool = False) -> None:
            self.fail = fail

        def refresh_due(self) -> bool:
            return True

        async def refresh_and_evaluate(self, *_args: Any, **_kwargs: Any) -> None:
            if self.fail:
                raise RuntimeError("binance timeout")

        def build_response(self, **_kwargs: Any) -> dict[str, Any]:
            return {"watchlist": [], "active": [], "resolved": []}

    class _FakeFutures:
        async def instruments(self) -> list[str]:
            return ["BTCUSDT"]

    class _FakeRuntime:
        settings = Settings(state_db_path=db)
        futures_market = _FakeFutures()

    async def _fake_runtime() -> Any:
        return _FakeRuntime()

    def _bump_wl() -> None:
        nonlocal wl_signals
        wl_signals += 1

    monkeypatch.setattr(portal, "get_portal_runtime", _fake_runtime)
    monkeypatch.setattr(portal, "_cached_instruments", ["BTCUSDT"])
    monkeypatch.setattr(portal, "_signal_telegram_watchlist", _bump_wl)

    # Successful refresh triggers _signal_telegram_watchlist
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda _rt=None: _FakeAutoWatch(False))
    res_ok = await portal.get_auto_watchlist(refresh=False, days=7)
    assert "refresh_warning" not in res_ok
    assert wl_signals == 1

    # Failed refresh does NOT trigger _signal_telegram_watchlist
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda _rt=None: _FakeAutoWatch(True))
    res_fail = await portal.get_auto_watchlist(refresh=False, days=7)
    assert "refresh_warning" in res_fail
    assert wl_signals == 1

    # Permanent 404 marks outbox failed_permanent (stops retrying) and prune cleans >14d rows
    store = TelegramAlertStore(db)
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    opps = [{"symbol": "BTCUSDT", "direction": "long"}]

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState("current", False, list(opps), None)

    svc = TelegramAlertService(
        _make_settings(db),
        store,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(
            lambda _req: httpx.Response(404, json={"ok": False, "description": "chat not found"})
        ),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )
    svc.notify_radar()
    await svc.process_once()
    opps.append({"symbol": "SOLUSDT", "direction": "long"})
    svc.notify_radar()
    assert await svc.process_once() == 0
    failed_rows = store.list_outbox(svc.destination_key, status="failed_permanent")
    assert len(failed_rows) == 1
    assert failed_rows[0].last_error_code == "chat_not_found"
    # Second drain does NOT retry permanent failures
    assert await svc.drain_due_outbox() == 0
    # Prune >14d deletes old terminal rows cleanly
    pruned = store.prune_history(now=now + timedelta(days=15), retention_days=14)
    assert pruned == 1


@pytest.mark.asyncio
async def test_manual_scan_deferral_and_strict_fifo_nonblocking_backoff(tmp_path: Path) -> None:
    db = tmp_path / "telegram_fifo_defer.sqlite3"
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    delivered_texts: list[str] = []
    send_calls = 0

    def _transport(request: httpx.Request) -> httpx.Response:
        nonlocal send_calls
        send_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        if send_calls == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 45}})
        delivered_texts.append(body["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 800 + send_calls}})

    state_holder: dict[str, Any] = {
        "manual": True,
        "opps": [{"symbol": "BTCUSDT", "direction": "long"}],
    }

    async def _provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState(
            radar_status="current",
            is_manual_scanning=state_holder["manual"],
            opportunities=list(state_holder["opps"]),
            watchlist_payload=None,
        )

    store = TelegramAlertStore(db)
    svc = TelegramAlertService(
        _make_settings(db),
        store,
        radar_watchlist_provider=_provider,
        http_client=_mock_client(_transport),
        now_fn=lambda: now,
    )

    # 1. Signal during active manual scan defers WITHOUT dropping _dirty_radar flag
    svc.notify_radar()
    deferred = await svc._evaluate_dirty_feeds()
    assert deferred is True
    assert svc._dirty_radar is True
    assert store.get_baseline(svc.destination_key, "radar") is None

    # Once manual scan completes, the preserved dirty flag seeds baseline cleanly
    state_holder["manual"] = False
    deferred2 = await svc._evaluate_dirty_feeds()
    assert deferred2 is False
    assert svc._dirty_radar is False
    assert store.get_baseline(svc.destination_key, "radar") is not None

    # 2. ETHUSDT added hits 429 retry_after=45s; 5s later ETHUSDT removed is committed to SQLite immediately!
    now += timedelta(seconds=5)
    state_holder["opps"] = [{"symbol": "BTCUSDT", "direction": "long"}, {"symbol": "ETHUSDT", "direction": "long"}]
    svc.notify_radar()
    assert await svc.process_once() == 0  # msg_1 hits 429

    now += timedelta(seconds=5)
    state_holder["opps"] = [{"symbol": "BTCUSDT", "direction": "long"}]
    svc.notify_radar()
    assert await svc.process_once() == 0  # msg_2 persisted to outbox, NOT sent ahead of msg_1!

    pending = store.list_outbox(svc.destination_key, status="pending")
    assert [m.event_type for m in pending] == ["added", "removed"]

    # send_test_message must return rate_limited immediately (<20ms) without blocking on _send_lock
    t0 = time.perf_counter()
    test_res = await svc.send_test_message()
    assert (time.perf_counter() - t0) * 1000.0 < 20.0
    assert test_res.ok is False and test_res.error_code == "rate_limited"

    # Once 45s backoff expires, strict FIFO delivers "added" BEFORE "removed"!
    now += timedelta(seconds=42)
    assert await svc.drain_due_outbox() == 1
    assert "ETHUSDT · LONG" in delivered_texts[0] and "Removed" not in delivered_texts[0]
    now += timedelta(seconds=2)
    assert await svc.drain_due_outbox() == 1
    assert "ETHUSDT · LONG" in delivered_texts[1] and "Removed" in delivered_texts[1]


@pytest.mark.asyncio
async def test_4h_status_digest_alignment_dedup_silent_flag_and_migration(tmp_path: Path) -> None:
    import sqlite3

    # Interval validation: must divide 24 evenly
    with pytest.raises(ValueError, match="divide evenly"):
        Settings(telegram_status_digest_interval_hours=5)

    # Simulate legacy DB missing the `silent` column on telegram_alert_outbox -> must migrate cleanly
    db = tmp_path / "telegram_digest.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE telegram_alert_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            destination_key TEXT NOT NULL,
            feed TEXT NOT NULL,
            event_type TEXT NOT NULL,
            dedupe_key TEXT NOT NULL,
            html_text TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL,
            telegram_message_id INTEGER,
            last_error_code TEXT,
            created_at TEXT NOT NULL,
            sent_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    sent_payloads: list[dict[str, Any]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 900 + len(sent_payloads)}})

    now = datetime(2026, 12, 10, 5, 1, tzinfo=UTC)  # non-4h boundary (05:01 UTC)
    opps = [{"symbol": "BTCUSDT", "direction": "long", "score": 85.0, "suggested_entry": 95000.0, "suggested_targets": [102000.0]}]
    wl_payload: dict[str, Any] = {
        "watchlist": [
            {
                "episode_id": "ep-1",
                "symbol": "CTUSDT",
                "direction": "short",
                "score": 84.0,
                "current_return_pct": 3.4,
                "target_1": 0.09947,
            }
        ],
        "resolved": [],
    }
    pbu_payload: dict[str, Any] = {
        "enabled": True,
        "active": [
            {
                "episode_id": "pbu-1",
                "symbol": "MEMEUSDT",
                "direction": "short",
                "shadow_only": True,
                "state": "watching",
                "entry_price": 0.42,
                "unrealized_r": 0.65,
            }
        ],
        "resolved": [],
    }

    async def _rw_provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState("current", False, list(opps), wl_payload)

    async def _pbu_provider() -> dict[str, Any]:
        return pbu_payload

    st2_payload: dict[str, Any] = {
        "active": [
            {
                "episode_id": "ranked-st2-observer-v2:rs6:62445:ARXUSDT",
                "symbol": "ARXUSDT",
                "direction": "long",
                "status": "ACTIVE",
                "expires_at": "2026-12-11T08:01:00+00:00",
                "entry_price": 0.2077,
                "stop_price": 0.1972,
                "target_price": 0.2234,
                "rs6_pp": 9.09,
                "return_6h_pct": 7.28,
                "current_return_pct": 2.15,
            }
        ],
        "resolved": [],
    }

    async def _st2_provider() -> dict[str, Any]:
        return st2_payload

    settings = Settings(
        state_db_path=db,
        telegram_alerts_enabled=True,
        telegram_bot_token=SecretStr(SECRET_TOKEN),
        telegram_chat_id="-1005631960785",
        telegram_status_digest_enabled=True,
        telegram_status_digest_interval_hours=4,
        telegram_status_digest_silent=True,
    )
    store = TelegramAlertStore(db)
    svc = TelegramAlertService(
        settings,
        store,
        radar_watchlist_provider=_rw_provider,
        pbu_provider=_pbu_provider,
        st2_provider=_st2_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
    )

    # At 05:01 UTC (not a 4H boundary): seeds baselines silently, sends ZERO digest
    svc.notify_radar_and_watchlist()
    assert await svc.process_once() == 0
    assert sent_payloads == []

    # At 08:01 UTC (4H boundary, unchanged membership): sends exactly ONE silent 4H digest!
    now = datetime(2026, 12, 10, 8, 1, tzinfo=UTC)
    svc.notify_radar_and_watchlist()
    assert await svc.process_once() == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0].get("disable_notification") is True
    digest_text = sent_payloads[0]["text"]
    digest_buttons = [
        btn["url"]
        for row in sent_payloads[0]["reply_markup"]["inline_keyboard"]
        for btn in row
    ]
    assert "ALFA TERMINAL · 4H DIGEST" in digest_text
    assert "2026-12-10 08:01 UTC" in digest_text
    assert "<pre>" in digest_text and "<blockquote>" not in digest_text
    assert "5/5 LIVE RADAR (1)" in digest_text
    assert "L BTC" in digest_text
    assert "48H WATCHLIST (1)" in digest_text
    assert "CT" in digest_text and "+3.40%" in digest_text
    assert "SHORT" in digest_text
    # By default (telegram_include_pbu_active=True, telegram_include_st2=True), both appear in digest
    assert "ST2 MOMENTUM · BETA (1)" in digest_text
    assert "L ARX" in digest_text and "+2.15%" in digest_text
    assert "PBU SHORTS · SHADOW (1)" in digest_text
    assert "S MEME" in digest_text and "+0.65R" in digest_text
    assert "https://alfaterminal.online/" in digest_buttons
    assert "https://alfaterminal.online/watchlist" in digest_buttons
    assert "https://alfaterminal.online/watchlist?tab=st2" in digest_buttons
    assert "https://alfaterminal.online/watchlist?tab=shadow" in digest_buttons

    # 08:16 UTC (same 4H bucket, e.g. 15m Scout or restart): ZERO duplicate digest!
    now = datetime(2026, 12, 10, 8, 16, tzinfo=UTC)
    svc_restarted = TelegramAlertService(
        settings,
        TelegramAlertStore(db),
        radar_watchlist_provider=_rw_provider,
        pbu_provider=_pbu_provider,
        st2_provider=_st2_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
    )
    svc_restarted.notify_radar_and_watchlist()
    assert await svc_restarted.process_once() == 0
    assert len(sent_payloads) == 1

    # Event-driven add at 09:01 UTC still fires immediately with normal sound (no disable_notification)
    now = datetime(2026, 12, 10, 9, 1, tzinfo=UTC)
    opps.append({"symbol": "ETHUSDT", "direction": "long", "score": 88.0})
    svc_restarted.notify_radar_and_watchlist()
    assert await svc_restarted.process_once() == 1
    assert len(sent_payloads) == 2
    assert "disable_notification" not in sent_payloads[1]
    assert "ETHUSDT · LONG" in sent_payloads[1]["text"] and "5/5 Live Radar" in sent_payloads[1]["text"]

    # Next 4H boundary at 12:01 UTC fires the next silent 4H digest!
    now = datetime(2026, 12, 10, 12, 1, tzinfo=UTC)
    svc_restarted.notify_radar_and_watchlist()
    assert await svc_restarted.process_once() == 1
    assert len(sent_payloads) == 3
    assert sent_payloads[2].get("disable_notification") is True
    assert "ALFA TERMINAL · 4H DIGEST" in sent_payloads[2]["text"]
    assert "2026-12-10 12:01 UTC" in sent_payloads[2]["text"]


@pytest.mark.asyncio
async def test_watchlist_breakout_breakdown_trigger_alerts_legacy_upgrade_and_15m_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    db = tmp_path / "telegram_triggers.sqlite3"
    now = datetime(2026, 12, 10, 7, 16, tzinfo=UTC)
    sent: list[dict[str, Any]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 500 + len(sent)}})

    store = TelegramAlertStore(db)
    settings = _make_settings(db)
    dest = destination_key_for(settings.telegram_chat_id, settings.telegram_message_thread_id)

    # 1. Seed a legacy baseline WITHOUT `breakout_touched` (simulates existing prod DB before upgrade).
    store.commit_feed_snapshot(
        dest,
        "watchlist",
        {
            "LEGACYUSDT:long": {
                "symbol": "LEGACYUSDT",
                "direction": "LONG",
                "episode_id": "ep-legacy",
                "entry": "1.000",
                "stop": "0.950",
                "t1": "1.100",
            },
            "RENDERUSDT:long": {
                "symbol": "RENDERUSDT",
                "direction": "LONG",
                "episode_id": "ep-render",
                "entry": "1.106",
                "trigger": "1.132",
                "stop": "1.036",
                "t1": "1.201",
                "breakout_touched": False,
            },
            "CTUSDT:short": {
                "symbol": "CTUSDT",
                "direction": "SHORT",
                "episode_id": "ep-ct",
                "entry": "0.1471",
                "trigger": "0.1352",
                "stop": "0.1596",
                "t1": "0.1265",
                "breakout_touched": False,
            },
        },
        lambda _p, _c: [],
        now=now,
    )

    wl_rows: list[dict[str, Any]] = [
        {
            "episode_id": "ep-legacy",
            "symbol": "LEGACYUSDT",
            "direction": "long",
            "score": 80.0,
            "entry_price": 1.0,
            "trigger_price": 1.02,
            "stop_price": 0.95,
            "target_1": 1.1,
            "last_price": 1.05,
            "current_return_pct": 5.0,
            "breakout_touched": True,  # Already broken out prior to upgrade -> must NOT alert!
        },
        {
            "episode_id": "ep-render",
            "symbol": "RENDERUSDT",
            "direction": "long",
            "score": 92.5,
            "entry_price": 1.106,
            "trigger_price": 1.132,
            "stop_price": 1.036,
            "target_1": 1.201,
            "last_price": 1.135,
            "current_return_pct": 1.07,
            "breakout_touched": True,  # False -> True LONG breakout!
        },
        {
            "episode_id": "ep-ct",
            "symbol": "CTUSDT",
            "direction": "short",
            "score": 88.0,
            "entry_price": 0.1471,
            "trigger_price": 0.1352,
            "stop_price": 0.1596,
            "target_1": 0.1265,
            "last_price": 0.1345,
            "current_return_pct": 3.85,
            "breakout_touched": True,  # False -> True SHORT breakdown!
        },
    ]

    async def _rw_provider() -> RadarAndWatchlistState:
        return RadarAndWatchlistState("current", False, [], {"watchlist": wl_rows, "resolved": []})

    svc = TelegramAlertService(
        settings,
        store,
        radar_watchlist_provider=_rw_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    svc.notify_watchlist()
    assert await svc.process_once() == 1  # spacing pauses before 2nd
    now += timedelta(seconds=2)
    assert await svc.drain_due_outbox() == 1
    assert len(sent) == 2
    assert any(
        "RENDERUSDT · LONG BREAKOUT" in m["text"]
        and "1.132" in m["text"]
        and "1.135" in m["text"]
        and "?watchlistEpisode=ep-render" in m["reply_markup"]["inline_keyboard"][0][0]["url"]
        for m in sent
    )
    assert any(
        "CTUSDT · SHORT BREAKDOWN" in m["text"]
        and "0.1352" in m["text"]
        and "0.1345" in m["text"]
        and "?watchlistEpisode=ep-ct" in m["reply_markup"]["inline_keyboard"][0][0]["url"]
        for m in sent
    )
    assert not any("LEGACYUSDT" in m["text"] for m in sent)

    # 2. Subsequent 15m ticks with unchanged breakout_touched=True emit ZERO duplicate alerts.
    now += timedelta(minutes=15)
    svc.notify_watchlist()
    assert await svc.process_once() == 0
    assert len(sent) == 2

    # 3. 4H Status Digest marks triggered rows with `*` and coiling rows cleanly without `*`.
    digest = build_status_digest_message(
        radar_opportunities=[],
        watchlist_rows=[
            *wl_rows,
            {
                "episode_id": "ep-coil",
                "symbol": "HYPEUSDT",
                "direction": "long",
                "score": 81.0,
                "target_1": 68.5,
                "current_return_pct": -0.5,
                "breakout_touched": False,
            },
        ],
        interval_hours=4,
        app_base_url="https://alfaterminal.online",
        now=now,
    )
    assert "RENDER *" in digest.html_text
    assert "CT *" in digest.html_text
    assert "HYPE  " in digest.html_text and "HYPE *" not in digest.html_text
    assert "* trigger crossed" in digest.html_text

    # 3b. 4H Status Digest aligns with Sidebar: excludes MONITORING_ONLY, unknown-telemetry grace,
    #     and live Radar duplicates from 48H WATCHLIST table while reporting Monitoring count cleanly.
    aligned_digest = build_status_digest_message(
        radar_opportunities=[
            {
                "symbol": "BLUAIUSDT",
                "direction": "short",
                "score": 80.6,
                "suggested_targets": ["0.00606"],
                "checklist": [{"passed": True} for _ in range(5)],
            }
        ],
        watchlist_rows=[
            {
                "episode_id": "ep-sky",
                "symbol": "SKYUSDT",
                "direction": "long",
                "score": 92.0,
                "target_1": 0.0466,
                "current_return_pct": 0.88,
                "breakout_touched": False,
                "watchlist_readiness": {"watch_stage": "ARMED_G2_CONFIRMATION"},
            },
            {
                "episode_id": "ep-uni",
                "symbol": "UNIUSDT",
                "direction": "long",
                "score": 88.0,
                "target_1": 5.315,
                "current_return_pct": -4.63,
                "watchlist_readiness": {
                    "watch_stage": "MONITORING_ONLY",
                    "readiness_blocker": "stalled_below_ceiling_breakout",
                },
            },
            {
                "episode_id": "ep-night",
                "symbol": "NIGHTUSDT",
                "direction": "long",
                "score": 95.0,
                "target_1": 0.0419,
                "eviction_reason": "transient_unknown_telemetry_grace",
                "radar_status_label": "DATA GRACE WATCH",
                "checklist": [{"status": "unknown", "passed": False} for _ in range(5)],
                "watchlist_readiness": {"watch_stage": "ARMED_G2_CONFIRMATION"},
            },
            {
                "episode_id": "ep-cow",
                "symbol": "COWUSDT",
                "direction": "short",
                "score": 84.0,
                "target_1": 0.0978,
                "watchlist_readiness": {
                    "watch_stage": "MONITORING_ONLY",
                    "readiness_blocker": "short_monitoring_only",
                },
            },
            {
                "episode_id": "ep-bluai-dup",
                "symbol": "BLUAIUSDT",
                "direction": "short",
                "score": 80.6,
                "target_1": 0.00606,
                "watchlist_readiness": {"watch_stage": "ARMED_G2_CONFIRMATION"},
            },
        ],
        interval_hours=4,
        app_base_url="https://alfaterminal.online",
        now=now,
    )
    assert "48H WATCHLIST (1)" in aligned_digest.html_text
    assert "SKY" in aligned_digest.html_text
    assert "UNI" not in aligned_digest.html_text
    assert "NIGHT" not in aligned_digest.html_text
    assert "COW" not in aligned_digest.html_text
    assert "+3 monitoring only on /watchlist" in aligned_digest.html_text

    # 4. 15m tick helper skips when full scan holds _scan_execution_lock, and signals Telegram when free.
    refresh_calls = 0
    wl_signals = 0

    class _FakeWatch:
        def refresh_due(self) -> bool:
            return True

        async def refresh_and_evaluate(self, *_args: Any, **_kwargs: Any) -> list[Any]:
            nonlocal refresh_calls
            refresh_calls += 1
            return []

    class _FakeMarket:
        async def instruments(self) -> list[str]:
            return ["RENDERUSDT"]

    def _record_wl_signal() -> None:
        nonlocal wl_signals
        wl_signals += 1

    fake_rt = SimpleNamespace(futures_market=_FakeMarket())
    monkeypatch.setattr(portal, "_get_auto_watchlist_service", lambda _rt=None: _FakeWatch())
    monkeypatch.setattr(portal, "_cached_instruments", None)
    monkeypatch.setattr(portal, "_signal_telegram_watchlist", _record_wl_signal)
    async with portal._scan_execution_lock:
        assert await portal._refresh_auto_watchlist_on_15m_tick(fake_rt) is False  # type: ignore[arg-type]
    assert refresh_calls == 0

    assert await portal._refresh_auto_watchlist_on_15m_tick(fake_rt) is True  # type: ignore[arg-type]
    assert refresh_calls == 1
    assert wl_signals == 1


@pytest.mark.asyncio
async def test_st2_momentum_alerts_outcomes_opt_out_and_archive_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    db = tmp_path / "telegram_st2.sqlite3"
    now = datetime(2026, 12, 28, 0, 2, tzinfo=UTC)
    sent: list[dict[str, Any]] = []

    def _ok_transport(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 700 + len(sent)}})

    st2_payload: dict[str, Any] = {
        "active": [],
        "resolved": [],
    }

    async def _st2_provider() -> dict[str, Any]:
        return st2_payload

    svc = TelegramAlertService(
        _make_settings(db),
        TelegramAlertStore(db),
        st2_provider=_st2_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
        sleep_fn=lambda _s: asyncio.sleep(0),
    )

    # 1. Seed silently
    svc.notify_st2()
    assert await svc.process_once() == 0
    assert sent == []

    # 2. New ST2 pick arrives -> instant ST2 Momentum [Beta] card with ?st2Episode= link
    now += timedelta(hours=8)
    ep_id = "ranked-st2-observer-v2:rs6:62445:ARXUSDT"
    st2_payload["active"] = [
        {
            "episode_id": ep_id,
            "symbol": "ARXUSDT",
            "direction": "long",
            "status": "ACTIVE",
            "expires_at": (now + timedelta(hours=24)).isoformat(),
            "entry_price": 0.2077,
            "stop_price": 0.1972,
            "target_price": 0.2234,
            "rs6_pp": 9.09,
            "return_6h_pct": 7.28,
            "current_return_pct": 0.0,
        }
    ]
    svc.notify_st2()
    assert await svc.process_once() == 1
    assert "ARXUSDT · LONG" in sent[-1]["text"]
    assert "ST2 Momentum" in sent[-1]["text"]
    assert "+9.09pp" in sent[-1]["text"]
    assert (
        "?st2Episode=ranked-st2-observer-v2%3Ars6%3A62445%3AARXUSDT"
        in sent[-1]["reply_markup"]["inline_keyboard"][0][0]["url"]
    )

    # 3. Episode resolves via TARGET_REACHED -> outcome alert with % and R
    now += timedelta(hours=4)
    st2_payload["active"] = []
    st2_payload["resolved"] = [
        {
            "episode_id": ep_id,
            "symbol": "ARXUSDT",
            "direction": "long",
            "status": "TARGET_REACHED",
            "resolved_return_pct": 7.56,
            "realized_net_r": 1.46,
        }
    ]
    svc.notify_st2()
    assert await svc.process_once() == 1
    assert "ARXUSDT · LONG" in sent[-1]["text"]
    assert "TARGET REACHED" in sent[-1]["text"]
    assert "+7.56%" in sent[-1]["text"] and "+1.46R" in sent[-1]["text"]

    # 4. Explicit opt-out (telegram_include_st2=False) suppresses ST2 alerts cleanly
    opt_out_svc = TelegramAlertService(
        Settings(
            state_db_path=tmp_path / "opt_out.sqlite3",
            telegram_alerts_enabled=True,
            telegram_bot_token=SecretStr(SECRET_TOKEN),
            telegram_chat_id="123456789",
            telegram_include_st2=False,
            telegram_include_pbu_active=False,
        ),
        TelegramAlertStore(tmp_path / "opt_out.sqlite3"),
        st2_provider=_st2_provider,
        http_client=_mock_client(_ok_transport),
        now_fn=lambda: now,
    )
    opt_out_svc.notify_st2()
    assert opt_out_svc._dirty_st2 is False

    # 5. Portal archive observer signals Telegram ST2 right after observing a scan
    st2_signals = 0

    class _FakeSt2Svc:
        def observe_archived_scan(self, _archive_dir: Path, _scan_id: str) -> dict[str, Any]:
            return {"status": "observed"}

    def _record_st2_signal() -> None:
        nonlocal st2_signals
        st2_signals += 1

    fake_rt = SimpleNamespace(settings=SimpleNamespace(research_archive_dir=tmp_path))
    monkeypatch.setattr(portal, "_get_st2_shadow_service", lambda _rt=None: _FakeSt2Svc())
    monkeypatch.setattr(portal, "_signal_telegram_st2", _record_st2_signal)
    await portal._observe_st2_shadow_from_archive(fake_rt, "scan-st2-1")  # type: ignore[arg-type]
    assert st2_signals == 1

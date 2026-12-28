"""Zero-bottleneck Telegram Bot alert dispatcher with SQLite outbox and token redaction."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from algotrader.config import Settings
from algotrader.domain.leadership_flow import (
    extract_leadership_flow_score,
    is_leadership_flow_fresh,
)
from algotrader.infrastructure.telegram_alerts import (
    OutboxMessage,
    PendingTelegramMessage,
    TelegramAlertStore,
)

LOGGER = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
BURST_INDIVIDUAL_LIMIT = 3
MAX_TELEGRAM_TEXT_LEN = 3900
PRIVATE_CHAT_MIN_SPACING_SECONDS = 1.1
GROUP_CHAT_MIN_SPACING_SECONDS = 3.1
TEST_COOLDOWN_SECONDS = 10.0
MAX_TRANSIENT_ATTEMPTS = 8
TRANSIENT_BACKOFF_SECONDS = (5.0, 15.0, 45.0, 120.0, 180.0, 300.0, 300.0, 300.0)
PRUNE_INTERVAL_SECONDS = 3600.0

_BOT_URL_TOKEN_RE = re.compile(r"/bot[^/\s\"'<>]+/", re.IGNORECASE)
_SYMBOL_RE = re.compile(r"^[A-Z0-9_-]{2,32}$")
_PBU_STAGE_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,24}$")

_REGISTERED_SECRETS: set[str] = set()
_REDACTION_FILTER_INSTALLED = False


def register_redacted_telegram_token(token: str) -> None:
    cleaned = token.strip()
    if cleaned:
        _REGISTERED_SECRETS.add(cleaned)


def redact_telegram_secrets(text: str) -> str:
    redacted = _BOT_URL_TOKEN_RE.sub("/bot<REDACTED>/", text)
    for secret in list(_REGISTERED_SECRETS):
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "<REDACTED>")
    return redacted


class TelegramTokenRedactionFilter(logging.Filter):
    """Scrub Telegram bot tokens from log records, including httpx/httpcore INFO URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_telegram_secrets(rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        if record.exc_text:
            record.exc_text = redact_telegram_secrets(record.exc_text)
        return True


def install_telegram_token_redaction() -> None:
    """Attach Telegram token redaction filter idempotently to httpx, httpcore.*, and notifier loggers."""
    global _REDACTION_FILTER_INSTALLED
    if _REDACTION_FILTER_INSTALLED:
        return
    redactor = TelegramTokenRedactionFilter()
    for logger_name in (
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks",
        __name__,
    ):
        target = logging.getLogger(logger_name)
        if not any(isinstance(f, TelegramTokenRedactionFilter) for f in target.filters):
            target.addFilter(redactor)
    _REDACTION_FILTER_INSTALLED = True


def destination_key_for(chat_id: str, thread_id: int | None) -> str:
    clean_chat = chat_id.strip()
    thread_part = str(thread_id) if thread_id is not None else ""
    return f"{clean_chat}:{thread_part}"


def min_spacing_seconds_for(chat_id: str) -> float:
    return (
        GROUP_CHAT_MIN_SPACING_SECONDS
        if chat_id.strip().startswith("-")
        else PRIVATE_CHAT_MIN_SPACING_SECONDS
    )


def _truncate_html(text: str, limit: int = MAX_TELEGRAM_TEXT_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)].rstrip() + "..."


def _fmt_price(val: Any) -> str | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    if num < 0.0001:
        return f"{num:.6f}"
    if num < 0.01:
        return f"{num:.5f}"
    if num < 1.0:
        return f"{num:.4f}"
    if num < 100.0:
        return f"{num:.3f}"
    return f"{num:.2f}"


def _fmt_score(val: Any) -> str | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return f"{num:.1f}"


def _fmt_pct(val: Any) -> str | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return f"{num:+.2f}%"


def _fmt_r(val: Any) -> str | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return f"{num:+.2f}R"


def _symbol_preview(symbols: Sequence[str], max_shown: int = 3) -> str:
    shown = [html.escape(s) for s in symbols[:max_shown]]
    extra = len(symbols) - len(shown)
    if extra > 0:
        return f"{', '.join(shown)} +{extra} more"
    return ", ".join(shown)


def _normalize_symbol(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    sym = raw.strip().upper()
    return sym if _SYMBOL_RE.match(sym) else None


def canonicalize_radar_baseline(opportunities: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build canonical Radar baseline keyed by uppercase symbol with base-asset dedup."""
    out: dict[str, dict[str, Any]] = {}
    seen_bases: set[str] = set()
    for opp in opportunities:
        sym = _normalize_symbol(opp.get("symbol"))
        if sym is None:
            continue
        raw_base = opp.get("base_asset")
        base_key = (
            str(raw_base).strip().upper()
            if isinstance(raw_base, str) and raw_base.strip()
            else sym.removesuffix("USDT").removesuffix("USDC")
        )
        if base_key and base_key in seen_bases:
            continue
        if base_key:
            seen_bases.add(base_key)
        targets = opp.get("suggested_targets")
        t1 = targets[0] if isinstance(targets, list) and targets else None
        out[sym] = {
            "symbol": sym,
            "direction": str(opp.get("direction") or "long").strip().upper(),
            "setup_label": str(opp.get("setup_label") or "").strip(),
            "score": _fmt_score(opp.get("score")),
            "lf_score": extract_leadership_flow_score(opp.get("leadership_flow")),
            "leadership_flow": opp.get("leadership_flow") if isinstance(opp.get("leadership_flow"), Mapping) else None,
            "entry": _fmt_price(opp.get("suggested_entry") or opp.get("pullback_entry")),
            "stop": _fmt_price(opp.get("suggested_stop")),
            "t1": _fmt_price(t1),
        }
    return out


def canonicalize_watchlist_baseline(watchlist_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build canonical Auto-Watchlist baseline keyed by SYMBOL:direction."""
    out: dict[str, dict[str, Any]] = {}
    for row in watchlist_rows:
        sym = _normalize_symbol(row.get("symbol"))
        if sym is None:
            continue
        direction = str(row.get("direction") or "long").strip().lower()
        key = f"{sym}:{direction}"
        if key in out:
            continue
        out[key] = {
            "symbol": sym,
            "direction": direction.upper(),
            "episode_id": str(row.get("episode_id") or "").strip(),
            "setup_label": str(row.get("setup_label") or "").strip(),
            "score": _fmt_score(row.get("score")),
            "entry": _fmt_price(row.get("entry_price") or row.get("signal_price")),
            "trigger": _fmt_price(row.get("trigger_price")),
            "stop": _fmt_price(row.get("stop_price")),
            "t1": _fmt_price(row.get("target_1")),
            "last_price": _fmt_price(row.get("last_price") or row.get("last_observed_price")),
            "ret": _fmt_pct(row.get("current_return_pct")),
            "breakout_touched": bool(row.get("breakout_touched")),
        }
    return out


def canonicalize_pbu_active_baseline(active_rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Build canonical PBU active watching baseline keyed by episode_id."""
    out: dict[str, dict[str, Any]] = {}
    for row in active_rows:
        if (
            row.get("shadow_only") is not True
            or str(row.get("direction") or "").lower() != "short"
            or str(row.get("state") or "").lower() != "watching"
        ):
            continue
        ep_id = str(row.get("episode_id") or "").strip()
        sym = _normalize_symbol(row.get("symbol"))
        if not ep_id or sym is None:
            continue
        out[ep_id] = {
            "episode_id": ep_id,
            "symbol": sym,
            "track": str(row.get("track") or "").strip(),
            "tier": str(row.get("conviction_tier") or "").strip(),
            "entry": _fmt_price(row.get("entry_price")),
            "stop": _fmt_price(row.get("stop_price")),
            "target": _fmt_price(row.get("target_price")),
        }
    return out


def canonicalize_st2_baseline(
    active_rows: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Build canonical ST2 Momentum (Beta) active baseline keyed by episode_id."""
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    out: dict[str, dict[str, Any]] = {}
    for row in active_rows:
        if str(row.get("status") or "").strip().upper() != "ACTIVE":
            continue
        ep_id = str(row.get("episode_id") or "").strip()
        sym = _normalize_symbol(row.get("symbol"))
        if not ep_id or sym is None or ep_id in out:
            continue
        exp = _parse_iso(row.get("expires_at"))
        if exp is not None and exp <= ref_now:
            continue
        rs6_raw = row.get("rs6_pp")
        rs6_str: str | None = None
        if rs6_raw is not None and rs6_raw != "":
            try:
                rs6_num = float(rs6_raw)
                if math.isfinite(rs6_num):
                    rs6_str = f"{rs6_num:+.2f}pp"
            except (TypeError, ValueError):
                rs6_str = None
        out[ep_id] = {
            "episode_id": ep_id,
            "symbol": sym,
            "direction": str(row.get("direction") or "long").strip().upper(),
            "entry": _fmt_price(row.get("entry_price")),
            "stop": _fmt_price(row.get("stop_price")),
            "target": _fmt_price(row.get("target_price")),
            "rs6_pp": rs6_str,
            "ret_6h": _fmt_pct(row.get("return_6h_pct")),
            "ret": _fmt_pct(row.get("current_return_pct")),
        }
    return out


def canonicalize_pbu_staged_baseline(
    stage_rows: Sequence[Mapping[str, Any]],
    *,
    active_symbols: set[str],
    now: datetime,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Build canonical PBU staged baseline keyed by stage:<SYMBOL> (stage transitions emit no diff)."""
    out: dict[str, dict[str, Any]] = {}
    expired_count = 0
    for row in stage_rows:
        raw_sym = row.get("symbol")
        if not isinstance(raw_sym, str):
            continue
        sym = raw_sym.strip().upper()
        if not _PBU_STAGE_SYMBOL_RE.match(sym) or sym in active_symbols:
            continue
        stage = row.get("stage")
        if stage not in {"early_watch", "exhaustion_staging"}:
            continue
        obs = _parse_iso(row.get("observed_at"))
        exp = _parse_iso(row.get("expires_at"))
        if obs is None or exp is None or obs > now:
            continue
        if exp <= now:
            expired_count += 1
            continue
        key = f"stage:{sym}"
        if key not in out:
            out[key] = {
                "symbol": sym,
                "stage": str(stage),
            }
    return out, expired_count


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _direction_badge(direction: str | None) -> str:
    return "🔴" if str(direction or "").strip().lower() == "short" else "🟢"


_SETUP_ACRONYMS = frozenset({"VCP", "UTAD", "POC", "VAH", "VAL", "EMA", "RSI", "OI", "PBU", "ST2", "HTF", "MTF"})


def _fmt_setup_label(raw: Any, default: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return default
    if re.fullmatch(r"[A-Z0-9_]+", text):
        words = [
            w if w in _SETUP_ACRONYMS else w.capitalize()
            for w in text.split("_")
            if w
        ]
        return " ".join(words)
    return text


def _outcome_icon(status: str) -> str:
    upper = status.upper()
    if "TARGET" in upper or "WIN" in upper or "PROFIT" in upper:
        return "✅"
    if "STOP" in upper or "LOSS" in upper:
        return "🛑"
    if "EXPIR" in upper:
        return "⌛"
    return "⚪"


def _short_ticker(symbol: str, max_len: int = 10) -> str:
    clean = str(symbol or "").strip().upper()
    for suffix in ("USDT", "USDC"):
        if len(clean) > len(suffix) and clean.endswith(suffix):
            clean = clean[: -len(suffix)]
            break
    return clean[:max_len]


def _kv_table(rows: Sequence[tuple[str, str]]) -> str | None:
    filtered = [(k, v) for k, v in rows if v]
    if not filtered:
        return None
    width = max(len(k) for k, _ in filtered)
    body = "\n".join(
        f"{html.escape(k.ljust(width))}  {html.escape(v)}" for k, v in filtered
    )
    return f"<pre>{body}</pre>"


def _inline_buttons(
    rows: Sequence[Sequence[tuple[str, str]]],
) -> dict[str, Any] | None:
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        btns: list[dict[str, str]] = []
        for label, url in row:
            if not url.startswith("https://"):
                return None
            btns.append({"text": label, "url": url})
        if btns:
            keyboard.append(btns)
    return {"inline_keyboard": keyboard} if keyboard else None


def _attach_fallback_link(
    lines: list[str],
    label: str,
    href: str,
    reply_markup: dict[str, Any] | None,
) -> None:
    if reply_markup is None:
        lines.extend(["", f'<a href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'])


def _bracket_rows(
    entry: str | None,
    stop: str | None,
    target: str | None,
    *,
    trigger: str | None = None,
) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    if entry:
        rows.append(("Entry", entry))
    if trigger:
        rows.append(("Trigger", trigger))
    if stop:
        rows.append(("Stop", stop))
    if target:
        rows.append(("T1", target))
    return rows


def build_radar_messages(
    prev: Mapping[str, Any],
    curr: Mapping[str, Any],
    *,
    app_base_url: str,
    now: datetime,
) -> list[PendingTelegramMessage]:
    base = app_base_url.rstrip("/")
    ts_key = int(now.timestamp())
    added = [curr[k] for k in sorted(curr.keys()) if k not in prev and isinstance(curr[k], dict)]
    removed = [prev[k] for k in sorted(prev.keys()) if k not in curr and isinstance(prev[k], dict)]
    messages: list[PendingTelegramMessage] = []

    if added:
        if len(added) <= BURST_INDIVIDUAL_LIMIT:
            for item in added:
                sym = str(item["symbol"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                badge = _direction_badge(dir_raw)
                setup = html.escape(_fmt_setup_label(item.get("setup_label"), "5/5 Verified Setup"))
                score = item.get("score")
                lines = [
                    f"{badge} <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>5/5 Live Radar</b>"
                    + (f"  ·  Score {html.escape(str(score))}" if score else ""),
                    f"<i>{setup}</i>",
                ]
                table = _kv_table(_bracket_rows(item.get("entry"), item.get("stop"), item.get("t1")))
                if table:
                    lines.extend(["", table])
                href = f"{base}/?symbol={quote(sym, safe='')}"
                markup = _inline_buttons([[(f"Open {sym} Chart ↗", href)]])
                _attach_fallback_link(lines, f"Open {sym} Chart", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="radar",
                        event_type="added",
                        dedupe_key=f"radar:added:{sym}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in added]
            href = f"{base}/"
            markup = _inline_buttons([[("Open Live Radar ↗", href)]])
            lines = [
                f"🟢 <b>+{len(added)} Added · 5/5 Live Radar</b>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Live Radar", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="radar",
                    event_type="added",
                    dedupe_key=f"radar:added:summary:{len(added)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    if removed:
        if len(removed) <= BURST_INDIVIDUAL_LIMIT:
            for item in removed:
                sym = str(item["symbol"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                href = f"{base}/?symbol={quote(sym, safe='')}"
                markup = _inline_buttons([[(f"Inspect {sym} Chart ↗", href)]])
                lines = [
                    f"⚪ <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>5/5 Live Radar</b>  ·  Removed",
                    "<i>No longer passes all 5/5 live gates.</i>",
                ]
                _attach_fallback_link(lines, f"Inspect {sym} Chart", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="radar",
                        event_type="removed",
                        dedupe_key=f"radar:removed:{sym}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in removed]
            href = f"{base}/"
            markup = _inline_buttons([[("Open Live Radar ↗", href)]])
            lines = [
                f"⚪ <b>-{len(removed)} Removed · 5/5 Live Radar</b>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Live Radar", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="radar",
                    event_type="removed",
                    dedupe_key=f"radar:removed:summary:{len(removed)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    return messages


def build_watchlist_messages(
    prev: Mapping[str, Any],
    curr: Mapping[str, Any],
    *,
    live_radar_symbols: set[str],
    resolved_by_episode_id: Mapping[str, Mapping[str, Any]],
    resolved_by_pair: Mapping[str, Mapping[str, Any]],
    app_base_url: str,
    now: datetime,
) -> list[PendingTelegramMessage]:
    base = app_base_url.rstrip("/")
    ts_key = int(now.timestamp())
    added = [curr[k] for k in sorted(curr.keys()) if k not in prev and isinstance(curr[k], dict)]
    triggered: list[dict[str, Any]] = []
    for k in sorted(curr.keys()):
        if k not in prev:
            continue
        prev_item = prev.get(k)
        curr_item = curr.get(k)
        if not isinstance(prev_item, dict) or not isinstance(curr_item, dict):
            continue
        # Strict `is False` check: upgrading a legacy baseline missing `breakout_touched`
        # records the current state silently without emitting stale false alerts.
        if prev_item.get("breakout_touched") is False and curr_item.get("breakout_touched") is True:
            triggered.append(curr_item)
    removed: list[dict[str, Any]] = []
    for k in sorted(prev.keys()):
        if k in curr or not isinstance(prev[k], dict):
            continue
        item = prev[k]
        sym = str(item.get("symbol") or "").upper()
        # Suppress redundant Watchlist removal when the symbol graduated onto 5/5 Radar in the same publication.
        if sym in live_radar_symbols:
            continue
        removed.append(item)

    messages: list[PendingTelegramMessage] = []

    if added:
        if len(added) <= BURST_INDIVIDUAL_LIMIT:
            for item in added:
                sym = str(item["symbol"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                badge = _direction_badge(dir_raw)
                ep_id = str(item.get("episode_id") or "")
                setup = html.escape(_fmt_setup_label(item.get("setup_label"), "48h Auto-Watchlist"))
                score = item.get("score")
                lines = [
                    f"{badge} <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>48h Watchlist</b>"
                    + (f"  ·  Score {html.escape(str(score))}" if score else ""),
                    f"<i>{setup}</i>",
                ]
                table = _kv_table(
                    _bracket_rows(
                        item.get("entry"),
                        item.get("stop"),
                        item.get("t1"),
                        trigger=item.get("trigger"),
                    )
                )
                if table:
                    lines.extend(["", table])
                href = (
                    f"{base}/?watchlistEpisode={quote(ep_id, safe='')}"
                    if ep_id
                    else f"{base}/watchlist"
                )
                markup = _inline_buttons([[(f"Open {sym} Episode ↗", href)]])
                _attach_fallback_link(lines, f"Open {sym} Episode", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="watchlist",
                        event_type="added",
                        dedupe_key=f"watchlist:added:{sym}:{dir_raw}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in added]
            href = f"{base}/watchlist"
            markup = _inline_buttons([[("Open Auto-Watchlist ↗", href)]])
            lines = [
                f"🟢 <b>+{len(added)} Added · 48h Watchlist</b>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Auto-Watchlist", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="watchlist",
                    event_type="added",
                    dedupe_key=f"watchlist:added:summary:{len(added)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    if triggered:
        if len(triggered) <= BURST_INDIVIDUAL_LIMIT:
            for item in triggered:
                sym = str(item["symbol"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                is_short = dir_raw == "SHORT"
                ep_id = str(item.get("episode_id") or "")
                icon = "🔻" if is_short else "🚀"
                headline = "SHORT BREAKDOWN" if is_short else "LONG BREAKOUT"
                rows: list[tuple[str, str]] = []
                if item.get("trigger"):
                    rows.append(("Trigger", str(item["trigger"])))
                if item.get("last_price"):
                    live_val = str(item["last_price"])
                    if item.get("ret"):
                        live_val = f"{live_val}  ({item['ret']})"
                    rows.append(("Live", live_val))
                rows.extend(_bracket_rows(item.get("entry"), item.get("stop"), item.get("t1")))
                lines = [
                    f"{icon} <b>{html.escape(sym)} · {headline}</b>",
                    "<b>48h Watchlist</b>  ·  Trigger Crossed",
                ]
                table = _kv_table(rows)
                if table:
                    lines.extend(["", table])
                href = (
                    f"{base}/?watchlistEpisode={quote(ep_id, safe='')}"
                    if ep_id
                    else f"{base}/watchlist"
                )
                markup = _inline_buttons([[(f"Open {sym} Episode ↗", href)]])
                _attach_fallback_link(lines, f"Open {sym} Episode", href, markup)
                dedupe = (
                    f"watchlist:breakout:{ep_id}"
                    if ep_id
                    else f"watchlist:breakout:{sym}:{dir_raw}:{ts_key}"
                )
                messages.append(
                    PendingTelegramMessage(
                        feed="watchlist",
                        event_type="breakout_triggered",
                        dedupe_key=dedupe,
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in triggered]
            href = f"{base}/watchlist"
            markup = _inline_buttons([[("Open Auto-Watchlist ↗", href)]])
            lines = [
                f"🚀 <b>{len(triggered)} Triggers Crossed · 48h Watchlist</b>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Auto-Watchlist", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="watchlist",
                    event_type="breakout_triggered",
                    dedupe_key=f"watchlist:breakout:summary:{len(triggered)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    if removed:
        if len(removed) <= BURST_INDIVIDUAL_LIMIT:
            for item in removed:
                sym = str(item["symbol"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                ep_id = str(item.get("episode_id") or "")
                pair_key = f"{sym}:{dir_raw.lower()}"
                resolved = resolved_by_episode_id.get(ep_id) or resolved_by_pair.get(pair_key)
                icon = "⚪"
                rows = []
                if resolved is not None:
                    status = str(resolved.get("status") or "").replace("_", " ").strip()
                    ret = _fmt_pct(resolved.get("resolved_return_pct"))
                    icon = _outcome_icon(status)
                    if status:
                        rows.append(("Outcome", status))
                    if ret:
                        rows.append(("Return", ret))
                href = f"{base}/watchlist"
                markup = _inline_buttons([[("View Auto-Watchlist ↗", href)]])
                lines = [
                    f"{icon} <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>48h Watchlist</b>  ·  Resolved" if rows else "<b>48h Watchlist</b>  ·  Removed",
                ]
                table = _kv_table(rows)
                if table:
                    lines.extend(["", table])
                else:
                    lines.append("<i>Removed from active 48h Watchlist.</i>")
                _attach_fallback_link(lines, "View Auto-Watchlist", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="watchlist",
                        event_type="removed",
                        dedupe_key=f"watchlist:removed:{sym}:{dir_raw}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in removed]
            href = f"{base}/watchlist"
            markup = _inline_buttons([[("View Auto-Watchlist ↗", href)]])
            lines = [
                f"⚪ <b>-{len(removed)} Resolved · 48h Watchlist</b>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "View Auto-Watchlist", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="watchlist",
                    event_type="removed",
                    dedupe_key=f"watchlist:removed:summary:{len(removed)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    return messages


def build_pbu_active_messages(
    prev: Mapping[str, Any],
    curr: Mapping[str, Any],
    *,
    resolved_by_id: Mapping[str, Mapping[str, Any]],
    app_base_url: str,
    now: datetime,
) -> list[PendingTelegramMessage]:
    base = app_base_url.rstrip("/")
    ts_key = int(now.timestamp())
    added = [curr[k] for k in sorted(curr.keys()) if k not in prev and isinstance(curr[k], dict)]
    removed = [prev[k] for k in sorted(prev.keys()) if k not in curr and isinstance(prev[k], dict)]
    messages: list[PendingTelegramMessage] = []

    if added:
        if len(added) <= BURST_INDIVIDUAL_LIMIT:
            for item in added:
                sym = str(item["symbol"])
                ep_id = str(item["episode_id"])
                track = html.escape(_fmt_setup_label(item.get("track"), "PBU Short").replace("_", " "))
                tier = str(item.get("tier") or "").replace("_", " ").strip().title()
                lines = [
                    f"🔴 <b>{html.escape(sym)} · SHORT</b>",
                    "<b>PBU Shadow Short</b>"
                    + (f"  ·  {html.escape(tier)}" if tier else ""),
                    f"<i>{track} · Shadow Research</i>",
                ]
                table = _kv_table(_bracket_rows(item.get("entry"), item.get("stop"), item.get("target")))
                if table:
                    lines.extend(["", table])
                href = f"{base}/?pbuEpisode={quote(ep_id, safe='')}"
                markup = _inline_buttons([[(f"Open {sym} Episode ↗", href)]])
                _attach_fallback_link(lines, f"Open {sym} Episode", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="pbu_active",
                        event_type="added",
                        dedupe_key=f"pbu_active:added:{ep_id}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in added]
            href = f"{base}/watchlist?tab=shadow"
            markup = _inline_buttons([[("Open Shadow Shorts ↗", href)]])
            lines = [
                f"🔴 <b>+{len(added)} Enrolled · PBU Shadow Shorts</b>",
                "<i>Shadow Research</i>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Shadow Shorts", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="pbu_active",
                    event_type="added",
                    dedupe_key=f"pbu_active:added:summary:{len(added)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    if removed:
        if len(removed) <= BURST_INDIVIDUAL_LIMIT:
            for item in removed:
                sym = str(item["symbol"])
                ep_id = str(item["episode_id"])
                resolved = resolved_by_id.get(ep_id)
                icon = "⚪"
                rows: list[tuple[str, str]] = []
                if resolved is not None:
                    state = str(resolved.get("state") or "").replace("_", " ").strip().upper()
                    r_val = _fmt_r(resolved.get("realized_r"))
                    ret_val = _fmt_pct(resolved.get("resolved_return_pct"))
                    icon = _outcome_icon(state)
                    if state:
                        rows.append(("Outcome", state))
                    metrics = "  ·  ".join(p for p in (ret_val, r_val) if p)
                    if metrics:
                        rows.append(("Result", metrics))
                href = f"{base}/?pbuEpisode={quote(ep_id, safe='')}"
                markup = _inline_buttons([[(f"Review {sym} Episode ↗", href)]])
                lines = [
                    f"{icon} <b>{html.escape(sym)} · SHORT</b>",
                    "<b>PBU Shadow Short</b>  ·  Resolved",
                    "<i>Shadow Research</i>",
                ]
                table = _kv_table(rows)
                if table:
                    lines.extend(["", table])
                _attach_fallback_link(lines, f"Review {sym} Episode", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="pbu_active",
                        event_type="removed",
                        dedupe_key=f"pbu_active:removed:{ep_id}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in removed]
            href = f"{base}/watchlist?tab=shadow"
            markup = _inline_buttons([[("Open Shadow Shorts ↗", href)]])
            lines = [
                f"⚪ <b>-{len(removed)} Resolved · PBU Shadow Shorts</b>",
                "<i>Shadow Research</i>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open Shadow Shorts", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="pbu_active",
                    event_type="removed",
                    dedupe_key=f"pbu_active:removed:summary:{len(removed)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    return messages


def build_st2_messages(
    prev: Mapping[str, Any],
    curr: Mapping[str, Any],
    *,
    resolved_by_id: Mapping[str, Mapping[str, Any]],
    app_base_url: str,
    now: datetime,
) -> list[PendingTelegramMessage]:
    base = app_base_url.rstrip("/")
    ts_key = int(now.timestamp())
    added = [curr[k] for k in sorted(curr.keys()) if k not in prev and isinstance(curr[k], dict)]
    removed = [prev[k] for k in sorted(prev.keys()) if k not in curr and isinstance(prev[k], dict)]
    messages: list[PendingTelegramMessage] = []

    if added:
        if len(added) <= BURST_INDIVIDUAL_LIMIT:
            for item in added:
                sym = str(item["symbol"])
                ep_id = str(item["episode_id"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                rows: list[tuple[str, str]] = []
                if item.get("rs6_pp"):
                    rs_val = str(item["rs6_pp"])
                    if item.get("ret_6h"):
                        rs_val = f"{rs_val}  (6h {item['ret_6h']})"
                    rows.append(("RS6", rs_val))
                elif item.get("ret_6h"):
                    rows.append(("6h Move", str(item["ret_6h"])))
                rows.extend(_bracket_rows(item.get("entry"), item.get("stop"), item.get("target")))
                href = f"{base}/?st2Episode={quote(ep_id, safe='')}"
                markup = _inline_buttons([[(f"Open {sym} Episode ↗", href)]])
                lines = [
                    f"⚡ <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>ST2 Momentum</b>  ·  <i>Beta</i>",
                ]
                table = _kv_table(rows)
                if table:
                    lines.extend(["", table])
                _attach_fallback_link(lines, f"Open {sym} Episode", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="st2",
                        event_type="added",
                        dedupe_key=f"st2:added:{ep_id}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in added]
            href = f"{base}/watchlist?tab=st2"
            markup = _inline_buttons([[("Open ST2 Momentum ↗", href)]])
            lines = [
                f"⚡ <b>+{len(added)} Added · ST2 Momentum</b>",
                "<i>Beta</i>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open ST2 Momentum", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="st2",
                    event_type="added",
                    dedupe_key=f"st2:added:summary:{len(added)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    if removed:
        if len(removed) <= BURST_INDIVIDUAL_LIMIT:
            for item in removed:
                sym = str(item["symbol"])
                ep_id = str(item["episode_id"])
                dir_raw = str(item.get("direction") or "LONG").upper()
                resolved = resolved_by_id.get(ep_id)
                icon = "⚪"
                rows = []
                if resolved is not None:
                    status = str(resolved.get("status") or "").replace("_", " ").strip().upper()
                    ret_val = _fmt_pct(resolved.get("resolved_return_pct"))
                    r_val = _fmt_r(resolved.get("realized_net_r"))
                    icon = _outcome_icon(status)
                    if status:
                        rows.append(("Outcome", status))
                    metrics = "  ·  ".join(p for p in (ret_val, r_val) if p)
                    if metrics:
                        rows.append(("Result", metrics))
                href = f"{base}/?st2Episode={quote(ep_id, safe='')}"
                markup = _inline_buttons([[(f"Review {sym} Episode ↗", href)]])
                lines = [
                    f"{icon} <b>{html.escape(sym)} · {html.escape(dir_raw)}</b>",
                    "<b>ST2 Momentum</b>  ·  Resolved",
                ]
                table = _kv_table(rows)
                if table:
                    lines.extend(["", table])
                _attach_fallback_link(lines, f"Review {sym} Episode", href, markup)
                messages.append(
                    PendingTelegramMessage(
                        feed="st2",
                        event_type="removed",
                        dedupe_key=f"st2:removed:{ep_id}:{ts_key}",
                        html_text=_truncate_html("\n".join(lines)),
                        reply_markup=markup,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in removed]
            href = f"{base}/watchlist?tab=st2"
            markup = _inline_buttons([[("Open ST2 Momentum ↗", href)]])
            lines = [
                f"⚪ <b>-{len(removed)} Resolved · ST2 Momentum</b>",
                "<i>Beta</i>",
                "",
                f"<pre>{html.escape(_symbol_preview(syms, max_shown=6))}</pre>",
            ]
            _attach_fallback_link(lines, "Open ST2 Momentum", href, markup)
            messages.append(
                PendingTelegramMessage(
                    feed="st2",
                    event_type="removed",
                    dedupe_key=f"st2:removed:summary:{len(removed)}:{ts_key}",
                    html_text=_truncate_html("\n".join(lines)),
                    reply_markup=markup,
                )
            )

    return messages


def build_pbu_staged_messages(
    prev: Mapping[str, Any],
    curr: Mapping[str, Any],
    *,
    active_symbols: set[str],
    app_base_url: str,
    now: datetime,
) -> list[PendingTelegramMessage]:
    base = app_base_url.rstrip("/")
    ts_key = int(now.timestamp())
    added = [curr[k] for k in sorted(curr.keys()) if k not in prev and isinstance(curr[k], dict)]
    removed: list[dict[str, Any]] = []
    for k in sorted(prev.keys()):
        if k in curr or not isinstance(prev[k], dict):
            continue
        item = prev[k]
        if str(item.get("symbol") or "").upper() in active_symbols:
            continue
        removed.append(item)

    messages: list[PendingTelegramMessage] = []
    href = f"{base}/watchlist?tab=shadow"

    if added:
        if len(added) <= BURST_INDIVIDUAL_LIMIT:
            for item in added:
                sym = str(item["symbol"])
                stage = html.escape(str(item.get("stage") or "staging").replace("_", " "))
                text = _truncate_html(
                    "\n".join(
                        [
                            f"<b>+ PBU Staged [Shadow Research] · {html.escape(sym)}</b>",
                            f"Stage: {stage}",
                            f'<a href="{html.escape(href, quote=True)}">Open Shadow Shorts</a>',
                        ]
                    )
                )
                messages.append(
                    PendingTelegramMessage(
                        feed="pbu_staged",
                        event_type="added",
                        dedupe_key=f"pbu_staged:added:{sym}:{ts_key}",
                        html_text=text,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in added]
            text = _truncate_html(
                "\n".join(
                    [
                        f"<b>+{len(added)} PBU Staged Watches [Shadow Research]</b>",
                        _symbol_preview(syms),
                        f'<a href="{html.escape(href, quote=True)}">Open Shadow Shorts</a>',
                    ]
                )
            )
            messages.append(
                PendingTelegramMessage(
                    feed="pbu_staged",
                    event_type="added",
                    dedupe_key=f"pbu_staged:added:summary:{len(added)}:{ts_key}",
                    html_text=text,
                )
            )

    if removed:
        if len(removed) <= BURST_INDIVIDUAL_LIMIT:
            for item in removed:
                sym = str(item["symbol"])
                text = _truncate_html(
                    "\n".join(
                        [
                            f"<b>- PBU Staged [Shadow Research] · {html.escape(sym)}</b>",
                            "Removed from staged shadow watch.",
                            f'<a href="{html.escape(href, quote=True)}">Open Shadow Shorts</a>',
                        ]
                    )
                )
                messages.append(
                    PendingTelegramMessage(
                        feed="pbu_staged",
                        event_type="removed",
                        dedupe_key=f"pbu_staged:removed:{sym}:{ts_key}",
                        html_text=text,
                    )
                )
        else:
            syms = [str(item["symbol"]) for item in removed]
            text = _truncate_html(
                "\n".join(
                    [
                        f"<b>-{len(removed)} PBU Staged Watches Removed [Shadow Research]</b>",
                        _symbol_preview(syms),
                        f'<a href="{html.escape(href, quote=True)}">Open Shadow Shorts</a>',
                    ]
                )
            )
            messages.append(
                PendingTelegramMessage(
                    feed="pbu_staged",
                    event_type="removed",
                    dedupe_key=f"pbu_staged:removed:summary:{len(removed)}:{ts_key}",
                    html_text=text,
                )
            )

    return messages


def status_digest_bucket_id(now: datetime, interval_hours: int) -> str:
    """Return the aligned UTC bucket identifier for a periodic status digest (e.g. '2026-12-10:H08')."""
    utc_now = now.astimezone(UTC)
    bucket_hour = (utc_now.hour // interval_hours) * interval_hours
    return f"{utc_now.strftime('%Y-%m-%d')}:H{bucket_hour:02d}"


def _is_armed_watchlist_row(row: Mapping[str, Any]) -> bool:
    """Mirror Sidebar Watchlist visibility: keep Armed G2 coils (and legacy rows without readiness),
    and exclude MONITORING_ONLY or transient unknown-telemetry grace holds."""
    eviction_reason = str(row.get("eviction_reason") or "").strip()
    status_label = str(row.get("radar_status_label") or "").strip()
    readiness = row.get("watchlist_readiness")
    readiness_map = readiness if isinstance(readiness, Mapping) else None
    blocker = str(readiness_map.get("readiness_blocker") or "").strip() if readiness_map else ""
    if (
        eviction_reason == "transient_unknown_telemetry_grace"
        or status_label == "DATA GRACE WATCH"
        or blocker == "telemetry_unavailable_grace"
    ):
        return False
    checklist = row.get("checklist")
    if (
        isinstance(checklist, Sequence)
        and not isinstance(checklist, (str, bytes))
        and len(checklist) > 0
        and all(isinstance(item, Mapping) and item.get("status") == "unknown" for item in checklist)
    ):
        return False
    if readiness_map is None or not readiness_map.get("watch_stage"):
        return True
    return str(readiness_map.get("watch_stage")) == "ARMED_G2_CONFIRMATION"


def build_status_digest_message(
    *,
    radar_opportunities: Sequence[Mapping[str, Any]],
    watchlist_rows: Sequence[Mapping[str, Any]],
    pbu_active_rows: Sequence[Mapping[str, Any]] = (),
    st2_active_rows: Sequence[Mapping[str, Any]] = (),
    interval_hours: int,
    app_base_url: str,
    now: datetime,
    silent: bool = True,
    include_pbu: bool = False,
    include_st2: bool = False,
    use_leadership_flow_ranking: bool = False,
) -> PendingTelegramMessage:
    """Format a structured periodic status digest of live Radar, Watchlist, ST2, and PBU."""
    base = app_base_url.rstrip("/")
    utc_now = now.astimezone(UTC)
    bucket_id = status_digest_bucket_id(utc_now, interval_hours)
    stamp = utc_now.strftime("%Y-%m-%d %H:%M UTC")

    radar_map = canonicalize_radar_baseline(radar_opportunities)
    radar_symbols = {str(item["symbol"]).upper() for item in radar_map.values()}
    wl_rows_norm: list[dict[str, Any]] = []
    seen_wl: set[str] = set()
    monitoring_wl_count = 0
    for row in watchlist_rows:
        sym = _normalize_symbol(row.get("symbol"))
        if sym is None or sym in radar_symbols:
            continue
        direction = str(row.get("direction") or "long").strip().lower()
        pair = f"{sym}:{direction}"
        if pair in seen_wl:
            continue
        seen_wl.add(pair)
        if not _is_armed_watchlist_row(row):
            monitoring_wl_count += 1
            continue
        ret_val = row.get("current_return_pct")
        try:
            ret_num = float(ret_val) if ret_val is not None and ret_val != "" else None
        except (TypeError, ValueError):
            ret_num = None
        raw_lf = row.get("leadership_flow")
        lf_score = (
            extract_leadership_flow_score(raw_lf)
            if (use_leadership_flow_ranking and is_leadership_flow_fresh(raw_lf, utc_now, max_age_hours=6.0))
            else None
        )
        wl_rows_norm.append(
            {
                "symbol": sym,
                "episode_id": str(row.get("episode_id") or "").strip(),
                "direction": direction.upper(),
                "score": float(row["score"]) if _fmt_score(row.get("score")) is not None else 0.0,
                "score_str": _fmt_score(row.get("score")),
                "lf_score": lf_score,
                "ret_num": ret_num,
                "ret_str": _fmt_pct(ret_val),
                "t1": _fmt_price(row.get("target_1")),
                "breakout_touched": bool(row.get("breakout_touched")),
                "gates_passed": row.get("gates_passed"),
                "gates_total": row.get("gates_total"),
            }
        )
    if use_leadership_flow_ranking:
        wl_rows_norm.sort(
            key=lambda r: (
                0 if r["lf_score"] is not None else 1,
                -(float(r["lf_score"]) if r["lf_score"] is not None else 0.0),
                -float(r["score"]),
                str(r["symbol"]),
            )
        )
    else:
        wl_rows_norm.sort(key=lambda r: (-float(r["score"]), str(r["symbol"])))

    pbu_map = canonicalize_pbu_active_baseline(pbu_active_rows)
    pbu_rows_norm: list[dict[str, Any]] = []
    for row in pbu_active_rows:
        ep_id = str(row.get("episode_id") or "").strip()
        if ep_id not in pbu_map:
            continue
        item = pbu_map[ep_id]
        ret_raw = row.get("current_return_pct")
        try:
            pbu_ret_num = float(ret_raw) if ret_raw is not None and ret_raw != "" else None
        except (TypeError, ValueError):
            pbu_ret_num = None
        pbu_rows_norm.append(
            {
                "episode_id": ep_id,
                "symbol": item["symbol"],
                "entry": item.get("entry"),
                "target": item.get("target"),
                "r_str": _fmt_r(row.get("unrealized_r") if row.get("unrealized_r") is not None else row.get("current_r")),
                "ret_num": pbu_ret_num,
                "ret_str": _fmt_pct(ret_raw),
            }
        )
    pbu_rows_norm.sort(key=lambda r: str(r["symbol"]))

    st2_map = canonicalize_st2_baseline(st2_active_rows, now=utc_now)
    st2_rows_norm: list[dict[str, Any]] = []
    for row in st2_active_rows:
        ep_id = str(row.get("episode_id") or "").strip()
        if ep_id not in st2_map:
            continue
        item = st2_map[ep_id]
        ret_raw = row.get("current_return_pct")
        try:
            st2_ret_num = float(ret_raw) if ret_raw is not None and ret_raw != "" else None
        except (TypeError, ValueError):
            st2_ret_num = None
        st2_rows_norm.append(
            {
                "episode_id": ep_id,
                "symbol": item["symbol"],
                "target": item.get("target"),
                "entry": item.get("entry"),
                "rs6_pp": item.get("rs6_pp"),
                "ret_num": st2_ret_num,
                "ret_str": item.get("ret"),
            }
        )
    st2_rows_norm.sort(key=lambda r: str(r["symbol"]))

    lines: list[str] = [
        f"<b>ALFA TERMINAL · {interval_hours}H DIGEST</b>",
        f"<i>{html.escape(stamp)}</i>",
        "",
        f"<b>5/5 LIVE RADAR ({len(radar_map)})</b>",
    ]
    if not radar_map:
        lines.append("<i>None qualified.</i>")
    else:
        radar_rows: list[str] = []
        if use_leadership_flow_ranking:
            def _fresh_radar_lf(item: Mapping[str, Any]) -> float | None:
                raw = item.get("leadership_flow")
                if not is_leadership_flow_fresh(raw, utc_now, max_age_hours=6.0):
                    return None
                return extract_leadership_flow_score(raw)

            shown_radar = sorted(
                radar_map.values(),
                key=lambda item: (
                    0 if _fresh_radar_lf(item) is not None else 1,
                    -(_fresh_radar_lf(item) or 0.0),
                    -(float(item["score"]) if item.get("score") else 0.0),
                    str(item.get("symbol") or ""),
                ),
            )[:8]
        else:
            shown_radar = list(radar_map.values())[:8]
        for item in shown_radar:
            side = "S" if str(item.get("direction") or "").upper() == "SHORT" else "L"
            tkr = _short_ticker(str(item["symbol"]), max_len=11)
            fresh_lf = (
                extract_leadership_flow_score(item.get("leadership_flow"))
                if (
                    use_leadership_flow_ranking
                    and is_leadership_flow_fresh(item.get("leadership_flow"), utc_now, max_age_hours=6.0)
                )
                else None
            )
            rank_txt = (
                f"F{fresh_lf:.0f}"
                if fresh_lf is not None
                else str(item.get("score") or "--")
            ).rjust(4)
            t1_txt = f"T1 {item['t1']}" if item.get("t1") else (f"E {item['entry']}" if item.get("entry") else "")
            radar_rows.append(f"{side} {tkr:<11} {rank_txt}  {t1_txt}".rstrip())
        if len(radar_map) > len(shown_radar):
            radar_rows.append(f"+{len(radar_map) - len(shown_radar)} more")
        lines.append(f"<pre>{html.escape(chr(10).join(radar_rows))}</pre>")

    long_wl = [r for r in wl_rows_norm if r["direction"] != "SHORT"]
    short_wl = [r for r in wl_rows_norm if r["direction"] == "SHORT"]
    split_note = ""
    if wl_rows_norm:
        split_parts: list[str] = []
        if long_wl:
            split_parts.append(f"{len(long_wl)}L")
        if short_wl:
            split_parts.append(f"{len(short_wl)}S")
        if split_parts:
            split_note = f"  <i>{' · '.join(split_parts)}</i>"

    lines.extend(["", f"<b>48H WATCHLIST ({len(wl_rows_norm)})</b>{split_note}"])
    if not wl_rows_norm:
        if monitoring_wl_count > 0:
            lines.append(f"<i>None armed ({monitoring_wl_count} monitoring only on /watchlist).</i>")
        else:
            lines.append("<i>None active.</i>")
    else:
        wl_table: list[str] = []
        has_triggered = False

        def _fmt_wl_line(row: Mapping[str, Any]) -> str:
            nonlocal has_triggered
            tkr = _short_ticker(str(row["symbol"]), max_len=9)
            if row.get("breakout_touched"):
                has_triggered = True
                label = f"{tkr} *"
            else:
                label = tkr
            ret_txt = str(row.get("ret_str") or "--").rjust(7)
            t1_txt = f"T1 {row['t1']}" if row.get("t1") else (f"Sc {row['score_str']}" if row.get("score_str") else "")
            return f"{label:<11} {ret_txt}  {t1_txt}".rstrip()

        shown_count = 0
        if long_wl:
            wl_table.append("LONG")
            for row in long_wl:
                if shown_count >= 18:
                    break
                wl_table.append(_fmt_wl_line(row))
                shown_count += 1
        if short_wl and shown_count < 18:
            if wl_table:
                wl_table.append("")
            wl_table.append("SHORT")
            for row in short_wl:
                if shown_count >= 18:
                    break
                wl_table.append(_fmt_wl_line(row))
                shown_count += 1
        if len(wl_rows_norm) > shown_count:
            wl_table.append(f"+{len(wl_rows_norm) - shown_count} more")
        lines.append(f"<pre>{html.escape(chr(10).join(wl_table))}</pre>")
        wl_footnotes: list[str] = []
        if has_triggered:
            wl_footnotes.append("* trigger crossed")
        if monitoring_wl_count > 0:
            wl_footnotes.append(f"+{monitoring_wl_count} monitoring only on /watchlist")
        if wl_footnotes:
            lines.append(f"<i>{' · '.join(wl_footnotes)}</i>")

    btn_row_1: list[tuple[str, str]] = [
        ("Radar ↗", f"{base}/"),
        ("Watchlist ↗", f"{base}/watchlist"),
    ]
    btn_row_2: list[tuple[str, str]] = []
    if include_st2:
        lines.extend(["", f"<b>ST2 MOMENTUM · BETA ({len(st2_rows_norm)})</b>"])
        if not st2_rows_norm:
            lines.append("<i>None active.</i>")
        else:
            st2_table: list[str] = []
            shown_st2 = st2_rows_norm[:6]
            for item in shown_st2:
                tkr = _short_ticker(str(item["symbol"]), max_len=9)
                ret_txt = str(item.get("ret_str") or "--").rjust(7)
                t1_txt = f"T1 {item['target']}" if item.get("target") else (f"E {item['entry']}" if item.get("entry") else "")
                st2_table.append(f"L {tkr:<9} {ret_txt}  {t1_txt}".rstrip())
            if len(st2_rows_norm) > len(shown_st2):
                st2_table.append(f"+{len(st2_rows_norm) - len(shown_st2)} more")
            lines.append(f"<pre>{html.escape(chr(10).join(st2_table))}</pre>")
        btn_row_2.append(("ST2 Momentum ↗", f"{base}/watchlist?tab=st2"))

    if include_pbu:
        lines.extend(["", f"<b>PBU SHORTS · SHADOW ({len(pbu_rows_norm)})</b>"])
        if not pbu_rows_norm:
            lines.append("<i>None watching.</i>")
        else:
            pbu_table: list[str] = []
            shown_pbu = pbu_rows_norm[:8]
            for item in shown_pbu:
                tkr = _short_ticker(str(item["symbol"]), max_len=9)
                perf_txt = str(item.get("r_str") or item.get("ret_str") or "--").rjust(7)
                t1_txt = f"T1 {item['target']}" if item.get("target") else (f"E {item['entry']}" if item.get("entry") else "")
                pbu_table.append(f"S {tkr:<9} {perf_txt}  {t1_txt}".rstrip())
            if len(pbu_rows_norm) > len(shown_pbu):
                pbu_table.append(f"+{len(pbu_rows_norm) - len(shown_pbu)} more")
            lines.append(f"<pre>{html.escape(chr(10).join(pbu_table))}</pre>")
        btn_row_2.append(("Shadow Shorts ↗", f"{base}/watchlist?tab=shadow"))

    btn_rows = [btn_row_1] + ([btn_row_2] if btn_row_2 else [])
    markup = _inline_buttons(btn_rows)
    if markup is None:
        all_links = [
            f'<a href="{html.escape(u, quote=True)}">{html.escape(lbl.replace(" ↗", ""))}</a>'
            for row in btn_rows
            for lbl, u in row
        ]
        lines.extend(["", "  ·  ".join(all_links)])

    return PendingTelegramMessage(
        feed="status_digest",
        event_type="digest",
        dedupe_key=f"status_digest:{bucket_id}",
        html_text=_truncate_html("\n".join(lines)),
        silent=silent,
        reply_markup=markup,
    )


@dataclass(frozen=True, slots=True)
class TelegramSendResult:
    ok: bool
    message_id: int | None = None
    error_code: str | None = None
    retryable: bool = False
    retry_after_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class TelegramTestResult:
    ok: bool
    configured: bool
    message_id: int | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class RadarAndWatchlistState:
    radar_status: str
    is_manual_scanning: bool
    opportunities: Sequence[Mapping[str, Any]]
    watchlist_payload: Mapping[str, Any] | None


RadarWatchlistProvider = Callable[[], Awaitable[RadarAndWatchlistState | None]]
PbuSnapshotProvider = Callable[[], Awaitable[Mapping[str, Any] | None]]
St2SnapshotProvider = Callable[[], Awaitable[Mapping[str, Any] | None]]


class TelegramAlertService:
    """Signal-driven background Telegram alert dispatcher backed by a durable SQLite outbox."""

    def __init__(
        self,
        settings: Settings,
        store: TelegramAlertStore,
        *,
        radar_watchlist_provider: RadarWatchlistProvider | None = None,
        pbu_provider: PbuSnapshotProvider | None = None,
        st2_provider: St2SnapshotProvider | None = None,
        http_client: httpx.AsyncClient | None = None,
        api_base_url: str = TELEGRAM_API_BASE,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        install_telegram_token_redaction()
        self._settings = settings
        self._store = store
        self._radar_watchlist_provider = radar_watchlist_provider
        self._pbu_provider = pbu_provider
        self._st2_provider = st2_provider
        self._external_client = http_client is not None
        self._client = http_client
        self._api_base = api_base_url.rstrip("/")
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._sleep = sleep_fn or asyncio.sleep

        token = settings.telegram_bot_token.get_secret_value().strip()
        if token:
            register_redacted_telegram_token(token)

        self._dirty_radar = False
        self._dirty_watchlist = False
        self._dirty_pbu = False
        self._dirty_st2 = False
        self._wake_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._last_test_sent_at: datetime | None = None
        self._last_pruned_at: datetime | None = None

    @property
    def is_configured(self) -> bool:
        token = self._settings.telegram_bot_token.get_secret_value().strip()
        chat_id = self._settings.telegram_chat_id.strip()
        return bool(self._settings.telegram_alerts_enabled and token and chat_id)

    @property
    def destination_key(self) -> str:
        return destination_key_for(
            self._settings.telegram_chat_id,
            self._settings.telegram_message_thread_id,
        )

    @property
    def min_spacing_seconds(self) -> float:
        return min_spacing_seconds_for(self._settings.telegram_chat_id)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=4.0),
                follow_redirects=False,
            )
        return self._client

    def start(self) -> None:
        """Start the background dispatcher task if configured (no-op otherwise)."""
        if not self.is_configured:
            return
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._worker_loop(),
                name="atlas-telegram-alerts",
            )
            # Wake immediately on startup so any pending outbox rows from before restart drain.
            self._wake_event.set()

    async def stop(self) -> None:
        """Cancel the background dispatcher cleanly and close the pooled HTTP client."""
        task = self._worker_task
        self._worker_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._wake_event = None
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def notify_radar(self) -> None:
        """Non-blocking <0.1ms signal after a current Radar publication (without Watchlist)."""
        if not self.is_configured:
            return
        self._dirty_radar = True
        if self._wake_event is not None:
            self._wake_event.set()

    def notify_radar_and_watchlist(self) -> None:
        """Non-blocking <0.1ms signal after a current Radar scan or 15m Scout promotion."""
        if not self.is_configured:
            return
        self._dirty_radar = True
        self._dirty_watchlist = True
        if self._wake_event is not None:
            self._wake_event.set()

    def notify_watchlist(self) -> None:
        """Non-blocking <0.1ms signal after /api/watchlist/auto persists fresh evaluations."""
        if not self.is_configured:
            return
        self._dirty_watchlist = True
        if self._wake_event is not None:
            self._wake_event.set()

    def notify_pbu(self) -> None:
        """Non-blocking <0.1ms signal after a PBU cycle commits (no snapshot read in caller)."""
        if not self.is_configured:
            return
        if not (self._settings.telegram_include_pbu_active or self._settings.telegram_include_pbu_staged):
            return
        self._dirty_pbu = True
        if self._wake_event is not None:
            self._wake_event.set()

    def notify_st2(self) -> None:
        """Non-blocking <0.1ms signal after ST2 shadow observes an archived scan."""
        if not self.is_configured:
            return
        if not self._settings.telegram_include_st2:
            return
        self._dirty_st2 = True
        if self._wake_event is not None:
            self._wake_event.set()

    async def process_once(self) -> int:
        """Evaluate any dirty feeds into the SQLite outbox and drain due messages once."""
        if not self.is_configured:
            return 0
        await self._evaluate_dirty_feeds()
        sent = await self.drain_due_outbox()
        await self._maybe_prune()
        return sent

    async def _worker_loop(self) -> None:
        assert self._wake_event is not None
        while True:
            try:
                self._wake_event.clear()
                deferred_manual_scan = await self._evaluate_dirty_feeds()
                await self.drain_due_outbox()
                await self._maybe_prune()

                if (
                    not deferred_manual_scan
                    and (self._dirty_radar or self._dirty_watchlist or self._dirty_pbu or self._dirty_st2)
                ) or self._dirty_pbu or self._dirty_st2:
                    continue

                wait_seconds = await self._compute_next_wait_seconds()
                if deferred_manual_scan:
                    wait_seconds = 0.5 if wait_seconds is None else min(wait_seconds, 0.5)
                if wait_seconds is None:
                    await self._wake_event.wait()
                elif wait_seconds > 0:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._wake_event.wait(), timeout=wait_seconds)
            except asyncio.CancelledError:
                break
            except Exception:
                LOGGER.warning("Telegram alert worker iteration failed", exc_info=False)
                await self._sleep(5.0)

    async def _compute_next_wait_seconds(self) -> float | None:
        dest = self.destination_key
        next_pending = await asyncio.to_thread(self._store.next_pending_wake_at, dest)
        if next_pending is None:
            return None
        next_eligible = await asyncio.to_thread(self._store.get_next_eligible_send_at, dest)
        target = next_pending
        if next_eligible is not None and next_eligible > target:
            target = next_eligible
        delta = (target - self._now()).total_seconds()
        return max(0.05, delta)

    async def _maybe_prune(self) -> None:
        now = self._now()
        if (
            self._last_pruned_at is not None
            and (now - self._last_pruned_at).total_seconds() < PRUNE_INTERVAL_SECONDS
        ):
            return
        self._last_pruned_at = now
        await asyncio.to_thread(self._store.prune_history, now=now, retention_days=14)

    async def _evaluate_dirty_feeds(self) -> bool:
        need_radar = self._dirty_radar
        need_watchlist = self._dirty_watchlist
        need_pbu = self._dirty_pbu
        need_st2 = self._dirty_st2
        self._dirty_radar = False
        self._dirty_watchlist = False
        self._dirty_pbu = False
        self._dirty_st2 = False
        deferred_manual_scan = False

        now = self._now()
        dest = self.destination_key
        app_base = self._settings.telegram_app_base_url
        pbu_payload_cache: Mapping[str, Any] | None = None
        pbu_loaded = False
        st2_payload_cache: Mapping[str, Any] | None = None
        st2_loaded = False

        if (need_radar or need_watchlist) and self._radar_watchlist_provider is not None:
            rw_state = await self._radar_watchlist_provider()
            if rw_state is not None and rw_state.is_manual_scanning:
                # Defer without dropping dirty flags while a manual/startup scan task is still finishing.
                self._dirty_radar = self._dirty_radar or need_radar
                self._dirty_watchlist = self._dirty_watchlist or need_watchlist
                deferred_manual_scan = True
            elif rw_state is not None and rw_state.radar_status == "current":
                radar_baseline = canonicalize_radar_baseline(rw_state.opportunities)
                live_radar_syms = set(radar_baseline.keys())

                if need_radar:
                    await asyncio.to_thread(
                        self._store.commit_feed_snapshot,
                        dest,
                        "radar",
                        radar_baseline,
                        lambda prev, curr: build_radar_messages(
                            prev, curr, app_base_url=app_base, now=now
                        ),
                        now=now,
                    )

                if need_watchlist and rw_state.watchlist_payload is not None:
                    wl_payload = rw_state.watchlist_payload
                    refresh_warning = wl_payload.get("refresh_warning")
                    wl_rows = wl_payload.get("watchlist")
                    if not refresh_warning and isinstance(wl_rows, list):
                        wl_baseline = canonicalize_watchlist_baseline(wl_rows)
                        resolved_raw = wl_payload.get("resolved")
                        resolved_by_id: dict[str, Mapping[str, Any]] = {}
                        resolved_by_pair: dict[str, Mapping[str, Any]] = {}
                        if isinstance(resolved_raw, list):
                            for ep in resolved_raw:
                                if not isinstance(ep, Mapping):
                                    continue
                                ep_id = str(ep.get("episode_id") or "").strip()
                                sym = _normalize_symbol(ep.get("symbol"))
                                direction = str(ep.get("direction") or "long").strip().lower()
                                if ep_id:
                                    resolved_by_id[ep_id] = ep
                                if sym:
                                    resolved_by_pair.setdefault(f"{sym}:{direction}", ep)
                        await asyncio.to_thread(
                            self._store.commit_feed_snapshot,
                            dest,
                            "watchlist",
                            wl_baseline,
                            lambda prev, curr: build_watchlist_messages(
                                prev,
                                curr,
                                live_radar_symbols=live_radar_syms,
                                resolved_by_episode_id=resolved_by_id,
                                resolved_by_pair=resolved_by_pair,
                                app_base_url=app_base,
                                now=now,
                            ),
                            now=now,
                        )

                # Periodic 4H (or configured interval) status digest on aligned UTC boundary hours.
                if (
                    need_radar
                    and self._settings.telegram_status_digest_enabled
                    and now.astimezone(UTC).hour % self._settings.telegram_status_digest_interval_hours == 0
                ):
                    interval = self._settings.telegram_status_digest_interval_hours
                    bucket_id = status_digest_bucket_id(now, interval)
                    include_pbu_digest = self._settings.telegram_include_pbu_active
                    include_st2_digest = self._settings.telegram_include_st2
                    if include_pbu_digest and self._pbu_provider is not None and not pbu_loaded:
                        pbu_payload_cache = await self._pbu_provider()
                        pbu_loaded = True
                    if include_st2_digest and self._st2_provider is not None and not st2_loaded:
                        st2_payload_cache = await self._st2_provider()
                        st2_loaded = True
                    raw_digest_wl = (
                        rw_state.watchlist_payload.get("watchlist")
                        if isinstance(rw_state.watchlist_payload, Mapping)
                        and not rw_state.watchlist_payload.get("refresh_warning")
                        else None
                    )
                    digest_wl_rows: list[Mapping[str, Any]] = (
                        [r for r in raw_digest_wl if isinstance(r, Mapping)]
                        if isinstance(raw_digest_wl, list)
                        else []
                    )
                    raw_digest_pbu = (
                        pbu_payload_cache.get("active")
                        if include_pbu_digest
                        and isinstance(pbu_payload_cache, Mapping)
                        and pbu_payload_cache.get("enabled") is True
                        else None
                    )
                    digest_pbu_rows: list[Mapping[str, Any]] = (
                        [r for r in raw_digest_pbu if isinstance(r, Mapping)]
                        if isinstance(raw_digest_pbu, list)
                        else []
                    )
                    raw_digest_st2 = (
                        st2_payload_cache.get("active")
                        if include_st2_digest and isinstance(st2_payload_cache, Mapping)
                        else None
                    )
                    digest_st2_rows: list[Mapping[str, Any]] = (
                        [r for r in raw_digest_st2 if isinstance(r, Mapping)]
                        if isinstance(raw_digest_st2, list)
                        else []
                    )
                    await asyncio.to_thread(
                        self._store.commit_status_digest_if_due,
                        dest,
                        bucket_id,
                        lambda: build_status_digest_message(
                            radar_opportunities=rw_state.opportunities,
                            watchlist_rows=digest_wl_rows,
                            pbu_active_rows=digest_pbu_rows,
                            st2_active_rows=digest_st2_rows,
                            interval_hours=interval,
                            app_base_url=app_base,
                            now=now,
                            silent=self._settings.telegram_status_digest_silent,
                            include_pbu=include_pbu_digest,
                            include_st2=include_st2_digest,
                            use_leadership_flow_ranking=self._settings.leadership_flow_ranking_enabled,
                        ),
                        now=now,
                    )

        if (
            need_pbu
            and self._pbu_provider is not None
            and (self._settings.telegram_include_pbu_active or self._settings.telegram_include_pbu_staged)
        ):
            pbu_payload = pbu_payload_cache if pbu_loaded else await self._pbu_provider()
            if isinstance(pbu_payload, Mapping):
                await self._evaluate_pbu_payload(pbu_payload, dest=dest, app_base=app_base, now=now)

        if need_st2 and self._st2_provider is not None and self._settings.telegram_include_st2:
            st2_payload = st2_payload_cache if st2_loaded else await self._st2_provider()
            if isinstance(st2_payload, Mapping):
                await self._evaluate_st2_payload(st2_payload, dest=dest, app_base=app_base, now=now)
        return deferred_manual_scan

    async def _evaluate_st2_payload(
        self,
        payload: Mapping[str, Any],
        *,
        dest: str,
        app_base: str,
        now: datetime,
    ) -> None:
        active_rows = payload.get("active")
        if not isinstance(active_rows, list):
            return
        st2_baseline = canonicalize_st2_baseline(active_rows, now=now)
        resolved_raw = payload.get("resolved")
        resolved_by_id: dict[str, Mapping[str, Any]] = {}
        if isinstance(resolved_raw, list):
            for ep in resolved_raw:
                if isinstance(ep, Mapping):
                    ep_id = str(ep.get("episode_id") or "").strip()
                    if ep_id:
                        resolved_by_id[ep_id] = ep
        await asyncio.to_thread(
            self._store.commit_feed_snapshot,
            dest,
            "st2",
            st2_baseline,
            lambda prev, curr: build_st2_messages(
                prev,
                curr,
                resolved_by_id=resolved_by_id,
                app_base_url=app_base,
                now=now,
            ),
            now=now,
        )

    async def _evaluate_pbu_payload(
        self,
        payload: Mapping[str, Any],
        *,
        dest: str,
        app_base: str,
        now: datetime,
    ) -> None:
        enabled = payload.get("enabled")
        if enabled is False:
            await asyncio.to_thread(self._store.clear_feed_baseline, dest, "pbu_active")
            await asyncio.to_thread(self._store.clear_feed_baseline, dest, "pbu_staged")
            return
        if enabled is not True:
            return

        active_rows = payload.get("active")
        if not isinstance(active_rows, list):
            return
        active_baseline = canonicalize_pbu_active_baseline(active_rows)
        active_symbols = {str(v["symbol"]) for v in active_baseline.values()}

        resolved_raw = payload.get("resolved")
        resolved_by_id: dict[str, Mapping[str, Any]] = {}
        if isinstance(resolved_raw, list):
            for ep in resolved_raw:
                if isinstance(ep, Mapping):
                    ep_id = str(ep.get("episode_id") or "").strip()
                    if ep_id:
                        resolved_by_id[ep_id] = ep

        if self._settings.telegram_include_pbu_active:
            await asyncio.to_thread(
                self._store.commit_feed_snapshot,
                dest,
                "pbu_active",
                active_baseline,
                lambda prev, curr: build_pbu_active_messages(
                    prev,
                    curr,
                    resolved_by_id=resolved_by_id,
                    app_base_url=app_base,
                    now=now,
                ),
                now=now,
            )

        if not self._settings.telegram_include_pbu_staged:
            return

        latest_cycle = payload.get("latest_cycle")
        policy_version = payload.get("policy_version")
        stage_rows = payload.get("watchlist_stages")
        if (
            not isinstance(latest_cycle, Mapping)
            or latest_cycle.get("status") != "ok"
            or not isinstance(policy_version, str)
            or not policy_version
            or latest_cycle.get("policy_version") != policy_version
            or not isinstance(stage_rows, list)
        ):
            return

        staged_baseline, expired_count = canonicalize_pbu_staged_baseline(
            stage_rows,
            active_symbols=active_symbols,
            now=now,
        )
        # Ambiguous empty protection matching frontend rules
        if not staged_baseline:
            if expired_count > 0:
                return
            for key in ("staging", "early_watch"):
                raw_candidates = payload.get(key)
                if isinstance(raw_candidates, list):
                    for row in raw_candidates:
                        if isinstance(row, Mapping):
                            sym = _normalize_symbol(row.get("symbol"))
                            if sym and sym not in active_symbols:
                                return

        await asyncio.to_thread(
            self._store.commit_feed_snapshot,
            dest,
            "pbu_staged",
            staged_baseline,
            lambda prev, curr: build_pbu_staged_messages(
                prev,
                curr,
                active_symbols=active_symbols,
                app_base_url=app_base,
                now=now,
            ),
            now=now,
        )

    async def drain_due_outbox(self, *, max_messages: int = 50) -> int:
        """Drain due pending outbox messages in strict per-destination FIFO order without blocking."""
        if not self.is_configured:
            return 0
        dest = self.destination_key
        sent_count = 0
        for _ in range(max_messages):
            now = self._now()
            msg: OutboxMessage | None = await asyncio.to_thread(
                self._store.next_pending_message, dest, now=now
            )
            if msg is None:
                break

            result = await self._send_one_message(
                msg.html_text,
                disable_notification=msg.silent,
                reply_markup=msg.reply_markup,
            )
            if result.ok:
                await asyncio.to_thread(
                    self._store.mark_sent, msg.id, result.message_id, now=self._now()
                )
                sent_count += 1
                continue

            if result.error_code == "rate_limited":
                # Only update next_attempt_at when Telegram returned 429 (retry_after persisted in rate_limit).
                # Stop draining immediately so _worker_loop can sleep interruptibly and persist new dirty feeds.
                if result.retry_after_seconds is not None and result.retry_after_seconds > 0:
                    next_at = self._now() + timedelta(seconds=float(result.retry_after_seconds))
                    await asyncio.to_thread(
                        self._store.mark_retry,
                        msg.id,
                        "rate_limited",
                        next_at,
                        max_attempts=MAX_TRANSIENT_ATTEMPTS,
                        count_attempt=False,
                    )
                break

            if result.retryable:
                idx = min(msg.attempts, len(TRANSIENT_BACKOFF_SECONDS) - 1)
                delay = TRANSIENT_BACKOFF_SECONDS[idx]
                next_at = self._now() + timedelta(seconds=delay)
                await asyncio.to_thread(
                    self._store.mark_retry,
                    msg.id,
                    result.error_code or "network_error",
                    next_at,
                    max_attempts=MAX_TRANSIENT_ATTEMPTS,
                    count_attempt=True,
                )
                break

            await asyncio.to_thread(
                self._store.mark_permanent_failure,
                msg.id,
                result.error_code or "telegram_rejected",
            )
        return sent_count

    async def send_test_message(self) -> TelegramTestResult:
        """Send one test alert via the exact same per-destination rate limiter and sender."""
        if not self.is_configured:
            return TelegramTestResult(ok=False, configured=False, error_code="not_configured")

        now = self._now()
        if (
            self._last_test_sent_at is not None
            and (now - self._last_test_sent_at).total_seconds() < TEST_COOLDOWN_SECONDS
        ):
            return TelegramTestResult(ok=False, configured=True, error_code="rate_limited")

        base = self._settings.telegram_app_base_url.rstrip("/")
        href = f"{base}/"
        markup = _inline_buttons([[("Open Alfa Terminal ↗", href)]])
        lines = [
            "<b>ALFA TERMINAL · Alerts Active</b>",
            "<i>Connection test from Atlas backend.</i>",
        ]
        _attach_fallback_link(lines, "Open Alfa Terminal", href, markup)
        text = _truncate_html("\n".join(lines))
        result = await self._send_one_message(text, reply_markup=markup)
        if result.ok:
            self._last_test_sent_at = self._now()
            return TelegramTestResult(
                ok=True,
                configured=True,
                message_id=result.message_id,
                error_code=None,
            )
        return TelegramTestResult(
            ok=False,
            configured=True,
            message_id=None,
            error_code=result.error_code or "telegram_rejected",
        )

    async def send_status_digest_preview(
        self,
        *,
        radar_opportunities: Sequence[Mapping[str, Any]],
        watchlist_rows: Sequence[Mapping[str, Any]],
        pbu_active_rows: Sequence[Mapping[str, Any]] = (),
        st2_active_rows: Sequence[Mapping[str, Any]] = (),
    ) -> TelegramTestResult:
        """Send one live status digest preview via the shared rate limiter and sender."""
        if not self.is_configured:
            return TelegramTestResult(ok=False, configured=False, error_code="not_configured")
        msg = build_status_digest_message(
            radar_opportunities=radar_opportunities,
            watchlist_rows=watchlist_rows,
            pbu_active_rows=pbu_active_rows,
            st2_active_rows=st2_active_rows,
            interval_hours=self._settings.telegram_status_digest_interval_hours,
            app_base_url=self._settings.telegram_app_base_url,
            now=self._now(),
            silent=self._settings.telegram_status_digest_silent,
            include_pbu=self._settings.telegram_include_pbu_active,
            include_st2=self._settings.telegram_include_st2,
            use_leadership_flow_ranking=self._settings.leadership_flow_ranking_enabled,
        )
        result = await self._send_one_message(
            msg.html_text,
            disable_notification=msg.silent,
            reply_markup=msg.reply_markup,
        )
        if result.ok:
            return TelegramTestResult(
                ok=True,
                configured=True,
                message_id=result.message_id,
                error_code=None,
            )
        return TelegramTestResult(
            ok=False,
            configured=True,
            message_id=None,
            error_code=result.error_code or "telegram_rejected",
        )

    async def _send_one_message(
        self,
        html_text: str,
        *,
        disable_notification: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> TelegramSendResult:
        token = self._settings.telegram_bot_token.get_secret_value().strip()
        chat_id = self._settings.telegram_chat_id.strip()
        if not (self._settings.telegram_alerts_enabled and token and chat_id):
            return TelegramSendResult(ok=False, error_code="not_configured", retryable=False)

        dest = self.destination_key
        async with self._send_lock:
            next_eligible = await asyncio.to_thread(self._store.get_next_eligible_send_at, dest)
            now = self._now()
            if next_eligible is not None and next_eligible > now:
                remaining = (next_eligible - now).total_seconds()
                return TelegramSendResult(
                    ok=False,
                    error_code="rate_limited",
                    retryable=True,
                    retry_after_seconds=remaining,
                )

            # Reserve spacing window immediately before sending so consecutive sends respect pacing.
            spacing_until = now + timedelta(seconds=self.min_spacing_seconds)
            await asyncio.to_thread(
                self._store.set_next_eligible_send_at, dest, spacing_until, now=now
            )

            body: dict[str, Any] = {
                "chat_id": chat_id,
                "text": _truncate_html(html_text),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if disable_notification:
                body["disable_notification"] = True
            if reply_markup is not None:
                body["reply_markup"] = reply_markup
            if self._settings.telegram_message_thread_id is not None:
                body["message_thread_id"] = self._settings.telegram_message_thread_id

            url = f"{self._api_base}/bot{token}/sendMessage"
            client = self._get_client()
            try:
                response = await client.post(url, json=body)
            except httpx.TimeoutException:
                LOGGER.warning("Telegram sendMessage timed out (error_code=timeout)")
                return TelegramSendResult(ok=False, error_code="timeout", retryable=True)
            except httpx.HTTPError:
                LOGGER.warning("Telegram sendMessage network error (error_code=network_error)")
                return TelegramSendResult(ok=False, error_code="network_error", retryable=True)

            payload: dict[str, Any] = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                payload = {}

            if response.status_code == 200 and payload.get("ok") is True:
                result_obj = payload.get("result")
                msg_id = (
                    int(result_obj["message_id"])
                    if isinstance(result_obj, dict) and isinstance(result_obj.get("message_id"), int)
                    else None
                )
                return TelegramSendResult(ok=True, message_id=msg_id)

            if response.status_code == 429:
                params = payload.get("parameters")
                raw_retry = (
                    params.get("retry_after") if isinstance(params, dict) else None
                )
                try:
                    retry_after = max(self.min_spacing_seconds, float(raw_retry)) if raw_retry is not None else 30.0
                except (TypeError, ValueError):
                    retry_after = 30.0
                backoff_until = self._now() + timedelta(seconds=retry_after)
                await asyncio.to_thread(
                    self._store.set_next_eligible_send_at,
                    dest,
                    backoff_until,
                    now=self._now(),
                )
                LOGGER.warning(
                    "Telegram rate limited destination=%s retry_after=%.1fs",
                    dest,
                    retry_after,
                )
                return TelegramSendResult(
                    ok=False,
                    error_code="rate_limited",
                    retryable=True,
                    retry_after_seconds=retry_after,
                )

            if response.status_code >= 500:
                LOGGER.warning("Telegram server error status=%d", response.status_code)
                return TelegramSendResult(ok=False, error_code="server_error", retryable=True)

            error_code = _classify_4xx_error(response.status_code, payload)
            LOGGER.warning(
                "Telegram rejected sendMessage status=%d error_code=%s",
                response.status_code,
                error_code,
            )
            return TelegramSendResult(ok=False, error_code=error_code, retryable=False)


def _classify_4xx_error(status_code: int, payload: Mapping[str, Any]) -> str:
    if status_code == 401:
        return "unauthorized_bot_token"
    desc = str(payload.get("description") or "").lower()
    if status_code == 404 or "chat not found" in desc or "bot was kicked" in desc or "forbidden" in desc:
        return "chat_not_found"
    if status_code == 400 and ("parse" in desc or "message" in desc or "bad request" in desc):
        return "invalid_payload"
    return "telegram_rejected"

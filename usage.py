"""``/app-widgets usage`` (1.8.0): what the services behind the Bots cost, and how much of their limits
is used, for the app's Usage page (docs/usage.md in the app's repository).

One entry per service, each with its own state, so one service failing never hides the others:

- OpenRouter: ``GET /api/v1/key`` (spend, the key's limit) and ``/api/v1/credits`` (the balance), with
  ``OPENROUTER_API_KEY``.
- Anthropic: the Admin API's cost and usage reports, with ``ANTHROPIC_ADMIN_API_KEY``. It has no balance.
- Codex: the newest ``rate_limits`` Codex CLI wrote into its session logs (``~/.codex/sessions``).
- Claude Code: the summary a helper on the Mac writes to ``BRIDGE`` (``claude_code_usage.py``).
- Antigravity: keeps no usage the gateway can read.
- Jev (TypeSafe): no balance call exists, so the shared Jev client records its last good call and when it
  ran out of credits in ``JEV_STATUS``; out of credits shows until a later call works (1.17.0).

Keys are read here and sent only to their own service, never in the answer or the log. Every call has
a short timeout, nothing follows a redirect, and the answer is cached for 15 minutes.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("hermes_app_widgets")

CACHE_SECONDS = 15 * 60
# A refresh the person asks for still waits a minute: Anthropic asks for no more than that.
REFRESH_SECONDS = 60
TIMEOUT = 6.0
BRIDGE = Path("/Users/Shared/hermes-usage/claude-code.json")
JEV_STATUS = Path(os.environ.get("HQ_JEV_STATUS") or "/Users/Shared/jev/status.json")
CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
# The newest session logs read for a rate-limit reading, and how much of each (they can be large).
CODEX_FILES = 20
CODEX_TAIL = 512 * 1024

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "report": None}


def _iso(moment: datetime | float | None) -> str | None:
    if moment is None:
        return None
    if not isinstance(moment, datetime):
        moment = datetime.fromtimestamp(float(moment), timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _env(key: str) -> str:
    """Hermes's own reader: the process environment, else the home's ``.env``."""
    try:
        from hermes_cli.config import get_env_value
        return (get_env_value(key) or "").strip()
    except Exception:
        return (os.environ.get(key) or "").strip()


def _get(url: str, headers: dict, params: dict | None = None) -> Any:
    import httpx
    response = httpx.get(url, headers=headers, params=params, timeout=TIMEOUT, follow_redirects=False)
    response.raise_for_status()
    return response.json()


def _number(value: Any) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_month(now: datetime) -> datetime:
    start = _month_start(now)
    return (start + timedelta(days=32)).replace(day=1)


def openrouter(get: Callable = _get, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    key = _env("OPENROUTER_API_KEY")
    if not key:
        return {"id": "openrouter", "state": "not_set_up", "reason": "no_key"}
    headers = {"Authorization": f"Bearer {key}"}
    data = (get("https://openrouter.ai/api/v1/key", headers) or {}).get("data") or {}
    out: dict[str, Any] = {
        "id": "openrouter", "state": "ready", "read_at": _iso(now),
        "spend_usd": {k: _number(data.get(f)) for k, f in
                      (("day", "usage_daily"), ("week", "usage_weekly"), ("month", "usage_monthly"), ("total", "usage"))},
        "limit_usd": _number(data.get("limit")), "limit_remaining_usd": _number(data.get("limit_remaining")),
        "limit_reset": data.get("limit_reset") if isinstance(data.get("limit_reset"), str) else None,
    }
    # OpenRouter resets a monthly key limit at the start of the month, UTC.
    if out["limit_reset"] == "monthly":
        out["limit_resets_at"] = _iso(_next_month(now))
    try:
        credits = (get("https://openrouter.ai/api/v1/credits", headers) or {}).get("data") or {}
        total, used = _number(credits.get("total_credits")), _number(credits.get("total_usage"))
        if total is not None and used is not None:
            out["balance_usd"] = round(total - used, 6)
    except Exception as exc:
        logger.info("widgets: usage: OpenRouter credits unavailable (%s)", type(exc).__name__)
        out["notes"] = ["no_balance"]
    return out


def _tokens(value: Any) -> int:
    """Every ``*_tokens`` count in a usage result, nested ones (cache_creation) included."""
    if isinstance(value, dict):
        return sum(_tokens(v) if isinstance(v, dict) else (int(v) if k.endswith("_tokens") and isinstance(v, (int, float))
                                                          and not isinstance(v, bool) else 0) for k, v in value.items())
    return 0


def _pages(get: Callable, url: str, headers: dict, params: dict, pages: int = 3) -> list:
    rows, params = [], dict(params)
    for _ in range(pages):
        answer = get(url, headers, params) or {}
        rows += answer.get("data") or []
        if not answer.get("has_more") or not answer.get("next_page"):
            break
        params["page"] = answer["next_page"]
    return rows


def anthropic(get: Callable = _get, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    key = _env("ANTHROPIC_ADMIN_API_KEY")
    if not key:
        return {"id": "anthropic", "state": "limited", "reason": "no_admin_key"}
    if not key.startswith("sk-ant-admin"):
        return {"id": "anthropic", "state": "limited", "reason": "not_admin_key"}
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    base = "https://api.anthropic.com/v1/organizations"
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month, week = _iso(_month_start(now)), _iso(today - timedelta(days=7))
    # Daily buckets to the last UTC midnight, amounts in cents as decimal strings. The same format as
    # ours, so the bucket starts compare as text.
    buckets = _pages(get, f"{base}/cost_report", headers,
                     {"starting_at": min(month, week), "ending_at": _iso(now), "bucket_width": "1d", "limit": 31})
    month_cents = week_cents = 0.0
    for bucket in buckets:
        cents = sum(_number(r.get("amount")) or 0.0 for r in bucket.get("results") or [])
        started = str(bucket.get("starting_at") or "")
        month_cents += cents if started >= month else 0.0
        week_cents += cents if started >= week else 0.0
    hours = _pages(get, f"{base}/usage_report/messages", headers,
                   {"starting_at": _iso(today), "ending_at": _iso(now), "bucket_width": "1h", "limit": 24})
    return {
        "id": "anthropic", "state": "ready", "read_at": _iso(now),
        "spend_usd": {"week": round(week_cents / 100, 6), "month": round(month_cents / 100, 6)},
        "tokens": {"day": {"total": sum(_tokens(r) for h in hours for r in h.get("results") or [])}},
        "notes": ["no_balance_api", "cost_lags_a_day"],
    }


def _codex_reading(path: Path) -> dict | None:
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - CODEX_TAIL))
        lines = handle.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        if '"token_count"' not in line or '"used_percent"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        limits = (event.get("payload") or {}).get("rate_limits") or {}
        if limits.get("primary") or limits.get("secondary"):
            return {"at": event.get("timestamp"), "limits": limits}
    return None


def codex(sessions: Path | None = None) -> dict:
    sessions = sessions or CODEX_SESSIONS
    if not sessions.is_dir():
        return {"id": "codex", "state": "not_set_up", "reason": "no_codex"}
    files = sorted(sessions.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:CODEX_FILES]
    reading = next((r for r in map(_codex_reading, files) if r), None)
    if reading is None:
        return {"id": "codex", "state": "limited", "reason": "no_reading"}
    limits = reading["limits"]
    windows = []
    for name in ("primary", "secondary"):
        window = limits.get(name) or {}
        if _number(window.get("used_percent")) is None:
            continue
        windows.append({"minutes": int(_number(window.get("window_minutes")) or 0),
                        "used_percent": _number(window.get("used_percent")),
                        "resets_at": _iso(_number(window.get("resets_at")))})
    return {"id": "codex", "state": "ready", "read_at": reading["at"], "windows": windows,
            "plan": limits.get("plan_type") if isinstance(limits.get("plan_type"), str) else None}


def claude_code(bridge: Path | None = None) -> dict:
    bridge = bridge or BRIDGE
    try:
        summary = json.loads(bridge.read_text())
    except FileNotFoundError:
        return {"id": "claude_code", "state": "not_set_up", "reason": "no_bridge"}
    tokens = summary.get("tokens") if isinstance(summary.get("tokens"), dict) else {}
    clean = {period: {k: int(v) for k, v in (tokens.get(period) or {}).items()
                      if isinstance(v, int) and not isinstance(v, bool)} for period in ("day", "week")}
    return {"id": "claude_code", "state": "limited", "reason": "limits_not_exposed",
            "read_at": summary.get("written_at") if isinstance(summary.get("written_at"), str) else None, "tokens": clean}


def antigravity() -> dict:
    return {"id": "antigravity", "state": "unavailable", "reason": "not_exposed"}


def jev(status: Path | None = None) -> dict:
    """Jev's state from the last call any of the person's tools made: TypeSafe has no balance to read."""
    try:
        seen = json.loads((status or JEV_STATUS).read_text())
    except (OSError, ValueError):
        return {"id": "jev", "state": "not_set_up", "reason": "no_status"}
    def iso(value: Any) -> str:
        text = str(value or "")
        return text[:-2] + ":" + text[-2:] if re.fullmatch(r".*[+-]\d{4}", text) else text
    ok, fail = iso(seen.get("ok_at")), iso(seen.get("fail_at"))
    if seen.get("fail") == "credits" and fail > ok:
        return {"id": "jev", "state": "error", "reason": "out_of_credits", "read_at": fail or None}
    return {"id": "jev", "state": "ready", "read_at": ok or None}


SOURCES: dict[str, Callable[[], dict]] = {"openrouter": openrouter, "anthropic": anthropic, "codex": codex,
                                          "claude_code": claude_code, "antigravity": antigravity, "jev": jev}


def _safe(name: str, source: Callable[[], dict]) -> dict:
    """A source that fails says so on its own card. Only the error's kind and an HTTP status are kept:
    a message can carry a URL or an echoed header."""
    try:
        return source()
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.info("widgets: usage: %s failed (%s %s)", name, type(exc).__name__, status or "")
        return {"id": name, "state": "error", "reason": "refused" if status in (401, 403) else "unreachable",
                **({"http_status": status} if status else {})}


def report(refresh: bool = False, clock: Callable[[], float] = time.time) -> dict:
    # A key added or removed (the app's Add Key…) reads again at once, whatever the cache says.
    keys = tuple(bool(_env(k)) for k in ("OPENROUTER_API_KEY", "ANTHROPIC_ADMIN_API_KEY"))
    with _lock:
        cached, age = _cache["report"], clock() - _cache["at"]
        if cached and _cache.get("keys") == keys and age < (REFRESH_SECONDS if refresh else CACHE_SECONDS):
            return {**cached, "cached": True}
        with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
            futures = [pool.submit(_safe, name, source) for name, source in SOURCES.items()]
            services = [future.result() for future in futures]
        answer = {"ok": True, "as_of": _iso(clock()), "services": services}
        _cache.update(at=clock(), report=answer, keys=keys)
        return {**answer, "cached": False}

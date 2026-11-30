"""``/app-widgets connections`` (1.15.0): the state of the person's connections, for the Connections
group in the app's Settings → Setup (docs/setup.md §4.28 in the app's repository).

One row per connection, each with its own state, so one failing never hides the others:

- Google, one row per signed-in account: the sign-ins the google-workspace tool server keeps
  (``GOOGLE_MCP_CREDENTIALS_DIR``, default ``~/.google_workspace_mcp/credentials/<email>.json``). The
  access token is refreshed in memory only (the file stays the tool server's). Gmail is read with its
  own sign-in, the multi-gmail tool server's (``GMAIL_MCP_OAUTH``, ``GMAIL_MCP_TOKENS``), because the
  workspace sign-ins carry no Gmail scope. Gmail, Calendar and Drive each get one cheap read-only call; Docs and Sheets have no call that reads nothing, so they
  count as working when the token carries their scope. The accounts signed in to Gmail,
  plus any in ``HQ_GOOGLE_ACCOUNTS`` (emails, comma separated), must be signed in: one with no file is a row
  of its own.
- WhatsApp business and personal: how fresh the Mac's copy is (whatsapp.py's ``COPY_ROOT``).
- Jev (TypeSafe): whether its key file is there and private. TypeSafe documents no balance or ping
  call, and a judgement call costs credits, so nothing is sent.

The MCP servers and apps are not here: the app reads those from Hermes itself (Apps and Tools).

Answers carry states and reason codes, never a token, a key or a message. Every call has a short
timeout, the probes run side by side, and the answer is cached for a minute.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import whatsapp

logger = logging.getLogger("hermes_app_widgets")

CACHE_SECONDS = 60
TIMEOUT = 4.0
# The copy job runs every 5 minutes: an hour of silence from it is not a quiet inbox.
STALE_SECONDS = 30 * 60
KEY_FILE = Path.home() / ".config" / "typesafe" / "key"
TOKEN_URI = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com"
# A service is working when its scope was granted; Calendar and Drive are also read once, Gmail with its own sign-in.
SCOPES = {
    "gmail": ("https://mail.google.com/", "https://www.googleapis.com/auth/gmail.readonly",
              "https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/gmail.metadata"),
    "calendar": ("https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.readonly",
                 "https://www.googleapis.com/auth/calendar.events"),
    "drive": ("https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/drive.readonly"),
    "docs": ("https://www.googleapis.com/auth/documents", "https://www.googleapis.com/auth/documents.readonly"),
    "sheets": ("https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/spreadsheets.readonly"),
}
PROBES = {
    "gmail": f"{API}/gmail/v1/users/me/profile",
    "calendar": f"{API}/calendar/v3/users/me/calendarList?maxResults=1",
    "drive": f"{API}/drive/v3/about?fields=user",
}
EMAIL = re.compile(r"[^@/\\\s]+@[^@/\\\s]+")

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "report": None}


def _http(url: str, headers: dict | None = None, form: dict | None = None) -> dict:
    """One GET (or a form POST), the answer as JSON. Raises ``urllib.error.HTTPError`` on a refusal."""
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers or {}), timeout=TIMEOUT) as response:
        return json.loads(response.read() or b"{}")


def _status(exc: Exception) -> int | None:
    return exc.code if isinstance(exc, urllib.error.HTTPError) else None


def _row(kind: str, name: str, state: str, reason: str, **more: Any) -> dict:
    return {"id": f"{kind}:{name}", "kind": kind, "name": name, "state": state, "reason": reason, **more}


def _credentials_dir() -> Path:
    return Path(os.environ.get("GOOGLE_MCP_CREDENTIALS_DIR") or Path.home() / ".google_workspace_mcp" / "credentials")


def _gmail_files() -> tuple[Path, Path]:
    home = Path.home()
    return (Path(os.environ.get("GMAIL_MCP_OAUTH") or home / ".gmail-mcp-oauth.json"),
            Path(os.environ.get("GMAIL_MCP_TOKENS") or home / ".gmail-mcp-tokens.db"))


def _gmail_accounts() -> list[str]:
    """The accounts signed in to Gmail: each must also have a workspace sign-in, so one missing there shows."""
    store = _gmail_files()[1]
    if not store.is_file():
        return []
    try:
        with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as con:
            return [r[0] for r in con.execute("select email from accounts") if r[0] and EMAIL.fullmatch(r[0])]
    except sqlite3.Error:
        return []


def _gmail_token(email: str, http: Callable) -> str | None:
    """Gmail has its own sign-in (the multi-gmail tool server's), not the workspace one: its client in
    the OAuth file and each account's refresh token in its token store. None when the account isn't there."""
    oauth, store = _gmail_files()
    if not (oauth.is_file() and store.is_file()):
        return None
    client = json.loads(oauth.read_text())
    client = client.get("installed") or client.get("web") or client
    with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as con:
        row = con.execute("select refresh_token from accounts where email = ?", (email,)).fetchone()
    if not row or not row[0]:
        return None
    return http(client.get("token_uri") or TOKEN_URI, form={"client_id": client["client_id"], "client_secret": client["client_secret"],
                                                            "refresh_token": row[0], "grant_type": "refresh_token"})["access_token"]


def _expected() -> list[str]:
    listed = [e for e in (p.strip() for p in (os.environ.get("HQ_GOOGLE_ACCOUNTS") or "").split(",")) if EMAIL.fullmatch(e)]
    return listed + _gmail_accounts()


def google_account(email: str, path: Path, http: Callable = _http) -> dict:
    if not path.is_file():
        return _row("google", email, "not_set_up", "no_sign_in")
    try:
        saved = json.loads(path.read_text())
        form = {"client_id": saved["client_id"], "client_secret": saved["client_secret"],
                "refresh_token": saved["refresh_token"], "grant_type": "refresh_token"}
    except (OSError, ValueError, KeyError):
        return _row("google", email, "not_set_up", "no_sign_in")
    try:
        answer = http(saved.get("token_uri") or TOKEN_URI, form=form)
        token = answer["access_token"]
    except Exception as exc:  # a revoked or expired sign-in is a 400 invalid_grant
        if _status(exc) in (400, 401):
            return _row("google", email, "not_set_up", "token_expired")
        logger.info("widgets: connections: Google refresh failed (%s)", type(exc).__name__)
        return _row("google", email, "unknown", "unreachable")
    granted = set(str(answer.get("scope") or "").split())
    headers = {"Authorization": f"Bearer {token}"}

    def check(service: str) -> str:
        if service == "gmail":
            try:
                mail = _gmail_token(email, http)
                if not mail:
                    return "missing"
                http(PROBES["gmail"], headers={"Authorization": f"Bearer {mail}"})
                return "ok"
            except Exception as exc:
                return "refused" if _status(exc) in (400, 401, 403) else "unreachable"
        if not granted.intersection(SCOPES[service]):
            return "missing"
        if service not in PROBES:
            return "ok"
        try:
            http(PROBES[service], headers=headers)
            return "ok"
        except Exception as exc:
            return "refused" if _status(exc) in (401, 403) else "unreachable"

    with ThreadPoolExecutor(max_workers=len(PROBES)) as pool:
        services = dict(zip(SCOPES, pool.map(check, SCOPES)))
    working = sum(v == "ok" for v in services.values())
    state = "ready" if working == len(services) else "limited" if working else "not_set_up"
    return _row("google", email, state, "ok" if state == "ready" else "partly" if working else "no_access", services=services)


def google(http: Callable = _http) -> list[dict]:
    folder = _credentials_dir()
    emails = sorted({*_expected(), *(p.stem for p in folder.glob("*@*.json") if EMAIL.fullmatch(p.stem))})
    if not emails:
        return [_row("google", "accounts", "not_set_up", "no_sign_in")]
    with ThreadPoolExecutor(max_workers=len(emails)) as pool:
        return list(pool.map(lambda e: google_account(e, folder / f"{e}.json", http), emails))


def _age(then: datetime, now: datetime) -> int:
    return max(0, int((now - then).total_seconds()))


def whatsapp_copy(account: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    path = whatsapp.COPY_ROOT / account / "messages.db"
    if not path.is_file():
        return _row("whatsapp", account, "not_set_up", "no_copy")
    try:
        with closing(whatsapp._connect(path)) as con:
            row = con.execute("select timestamp from messages order by timestamp desc limit 1").fetchone()
        last = datetime.fromisoformat(str(row[0]).replace(" ", "T", 1)) if row and row[0] else None
    except (sqlite3.Error, ValueError):
        return _row("whatsapp", account, "limited", "unreadable")
    copied = _age(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc), now)
    more = {"copy_age_s": copied, **({"last_message_age_s": _age(last if last.tzinfo else last.replace(tzinfo=timezone.utc), now)} if last else {})}
    return _row("whatsapp", account, "limited" if copied > STALE_SECONDS else "ready", "stale" if copied > STALE_SECONDS else "ok", **more)


def jev(key: Path | None = None) -> dict:
    key = key or KEY_FILE
    try:
        info = key.stat()
    except OSError:
        return _row("jev", "jev", "not_set_up", "no_key")
    if info.st_size == 0:
        return _row("jev", "jev", "not_set_up", "no_key")
    # jev_sort.py refuses a key other people can read.
    return _row("jev", "jev", "limited" if info.st_mode & 0o077 else "ready", "key_open" if info.st_mode & 0o077 else "key_found")


def _safe(name: str, probe: Callable[[], list[dict] | dict]) -> list[dict]:
    """A probe that fails says so in its own row: only the error's kind is kept, never its text."""
    try:
        out = probe()
        return out if isinstance(out, list) else [out]
    except Exception as exc:
        logger.info("widgets: connections: %s failed (%s)", name, type(exc).__name__)
        return [_row(name, name, "unknown", "unreachable")]


def report(clock: Callable[[], float] = time.time) -> dict:
    with _lock:
        cached = _cache["report"]
        if cached and clock() - _cache["at"] < CACHE_SECONDS:
            return {**cached, "cached": True}
        probes = {"google": google, **{f"whatsapp.{a}": (lambda a=a: whatsapp_copy(a)) for a in whatsapp.ACCOUNTS}, "jev": jev}
        with ThreadPoolExecutor(max_workers=len(probes)) as pool:
            rows = [r for done in [pool.submit(_safe, n, p) for n, p in probes.items()] for r in done.result()]
        answer = {"ok": True, "as_of": datetime.fromtimestamp(clock(), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                  "rows": rows}
        _cache.update(at=clock(), report=answer)
        return {**answer, "cached": False}

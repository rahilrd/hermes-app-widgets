"""``/app-widgets connections`` (connections.py): Google accounts, the WhatsApp copy and Jev's key each
become their own row, a failing one is a state rather than an error, no token or key comes back, and
nothing reaches the network (every HTTP call is a fake). Needs no Hermes checkout: the plugin's folder
is loaded as a package of its own."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("hwc", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)])
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["hwc"] = _pkg
_spec.loader.exec_module(_pkg)
connections = importlib.import_module("hwc.connections")
whatsapp = importlib.import_module("hwc.whatsapp")

SECRET = "refresh-secret-not-real"
ALL = " ".join(s for scopes in connections.SCOPES.values() for s in scopes[:1])
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)


def refused(code):
    return urllib.error.HTTPError("https://x", code, "no", {}, None)


def fake(scope=ALL, refresh=None, probes=None):
    probes = probes or {}

    def http(url, headers=None, form=None):
        if form is not None:
            if isinstance(refresh, Exception):
                raise refresh
            return {"access_token": "tok-not-real", "scope": scope}
        for part, answer in probes.items():
            if part in url:
                if isinstance(answer, Exception):
                    raise answer
        return {}
    return http


@pytest.fixture
def creds(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_MCP_CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.delenv("HQ_GOOGLE_ACCOUNTS", raising=False)
    (tmp_path / "ada@example.com.json").write_text(json.dumps(
        {"client_id": "c", "client_secret": "s", "refresh_token": SECRET}))
    # Gmail's own sign-in, as the multi-gmail tool server keeps it.
    oauth, store = tmp_path / "gmail-oauth.json", tmp_path / "gmail-tokens.db"
    oauth.write_text(json.dumps({"installed": {"client_id": "g", "client_secret": "gs"}}))
    with sqlite3.connect(store) as con:
        con.execute("create table accounts (email text primary key, access_token text, refresh_token text, expiry text, scopes text, label text)")
        con.execute("insert into accounts (email, refresh_token) values ('ada@example.com', ?)", (SECRET,))
    monkeypatch.setenv("GMAIL_MCP_OAUTH", str(oauth))
    monkeypatch.setenv("GMAIL_MCP_TOKENS", str(store))
    return tmp_path


def test_google_ready_partly_expired_and_unreachable(creds):
    path = creds / "ada@example.com.json"
    ok = connections.google_account("ada@example.com", path, fake())
    assert ok["state"] == "ready" and set(ok["services"].values()) == {"ok"}
    # Calendar is refused and Docs was never granted: partly set up, each service says which.
    scope = " ".join(s for k, v in connections.SCOPES.items() if k != "docs" for s in v[:1])
    part = connections.google_account("ada@example.com", path, fake(scope, probes={"calendar": refused(403)}))
    assert part["state"] == "limited" and part["reason"] == "partly"
    assert part["services"] == {"gmail": "ok", "calendar": "refused", "drive": "ok", "docs": "missing", "sheets": "ok"}
    assert connections.google_account("ada@example.com", path, fake(refresh=refused(400)))["reason"] == "token_expired"
    assert connections.google_account("ada@example.com", path, fake(refresh=OSError("down")))["state"] == "unknown"
    assert connections.google_account("ada@example.com", creds / "none.json", fake())["reason"] == "no_sign_in"
    # A workspace sign-in with no Gmail scope still reads Gmail through Gmail's own sign-in;
    # an account missing from that store shows Gmail as missing, not the whole row as broken.
    no_mail = " ".join(s for k, v in connections.SCOPES.items() if k != "gmail" for s in v[:1])
    assert connections.google_account("ada@example.com", path, fake(no_mail))["state"] == "ready"
    other = creds / "bob@example.com.json"
    other.write_text(path.read_text())
    assert connections.google_account("bob@example.com", other, fake(no_mail))["services"]["gmail"] == "missing"
    assert SECRET not in json.dumps([ok, part])


def test_an_expected_account_with_no_file_is_its_own_row(creds, monkeypatch):
    monkeypatch.setenv("HQ_GOOGLE_ACCOUNTS", "grace@example.com, not an email")
    rows = connections.google(fake())
    assert [(r["name"], r["state"]) for r in rows] == [("ada@example.com", "ready"), ("grace@example.com", "not_set_up")]


def test_a_gmail_account_with_no_workspace_sign_in_is_its_own_row(creds):
    with sqlite3.connect(os.environ["GMAIL_MCP_TOKENS"]) as con:
        con.execute("insert into accounts (email, refresh_token) values ('hal@example.com', 'x')")
    rows = connections.google(fake())
    assert [(r["name"], r["state"], r["reason"]) for r in rows] == [
        ("ada@example.com", "ready", "ok"), ("hal@example.com", "not_set_up", "no_sign_in")]


def make_copy(root, account, stamp, age_s):
    folder = root / account
    folder.mkdir(parents=True)
    con = sqlite3.connect(folder / "messages.db")
    con.execute("create table messages (timestamp text)")
    con.execute("insert into messages values (?)", (stamp,))
    con.commit()
    con.close()
    t = NOW.timestamp() - age_s
    os.utime(folder / "messages.db", (t, t))


def test_whatsapp_fresh_stale_and_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(whatsapp, "COPY_ROOT", tmp_path)
    make_copy(tmp_path, "business", "2026-11-30 17:57:00+08:00", 120)
    make_copy(tmp_path, "personal", "2026-11-30 09:00:00+00:00", 3 * 3600)
    fresh = connections.whatsapp_copy("business", NOW)
    assert (fresh["state"], fresh["reason"], fresh["last_message_age_s"]) == ("ready", "ok", 180)
    stale = connections.whatsapp_copy("personal", NOW)
    assert (stale["state"], stale["reason"], stale["copy_age_s"]) == ("limited", "stale", 3 * 3600)
    monkeypatch.setattr(whatsapp, "COPY_ROOT", tmp_path / "gone")
    assert connections.whatsapp_copy("business", NOW)["reason"] == "no_copy"


def test_jev_key_present_private_or_missing(tmp_path):
    key = tmp_path / "key"
    assert connections.jev(key)["reason"] == "no_key"
    key.write_text(SECRET)
    key.chmod(0o644)
    assert connections.jev(key)["state"] == "limited"
    key.chmod(0o600)
    out = connections.jev(key)
    assert (out["state"], out["reason"]) == ("ready", "key_found") and SECRET not in json.dumps(out)


def test_a_failing_probe_is_one_row_and_the_answer_is_cached(monkeypatch):
    def boom():
        raise RuntimeError(f"secret {SECRET}")
    monkeypatch.setattr(connections, "google", boom)
    monkeypatch.setattr(connections, "whatsapp_copy", lambda a: connections._row("whatsapp", a, "ready", "ok"))
    monkeypatch.setattr(connections, "jev", lambda: connections._row("jev", "jev", "ready", "key_found"))
    connections._cache.update(at=0.0, report=None)
    first = connections.report(clock=lambda: 1000.0)
    assert [r["id"] for r in first["rows"]] == ["google:google", "whatsapp:business", "whatsapp:personal", "jev:jev"]
    assert first["rows"][0]["state"] == "unknown" and SECRET not in json.dumps(first) and first["cached"] is False
    assert connections.report(clock=lambda: 1030.0)["cached"] is True
    assert connections.report(clock=lambda: 1061.0)["cached"] is False

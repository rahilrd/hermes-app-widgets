"""``/app-widgets usage`` (usage.py): each service reads its own source into its own entry, a missing
key or a failing service is a state rather than an error, keys never come back, and nothing here
reaches the network (every HTTP call is a fake)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from harness import plugin_module, session

NOW = datetime(2026, 11, 27, 9, 30, tzinfo=timezone.utc)
SECRET = "sk-or-test-not-a-real-key"


@pytest.fixture
def usage(hermes, monkeypatch):
    module = plugin_module("usage")
    monkeypatch.setitem(module._cache, "report", None)
    for key in ("OPENROUTER_API_KEY", "ANTHROPIC_ADMIN_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    return module


def fake(answers):
    """A ``get`` that answers by URL ending and records what it was sent."""
    sent = []

    def get(url, headers, params=None):
        sent.append((url, headers, params))
        for ending, answer in answers.items():
            if url.endswith(ending):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected call {url}")
    get.sent = sent
    return get


def test_openrouter_reads_spend_limit_and_balance(usage, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    get = fake({"/key": {"data": {"usage": 7.25, "usage_daily": 0.5, "usage_weekly": 2.0, "usage_monthly": 7.25,
                                  "limit": 20, "limit_remaining": 12.75, "limit_reset": "monthly"}},
                "/credits": {"data": {"total_credits": 50, "total_usage": 31.5}}})
    out = usage.openrouter(get, now=NOW)
    assert out["state"] == "ready" and out["spend_usd"] == {"day": 0.5, "week": 2.0, "month": 7.25, "total": 7.25}
    assert (out["limit_usd"], out["limit_remaining_usd"], out["limit_resets_at"]) == (20.0, 12.75, "2026-12-01T00:00:00Z")
    assert out["balance_usd"] == 18.5
    assert get.sent[0][1] == {"Authorization": f"Bearer {SECRET}"}
    assert SECRET not in json.dumps(out)


def test_openrouter_without_a_key_or_a_balance(usage, monkeypatch):
    assert usage.openrouter(fake({}), now=NOW) == {"id": "openrouter", "state": "not_set_up", "reason": "no_key"}
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    out = usage.openrouter(fake({"/key": {"data": {"usage": 1}}, "/credits": RuntimeError("403")}), now=NOW)
    assert out["state"] == "ready" and out["notes"] == ["no_balance"] and "balance_usd" not in out


def test_anthropic_needs_an_admin_key(usage, monkeypatch):
    assert usage.anthropic(fake({}), now=NOW)["reason"] == "no_admin_key"
    monkeypatch.setenv("ANTHROPIC_ADMIN_API_KEY", "sk-ant-api03-user-key")
    assert usage.anthropic(fake({}), now=NOW) == {"id": "anthropic", "state": "limited", "reason": "not_admin_key"}


def test_anthropic_sums_cents_by_month_and_week(usage, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_ADMIN_API_KEY", "sk-ant-admin01-test")
    buckets = [{"starting_at": "2026-11-01T00:00:00Z", "results": [{"currency": "USD", "amount": "150.5"}]},
               {"starting_at": "2026-11-25T00:00:00Z", "results": [{"amount": "100"}, {"amount": "49.5"}]}]
    hours = [{"results": [{"uncached_input_tokens": 10, "output_tokens": 5,
                           "cache_creation": {"ephemeral_5m_input_tokens": 3}, "server_tool_use": {"web_search_requests": 2}}]}]
    get = fake({"/cost_report": {"data": buckets, "has_more": False},
                "/usage_report/messages": {"data": hours, "has_more": False}})
    out = usage.anthropic(get, now=NOW)
    assert out["spend_usd"] == {"week": 1.495, "month": 3.0}
    assert out["tokens"] == {"day": {"total": 18}}
    assert "no_balance_api" in out["notes"]
    assert get.sent[0][2]["starting_at"] == "2026-11-01T00:00:00Z" and get.sent[0][1]["anthropic-version"] == "2023-06-01"


def test_codex_reads_the_newest_reading_with_windows(usage, tmp_path):
    day = tmp_path / "2026" / "11" / "24"
    day.mkdir(parents=True)
    reading = {"timestamp": "2026-11-24T10:19:38.912Z", "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "limit_id": "codex", "primary": {"used_percent": 43.0, "window_minutes": 300, "resets_at": 1795527638},
        "secondary": {"used_percent": 7.0, "window_minutes": 10080, "resets_at": 1795759228}, "plan_type": "plus"}}}
    empty = {"timestamp": "2026-11-24T10:43:42Z", "payload": {"type": "token_count", "rate_limits": {
        "limit_id": "premium", "primary": None, "secondary": None, "used_percent": None}}}
    (day / "a.jsonl").write_text(json.dumps(reading) + "\n")
    (day / "b.jsonl").write_text(json.dumps(empty) + "\n")  # newer, but without a reading
    out = usage.codex(tmp_path)
    assert out["state"] == "ready" and out["plan"] == "plus" and out["read_at"] == "2026-11-24T10:19:38.912Z"
    assert out["windows"] == [{"minutes": 300, "used_percent": 43.0, "resets_at": "2026-11-24T13:40:38Z"},
                              {"minutes": 10080, "used_percent": 7.0, "resets_at": "2026-11-27T06:00:28Z"}]
    assert usage.codex(tmp_path / "none")["state"] == "not_set_up"


def test_claude_code_reads_the_bridge(usage, tmp_path):
    assert usage.claude_code(tmp_path / "missing.json")["reason"] == "no_bridge"
    bridge = tmp_path / "claude-code.json"
    bridge.write_text(json.dumps({"written_at": "2026-11-27T15:58:17+08:00",
                                  "tokens": {"day": {"input": 5, "output": 7, "text": "dropped"}, "week": {"input": 9}}}))
    out = usage.claude_code(bridge)
    assert out["state"] == "limited" and out["reason"] == "limits_not_exposed"
    assert out["tokens"] == {"day": {"input": 5, "output": 7}, "week": {"input": 9}}


def test_a_failing_service_is_its_own_state_and_the_answer_is_cached(usage, monkeypatch):
    class Refused(Exception):
        response = type("R", (), {"status_code": 401})()

    def refuses():
        raise Refused(f"401 for https://openrouter.ai?key={SECRET}")

    monkeypatch.setitem(usage.SOURCES, "openrouter", refuses)
    monkeypatch.setitem(usage.SOURCES, "anthropic", lambda: {"id": "anthropic", "state": "limited", "reason": "no_admin_key"})
    now = [1000.0]
    first = usage.report(clock=lambda: now[0])
    assert [s["id"] for s in first["services"]] == ["openrouter", "anthropic", "codex", "claude_code", "antigravity", "jev"]
    assert first["services"][0] == {"id": "openrouter", "state": "error", "reason": "refused", "http_status": 401}
    assert SECRET not in json.dumps(first) and first["cached"] is False
    now[0] += 30
    assert usage.report(refresh=True, clock=lambda: now[0])["cached"] is True  # a refresh waits a minute
    now[0] += 60
    assert usage.report(refresh=True, clock=lambda: now[0])["cached"] is False
    monkeypatch.setenv("ANTHROPIC_ADMIN_API_KEY", "sk-ant-admin01-test")  # Add Key… reads again at once
    assert usage.report(clock=lambda: now[0])["cached"] is False


def test_the_command_answers_the_app_and_refuses_messaging(usage, monkeypatch):
    from hermes_cli import plugins
    monkeypatch.setitem(usage.SOURCES, "openrouter", lambda: {"id": "openrouter", "state": "not_set_up", "reason": "no_key"})
    handler = plugins.get_plugin_command_handler("app-widgets")
    answer = json.loads(handler("usage {}"))
    assert answer["ok"] is True and answer["services"][0]["id"] == "openrouter"
    with session(platform="telegram", session_id="sess-tg", chat_id="1"):
        refused = json.loads(handler("usage {}"))
    assert refused == {"ok": False, "error": "/app-widgets usage is for the Hermes app, not telegram"}


def test_jev_reads_the_shared_status(usage, tmp_path):
    status = tmp_path / "status.json"
    assert usage.jev(status) == {"id": "jev", "state": "not_set_up", "reason": "no_status"}
    status.write_text('{"ok_at": "2026-11-30T20:10:44+0800"}')
    assert usage.jev(status) == {"id": "jev", "state": "ready", "read_at": "2026-11-30T20:10:44+08:00"}
    status.write_text('{"ok_at": "2026-11-30T20:10:44+0800", "fail_at": "2026-11-30T21:00:00+0800", "fail": "credits"}')
    assert usage.jev(status)["reason"] == "out_of_credits"
    status.write_text('{"ok_at": "2026-11-30T22:00:00+0800", "fail_at": "2026-11-30T21:00:00+0800", "fail": "credits"}')
    assert usage.jev(status)["state"] == "ready", "a good call after the top-up clears it"

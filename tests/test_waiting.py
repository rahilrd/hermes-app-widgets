"""Waiting On's Jev filter (waiting.py): without its settings file nothing is added, a message is judged once in
the background and its answer is kept, a refusal leaves chats unjudged and says so, and the allowlist wins. Jev
is a fake client (no network, no credits). Needs no Hermes checkout."""
from __future__ import annotations

import importlib
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("hww", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)])
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["hww"] = _pkg
_spec.loader.exec_module(_pkg)
waiting = importlib.import_module("hww.waiting")
whatsapp = importlib.import_module("hww.whatsapp")
store = importlib.import_module("hww.store")

CLIENT = """
CALLS = []
def _key():
    return "key-not-real"
def ask(state, questions, key):
    CALLS.append(len(state["msgs"]))
    answers = {}
    for i, m in state["msgs"].items():
        thanks = m["text"].startswith("Ok")
        answers[i + "_reply"] = {"choice": "no reply expected" if thanks else "reply expected", "confidence": 0.95 if thanks else 0.7}
        answers[i + "_job"] = {"choice": "Not work" if m["chat"] == "Mum" else "Job A", "confidence": 0.9}
    return {"answers": answers}
"""


def stamp(hours):
    return (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=hours)).isoformat(sep=" ", timespec="seconds")


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "copy"
    (root / "personal").mkdir(parents=True)
    con = sqlite3.connect(root / "personal" / "messages.db")
    con.executescript("""
        create table chats (jid text primary key, name text, last_message_time timestamp);
        create table messages (id text, chat_jid text, sender text, content text, timestamp timestamp, is_from_me boolean,
            media_type text, filename text, url text, media_key blob, file_sha256 blob, file_enc_sha256 blob, file_length integer);
    """)
    for jid, name, mid, text, hours in [("1@lid", "Alex", "a1", "Ok will do", 30), ("2@lid", "Mum", "b1", "Dinner?", 50),
                                        ("3@lid", "Sam", "c1", "Can you send the quote?", 70)]:
        con.execute("insert into chats values (?,?,?)", (jid, name, stamp(hours)))
        con.execute("insert into messages values (?,?,?,?,?,1,'','','',null,null,null,0)", (mid, jid, "me", text, stamp(hours)))
    con.commit()
    con.close()
    monkeypatch.setattr(whatsapp, "COPY_ROOT", root)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(store, "data_dir", lambda: data)
    (tmp_path / "client.py").write_text(CLIENT)
    monkeypatch.setattr(waiting, "_spawn", lambda run: run())  # judged inline
    loaded = []
    real = waiting._client
    monkeypatch.setattr(waiting, "_client", lambda path: loaded.append(real(path)) or loaded[-1])
    monkeypatch.setattr(waiting, "loaded", loaded, raising=False)
    return data, tmp_path


def configure(data, tmp, **more):
    (data / "waiting-jev.json").write_text(json.dumps(
        {"client": str(tmp / "client.py"), "context": "ctx", "jobs": {"Job A": "a job", "Not work": "personal"}, **more}))


def chats():
    answer = whatsapp.chats({"account": "personal"})
    return answer, {c["name"]: c for c in answer["chats"]}


def test_without_the_settings_file_nothing_is_added(env):
    answer, by = chats()
    assert answer["waiting"] == {"jev": "not_set_up"}
    assert not {"expects_reply", "job", "work"} & by["Alex"].keys()


def test_each_message_is_judged_once_and_the_answer_is_kept(env):
    data, tmp = env
    configure(data, tmp)
    first, _ = chats()
    assert first["waiting"] == {"jev": "ready", "pending": 3}  # the list answers before the judging lands
    answer, by = chats()
    assert answer["waiting"] == {"jev": "ready", "pending": 0}
    assert by["Alex"]["expects_reply"] is False and by["Alex"]["expects_reply_conf"] == 0.95
    assert by["Sam"]["expects_reply"] is True and by["Sam"]["job"] == "Job A" and by["Sam"]["work"] is True
    assert by["Mum"]["work"] is False and "job" not in by["Mum"]
    chats()
    assert [c.CALLS for c in waiting.loaded] == [[3]]  # one request, never repeated


def test_the_allowlist_wins_over_jev(env):
    data, tmp = env
    configure(data, tmp, work_jids=["2@lid"])
    chats()
    _, by = chats()
    assert by["Mum"]["work"] is True


def test_a_refusal_leaves_chats_unjudged_and_says_unavailable(env):
    data, tmp = env
    configure(data, tmp)
    (tmp / "client.py").write_text(CLIENT.replace('    CALLS.append', '    raise SystemExit("JEV OUT OF CREDITS: top up")\n    CALLS.append'))
    chats()
    answer, by = chats()
    assert answer["waiting"] == {"jev": "unavailable", "reason": "credits", "pending": 3}
    assert "expects_reply" not in by["Alex"]


def test_the_daily_cap_stops_judging(env, monkeypatch):
    data, tmp = env
    configure(data, tmp)
    monkeypatch.setattr(waiting, "DAILY_CAP", 2)
    chats()
    answer, _ = chats()
    assert answer["waiting"]["pending"] == 1  # two judged today, the third waits for tomorrow


def test_a_chat_that_moved_on_is_not_judged(env):
    data, tmp = env
    configure(data, tmp)
    chat = {"jid": "1@lid", "name": "Alex", "time": "2026-11-27T10:00:00+08:00"}
    assert waiting._context("personal", chat, "not-the-last-id") is None

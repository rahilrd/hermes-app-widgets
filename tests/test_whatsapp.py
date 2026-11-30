"""``/app-widgets whatsapp.*`` (whatsapp.py): reads a made-up copy of a WhatsApp bridge's store, names
chats the way WhatsApp does, keeps WhatsApp's order and flags, carries replies, links and photos, keeps
the app's pins, and is never offered to a messaging platform."""
from __future__ import annotations

import base64
import json
import sqlite3

import pytest

from harness import plugin_module, session


@pytest.fixture
def wa(hermes, tmp_path, monkeypatch):
    module = plugin_module("whatsapp")
    root = tmp_path / "copy"
    (root / "business" / "avatars").mkdir(parents=True)
    con = sqlite3.connect(root / "business" / "messages.db")
    con.executescript("""
        create table chats (jid text primary key, name text, last_message_time timestamp);
        create table messages (id text, chat_jid text, sender text, content text, timestamp timestamp, is_from_me boolean,
            media_type text, filename text, url text, media_key blob, file_sha256 blob, file_enc_sha256 blob, file_length integer);
        create table message_extras (id text, chat_jid text, quoted_id text, quoted_sender text, quoted_text text,
            link_url text, link_title text, link_description text, thumbnail blob);
        insert into chats values ('111@lid', '111', '2026-11-27 17:00:00+08:00');
        insert into chats values ('222@g.us', 'Site Team', '2026-11-27 16:00:00+08:00');
        insert into chats values ('333@lid', '333', '2026-11-27 15:00:00+08:00');
        insert into messages values ('m1', '111@lid', '111', 'Which gate?', '2026-11-27 17:00:00+08:00', 0, '', '', '', null, null, null, 0);
        insert into messages values ('m0', '111@lid', '999', 'Lorry at 9?', '2026-11-27 16:50:00+08:00', 1, '', '', '', null, null, null, 0);
        insert into messages values ('g1', '222@g.us', '111', '', '2026-11-27 16:00:00+08:00', 0, 'audio', 'a.ogg', '', null, null, null, 0);
        update messages set content = '[voice note] Ceiling done' where id = 'g1';
        insert into message_extras values ('m1', '111@lid', 'm0', '999', 'Lorry at 9?', 'https://example.com', 'Map', 'Gates', x'FFD8');
    """)
    con.commit()
    con.close()
    names = sqlite3.connect(root / "business" / "whatsapp.db")
    names.executescript("""
        create table whatsmeow_contacts (our_jid text, their_jid text, first_name text, full_name text, push_name text,
            business_name text, redacted_phone text);
        create table whatsmeow_lid_map (lid text primary key, pn text);
        create table whatsmeow_chat_settings (our_jid text, chat_jid text, muted_until bigint, pinned boolean, archived boolean);
        insert into whatsmeow_contacts values ('me', '6591234567@s.whatsapp.net', 'Ah', 'Alex Tan', 'AS', '', '');
        insert into whatsmeow_lid_map values ('111', '6591234567');
        insert into whatsmeow_chat_settings values ('me', '333@lid', 0, 1, 0);
        insert into whatsmeow_chat_settings values ('me', '222@g.us', -1, 0, 1);
    """)
    names.commit()
    names.close()
    (root / "business" / "avatars" / "111@lid.jpg").write_bytes(b"\xff\xd8photo")
    (root / "business" / "avatars" / "333@lid.jpg").write_bytes(b"")
    monkeypatch.setattr(module, "COPY_ROOT", root)
    return module


def test_the_list_carries_names_flags_and_last_messages(wa):
    answer = wa.chats({"account": "business"})
    chats = {c["jid"]: c for c in answer["chats"]}
    assert [c["jid"] for c in answer["chats"]] == ["111@lid", "222@g.us", "333@lid"]
    assert chats["111@lid"]["name"] == "Alex Tan"
    assert chats["111@lid"]["last"] == "Which gate?"
    assert chats["111@lid"]["avatar"] is not None
    assert chats["333@lid"]["avatar"] is None  # an empty file means no photo
    assert chats["333@lid"]["pinned"] and not chats["333@lid"]["archived"]
    assert chats["222@g.us"]["archived"] and chats["222@g.us"]["muted"]
    assert chats["222@g.us"]["last"] == "Voice note: Ceiling done"
    assert chats["222@g.us"]["last_sender"] == "Alex Tan"


def test_a_chat_archived_under_its_other_jid_reads_archived(wa):
    # WhatsApp kept the setting under the number; the list knows the chat by its LID.
    con = sqlite3.connect(wa.COPY_ROOT / "business" / "whatsapp.db")
    con.execute("insert into whatsmeow_chat_settings values ('me', '6591234567@s.whatsapp.net', 0, 0, 1)")
    con.commit()
    con.close()
    chats = {c["jid"]: c for c in wa.chats({"account": "business"})["chats"]}
    assert chats["111@lid"]["archived"]


def test_a_broadcast_list_follows_its_senders_archived_chat(wa):
    # A seller's broadcast list arrives under its own @broadcast chat; WhatsApp shows it in his chat,
    # which Rahil archived, so it must read archived (and carry his name) instead of needing him.
    con = sqlite3.connect(wa.COPY_ROOT / "business" / "messages.db")
    con.execute("insert into chats values ('555@broadcast', '111', '2026-11-27 18:00:00+08:00')")
    con.execute("insert into messages values ('b1', '555@broadcast', '111', 'Stock list', '2026-11-27 18:00:00+08:00', 0, '', '', '', null, null, null, 0)")
    con.commit()
    con.close()
    con = sqlite3.connect(wa.COPY_ROOT / "business" / "whatsapp.db")
    con.execute("insert into whatsmeow_chat_settings values ('me', '111@lid', 0, 0, 1)")
    con.commit()
    con.close()
    chats = {c["jid"]: c for c in wa.chats({"account": "business"})["chats"]}
    assert chats["555@broadcast"]["archived"]
    assert chats["555@broadcast"]["name"] == "Alex Tan"


def test_messages_carry_replies_links_and_transcripts(wa):
    messages = wa.messages({"account": "business", "jid": "111@lid"})["messages"]
    assert [m["id"] for m in messages] == ["m0", "m1"]
    reply = messages[1]
    assert reply["quoted"] == {"id": "m0", "text": "Lorry at 9?", "sender": None}
    assert reply["link"]["title"] == "Map"
    assert base64.b64decode(reply["thumbnail"]) == b"\xff\xd8"
    voice = wa.messages({"account": "business", "jid": "222@g.us"})["messages"][0]
    assert voice["kind"] == "audio" and voice["transcript"] == "Ceiling done" and voice["text"] == ""


def test_avatars_and_pins(wa):
    found = wa.avatars({"account": "business", "jids": ["111@lid", "333@lid", "not a jid"]})["avatars"]
    assert base64.b64decode(found["111@lid"]) == b"\xff\xd8photo"
    assert found["333@lid"] is None and "not a jid" not in found
    assert wa.pin({"account": "business", "jid": "333@lid", "pinned": True})["app_pins"] == ["333@lid"]
    assert wa.pin({"account": "business", "jid": "111@lid", "pinned": True})["app_pins"] == ["111@lid", "333@lid"]
    assert wa.chats({"account": "business"})["app_pins"] == ["111@lid", "333@lid"]
    assert wa.pin({"account": "business", "jid": "111@lid", "pinned": False})["app_pins"] == ["333@lid"]


def test_settled_chats_are_kept_and_listed(wa):
    """Settle (1.10.0): kept on the gateway beside the pins, so the iPhone and the Mac agree."""
    assert wa.chats({"account": "business"})["settled"] == {}
    marks = wa.settle({"account": "business", "jid": "333@lid", "settled": True})["settled"]
    assert list(marks) == ["333@lid"] and marks["333@lid"].endswith("Z")
    assert wa.chats({"account": "business"})["settled"] == marks
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": False})["settled"] == {}
    assert wa.settle({"account": "business", "jid": "not a jid", "settled": True})["ok"] is False


def test_not_now_is_kept_beside_the_settles_until_its_time(wa):
    """Not Now (1.13.0): the chat waits until a time, not settled, in the same file as the settles."""
    from datetime import datetime, timedelta, timezone
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    answer = wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": soon})
    assert answer["settled"] == {} and list(answer["later"]) == ["333@lid"]
    assert answer["later"]["333@lid"]["until"].endswith("Z") and answer["later"]["333@lid"]["at"].endswith("Z")
    assert wa.chats({"account": "business"})["later"] == answer["later"]
    # A settle elsewhere keeps it; settling this chat, or bringing it back, clears it.
    assert wa.settle({"account": "business", "jid": "111@lid", "settled": True})["later"] == answer["later"]
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": True})["later"] == {}
    wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": soon})
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": False})["later"] == {}
    assert wa.chats({"account": "business"})["settled"] == {"111@lid": wa.chats({"account": "business"})["settled"]["111@lid"]}
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": past})["ok"] is False
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": True, "until": soon})["ok"] is False
    assert wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": "tomorrow"})["ok"] is False
    # A mark whose time has passed is gone from the answers, without waiting for the next settle.
    import json
    wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": soon})
    data = json.loads(wa._settled_path().read_text())
    data["later"]["business"]["333@lid"]["until"] = past.replace("+00:00", "Z")
    wa._settled_path().write_text(json.dumps(data))
    assert wa.chats({"account": "business"})["later"] == {}


def test_the_settles_and_not_now_marks_come_from_one_read_of_the_file(wa, monkeypatch):
    """Another device settles a chat between two reads of the file: a chat that was waiting (Not Now) must still
    be in one list, never in neither, or it flashes back into Needs You until the next refresh."""
    from datetime import datetime, timedelta, timezone
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    wa.settle({"account": "business", "jid": "333@lid", "settled": False, "until": soon})
    real = wa._settled_path()
    reads = []

    class Racing:
        def read_text(self):
            text = real.read_text()
            reads.append(1)
            if len(reads) == 1:  # right after the first read, another device settles the chat
                monkeypatch.setattr(wa, "_settled_path", lambda: real)
                wa.settle({"account": "business", "jid": "333@lid", "settled": True})
            return text

    monkeypatch.setattr(wa, "_settled_path", lambda: Racing())
    answer = wa.chats({"account": "business"})
    assert len(reads) == 1
    assert "333@lid" in answer["settled"] or "333@lid" in answer["later"]


def test_bad_input_is_refused_not_raised(wa):
    assert wa.chats({"account": "work"})["ok"] is False
    assert wa.messages({"account": "business", "jid": "x; drop table"})["ok"] is False
    assert wa.chats({"account": "personal"})["error"] == "not_set_up"


def test_the_apps_own_chats_are_answered_and_messaging_is_refused(wa):
    """The app runs these commands inside its own chats, which Hermes 0.23.4 marks ``local`` (Bot Mode)
    or ``tui``; refusing those left the app's Watchman list at "Couldn't Load WhatsApp" (27 Nov 2026)."""
    from hermes_cli import plugins
    handler = plugins.get_plugin_command_handler("app-widgets")
    for platform in ("local", "tui", "cli", "api_server"):
        with session(platform=platform, session_id=f"sess-{platform}", chat_id="1"):
            assert json.loads(handler('whatsapp.chats {"account":"business"}'))["ok"] is True, platform
    with session(platform="telegram", session_id="sess-tg", chat_id="1"):
        refused = json.loads(handler('whatsapp.chats {"account":"business"}'))
    assert refused == {"ok": False, "error": "/app-widgets whatsapp.chats is for the Hermes app, not telegram"}


def test_recheck_writes_one_request_file(wa, tmp_path, monkeypatch):
    """Recheck (1.12.0): one request file for the watcher, never created when its folder is missing."""
    folder = tmp_path / "requests"
    monkeypatch.setattr(wa, "REQUESTS", folder)
    assert wa.recheck({"account": "business", "jids": ["111@lid"]}) == {"ok": False, "error": "not_set_up",
                                                                       "note": "The WhatsApp watcher's requests folder is missing."}
    assert not folder.exists()
    folder.mkdir()
    answer = wa.recheck({"account": "business", "jids": ["111@lid", "222@g.us", "111@lid"], "reason": "all"})
    assert answer["ok"] is True and answer["asked_at"].endswith("Z")
    (path,) = folder.iterdir()
    assert path.name.endswith(".json") and len(path.stem.rsplit("-", 1)[1]) == 8
    assert path.stat().st_mode & 0o777 == 0o660
    assert json.loads(path.read_text()) == {"account": "business", "jids": ["111@lid", "222@g.us"], "asked_at": answer["asked_at"]}
    # 1.12.4: Stop marks its request so the watcher drops this account's Rechecks still waiting.
    path.unlink()
    stopped = wa.recheck({"account": "personal", "jids": ["333@lid"], "reason": "stop"})
    (path,) = folder.iterdir()
    assert json.loads(path.read_text()) == {"account": "personal", "jids": ["333@lid"], "asked_at": stopped["asked_at"], "stop": True}


def test_recheck_refuses_bad_input_without_writing(wa, tmp_path, monkeypatch):
    folder = tmp_path / "requests"
    folder.mkdir()
    monkeypatch.setattr(wa, "REQUESTS", folder)
    for args in ({"account": "work", "jids": ["111@lid"]}, {"account": "business", "jids": []},
                 {"account": "business", "jids": "111@lid"}, {"account": "business", "jids": ["x; rm"]},
                 {"account": "business", "jids": ["1@lid"] * 61}, {"account": "business", "jids": ["1@lid"], "reason": "now"}):
        assert wa.recheck(args)["ok"] is False
    assert list(folder.iterdir()) == []
    assert wa.recheck({"account": "business", "jids": [f"{n}@lid" for n in range(60)]})["ok"] is True


def test_teach_writes_a_lesson_request_and_refuses_bad_input(wa, tmp_path, monkeypatch):
    """Teach (1.13.2): a request file like Recheck's, carrying the person's lesson."""
    folder = tmp_path / "requests"
    folder.mkdir()
    monkeypatch.setattr(wa, "REQUESTS", folder)
    for args in ({"account": "business", "jid": "111@lid"}, {"account": "business", "jid": "111@lid", "needs": "yes"},
                 {"account": "work", "jid": "111@lid", "needs": True}, {"account": "business", "jid": "x; rm", "needs": True},
                 {"account": "business", "jid": "111@lid", "needs": True, "why": "x" * 201},
                 {"account": "business", "jid": "111@lid", "needs": True, "why": 5}):
        assert wa.teach(args)["ok"] is False
    assert list(folder.iterdir()) == []
    answer = wa.teach({"account": "business", "jid": "222@g.us", "needs": False, "why": " For the vendor "})
    (path,) = folder.iterdir()
    assert json.loads(path.read_text()) == {"account": "business", "jids": ["222@g.us"], "asked_at": answer["asked_at"],
                                            "teach": {"needs": False, "why": "For the vendor"}}
    path.unlink()
    wa.teach({"account": "business", "jid": "111@lid", "needs": True, "why": "  "})
    (path,) = folder.iterdir()
    assert json.loads(path.read_text())["teach"] == {"needs": True}
    assert wa.chats({"account": "business"})["teach"] is True


def test_a_document_carries_its_copied_file_and_nothing_outside_its_chat(wa):
    """File (1.13.3): the absolute path of a document's copied file, only inside that chat's folder."""
    root = wa.COPY_ROOT / "business"
    (root / "111@lid").mkdir()
    (root / "111@lid" / "Quote R2.pdf").write_bytes(b"%PDF-1.4")
    (root / "secret.txt").write_text("x")
    con = sqlite3.connect(root / "messages.db")
    con.execute("insert into messages values ('d1', '111@lid', '111', '', '2026-11-27 17:01:00+08:00', 0, 'document', 'Quote R2.pdf', '', null, null, null, 0)")
    con.execute("insert into messages values ('d2', '111@lid', '111', '', '2026-11-27 17:02:00+08:00', 0, 'document', '../secret.txt', '', null, null, null, 0)")
    con.execute("insert into messages values ('d3', '111@lid', '111', '', '2026-11-27 17:03:00+08:00', 0, 'document', 'Gone.pdf', '', null, null, null, 0)")
    con.commit()
    con.close()
    found = {m["id"]: m for m in wa.messages({"account": "business", "jid": "111@lid"})["messages"]}
    assert found["d1"]["file"] == str((root / "111@lid" / "Quote R2.pdf").resolve())
    assert "file" not in found["d2"] and "file" not in found["d3"]


def test_a_direct_chat_carries_the_persons_other_id(wa):
    chats = {c["jid"]: c for c in wa.chats({"account": "business"})["chats"]}
    assert chats["111@lid"]["alt"] == "6591234567@s.whatsapp.net"
    assert "alt" not in chats["222@g.us"] and "alt" not in chats["333@lid"]


def test_mentions_show_names_and_the_own_number_as_you(wa):
    """28 Nov 2026: a group message read "@181750802206962 could we do This" (Rahil's own number)."""
    assert wa._mentions("@1110000 could we do this? cc @6591234567 and @12345678", {"1110000": "Alex Tan", "6591234567": "Alex Tan"},
                        {"9990000"}) == "@Alex Tan could we do this? cc @Alex Tan and @12345678"
    assert wa._mentions("@9990000 see this", {}, {"9990000"}) == "@You see this"
    assert wa._mentions("no mention, 2026", {}, set()) == "no mention, 2026"

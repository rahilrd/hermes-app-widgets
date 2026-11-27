"""phone_photos (photos.py): a call waits for the app's answer through the root's files, gives up
plainly when no app answers, and keeps only checked facts and real JPEGs."""
from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path

from harness import plugin_module

JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 64).decode()


def _wait_for_request(pending):
    for _ in range(100):
        requests = pending()
        if requests:
            return requests
        time.sleep(0.05)
    return []


def test_the_tool_is_on_the_api_servers_tool_list(hermes):
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools
    from toolsets import resolve_toolset
    assert set(resolve_toolset("phone")) == {"phone_photos"}
    assert "phone" in _get_platform_tools(load_config(), "api_server", include_default_mcp_servers=False)


def test_no_app_means_a_plain_answer_not_a_hang(widgets):
    widgets.photos.wait = 0.3
    started = time.monotonic()
    answer = json.loads(widgets.phone_photos({"action": "search", "query": "wallpaper"}, session_id="sess-app"))
    assert time.monotonic() - started < 2
    assert answer["ok"] is False and answer["error"] == "phone_not_reachable" and "open HQ" in answer["note"]
    assert widgets.photos.pending()["requests"] == []  # withdrawn, so a late app doesn't answer it


def test_the_app_answers_through_the_command(hermes):
    plugins, _core = hermes
    handler = plugins.get_plugin_command_handler("app-widgets")
    instance = plugin_module("")._instance()
    out = {}
    args = {"action": "search", "from": "2026-11-01", "to": "2026-11-20", "n": 2, "near": {"lat": 18.5, "lon": 73.8}}
    call = threading.Thread(target=lambda: out.update(json.loads(instance.phone_photos(args, session_id="sess-app"))))
    call.start()
    requests = _wait_for_request(lambda: json.loads(handler("photos.pending {}"))["requests"])
    assert len(requests) == 1
    request = requests[0]
    assert request["args"] == {"action": "search", "from": "2026-11-01", "to": "2026-11-20", "n": 2,
                               "near": {"lat": 18.5, "lon": 73.8, "km": 5.0}}
    too_many = {"request_id": request["id"], "photos": [{"id": f"A{i}", "jpeg": JPEG} for i in range(3)]}
    assert json.loads(handler("photos.answer " + json.dumps(too_many)))["ok"] is False
    not_jpeg = {"request_id": request["id"], "photos": [{"id": "A", "jpeg": base64.b64encode(b"<html>").decode()}]}
    assert json.loads(handler("photos.answer " + json.dumps(not_jpeg)))["ok"] is False
    good = {"request_id": request["id"], "photos": [
        {"id": "ABC-1/L0/001", "taken": "2026-11-12T10:00:00+05:30", "kind": "photo", "favorite": True,
         "width": 4032, "height": 3024, "lat": 18.52, "lon": 73.85, "labels": ["wallpaper", "room"], "jpeg": JPEG,
         "secret": "dropped"}]}
    assert json.loads(handler("photos.answer " + json.dumps(good))) == {"ok": True, "saved": 1}
    assert json.loads(handler("photos.answer " + json.dumps(good)))["ok"] is False  # the first answer wins
    call.join(5)
    assert out["ok"] is True and len(out["photos"]) == 1
    photo = out["photos"][0]
    assert "secret" not in photo and "jpeg" not in photo and photo["labels"] == ["wallpaper", "room"]
    path = Path(photo["path"])
    assert path.read_bytes() == base64.b64decode(JPEG) and path.stat().st_mode & 0o777 == 0o600
    assert json.loads(handler("photos.pending {}"))["requests"] == []


def test_arguments_are_checked_before_anything_is_asked(widgets):
    for args in ({"action": "delete"}, {"action": "get"}, {"action": "search", "n": 50},
                 {"action": "search", "from": "yesterday"}, {"action": "search", "near": {"lat": 200, "lon": 0}},
                 {"action": "search", "from": "2026-11-02", "to": "2026-11-01"}):
        answer = json.loads(widgets.phone_photos(args, session_id="sess-app"))
        assert answer["error"] == "invalid", args
    assert widgets.photos.pending()["requests"] == []


def test_helpers_never_see_the_photos(widgets):
    widgets.subagent_start(child_session_id="sess-child")
    answer = json.loads(widgets.phone_photos({"action": "search"}, session_id="sess-child"))
    assert answer["error"] == "subagent"
    assert widgets.photos.pending()["requests"] == []


def test_the_app_can_say_it_has_no_access(widgets):
    out = {}
    widgets.photos.wait = 5
    call = threading.Thread(target=lambda: out.update(json.loads(
        widgets.phone_photos({"action": "get", "id": "X1"}, session_id="sess-app"))))
    call.start()
    requests = _wait_for_request(lambda: widgets.photos.pending()["requests"])
    assert widgets.photos.answer({"request_id": requests[0]["id"], "error": "no_access"}) == {"ok": True}
    call.join(5)
    assert out["error"] == "no_access" and "Settings" in out["note"]

"""``/app-widgets reports.*`` (report_projects.py): Reports' project pins, names, merges and hidden
ones, kept on the gateway so every device agrees, checked and never offered to a messaging platform."""
from __future__ import annotations

import json

import pytest

from harness import plugin_module, session


@pytest.fixture
def rp(hermes):
    return plugin_module("report_projects")


def test_changes_are_kept_and_answered_whole(rp):
    assert rp.projects({}) == {"ok": True, "pins": [], "renames": {}, "merges": {}, "hidden": [], "read": []}
    rp.project({"action": "pin", "name": "Saint Thomas"})
    rp.project({"action": "pin", "name": "Pune Anusha"})
    rp.project({"action": "rename", "name": "Pune Anusha", "value": "Pune"})
    rp.project({"action": "merge", "name": "Saint Thomas Suites", "value": "Saint Thomas"})
    answer = rp.project({"action": "hide", "name": "Old Job"})
    assert answer == {"ok": True, "pins": ["Saint Thomas", "Pune Anusha"], "renames": {"Pune Anusha": "Pune"},
                      "merges": {"Saint Thomas Suites": "Saint Thomas"}, "hidden": ["Old Job"], "read": []}
    assert rp.projects({}) == answer
    rp.project({"action": "unpin", "name": "Saint Thomas"})
    rp.project({"action": "rename", "name": "Pune Anusha"})
    rp.project({"action": "unmerge", "name": "Saint Thomas Suites"})
    assert rp.project({"action": "show", "name": "Old Job"}) == {
        "ok": True, "pins": ["Pune Anusha"], "renames": {}, "merges": {}, "hidden": [], "read": []}


def test_read_marks_are_kept_beside_the_pins(rp):
    rp.project({"action": "pin", "name": "Saint Thomas"})
    assert rp.project({"action": "read", "ids": ["ops:m12", "ops:m13", "ops:m12"]})["read"] == ["ops:m12", "ops:m13"]
    answer = rp.project({"action": "unread", "ids": ["ops:m12"]})
    assert answer["read"] == ["ops:m13"] and "Saint Thomas" in answer["pins"]
    assert rp.projects({})["read"] == ["ops:m13"]
    for args in ({"action": "read"}, {"action": "read", "ids": []}, {"action": "read", "ids": ["x" * 201]},
                 {"action": "read", "ids": ["bad\nid"]}, {"action": "read", "ids": [7]},
                 {"action": "read", "ids": ["a"] * 501}):
        assert rp.project(args)["ok"] is False, args
    assert rp.projects({})["read"] == ["ops:m13"]


def test_read_marks_keep_the_newest(rp):
    for start in range(0, rp.MAX_READ + 500, 500):
        rp.project({"action": "read", "ids": [f"ops:m{n}" for n in range(start, start + 500)]})
    read = rp.projects({})["read"]
    assert len(read) == rp.MAX_READ and read[-1] == f"ops:m{rp.MAX_READ + 499}" and "ops:m0" not in read


def test_bad_input_is_refused_not_raised(rp):
    before = rp.projects({})
    for args in ({}, {"action": "pin"}, {"action": "drop", "name": "A"}, {"action": "pin", "name": "x" * 121},
                 {"action": "pin", "name": "bad\nname"}, {"action": "pin", "name": 7},
                 {"action": "merge", "name": "A", "value": "A"}, {"action": "rename", "name": "A", "value": ""}):
        assert rp.project(args)["ok"] is False, args
    assert rp.projects({}) == before


def test_messaging_platforms_are_refused(hermes):
    from hermes_cli import plugins
    handler = plugins.get_plugin_command_handler("app-widgets")
    with session(platform="local", session_id="sess-local", chat_id="1"):
        assert json.loads(handler("reports.projects {}"))["ok"] is True
    with session(platform="telegram", session_id="sess-tg", chat_id="1"):
        refused = json.loads(handler("reports.projects {}"))
    assert refused == {"ok": False, "error": "/app-widgets reports.projects is for the Hermes app, not telegram"}

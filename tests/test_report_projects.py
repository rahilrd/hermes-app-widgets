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
    assert rp.projects({}) == {"ok": True, "pins": [], "renames": {}, "merges": {}, "hidden": []}
    rp.project({"action": "pin", "name": "Saint Thomas"})
    rp.project({"action": "pin", "name": "Pune Anusha"})
    rp.project({"action": "rename", "name": "Pune Anusha", "value": "Pune"})
    rp.project({"action": "merge", "name": "Saint Thomas Suites", "value": "Saint Thomas"})
    answer = rp.project({"action": "hide", "name": "Old Job"})
    assert answer == {"ok": True, "pins": ["Saint Thomas", "Pune Anusha"], "renames": {"Pune Anusha": "Pune"},
                      "merges": {"Saint Thomas Suites": "Saint Thomas"}, "hidden": ["Old Job"]}
    assert rp.projects({}) == answer
    rp.project({"action": "unpin", "name": "Saint Thomas"})
    rp.project({"action": "rename", "name": "Pune Anusha"})
    rp.project({"action": "unmerge", "name": "Saint Thomas Suites"})
    assert rp.project({"action": "show", "name": "Old Job"}) == {
        "ok": True, "pins": ["Pune Anusha"], "renames": {}, "merges": {}, "hidden": []}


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

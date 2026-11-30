"""``/app-widgets reports.*`` (1.11.0): how the app shows Reports → Projects, kept on the gateway so
the iPhone and the Mac agree (the app's docs/tasks.md §8.1). One JSON file in the plugin's data folder,
beside the WhatsApp pins and settles:

- ``reports.projects {}``: ``{pins: [name], renames: {original: shown}, merges: {from: into},
  hidden: [name]}``.
- ``reports.project {action, name, value?}``: one change (``pin``, ``unpin``, ``rename`` with the
  shown name as ``value`` or none to undo, ``merge`` into ``value``, ``unmerge``, ``hide``, ``show``),
  answering the whole settings.
- ``reports.project {action: "read" | "unread", ids: [id]}`` (1.14.0): the reports read, by the app's
  report id, so a report read on the iPhone is read on the Mac too. At most 500 ids a call; the
  settings keep the newest ``MAX_READ`` and answer them as ``read``.

Names are a project's name as its reports file it: strings of at most 120 characters, no control
characters; each list and map holds at most 500. Report ids are at most 200 characters.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MAX_NAME = 120
MAX_ENTRIES = 500
ACTIONS = ("pin", "unpin", "rename", "merge", "unmerge", "hide", "show")
MAX_ID = 200
MAX_IDS = 500  # read marks a call
# ponytail: the newest 5000 read marks; an older report the app still lists would read unread again.
MAX_READ = 5000


def _path() -> Path:
    from .store import data_dir
    return data_dir() / "report-projects.json"


def _name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > MAX_NAME or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


def _id(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > MAX_ID or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


def _read() -> dict:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    names = lambda key: [n for n in (data.get(key) or []) if _name(n)][:MAX_ENTRIES] if isinstance(data.get(key), list) else []
    pairs = lambda key: {k: v for k, v in (data.get(key) or {}).items() if _name(k) and _name(v)} if isinstance(data.get(key), dict) else {}
    read = [i for i in data.get("read") or [] if _id(i)][-MAX_READ:] if isinstance(data.get("read"), list) else []
    return {"pins": names("pins"), "renames": pairs("renames"), "merges": pairs("merges"), "hidden": names("hidden"),
            "read": read}


def _write(settings: dict) -> None:
    import contextlib
    import os
    import tempfile
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(settings, out)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _locked():
    import contextlib
    import fcntl
    @contextlib.contextmanager
    def _guard():
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return _guard()


def projects(args: dict) -> dict:
    return {"ok": True, **_read()}


def _reads(action: str, args: dict) -> dict:
    ids = args.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > MAX_IDS or not all(_id(i) for i in ids):
        return {"ok": False, "error": f"ids must be 1 to {MAX_IDS} report ids of at most {MAX_ID} characters"}
    with _locked():
        settings = _read()
        changed = set(ids)
        settings["read"] = ([i for i in settings["read"] if i not in changed]
                            + (list(dict.fromkeys(ids)) if action == "read" else []))[-MAX_READ:]
        _write(settings)
    return {"ok": True, **settings}


def project(args: dict) -> dict:
    if args.get("action") in ("read", "unread"):
        return _reads(args["action"], args)
    action, name = args.get("action"), _name(args.get("name"))
    if action not in ACTIONS or not name:
        return {"ok": False, "error": "action must be one of " + ", ".join(ACTIONS) + ", with a name"}
    value = args.get("value")
    with _locked():
        settings = _read()
        if action in ("pin", "unpin"):
            settings["pins"] = [n for n in settings["pins"] if n != name] + ([name] if action == "pin" else [])
        elif action in ("hide", "show"):
            settings["hidden"] = [n for n in settings["hidden"] if n != name] + ([name] if action == "hide" else [])
        elif action == "rename":
            settings["renames"].pop(name, None)
            if value is not None:
                shown = _name(value)
                if not shown:
                    return {"ok": False, "error": "value must be a name of at most 120 characters"}
                settings["renames"][name] = shown
        elif action == "merge":
            into = _name(value)
            if not into or into == name:
                return {"ok": False, "error": "value must name another project"}
            cursor, seen = into, {name}
            while cursor in settings["merges"]:
                if cursor in seen:
                    return {"ok": False, "error": "merge would create a cycle"}
                seen.add(cursor)
                cursor = settings["merges"][cursor]
            if cursor in seen:
                return {"ok": False, "error": "merge would create a cycle"}
            settings["merges"][name] = into
        else:
            settings["merges"].pop(name, None)
        if any(len(settings[key]) > MAX_ENTRIES for key in settings if key != "read"):
            return {"ok": False, "error": f"at most {MAX_ENTRIES} entries each"}
        _write(settings)
    return {"ok": True, **settings}


COMMANDS = {"reports.projects": projects, "reports.project": project}

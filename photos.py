"""``phone_photos``: a Bot finds photos in the person's iPhone library by asking the app.

Nothing of the library lives on the gateway. A tool call files a request and waits; the app, open on
the iPhone, sees the call start (or comes to the front), reads the open requests
(``/app-widgets photos.pending``), searches its library with PhotoKit and Apple's on-device labels,
and answers with at most ``MAX_RESULTS`` small JPEGs (``photos.answer``). The plugin saves them as
owner-only files the agent can look at (``vision_analyze``) or show (``MEDIA:<path>``). With no app
to answer, the call gives up after ``WAIT_S`` and says to open the app. docs/photos.md.

Files live in ``<Hermes root>/widgets/photos/``: ``requests/<id>.json``, ``answers/<id>.json`` and
``files/<id>/<n>.jpg``, swept after ``KEEP_S``. Every Hermes process shares the root, so the tool
(the gateway's process) and the command (the backend's) meet there; the store's lock makes the
first answer win.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from .store import ID_ALPHABET, Store

TOOL = "phone_photos"
ACTIONS = ("search", "get")
# How long a call waits for the app. A turn holds while it waits, so it's short, and a person
# opening the app within it still gets the answer.
WAIT_S = 25.0
POLL_S = 0.25
MAX_RESULTS = 8
MAX_QUERY = 100
MAX_THUMB_BYTES = 200_000
MAX_FULL_BYTES = 6_000_000
MAX_LABELS = 8
KEEP_S = 86_400
REQUEST_ID = re.compile(r"^p_[A-Za-z0-9]{10}$")
PHOTO_ID = re.compile(r"^[A-Za-z0-9/_+=.-]{1,100}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

class PhotoError(Exception):
    pass


def _clean_args(args: Any) -> dict:
    """The call's arguments as the app gets them: known keys only, each checked."""
    if not isinstance(args, dict) or args.get("action") not in ACTIONS:
        raise PhotoError(f"action is one of {', '.join(ACTIONS)}")
    action = args["action"]
    if action == "get":
        photo = args.get("id")
        if not isinstance(photo, str) or not PHOTO_ID.match(photo):
            raise PhotoError("get needs id, from search")
        return {"action": "get", "id": photo}
    out: dict[str, Any] = {"action": "search"}
    query = args.get("query")
    if query not in (None, ""):
        if not isinstance(query, str) or len(query) > MAX_QUERY:
            raise PhotoError(f"query is text of at most {MAX_QUERY} characters")
        out["query"] = query.strip()
    for key in ("from", "to"):
        value = args.get(key)
        if value not in (None, ""):
            if not isinstance(value, str) or not DATE.match(value):
                raise PhotoError(f"{key} is a day, YYYY-MM-DD")
            out[key] = value
    if "from" in out and "to" in out and out["to"] < out["from"]:
        raise PhotoError("from must be on or before to")
    for key in ("favorites", "screenshots"):
        if isinstance(args.get(key), bool):
            out[key] = args[key]
    near = args.get("near")
    if near not in (None, {}):
        try:
            lat, lon, km = float(near["lat"]), float(near["lon"]), float(near.get("km", 5))
        except (TypeError, KeyError, ValueError):
            raise PhotoError("near is {lat, lon, km}") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < km <= 500):
            raise PhotoError("near: lat -90…90, lon -180…180, km above 0 and at most 500")
        out["near"] = {"lat": lat, "lon": lon, "km": km}
    count = args.get("n", 4)
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_RESULTS:
        raise PhotoError(f"n is a whole number from 1 to {MAX_RESULTS}")
    out["n"] = count
    return out


def _photo(value: Any, limit: int) -> tuple[dict, bytes]:
    """One photo from the app's answer: its facts (known keys, checked) and its JPEG."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not PHOTO_ID.match(value["id"]):
        raise PhotoError("each photo needs an id")
    try:
        jpeg = base64.b64decode(value.get("jpeg") or "", validate=True)
    except (ValueError, TypeError):
        raise PhotoError("jpeg must be base64") from None
    if not jpeg.startswith(b"\xff\xd8\xff") or len(jpeg) > limit:
        raise PhotoError(f"jpeg must be a JPEG of at most {limit} bytes")
    facts: dict[str, Any] = {"id": value["id"]}
    if isinstance(value.get("taken"), str) and len(value["taken"]) <= 40:
        facts["taken"] = value["taken"]
    if value.get("kind") in ("photo", "screenshot"):
        facts["kind"] = value["kind"]
    if isinstance(value.get("favorite"), bool):
        facts["favorite"] = value["favorite"]
    for key in ("width", "height"):
        if isinstance(value.get(key), int) and not isinstance(value.get(key), bool) and 0 < value[key] < 100_000:
            facts[key] = value[key]
    for key, bound in (("lat", 90), ("lon", 180)):
        if isinstance(value.get(key), (int, float)) and not isinstance(value.get(key), bool) and abs(value[key]) <= bound:
            facts[key] = round(float(value[key]), 4)
    labels = value.get("labels")
    if isinstance(labels, list):
        facts["labels"] = [label[:40] for label in labels if isinstance(label, str)][:MAX_LABELS]
    return facts, jpeg


class Photos:
    def __init__(self, store: Store, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, wait: float = WAIT_S):
        self.store, self.clock, self.sleep, self.wait = store, clock, sleep, wait

    @property
    def dir(self) -> Path:
        return self.store.dir / "photos"

    def _write(self, path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _read(self, path: Path) -> Any:
        return self.store._load(path)

    # -- the tool

    def call(self, args: Any) -> dict:
        try:
            request = _clean_args(args)
        except PhotoError as exc:
            return {"ok": False, "error": "invalid", "note": str(exc)}
        self.sweep()
        request_id = "p_" + "".join(secrets.choice(ID_ALPHABET) for _ in range(10))
        with self.store.locked():
            self._write(self.dir / "requests" / f"{request_id}.json",
                        {"id": request_id, "at": self.clock(), "args": request})
        deadline = self.clock() + self.wait
        answer_path = self.dir / "answers" / f"{request_id}.json"
        while True:
            answer = self._read(answer_path)
            if answer is not None:
                return answer
            if self.clock() >= deadline:
                break
            self.sleep(POLL_S)
        with self.store.locked():
            (self.dir / "requests" / f"{request_id}.json").unlink(missing_ok=True)
            answer = self._read(answer_path)  # answered as it gave up
        return answer or {
            "ok": False, "error": "phone_not_reachable",
            "note": "The user's iPhone didn't answer: the Hermes app (HQ) has to be open on it, connected to this "
                    "gateway with Bot Mode. Ask the user to open HQ on their iPhone, then try again."}

    # -- the app's commands

    def pending(self) -> dict:
        """Requests still waiting: what the app answers."""
        now, out = self.clock(), []
        folder = self.dir / "requests"
        for path in sorted(folder.glob("p_*.json")) if folder.exists() else []:
            record = self._read(path)
            if record and now - float(record.get("at", 0)) <= self.wait and not (self.dir / "answers" / path.name).exists():
                out.append({"id": record["id"], "args": record["args"]})
        return {"ok": True, "requests": out}

    def answer(self, args: dict) -> dict:
        request_id = str(args.get("request_id") or "")
        if not REQUEST_ID.match(request_id):
            return {"ok": False, "error": "request_id is required"}
        error = args.get("error")
        with self.store.locked():
            request = self._read(self.dir / "requests" / f"{request_id}.json")
            answer_path = self.dir / "answers" / f"{request_id}.json"
            if request is None or answer_path.exists():
                return {"ok": False, "error": "no such request, or answered already"}
            if error is not None:
                if error not in ("no_access", "not_found"):
                    return {"ok": False, "error": "error is no_access or not_found"}
                note = ("The user hasn't let HQ read their photos. They can allow it in HQ: Settings → Setup → Photos."
                        if error == "no_access" else "No photo has that id on the phone. Search again.")
                self._write(answer_path, {"ok": False, "error": error, "note": note})
                return {"ok": True}
            raw = args.get("photos")
            full = request["args"]["action"] == "get"
            limit = 1 if full else request["args"].get("n", MAX_RESULTS)
            if not isinstance(raw, list) or len(raw) > limit:
                return {"ok": False, "error": f"photos is a list of at most {limit}"}
            try:
                checked = [_photo(value, MAX_FULL_BYTES if full else MAX_THUMB_BYTES) for value in raw]
            except PhotoError as exc:
                return {"ok": False, "error": str(exc)}
            folder = self.dir / "files" / request_id
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            found = []
            for index, (facts, jpeg) in enumerate(checked, 1):
                path = folder / f"{index}.jpg"
                path.write_bytes(jpeg)
                os.chmod(path, 0o600)
                found.append({**facts, "path": str(path)})
            if found:
                note = ("Thumbnails from the user's iPhone, newest first: look with vision_analyze(path), show one "
                        "with MEDIA:<path>, get a photo at full size with action get and its id. Labels are Apple's "
                        "guesses. Files go after a day." if not full else
                        "The photo at full size: look with vision_analyze(path), show it with MEDIA:<path>.")
            else:
                note = "Nothing matches on the phone. Try fewer or other words, or only a date range."
            self._write(answer_path, {"ok": True, "photos": found, "note": note})
        return {"ok": True, "saved": len(found)}

    def sweep(self) -> None:
        """Requests, answers and files older than ``KEEP_S``."""
        cutoff = self.clock() - KEEP_S
        for sub in ("requests", "answers", "files"):
            folder = self.dir / sub
            for path in folder.iterdir() if folder.exists() else []:
                try:
                    if path.stat().st_mtime < cutoff:
                        shutil.rmtree(path) if path.is_dir() else path.unlink()
                except OSError:
                    pass

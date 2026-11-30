"""Waiting On's Jev filter (1.16.0): ``whatsapp.chats`` carries, for each chat the person sent the last
message of, whether that message expects a reply and which job the chat is about (docs/setup.md §4.27 and
docs/pulse.md §1 in the app's repository).

Jev judges each message once, in a background thread, so ``whatsapp.chats`` never waits for it. The answer is
kept in ``waiting-judged.json`` in the plugin's data folder, keyed by account, chat and last message id; a chat
answers with what is kept and nothing more until its message is judged. Everything private (the job list, the
people context, the path of the Jev client, an allowlist of work chats) lives in one file the person makes,
``waiting-jev.json`` in the same folder; the plugin holds none of it. Without that file nothing is added and
the app says Jev filtering is not set up.

``waiting-jev.json``: ``{"client": "<path of the Jev client module>", "context": "<who is who>", "jobs":
{"<job>": "<what it is>", ..., "Not work": "<personal chats>"}, "work_jids": ["<chat id>", ...]}``. The client
module offers ``ask(state, questions, key)`` and ``_key()`` (it may exit the process on a refusal: that is caught).
``work_jids`` is optional: a personal-account chat on it is work whatever Jev says.

Added to each chat in the list: ``expects_reply`` (bool), ``expects_reply_conf`` (0 to 1), ``job`` (text) and
``work`` (bool). A field is left out when nothing is known. The answer gains ``waiting: {jev, pending, reason?}``:
``jev`` is ``ready``, ``not_set_up`` or ``unavailable`` (Jev failed or has no credits; retried after a pause).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import whatsapp

logger = logging.getLogger("hermes_app_widgets")

CONFIG_FILE = "waiting-jev.json"
CACHE_FILE = "waiting-judged.json"
BATCH = 20  # messages per Jev request, two questions each: 40 questions, as the WhatsApp judge sends
DAILY_CAP = 400  # messages judged a day
RETRY_AFTER = 1800  # seconds Jev is left alone after a failure
KEEP = 30 * 86400
WINDOW = 15 * 86400  # chats waiting longer than the app shows (14 days) aren't judged
NOT_WORK = "Not work"
NOT_WORK_MIN = 0.8  # a chat leaves the work list only when Jev is this sure
JOB_MIN = 0.6  # a job shows on a row only when Jev is this sure
REPLY = {
    "reply expected": "Rahil asks, requests, proposes or follows up, so the other person is expected to answer",
    "no reply expected": "Rahil only acknowledges, confirms, thanks, shares a file or photo, or closes the conversation",
}

_lock = threading.Lock()  # one judging run at a time
_spawn = lambda run: threading.Thread(target=run, daemon=True).start()  # noqa: E731  (tests run it inline)


def _dir() -> Path:
    from .store import data_dir
    return data_dir()


def config() -> dict | None:
    try:
        cfg = json.loads((_dir() / CONFIG_FILE).read_text())
    except (OSError, ValueError):
        return None
    ok = isinstance(cfg, dict) and isinstance(cfg.get("client"), str) and isinstance(cfg.get("context"), str) \
        and isinstance(cfg.get("jobs"), dict) and cfg["jobs"] and all(isinstance(v, str) for v in cfg["jobs"].values())
    return cfg if ok else None


def _read() -> dict:
    try:
        data = json.loads((_dir() / CACHE_FILE).read_text())
        return data if isinstance(data, dict) and isinstance(data.get("judged"), dict) else {"judged": {}}
    except (OSError, ValueError):
        return {"judged": {}}


def _update(change) -> None:
    """Read, change and write the cache under its lock (the judging thread and ``whatsapp.chats`` both touch it)."""
    path = _dir() / CACHE_FILE
    with whatsapp._locked(path):
        data = _read()
        change(data)
        cutoff = time.time() - KEEP
        data["judged"] = {k: v for k, v in data["judged"].items() if v.get("at", 0) >= cutoff}
        whatsapp._write(path, data)


def _client(path: str) -> Any:
    """The Jev client module at ``path``; its own folder is on the import path while it loads."""
    folder = str(Path(path).resolve().parent)
    sys.path.insert(0, folder)
    try:
        spec = importlib.util.spec_from_file_location("waiting_jev_client", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(folder)


def _key(account: str, jid: str, mid: str) -> str:
    return f"{account}:{jid}:{mid}"


def _fields(entry: dict | None, allowed: bool) -> dict:
    """What a chat answers with: what is kept for its message, and the allowlist."""
    out: dict[str, Any] = {}
    if entry:
        out["expects_reply"] = entry["reply"] == "reply expected"
        out["expects_reply_conf"] = entry["rc"]
        job, jc = entry.get("job"), entry.get("jc", 0)
        if job == NOT_WORK and jc >= NOT_WORK_MIN:
            out["work"] = False
        elif job and job != NOT_WORK:
            out["work"] = True
            if jc >= JOB_MIN:
                out["job"] = job
    if allowed:
        out["work"] = True
    return out


def _context(account: str, chat: dict, mid: str) -> dict | None:
    """The message and the 4 before it, for Jev; None when the chat has moved on since the list was read."""
    got = whatsapp.messages({"account": account, "jid": chat["jid"], "limit": 5})
    rows = got.get("messages") if got.get("ok") else None
    if not rows or rows[-1]["id"] != mid:
        return None

    def line(m: dict) -> str:
        return f"{'Rahil' if m['from_me'] else m['sender'] or chat['name']}: {(m['text'] or '[' + m['kind'] + ']')[:200]}"
    last = rows[-1]
    return {"chat": chat["name"], "time": str(chat["time"])[:16], "sender": "Rahil",
            "before": [line(m) for m in rows[:-1]], "text": (last["text"] or f"[{last['kind']}]")[:600]}


def _ask(client: Any, key: str, cfg: dict, batch: list[tuple[str, dict]]) -> dict[str, dict]:
    """One Jev request for up to BATCH messages: does Rahil's message expect a reply, and which job is it about."""
    state = {"context": cfg["context"], "msgs": {f"m{i}": m for i, (_, m) in enumerate(batch)}}
    questions: dict[str, dict] = {}
    for i in range(len(batch)):
        text = f"`msgs.m{i}.text`"
        questions[f"m{i}_reply"] = {"type": "choice", "criteria": REPLY, "instructions":
                                    f"Using `context`, the chat name and `msgs.m{i}.before`, does Rahil's message {text} expect a reply from the other person?"}
        questions[f"m{i}_job"] = {"type": "choice", "criteria": cfg["jobs"], "instructions":
                                  f"Using `context`, the chat name and `msgs.m{i}.before`, which job or stream is {text} about?"}
    answers = client.ask(state, questions, key)["answers"]
    found: dict[str, dict] = {}
    for i, (key_, _) in enumerate(batch):
        reply, job = answers.get(f"m{i}_reply") or {}, answers.get(f"m{i}_job") or {}
        if reply.get("choice") in REPLY:
            found[key_] = {"at": time.time(), "reply": reply["choice"], "rc": round(float(reply.get("confidence") or 0), 3)}
            if job.get("choice") in cfg["jobs"]:
                found[key_].update(job=job["choice"], jc=round(float(job.get("confidence") or 0), 3))
    return found


def _run(cfg: dict, work: list[tuple[str, str, dict, str]]) -> None:
    """The judging thread. A refusal, no credits or a missing key ends the run and leaves the rest unjudged."""
    try:
        client = _client(cfg["client"])
        key = client._key()
        for start in range(0, len(work), BATCH):
            batch = []
            for k, account, chat, mid in work[start:start + BATCH]:
                context = _context(account, chat, mid)
                if context:
                    batch.append((k, context))
            if not batch:
                continue
            found = _ask(client, key, cfg, batch)
            day = time.strftime("%Y-%m-%d")

            def save(data: dict, found: dict = found, n: int = len(batch)) -> None:
                data["judged"].update(found)
                data["count"] = (data["count"] if data.get("day") == day else 0) + n
                data["day"] = day
                data.pop("unavailable", None)
            _update(save)
    except (Exception, SystemExit) as exc:  # the client exits the process when Jev refuses
        credits = "CREDITS" in str(exc)
        logger.info("widgets: waiting: Jev failed (%s)", type(exc).__name__)
        try:
            _update(lambda data: data.update(unavailable={"reason": "credits" if credits else "error", "until": time.time() + RETRY_AFTER}))
        except Exception as inner:
            logger.info("widgets: waiting: keeping the failure failed (%s)", type(inner).__name__)
    finally:
        _lock.release()


def annotate(account: str, chats: list[dict], ids: dict[str, str]) -> dict:
    """Adds the kept answers to ``chats`` (the list ``whatsapp.chats`` is about to return) and starts judging
    the chats the person sent the last message of that aren't judged yet. ``ids``: chat id to its last message
    id. Answers the ``waiting`` state. Never raises."""
    try:
        cfg = config()
        if not cfg:
            return {"jev": "not_set_up"}
        data = _read()
        judged = data["judged"]
        allowed = set(cfg.get("work_jids") or []) if account == "personal" else set()
        now = time.time()
        todo = []
        for chat in chats:
            mid = ids.get(chat["jid"])
            chat.update(_fields(judged.get(_key(account, chat["jid"], mid)) if mid else None,
                                bool(allowed & {chat["jid"], chat.get("alt")})))
            when = whatsapp._when(chat["time"])
            if (mid and chat["last_from_me"] and not chat["archived"] and not chat["muted"] and when
                    and now - when.timestamp() <= WINDOW and _key(account, chat["jid"], mid) not in judged):
                todo.append((_key(account, chat["jid"], mid), account, chat, mid))
        down = data.get("unavailable") or {}
        if down.get("until", 0) > now:
            return {"jev": "unavailable", "reason": down.get("reason", "error"), "pending": len(todo)}
        used = data.get("count", 0) if data.get("day") == time.strftime("%Y-%m-%d") else 0
        waiting = len(todo)
        todo = todo[:max(0, DAILY_CAP - used)]
        if todo and _lock.acquire(blocking=False):
            _spawn(lambda: _run(cfg, todo))
        return {"jev": "ready", "pending": waiting}
    except Exception as exc:
        logger.info("widgets: waiting: annotate failed (%s)", type(exc).__name__)
        return {"jev": "unavailable", "reason": "error"}

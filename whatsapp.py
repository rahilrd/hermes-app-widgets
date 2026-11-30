"""``/app-widgets whatsapp.*`` (1.9.0): the person's WhatsApp chat list and messages, read-only, for the
app's WhatsApp Watch (docs/tasks.md §8.2 in the app's repository).

It reads a one-way copy of a WhatsApp bridge's store that a helper on the Mac refreshes every minute
(``COPY_ROOT/<account>/``): ``messages.db`` (chats, messages and ``message_extras``: replies, link
previews and thumbnails), ``whatsapp.db`` (contact names, the LID map and chat settings, never login
keys) and ``avatars/<jid>.jpg`` (profile photos; an empty file means none). Nothing here writes to the
copy or reaches WhatsApp. Pins made in the app are kept in the plugin's own data folder.

- ``whatsapp.chats {account, limit}``: chats as WhatsApp orders them, with names, the last message,
  WhatsApp's pinned, archived and muted flags, and the app's pins.
- Waiting On's Jev filter (1.16.0, waiting.py): each chat the person sent the last message of can carry
  ``expects_reply``, ``expects_reply_conf``, ``job`` and ``work``, and the answer carries ``waiting``.
- ``whatsapp.messages {account, jid, limit, before}``: one chat's newest messages, oldest first.
- ``whatsapp.avatars {account, jids}``: profile photos, base64.
- ``whatsapp.pin {account, jid, pinned}``: pins or unpins a chat in the app.
- Mentions (1.12.1): ``@<number>`` in a message shows as ``@<name>``, and the account's own number as ``@You``,
  as WhatsApp shows them.
- ``whatsapp.settle {account, jid, settled}`` (1.10.0): marks a chat as not needing the person now, or
  takes the mark off; answers the account's marks, ``{jid: ISO time}``. ``whatsapp.chats`` carries them
  as ``settled``, so every device the person uses agrees. From 1.12.0 it also says ``recheck: true``, so the
  app knows ``whatsapp.recheck`` is there without trying it.
- Not Now (1.13.0): ``whatsapp.settle {account, jid, settled: false, until}`` keeps the chat out of the
  person's Needs You until ``until`` (an ISO time), without settling it. It is kept in the same file
  as the settle marks and answered beside them as ``later``, ``{jid: {at, until}}``, by
  ``whatsapp.settle`` and ``whatsapp.chats``. Any settle call clears it; ``settled: false`` alone
  brings the chat back now. Marks past their time are dropped.
- ``whatsapp.recheck {account, jids, reason?}`` (1.12.0): asks Watchman to read these chats afresh. It
  writes one request file into ``REQUESTS`` for the watcher on the Mac, which wakes Watchman's job.
- ``whatsapp.teach {account, jid, needs, why?}`` (1.13.2): the person tells Watchman a chat did (``needs: true``)
  or didn't need them. It writes a request file like Recheck's, with ``teach: {needs, why}``; the watcher keeps
  it as a lesson for Jev and, for ``needs: true``, has Watchman read the chat again and write a draft.
  ``whatsapp.chats`` says ``teach: true``.
- File (1.13.3): a document whose file the copy holds (``COPY_ROOT/<account>/<jid>/<filename>``) carries
  ``file``, its absolute path on this Mac, so the app can open it through the gateway's file download.
- Other id (1.13.2): a direct chat carries ``alt``, the same person's other JID (their number for a LID chat,
  their LID for a number chat), from the LID map, so the app finds a report filed under either.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

COPY_ROOT = Path(os.environ.get("HQ_WHATSAPP_COPY") or "/Users/Shared/hermes-wa")
REQUESTS = Path(os.environ.get("HQ_WHATSAPP_REQUESTS") or "/Users/Shared/hermes-wa-watch/requests")
MAX_RECHECK = 60
MAX_WHY = 200
REASONS = ("row", "chat", "all", "stop")
ACCOUNTS = ("business", "personal")
JID = re.compile(r"[0-9A-Za-z.:_-]{1,64}@(s\.whatsapp\.net|lid|g\.us|broadcast|newsletter|bot)")
MAX_CHATS = 300
MAX_MESSAGES = 200
MAX_AVATARS = 60
KINDS = {"image": "Photo", "video": "Video", "audio": "Voice note", "document": "Document", "sticker": "Sticker"}


def _account(args: dict) -> str | None:
    account = str(args.get("account") or "")
    return account if account in ACCOUNTS else None


def _jid(value: Any) -> str | None:
    value = str(value or "")
    return value if JID.fullmatch(value) else None


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)


def _names(account: str, chats: sqlite3.Connection) -> dict[str, str]:
    """User part of a JID → the name WhatsApp shows: the address book's, else the business or push name."""
    names = {j.split("@")[0]: n for j, n in chats.execute("select jid, name from chats") if n and not n.isdigit()}
    wa_path = COPY_ROOT / account / "whatsapp.db"
    if wa_path.exists():
        with closing(_connect(wa_path)) as wa:
            contacts = {j.split("@")[0]: n for j, n in wa.execute(
                "select their_jid, coalesce(nullif(full_name, ''), nullif(business_name, ''), nullif(push_name, '')) "
                "from whatsmeow_contacts order by full_name != ''") if n}
            contacts.update({lid: contacts[pn] for lid, pn in wa.execute("select lid, pn from whatsmeow_lid_map")
                             if pn in contacts})
            names.update(contacts)
    return names


MENTION = re.compile(r"@(\d{6,20})\b")


def _own(account: str) -> set[str]:
    """The account's own number and LID (user parts), from the chat settings' ``our_jid`` and the LID map."""
    path = COPY_ROOT / account / "whatsapp.db"
    if not path.exists():
        return set()
    try:
        with closing(_connect(path)) as wa:
            own = {str(j).split("@")[0].split(":")[0] for (j,) in wa.execute("select distinct our_jid from whatsmeow_chat_settings") if j}
            own |= {str(lid) for lid, pn in wa.execute("select lid, pn from whatsmeow_lid_map") if str(pn) in own}
            return own
    except sqlite3.Error:
        return set()


def _mentions(text: str, names: dict[str, str], own: set[str]) -> str:
    """``@6591234567`` as ``@Ah Shee``, the account's own as ``@You``; an unknown number stays as it is."""
    if "@" not in text:
        return text
    return MENTION.sub(lambda m: "@You" if m.group(1) in own else f"@{names[m.group(1)]}" if m.group(1) in names else m.group(0), text)


def _alts(account: str) -> dict[str, str]:
    """A person's two JIDs, each to the other: ``<lid>@lid`` ↔ ``<number>@s.whatsapp.net``."""
    path = COPY_ROOT / account / "whatsapp.db"
    if not path.exists():
        return {}
    try:
        with closing(_connect(path)) as wa:
            pairs = [(f"{lid}@lid", f"{pn}@s.whatsapp.net") for lid, pn in wa.execute("select lid, pn from whatsmeow_lid_map")]
    except sqlite3.Error:
        return {}
    return {**dict(pairs), **{pn: lid for lid, pn in pairs}}


def _settings(account: str) -> dict[str, tuple[bool, bool, bool]]:
    """Chat JID → (pinned, archived, muted) as set in WhatsApp."""
    path = COPY_ROOT / account / "whatsapp.db"
    if not path.exists():
        return {}
    import time
    now = int(time.time())
    try:
        with closing(_connect(path)) as wa:
            found = {jid: (bool(p), bool(a), m == -1 or m > now) for jid, m, p, a in wa.execute(
                "select chat_jid, muted_until, pinned, archived from whatsmeow_chat_settings")}
            # One person has two JIDs (their number and their LID); WhatsApp may keep the setting
            # under either, so an archived chat read as active when the list used the other.
            for lid, pn in wa.execute("select lid, pn from whatsmeow_lid_map"):
                by_lid, by_pn = f"{lid}@lid", f"{pn}@s.whatsapp.net"
                if by_lid in found and by_pn not in found:
                    found[by_pn] = found[by_lid]
                elif by_pn in found and by_lid not in found:
                    found[by_lid] = found[by_pn]
            return found
    except sqlite3.Error:
        return {}


def _preview(kind: str | None, content: str | None) -> str:
    text = (content or "").strip()
    if text.startswith("[voice note]"):
        text = text[len("[voice note]"):].strip()
    if kind in KINDS:
        return f"{KINDS[kind]}: {text}" if text else KINDS[kind]
    return text


def _iso(value: str | None) -> str | None:
    """``2026-11-27 17:39:00+08:00`` → ``2026-11-27T17:39:00+08:00``."""
    return value.replace(" ", "T", 1) if value else None


def _avatar_stamp(account: str, jid: str) -> int | None:
    path = COPY_ROOT / account / "avatars" / f"{jid}.jpg"
    try:
        stat = path.stat()
    except OSError:
        return None
    return int(stat.st_mtime) if stat.st_size else None


def _pins_path() -> Path:
    from .store import data_dir
    return data_dir() / "whatsapp-pins.json"


def _app_pins() -> dict[str, list[str]]:
    try:
        data = json.loads(_pins_path().read_text())
        return {a: [j for j in data.get(a, []) if _jid(j)] for a in ACCOUNTS}
    except (OSError, ValueError, AttributeError):
        return {a: [] for a in ACCOUNTS}


def _settled_path() -> Path:
    from .store import data_dir
    return data_dir() / "whatsapp-settled.json"


def _marks() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, dict[str, str]]]]:
    """The settle marks and the Not Now marks (1.13.0, ``later``: ``{account: {jid: {at, until}}}``, those still
    waiting), both from one read of the file. Two reads could straddle another device's settle, which moves
    a chat from one list to the other, and show the chat in neither."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    try:
        data = json.loads(_settled_path().read_text())
    except (OSError, ValueError):
        data = {}
    try:
        settled = {a: {j: t for j, t in (data.get(a) or {}).items() if _jid(j) and isinstance(t, str)} for a in ACCOUNTS}
    except AttributeError:
        settled = {a: {} for a in ACCOUNTS}
    try:
        later = data.get("later") or {}
        waiting = {a: {j: {"at": m["at"], "until": m["until"]} for j, m in (later.get(a) or {}).items()
                       if _jid(j) and isinstance(m, dict) and _when(m.get("at")) and _when(m.get("until"))
                       and _when(m["until"]) > now} for a in ACCOUNTS}
    except AttributeError:
        waiting = {a: {} for a in ACCOUNTS}
    return settled, waiting


def _when(value: Any):
    """An ISO time with its zone, as an aware datetime, else None."""
    from datetime import datetime
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _write(path: Path, data: Any) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _locked(path: Path):
    import fcntl
    @contextlib.contextmanager
    def _guard():
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return _guard()


MAX_AVATAR_BYTES = 256 * 1024
MAX_AVATARS_TOTAL_BYTES = 2 * 1024 * 1024


def chats(args: dict) -> dict:
    account = _account(args)
    if not account:
        return {"ok": False, "error": "account must be business or personal"}
    path = COPY_ROOT / account / "messages.db"
    if not path.exists():
        return {"ok": False, "error": "not_set_up", "note": f"No WhatsApp copy for {account} on this gateway."}
    limit = max(1, min(int(args.get("limit") or 200), MAX_CHATS))
    settings = _settings(account)
    alts = _alts(account)
    app_pins = _app_pins()[account]
    with closing(_connect(path)) as con:
        names = _names(account, con)
        rows = con.execute(
            "select jid, name, last_message_time from chats where jid != 'status@broadcast' "
            "order by last_message_time desc limit ?", (limit,)).fetchall()
        wanted = [r[0] for r in rows]
        last: dict[str, tuple] = {}
        if wanted:
            marks = ",".join("?" * len(wanted))
            for chat, content, ts, me, kind, sender, mid in con.execute(
                    f"select chat_jid, content, timestamp, is_from_me, media_type, sender, id from ("
                    f"select *, row_number() over (partition by chat_jid order by timestamp desc) as rn "
                    f"from messages where chat_jid in ({marks})) where rn = 1", wanted):
                last[chat] = (content, ts, me, kind, sender, mid)
    own = _own(account)
    out = []
    last_ids: dict[str, str] = {}
    for jid, stored, last_time in rows:
        user = jid.split("@")[0]
        name = names.get(user) or (stored if stored and not stored.isdigit() else None) or "+" + user
        content, ts, me, kind, sender, mid = last.get(jid, (None, None, False, None, None, None))
        last_ids[jid] = mid
        pinned, archived, muted = settings.get(jid, (False, False, False))
        if jid.endswith("@broadcast") and sender:
            # A broadcast list arrives under its own chat, which WhatsApp never archives or mutes: WhatsApp
            # shows it in the sender's chat, so it takes that chat's flags and name.
            own_chat = settings.get(f"{sender}@lid") or settings.get(f"{sender}@s.whatsapp.net")
            if own_chat:
                pinned, archived, muted = own_chat
            name = names.get(str(sender)) or name
        group = jid.endswith("@g.us")
        out.append({
            "jid": jid, "name": name, "group": group,
            "time": _iso(ts or (str(last_time) if last_time else None)),
            "last": _mentions(_preview(kind, content), names, own), "last_from_me": bool(me),
            "last_sender": None if me or not group else names.get(str(sender or ""), sender),
            "pinned": pinned, "archived": archived, "muted": muted,
            "avatar": _avatar_stamp(account, jid),
            **({"alt": alts[jid]} if jid in alts else {}),
        })
    settled, later = _marks()
    from . import waiting
    return {"ok": True, "account": account, "chats": out, "app_pins": app_pins, "settled": settled[account],
            "later": later[account], "recheck": True, "teach": True, "waiting": waiting.annotate(account, out, last_ids)}


def messages(args: dict) -> dict:
    account, jid = _account(args), _jid(args.get("jid"))
    if not account or not jid:
        return {"ok": False, "error": "account and jid are required"}
    path = COPY_ROOT / account / "messages.db"
    if not path.exists():
        return {"ok": False, "error": "not_set_up"}
    limit = max(1, min(int(args.get("limit") or 80), MAX_MESSAGES))
    before = str(args.get("before") or "9999")
    with closing(_connect(path)) as con:
        names = _names(account, con)
        has_extras = con.execute("select 1 from sqlite_master where name = 'message_extras'").fetchone() is not None
        extras = ("e.quoted_id, e.quoted_sender, e.quoted_text, e.link_url, e.link_title, e.link_description, e.thumbnail"
                  if has_extras else "null, null, null, null, null, null, null")
        join = "left join message_extras e on e.id = m.id and e.chat_jid = m.chat_jid" if has_extras else ""
        rows = con.execute(
            f"select m.id, m.sender, m.content, m.timestamp, m.is_from_me, m.media_type, m.filename, {extras} "
            f"from messages m {join} where m.chat_jid = ? and replace(m.timestamp, ' ', 'T') < ? "
            f"order by m.timestamp desc limit ?", (jid, before.replace(" ", "T"), limit)).fetchall()
        has_earlier = len(rows) == limit
    own = _own(account)
    out = []
    for mid, sender, content, ts, me, kind, filename, qid, qsender, qtext, lurl, ltitle, ldesc, thumb in reversed(rows):
        text = _mentions((content or "").strip(), names, own)
        transcript = None
        if kind == "audio" and text.startswith("[voice note]"):
            transcript, text = text[len("[voice note]"):].strip() or None, ""
        item: dict[str, Any] = {
            "id": mid, "time": _iso(ts), "from_me": bool(me),
            "sender": None if me else names.get(str(sender or ""), "+" + str(sender or "")),
            "text": text, "kind": kind or "text",
        }
        if kind == "document" and filename:
            item["filename"] = filename
            path = _copied_file(account, jid, filename)
            if path:
                item["file"] = path
        if transcript:
            item["transcript"] = transcript
        if qid:
            item["quoted"] = {"id": qid, "text": _mentions(qtext or "", names, own),
                              "sender": names.get(str(qsender or ""), None) if qsender else None}
        if lurl:
            item["link"] = {"url": lurl, "title": ltitle or "", "description": ldesc or ""}
        if thumb:
            item["thumbnail"] = base64.b64encode(thumb).decode()
        out.append(item)
    return {"ok": True, "account": account, "jid": jid, "messages": out, "has_earlier": has_earlier}


def _copied_file(account: str, jid: str, filename: str) -> str | None:
    """The copy's file for a message, when it is there and stays inside the chat's own folder."""
    folder = (COPY_ROOT / account / jid).resolve()
    try:
        path = (folder / filename).resolve()
    except (OSError, ValueError):
        return None
    return str(path) if path.parent == folder and path.is_file() else None


def avatars(args: dict) -> dict:
    account = _account(args)
    jids = [j for j in (args.get("jids") or [])[:MAX_AVATARS] if _jid(j)] if isinstance(args.get("jids"), list) else []
    if not account:
        return {"ok": False, "error": "account must be business or personal"}
    found: dict[str, str | None] = {}
    total = 0
    for jid in jids:
        avatar_path = COPY_ROOT / account / "avatars" / f"{jid}.jpg"
        data = b""
        try:
            size = avatar_path.stat().st_size
            if 0 < size <= MAX_AVATAR_BYTES and total + size <= MAX_AVATARS_TOTAL_BYTES:
                data = avatar_path.read_bytes()
                total += len(data)
        except OSError:
            data = b""
        found[jid] = base64.b64encode(data).decode() if data else None
    return {"ok": True, "account": account, "avatars": found}


def pin(args: dict) -> dict:
    account, jid = _account(args), _jid(args.get("jid"))
    if not account or not jid:
        return {"ok": False, "error": "account and jid are required"}
    path = _pins_path()
    with _locked(path):
        pins = _app_pins()
        pins[account] = [j for j in pins[account] if j != jid]
        if args.get("pinned") is True:
            pins[account].insert(0, jid)
        _write(path, pins)
    return {"ok": True, "account": account, "app_pins": pins[account]}


def settle(args: dict) -> dict:
    account, jid = _account(args), _jid(args.get("jid"))
    if not account or not jid:
        return {"ok": False, "error": "account and jid are required"}
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    until = args.get("until")
    if until is not None and (args.get("settled") is True or not _when(until) or _when(until) <= now):
        return {"ok": False, "error": "until must be a future ISO time, with settled false"}
    stamp = lambda moment: moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")  # noqa: E731
    path = _settled_path()
    with _locked(path):
        marks, later = _marks()
        marks[account].pop(jid, None)
        later[account].pop(jid, None)
        if args.get("settled") is True:
            marks[account][jid] = stamp(now)
        elif until is not None:
            later[account][jid] = {"at": stamp(now), "until": stamp(_when(until))}
        _write(path, {**marks, "later": later})
    return {"ok": True, "account": account, "settled": marks[account], "later": later[account]}


def recheck(args: dict) -> dict:
    """One request file per call; the watcher on the Mac picks it up. Never creates the folder: a gateway
    without the watcher answers ``not_set_up``."""
    account, jids = _account(args), args.get("jids")
    if not account or not isinstance(jids, list) or not 1 <= len(jids) <= MAX_RECHECK or not all(_jid(j) for j in jids):
        return {"ok": False, "error": f"account and 1 to {MAX_RECHECK} jids are required"}
    if args.get("reason") not in (None, *REASONS):
        return {"ok": False, "error": "reason must be row, chat, all or stop"}
    return _request(account, jids, {"stop": True} if args.get("reason") == "stop" else {})


def teach(args: dict) -> dict:
    """The person says a chat did or didn't need them: a lesson for Watchman, through the watcher."""
    account, jid, why = _account(args), _jid(args.get("jid")), args.get("why")
    if not account or not jid or not isinstance(args.get("needs"), bool):
        return {"ok": False, "error": "account, jid and needs (true or false) are required"}
    if why is not None and (not isinstance(why, str) or len(why) > MAX_WHY):
        return {"ok": False, "error": f"why must be text of at most {MAX_WHY} characters"}
    lesson = {"needs": args["needs"], **({"why": why.strip()} if why and why.strip() else {})}
    return _request(account, [jid], {"teach": lesson})


def _request(account: str, jids: list, extra: dict) -> dict:
    """One request file for the watcher; ``extra`` rides along (``stop``, ``teach``)."""
    import secrets
    from datetime import datetime, timezone
    if not REQUESTS.is_dir() or not os.access(REQUESTS, os.W_OK):
        return {"ok": False, "error": "not_set_up", "note": "The WhatsApp watcher's requests folder is missing."}
    now = datetime.now(timezone.utc)
    asked_at = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    path = REQUESTS / f"{now:%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}.json"
    tmp = path.with_suffix(".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
        with os.fdopen(fd, "w") as out:
            # ``stop``: the watcher drops this account's Rechecks still waiting.
            json.dump({"account": account, "jids": list(dict.fromkeys(jids)), "asked_at": asked_at, **extra}, out)
        os.chmod(tmp, 0o660)  # the umask can narrow the mode above
        tmp.replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return {"ok": False, "error": "not_set_up", "note": "The WhatsApp watcher's requests folder can't be written."}
    return {"ok": True, "asked_at": asked_at}


COMMANDS = {"whatsapp.chats": chats, "whatsapp.messages": messages, "whatsapp.avatars": avatars, "whatsapp.pin": pin,
            "whatsapp.settle": settle, "whatsapp.recheck": recheck, "whatsapp.teach": teach}

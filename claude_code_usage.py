#!/usr/bin/env python3
"""Claude Code's token use, summed for the Hermes app's Usage page (usage.py, docs/usage.md).

Hermes runs as its own macOS user and can't read another user's ``~/.claude``, so this runs as the
person who uses Claude Code (a LaunchAgent, every 15 minutes) and writes only counts, no text and no
keys, to a file the gateway can read: ``/Users/Shared/hermes-usage/claude-code.json``.

It reads the transcripts changed in the last 7 days (``~/.claude/projects/**/*.jsonl``) and sums each
assistant message's ``usage`` once (by message id) for today and the last 7 days, local time. Claude
Code keeps no record of the 5-hour and weekly limits on disk, so there are none here.

    python3 -I claude_code_usage.py [--out PATH] [--check]
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

FIELDS = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens",
          "cache_write": "cache_creation_input_tokens"}


def summarise(projects: Path, now: datetime) -> dict:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=6)
    seen: dict[str, tuple[datetime, dict]] = {}
    cutoff = time.time() - 8 * 86400
    for path in projects.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                continue
            lines = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with lines:
            for lineno, line in enumerate(lines, 1):
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                    message = entry["message"]
                    usage = message["usage"]
                    at = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if at >= week:
                    # A streamed message repeats its usage on every line: the last one counts.
                    key = message.get("id") or entry.get("uuid")
                    seen[str(key) if key is not None else f"{path}:{lineno}"] = (at, usage)
    totals = {period: dict.fromkeys(FIELDS, 0) for period in ("day", "week")}
    for at, usage in seen.values():
        for name, field in FIELDS.items():
            count = usage.get(field)
            if isinstance(count, int) and not isinstance(count, bool):
                totals["week"][name] += count
                if at >= today:
                    totals["day"][name] += count
    return {"written_at": datetime.now().astimezone().isoformat(timespec="seconds"), "tokens": totals}


def write(summary: dict, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=out.parent, prefix=".claude-code.")
    with os.fdopen(handle, "w") as file:
        json.dump(summary, file)
    os.chmod(temporary, 0o644)
    os.replace(temporary, out)


def _check() -> None:
    """``--check``: two lines of one streamed message count once, yesterday's only in the week."""
    with tempfile.TemporaryDirectory() as folder:
        now = datetime(2026, 11, 27, 15, 0)
        line = lambda mid, at, out: json.dumps({"type": "assistant", "timestamp": at.astimezone().isoformat(),
                                                "message": {"id": mid, "usage": {"input_tokens": 10, "output_tokens": out}}})
        Path(folder, "a.jsonl").write_text("\n".join([line("m1", now, 5), line("m1", now, 7),
                                                     line("m2", now - timedelta(days=1), 3)]))
        tokens = summarise(Path(folder), now)["tokens"]
        assert tokens["day"] == {"input": 10, "output": 7, "cache_read": 0, "cache_write": 0}, tokens
        assert tokens["week"]["output"] == 10 and tokens["week"]["input"] == 20, tokens
    print("ok")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path("/Users/Shared/hermes-usage/claude-code.json"))
    parser.add_argument("--check", action="store_true", help="run the self-check and exit")
    args = parser.parse_args()
    if args.check:
        _check()
    else:
        write(summarise(Path.home() / ".claude" / "projects", datetime.now()), args.out)

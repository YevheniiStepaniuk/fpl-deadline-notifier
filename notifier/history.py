"""Every message this service has sent, in one SQLite file next to the state file.

Two jobs: a joke is never made twice about the same move, and `/explainlast` can show the
numbers behind the last one. SQLite because it ships with Python and needs no server; at a
handful of messages a week there is nothing here for a bigger database to do.

Raises on any database trouble. `__main__.py` owns the guarantee that history can never
cost an alert.
"""

import contextlib
import dataclasses
import datetime
import pathlib
import sqlite3
from collections.abc import Iterator

# How many earlier lines go back into the prompt as "do not repeat these".
EARLIER_LINES = 15

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id      INTEGER PRIMARY KEY,
    sent_at TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    text    TEXT NOT NULL,
    banter  TEXT,
    target  TEXT,
    move    TEXT,
    facts   TEXT
)
"""


@dataclasses.dataclass(frozen=True)
class Banter:
    """One line and where it came from. Only an AI line has a `target` or `facts`, and
    `move` is None when that line was about the table instead."""

    text: str
    target: str | None = None
    move: str | None = None
    facts: str | None = None


@contextlib.contextmanager
def _open(path: pathlib.Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute(_SCHEMA)
        yield db


def record(
    path: pathlib.Path, now: datetime.datetime, chat_id: str, text: str, banter: Banter | None = None
) -> None:
    line = banter or Banter(text="")
    with _open(path) as db:
        db.execute(
            "INSERT INTO messages (sent_at, chat_id, text, banter, target, move, facts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now.isoformat(), chat_id, text, line.text or None, line.target, line.move, line.facts),
        )


def used_moves(path: pathlib.Path) -> set[str]:
    with _open(path) as db:
        return {move for (move,) in db.execute("SELECT move FROM messages WHERE move IS NOT NULL")}


def earlier_lines(path: pathlib.Path, target: str | None = None) -> list[str]:
    """The latest AI lines, newest first: everybody's, or only those about `target`."""
    with _open(path) as db:
        rows = db.execute(
            "SELECT banter FROM messages WHERE facts IS NOT NULL AND (? IS NULL OR target = ?)"
            " ORDER BY id DESC LIMIT ?",
            (target, target, EARLIER_LINES),
        )
        return [line for (line,) in rows]


def ai_lines_since(path: pathlib.Path, since: datetime.datetime) -> int:
    with _open(path) as db:
        return db.execute(
            "SELECT count(*) FROM messages WHERE facts IS NOT NULL AND sent_at >= ?", (since.isoformat(),)
        ).fetchone()[0]


def last_banter(path: pathlib.Path, chat_id: str) -> Banter | None:
    """The last line sent to *this* chat: the command works anywhere the bot is, and one
    chat must not be able to read what was said in another."""
    with _open(path) as db:
        row = db.execute(
            "SELECT banter, target, move, facts FROM messages"
            " WHERE chat_id = ? AND banter IS NOT NULL ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
    return Banter(*row) if row else None

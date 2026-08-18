"""Best-effort shared geometry for independently computed carpets."""

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from clive.constants import CARPET_DATABASE_FILENAME
from clive.constants import CARPET_DATABASE_TIMEOUT_SECONDS
from clive.constants import CARPET_HEARTBEAT_SECONDS
from clive.constants import CARPET_STALE_SECONDS


class CarpetLink:
    """Records geometry events; SQLite owns all cross-process locking."""

    def __init__(self, member_id):
        self._member_id = member_id
        self._path = _cache_directory() / CARPET_DATABASE_FILENAME
        self._width = None
        self._stop = threading.Event()
        self._thread = None

    @property
    def member_id(self):
        return self._member_id

    def start(self, width, wall_time):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._database() as database:
            _create_schema(database)
            database.execute("BEGIN IMMEDIATE")
            _expire(database, wall_time)
            active = database.execute(
                "SELECT 1 FROM members WHERE active = 1 LIMIT 1"
            ).fetchone()
            if active is None:
                database.execute("DELETE FROM events")
                database.execute("DELETE FROM members")
            database.execute(
                "INSERT INTO members VALUES (?, ?, ?, 1)",
                (self._member_id, width, wall_time),
            )
            database.execute(
                "INSERT INTO events(wall_time, member_id, kind, width) "
                "VALUES (?, ?, 'join', ?)",
                (wall_time, self._member_id, width),
            )
        self._width = width
        self._thread = threading.Thread(
            target=self._heartbeat,
            name="carpet-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def snapshot(self, width, wall_time):
        if self._width is None:
            self.start(width, wall_time)
        with self._database() as database:
            database.execute("BEGIN IMMEDIATE")
            _expire(database, wall_time)
            if width != self._width:
                changed = database.execute(
                    "UPDATE members SET width = ? "
                    "WHERE id = ? AND active = 1",
                    (width, self._member_id),
                ).rowcount
                if changed:
                    database.execute(
                        "INSERT INTO events"
                        "(wall_time, member_id, kind, width) "
                        "VALUES (?, ?, 'resize', ?)",
                        (wall_time, self._member_id, width),
                    )
                    self._width = width
            rows = database.execute(
                "SELECT sequence, wall_time, member_id, kind, width "
                "FROM events ORDER BY sequence"
            ).fetchall()
        return tuple(rows)

    def close(self):
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=CARPET_DATABASE_TIMEOUT_SECONDS)
        if self._width is None:
            return
        try:
            now = time.time()
            with self._database() as database:
                database.execute("BEGIN IMMEDIATE")
                changed = database.execute(
                    "UPDATE members SET active = 0 WHERE id = ? AND active = 1",
                    (self._member_id,),
                ).rowcount
                if changed:
                    database.execute(
                        "INSERT INTO events"
                        "(wall_time, member_id, kind, width) "
                        "VALUES (?, ?, 'leave', NULL)",
                        (now, self._member_id),
                    )
        except (OSError, sqlite3.Error):
            pass

    def _heartbeat(self):
        while not self._stop.wait(CARPET_HEARTBEAT_SECONDS):
            try:
                with self._database() as database:
                    database.execute(
                        "UPDATE members SET heartbeat = ? "
                        "WHERE id = ? AND active = 1",
                        (time.time(), self._member_id),
                    )
            except (OSError, sqlite3.Error):
                pass

    def _connect(self):
        return sqlite3.connect(
            self._path,
            timeout=CARPET_DATABASE_TIMEOUT_SECONDS,
            isolation_level=None,
        )

    @contextmanager
    def _database(self):
        database = self._connect()
        try:
            with database:
                yield database
        finally:
            database.close()


def _cache_directory():
    value = os.environ.get("XDG_CACHE_HOME")
    if value and Path(value).is_absolute():
        return Path(value) / "clive"
    return Path.home() / ".cache" / "clive"


def _create_schema(database):
    database.execute(
        "CREATE TABLE IF NOT EXISTS members ("
        "id TEXT PRIMARY KEY, width INTEGER NOT NULL, "
        "heartbeat REAL NOT NULL, active INTEGER NOT NULL)"
    )
    database.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        "sequence INTEGER PRIMARY KEY, wall_time REAL NOT NULL, "
        "member_id TEXT NOT NULL, kind TEXT NOT NULL, width INTEGER)"
    )


def _expire(database, wall_time):
    cutoff = wall_time - CARPET_STALE_SECONDS
    stale = database.execute(
        "SELECT id FROM members WHERE active = 1 AND heartbeat < ?",
        (cutoff,),
    ).fetchall()
    for (member_id,) in stale:
        changed = database.execute(
            "UPDATE members SET active = 0 WHERE id = ? AND active = 1",
            (member_id,),
        ).rowcount
        if changed:
            database.execute(
                "INSERT INTO events(wall_time, member_id, kind, width) "
                "VALUES (?, ?, 'leave', NULL)",
                (wall_time, member_id),
            )

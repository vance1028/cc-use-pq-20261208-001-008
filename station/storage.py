"""站内数据库、并发事务与按序留痕。"""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Iterator

from .contracts import RuleError, decode, encode


SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
    id TEXT PRIMARY KEY, building TEXT NOT NULL, name TEXT NOT NULL,
    min_points INTEGER NOT NULL, max_gap_ms INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS points (
    id TEXT PRIMARY KEY, zone TEXT NOT NULL REFERENCES zones(id), name TEXT NOT NULL,
    unit TEXT NOT NULL, lower TEXT NOT NULL, upper TEXT NOT NULL,
    max_error TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, protocol TEXT NOT NULL, tick_ms INTEGER NOT NULL,
    max_drift_ppm INTEGER NOT NULL, max_age_ms INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    id INTEGER PRIMARY KEY, point TEXT NOT NULL REFERENCES points(id),
    device TEXT NOT NULL REFERENCES devices(id), channel INTEGER NOT NULL,
    start INTEGER NOT NULL, end INTEGER, reason TEXT NOT NULL,
    UNIQUE(device, channel, start)
);
CREATE INDEX IF NOT EXISTS bindings_point ON bindings(point, start, end);
CREATE INDEX IF NOT EXISTS bindings_channel ON bindings(device, channel, start, end);
CREATE TABLE IF NOT EXISTS calibration (
    id INTEGER PRIMARY KEY, binding INTEGER NOT NULL REFERENCES bindings(id),
    valid_from INTEGER NOT NULL, scale TEXT NOT NULL, offset TEXT NOT NULL,
    uncertainty TEXT NOT NULL, raw_low INTEGER NOT NULL, raw_high INTEGER NOT NULL,
    reference TEXT NOT NULL, UNIQUE(binding, valid_from)
);
CREATE TABLE IF NOT EXISTS boots (
    device TEXT NOT NULL REFERENCES devices(id), token TEXT NOT NULL,
    tick INTEGER NOT NULL, at INTEGER NOT NULL, anchor_error INTEGER NOT NULL,
    max_absolute INTEGER, PRIMARY KEY(device, token), UNIQUE(device, at)
);
CREATE INDEX IF NOT EXISTS boots_at ON boots(device, at);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY, device TEXT NOT NULL, boot TEXT NOT NULL,
    channel INTEGER NOT NULL, ordinal INTEGER NOT NULL, counter INTEGER NOT NULL,
    tick INTEGER NOT NULL, event_time INTEGER NOT NULL, error_ms INTEGER NOT NULL,
    arrived INTEGER NOT NULL, raw INTEGER NOT NULL, flags INTEGER NOT NULL,
    binding INTEGER REFERENCES bindings(id), point TEXT REFERENCES points(id),
    calibration INTEGER REFERENCES calibration(id), low TEXT, high TEXT,
    status TEXT NOT NULL,
    FOREIGN KEY(device, boot) REFERENCES boots(device, token),
    UNIQUE(device, boot, channel, ordinal)
);
CREATE INDEX IF NOT EXISTS samples_point ON samples(point, event_time, id);
CREATE INDEX IF NOT EXISTS samples_device ON samples(device, event_time, channel);
CREATE UNIQUE INDEX IF NOT EXISTS samples_channel_tick ON samples(device, boot, channel, event_time);
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY, zone TEXT NOT NULL REFERENCES zones(id),
    start INTEGER NOT NULL, end INTEGER NOT NULL, cutoff INTEGER NOT NULL,
    state TEXT NOT NULL, body TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_by_zone ON reviews(zone, created, id);
CREATE TABLE IF NOT EXISTS work (
    id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id),
    state TEXT NOT NULL, owner TEXT, due INTEGER NOT NULL, initial_due INTEGER NOT NULL, created INTEGER NOT NULL,
    updated INTEGER NOT NULL, revision INTEGER NOT NULL, round INTEGER NOT NULL, closed_by TEXT, closure TEXT,
    UNIQUE(review)
);
CREATE TABLE IF NOT EXISTS checks (
    id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES work(id),
    point TEXT NOT NULL REFERENCES points(id), at INTEGER NOT NULL,
    lower TEXT NOT NULL, upper TEXT NOT NULL, tech TEXT NOT NULL,
    method TEXT NOT NULL, note TEXT NOT NULL, round INTEGER NOT NULL,
    UNIQUE(task, point, at)
);
CREATE INDEX IF NOT EXISTS checks_task ON checks(task, point, at);
CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY, review TEXT NOT NULL REFERENCES reviews(id),
    task TEXT REFERENCES work(id), destination TEXT NOT NULL, state TEXT NOT NULL,
    issued INTEGER NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
    received INTEGER, receipt TEXT UNIQUE, UNIQUE(review, destination)
);
CREATE INDEX IF NOT EXISTS reports_destination ON reports(destination, issued, id);
CREATE TABLE IF NOT EXISTS audit (
    ordinal INTEGER PRIMARY KEY, at INTEGER NOT NULL, kind TEXT NOT NULL,
    entity TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_entity ON audit(kind, entity, ordinal);
"""


class Store:
    """每次业务操作使用独立连接，写入沿同一事务提交。"""

    def __init__(self, location: str | Path):
        self.path = str(location)
        if self.path == ":memory:":
            raise ValueError("请为站点指定持久化数据库文件")
        self._initialized = False
        self._initialization_lock = Lock()

    def _open(self):
        db = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=4000")
        return db

    def initialize(self):
        with self._initialization_lock:
            if self._initialized:
                return
            with closing(self._open()) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript(SCHEMA)
                self._initialized = True

    @contextmanager
    def transaction(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._initialized:
            self.initialize()
        db = self._open()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if db.in_transaction:
                db.execute("ROLLBACK")
            if "locked" in str(exc) or "busy" in str(exc):
                raise RuleError("station-busy", "值守库忙，请重试", 503) from exc
            raise
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()


def anchor(db, at: int, kind: str, entity: str, action: str, detail: dict) -> int:
    cursor = db.execute(
        "INSERT INTO audit(at,kind,entity,action,detail) VALUES(?,?,?,?,?)",
        (at, kind, entity, action, encode(detail)),
    )
    return int(cursor.lastrowid)


def audit_page(db, kind: str | None, entity: str | None, after: int, limit: int) -> dict:
    clauses = ["ordinal > ?"]
    args: list = [after]
    if kind is not None:
        clauses.append("kind = ?")
        args.append(kind)
    if entity is not None:
        clauses.append("entity = ?")
        args.append(entity)
    where = " AND ".join(clauses)
    rows = db.execute(
        f"SELECT * FROM audit WHERE {where} ORDER BY ordinal LIMIT ?", (*args, limit + 1)
    ).fetchall()
    alive = len(rows) > limit
    records = [dict(row) | {"detail": decode(row["detail"])} for row in rows[:limit]]
    return {"entries": records, "cursor": records[-1]["ordinal"] if records and alive else None}


def entities(db, table: str, after: str, limit: int):
    if table not in {"zones", "points", "devices", "reviews", "work", "reports"}:
        raise ValueError("未知索引")
    rows = db.execute(f"SELECT * FROM {table} WHERE id>? ORDER BY id LIMIT ?", (after, limit + 1)).fetchall()
    return rows[:limit], rows[limit - 1]["id"] if len(rows) > limit else None


def get_row(db, table: str, identifier: str):
    if table not in {"zones", "points", "devices", "reviews", "work", "reports", "checks"}:
        raise ValueError("未知索引")
    return db.execute(f"SELECT * FROM {table} WHERE id=?", (identifier,)).fetchone()

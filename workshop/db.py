"""SQLite storage for the workshop service.

The physical ledger is authoritative.  Every unit has at most one placement row,
and CHECK constraints make "exactly one place OR out of the workshop" a database
invariant instead of an application convention.

No transport and no billing tables exist by design.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS instruments (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    id             TEXT PRIMARY KEY,
    instrument_id  TEXT NOT NULL REFERENCES instruments(id) ON DELETE CASCADE,
    number         INTEGER NOT NULL,
    label          TEXT NOT NULL,
    parent_slot_id TEXT REFERENCES slots(id),
    accepts_all    INTEGER NOT NULL DEFAULT 0,
    CHECK (parent_slot_id IS NULL OR parent_slot_id <> id),
    UNIQUE (instrument_id, number)
);
CREATE INDEX IF NOT EXISTS ix_slots_parent ON slots(parent_slot_id);
CREATE INDEX IF NOT EXISTS ix_slots_instrument ON slots(instrument_id);

CREATE TABLE IF NOT EXISTS slot_models (
    slot_id TEXT NOT NULL REFERENCES slots(id) ON DELETE CASCADE,
    model   TEXT NOT NULL,
    PRIMARY KEY (slot_id, model)
);

CREATE TABLE IF NOT EXISTS boxes (
    id         TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS parts (
    id         TEXT PRIMARY KEY,
    model      TEXT NOT NULL,
    label      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    CHECK (status IN ('active', 'handed_back', 'scrapped'))
);
CREATE INDEX IF NOT EXISTS ix_parts_status ON parts(status);

CREATE TABLE IF NOT EXISTS part_attributes (
    part_id TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (part_id, name)
);

-- Composition/ownership is a forest: one parent per component.
CREATE TABLE IF NOT EXISTS part_components (
    part_id      TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    component_id TEXT NOT NULL UNIQUE REFERENCES parts(id) ON DELETE CASCADE,
    CHECK (part_id <> component_id)
);
CREATE INDEX IF NOT EXISTS ix_components_parent ON part_components(part_id);

CREATE TABLE IF NOT EXISTS part_component_models (
    part_id TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    model   TEXT NOT NULL,
    PRIMARY KEY (part_id, model)
);

-- Exactly one place.  A unit is either mounted on an instrument (instrument_id
-- and slot_id) or in a box.  Units that left the workshop have no row at all,
-- so they cannot masquerade as stock.
CREATE TABLE IF NOT EXISTS placements (
    part_id       TEXT PRIMARY KEY REFERENCES parts(id) ON DELETE CASCADE,
    instrument_id TEXT REFERENCES instruments(id),
    slot_id       TEXT REFERENCES slots(id),
    box_id        TEXT REFERENCES boxes(id),
    CHECK (
        (instrument_id IS NOT NULL AND slot_id IS NOT NULL AND box_id IS NULL)
        OR
        (instrument_id IS NULL AND slot_id IS NULL AND box_id IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_placements_slot ON placements(slot_id);
CREATE INDEX IF NOT EXISTS ix_placements_box ON placements(box_id);
CREATE INDEX IF NOT EXISTS ix_placements_instrument ON placements(instrument_id);

CREATE TABLE IF NOT EXISTS part_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id    TEXT NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    detail     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_part ON part_events(part_id);

-- Frozen mounted compositions.  Only mounted units appear here.
CREATE TABLE IF NOT EXISTS states (
    id            TEXT PRIMARY KEY,
    instrument_id TEXT NOT NULL REFERENCES instruments(id) ON DELETE RESTRICT,
    label         TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state_items (
    state_id TEXT NOT NULL REFERENCES states(id) ON DELETE CASCADE,
    part_id  TEXT NOT NULL REFERENCES parts(id),
    slot_id  TEXT NOT NULL REFERENCES slots(id),
    PRIMARY KEY (state_id, part_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_state_items_slot
    ON state_items(state_id, slot_id);
CREATE INDEX IF NOT EXISTS ix_state_items_slot ON state_items(slot_id);

CREATE TABLE IF NOT EXISTS milestones (
    id            TEXT PRIMARY KEY,
    instrument_id TEXT NOT NULL REFERENCES instruments(id) ON DELETE RESTRICT,
    label         TEXT NOT NULL,
    state_id      TEXT REFERENCES states(id),
    created_at    TEXT NOT NULL
);

-- Immutable delivery inventory.  Units already returned/scrapped have no
-- workshop location, and the CHECK makes that explicit.
CREATE TABLE IF NOT EXISTS milestone_items (
    milestone_id TEXT NOT NULL REFERENCES milestones(id) ON DELETE CASCADE,
    part_id      TEXT NOT NULL REFERENCES parts(id),
    status       TEXT NOT NULL DEFAULT 'active',
    slot_id      TEXT REFERENCES slots(id),
    box_id       TEXT REFERENCES boxes(id),
    PRIMARY KEY (milestone_id, part_id),
    CHECK (
        (status = 'active' AND (
            (slot_id IS NOT NULL AND box_id IS NULL)
            OR (slot_id IS NULL AND box_id IS NOT NULL)))
        OR
        (status IN ('handed_back', 'scrapped')
            AND slot_id IS NULL AND box_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_milestone_items_slot ON milestone_items(slot_id);

CREATE TABLE IF NOT EXISTS authorizations (
    id            TEXT PRIMARY KEY,
    client        TEXT NOT NULL,
    instrument_id TEXT REFERENCES instruments(id),
    base_state_id TEXT REFERENCES states(id),
    confirmed_by  TEXT,
    status        TEXT NOT NULL DEFAULT 'draft',
    total_units   INTEGER,
    confirmed_at  TEXT,
    created_at    TEXT NOT NULL,
    CHECK (status IN ('draft', 'confirmed', 'revoked'))
);

CREATE TABLE IF NOT EXISTS authorization_items (
    authorization_id TEXT NOT NULL REFERENCES authorizations(id) ON DELETE CASCADE,
    part_id          TEXT NOT NULL REFERENCES parts(id),
    PRIMARY KEY (authorization_id, part_id)
);

CREATE TABLE IF NOT EXISTS authorization_steps (
    seq              INTEGER NOT NULL,
    authorization_id TEXT NOT NULL REFERENCES authorizations(id) ON DELETE CASCADE,
    step_json        TEXT NOT NULL,
    PRIMARY KEY (authorization_id, seq)
);

CREATE TABLE IF NOT EXISTS requests (
    id               TEXT PRIMARY KEY,
    instrument_id    TEXT NOT NULL REFERENCES instruments(id),
    milestone_id     TEXT NOT NULL REFERENCES milestones(id),
    delegate         TEXT NOT NULL,
    authorization_id TEXT REFERENCES authorizations(id),
    storage_box_id   TEXT NOT NULL REFERENCES boxes(id),
    plan_json        TEXT NOT NULL,
    plan_hash        TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'open',
    created_at       TEXT NOT NULL,
    CHECK (status IN ('open', 'in_progress', 'stopped', 'completed', 'blocked'))
);

CREATE TABLE IF NOT EXISTS executions (
    id               TEXT PRIMARY KEY,
    request_id       TEXT NOT NULL REFERENCES requests(id),
    status           TEXT NOT NULL,
    log_json         TEXT NOT NULL,
    certificate_json TEXT,
    plan_hash        TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    finished_at      TEXT,
    CHECK (status IN ('completed', 'stopped', 'blocked'))
);
CREATE INDEX IF NOT EXISTS ix_executions_request ON executions(request_id);

CREATE TABLE IF NOT EXISTS position_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next INTEGER NOT NULL
);
INSERT OR IGNORE INTO position_counter (id, next) VALUES (1, 1);
"""


class Db:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._conn = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        # FastAPI runs sync endpoints in a worker pool, so one shared
        # connection needs a lock around every transaction / query batch.
        self._lock = threading.RLock()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self):
        """Write transaction; rolls back on any exception."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def q1(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def ex(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

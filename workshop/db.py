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

-- ---------------------------------------------------------------------
-- Scheduling: craftsmen, workstations, work orders, reservations, runs.
-- All business timestamps are timezone-aware absolute times stored as
-- UTC ISO strings truncated to the minute; intervals are half-open.
-- ---------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS craftsmen (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS craftsman_skills (
    craftsman_id TEXT NOT NULL REFERENCES craftsmen(id) ON DELETE CASCADE,
    skill        TEXT NOT NULL,
    PRIMARY KEY (craftsman_id, skill)
);

-- Working windows of a craftsman; an operation must fit inside ONE window.
CREATE TABLE IF NOT EXISTS craftsman_windows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    craftsman_id TEXT NOT NULL REFERENCES craftsmen(id) ON DELETE CASCADE,
    start_ts     TEXT NOT NULL,
    end_ts       TEXT NOT NULL,
    CHECK (start_ts < end_ts)
);
CREATE INDEX IF NOT EXISTS ix_windows_craftsman ON craftsman_windows(craftsman_id);

CREATE TABLE IF NOT EXISTS workstations (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workstation_capabilities (
    workstation_id TEXT NOT NULL REFERENCES workstations(id) ON DELETE CASCADE,
    capability     TEXT NOT NULL,
    PRIMARY KEY (workstation_id, capability)
);

-- Downtime windows of a workstation; nothing may occupy the station then.
CREATE TABLE IF NOT EXISTS workstation_downtimes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    workstation_id TEXT NOT NULL REFERENCES workstations(id) ON DELETE CASCADE,
    start_ts       TEXT NOT NULL,
    end_ts         TEXT NOT NULL,
    CHECK (start_ts < end_ts)
);
CREATE INDEX IF NOT EXISTS ix_downtimes_workstation ON workstation_downtimes(workstation_id);

CREATE TABLE IF NOT EXISTS work_orders (
    id             TEXT PRIMARY KEY,
    instrument_id  TEXT NOT NULL REFERENCES instruments(id),
    earliest_start TEXT NOT NULL,
    due            TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'open',
    created_at     TEXT NOT NULL,
    CHECK (status IN ('open', 'completed', 'cancelled')),
    CHECK (earliest_start < due)
);
CREATE INDEX IF NOT EXISTS ix_work_orders_instrument ON work_orders(instrument_id);

-- One operation of a work order.  ``cancelled`` is the only persisted
-- lifecycle flag; every other state is derived from reservations/runs so
-- a started operation can never be made to look unstarted.
CREATE TABLE IF NOT EXISTS work_order_operations (
    id           TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    op_key       TEXT NOT NULL,
    skill        TEXT NOT NULL,
    capability   TEXT NOT NULL,
    op_minutes   INTEGER NOT NULL CHECK (op_minutes > 0),
    rest_minutes INTEGER NOT NULL CHECK (rest_minutes >= 0),
    cancelled    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (order_id, op_key)
);
CREATE INDEX IF NOT EXISTS ix_operations_order ON work_order_operations(order_id);

-- Dependencies stay inside one work order.
CREATE TABLE IF NOT EXISTS operation_dependencies (
    op_id            TEXT NOT NULL REFERENCES work_order_operations(id) ON DELETE CASCADE,
    depends_on_op_id TEXT NOT NULL REFERENCES work_order_operations(id) ON DELETE CASCADE,
    PRIMARY KEY (op_id, depends_on_op_id),
    CHECK (op_id <> depends_on_op_id)
);

-- Confirmed reservations.  A group confirms a whole batch atomically; an
-- operation keeps at most one ``active`` reservation at a time, replaced
-- as a whole when its batch is rescheduled.  ``started`` reservations are
-- frozen history backing the run record.
CREATE TABLE IF NOT EXISTS operation_reservations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id       TEXT NOT NULL,
    op_id          TEXT NOT NULL REFERENCES work_order_operations(id) ON DELETE CASCADE,
    craftsman_id   TEXT NOT NULL REFERENCES craftsmen(id),
    workstation_id TEXT NOT NULL REFERENCES workstations(id),
    op_start       TEXT NOT NULL,
    op_end         TEXT NOT NULL,
    rest_end       TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    created_at     TEXT NOT NULL,
    CHECK (status IN ('active', 'replaced', 'cancelled', 'started')),
    CHECK (op_start < op_end AND op_end <= rest_end)
);
CREATE INDEX IF NOT EXISTS ix_reservations_op ON operation_reservations(op_id, status);
CREATE INDEX IF NOT EXISTS ix_reservations_craftsman ON operation_reservations(craftsman_id, status);
CREATE INDEX IF NOT EXISTS ix_reservations_workstation ON operation_reservations(workstation_id, status);

-- Actual execution.  One run per operation, ever: a started operation can
-- never be treated as if it had not happened.  The instrument and the
-- workstation stay seized until ``released_at`` is set.
CREATE TABLE IF NOT EXISTS operation_runs (
    op_id            TEXT PRIMARY KEY REFERENCES work_order_operations(id) ON DELETE CASCADE,
    reservation_id   INTEGER NOT NULL REFERENCES operation_reservations(id),
    craftsman_id     TEXT NOT NULL REFERENCES craftsmen(id),
    workstation_id   TEXT NOT NULL REFERENCES workstations(id),
    actual_op_start  TEXT NOT NULL,
    actual_op_end    TEXT,
    rest_end         TEXT,
    released_at      TEXT,
    created_at       TEXT NOT NULL
);

-- ---------------------------------------------------------------------
-- Settlement: client accounts, approved charges, prepayments, reversals,
-- settlement groups and vouchers.  Local settlement facts only: no
-- payment-channel integration, no tax, no debt collection.  All amounts
-- are integer cents; deposits, reversals and charges are always positive.
-- ---------------------------------------------------------------------

-- A client account groups the work orders one client pays for.
CREATE TABLE IF NOT EXISTS client_accounts (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- One-time registration: which account pays for a work order.
CREATE TABLE IF NOT EXISTS work_order_billing (
    order_id    TEXT PRIMARY KEY REFERENCES work_orders(id),
    account_id  TEXT NOT NULL REFERENCES client_accounts(id),
    created_at  TEXT NOT NULL
);

-- Approved fixed charge per operation; registered once, never rewritten.
CREATE TABLE IF NOT EXISTS approved_charges (
    op_id        TEXT PRIMARY KEY REFERENCES work_order_operations(id),
    order_id     TEXT NOT NULL REFERENCES work_orders(id),
    account_id   TEXT NOT NULL REFERENCES client_accounts(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_charges_account ON approved_charges(account_id);

-- A prepayment booked by bank reference.  ``account`` scope covers every
-- work order of the account; ``orders`` scope covers only the orders
-- listed in prepayment_orders at registration time.  ``reversed_cents``
-- accumulates bank reversals and may never exceed the original amount.
CREATE TABLE IF NOT EXISTS prepayments (
    ref            TEXT PRIMARY KEY,
    account_id     TEXT NOT NULL REFERENCES client_accounts(id),
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    scope          TEXT NOT NULL CHECK (scope IN ('account', 'orders')),
    reversed_cents INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    CHECK (reversed_cents >= 0 AND reversed_cents <= amount_cents)
);
CREATE INDEX IF NOT EXISTS ix_prepayments_account ON prepayments(account_id);

CREATE TABLE IF NOT EXISTS prepayment_orders (
    ref      TEXT NOT NULL REFERENCES prepayments(ref) ON DELETE CASCADE,
    order_id TEXT NOT NULL REFERENCES work_orders(id),
    PRIMARY KEY (ref, order_id)
);

-- A bank reversal with its own independent reference, pointing at the
-- original deposit.  Booked even when it breaks earlier promises.
CREATE TABLE IF NOT EXISTS reversals (
    ref          TEXT PRIMARY KEY,
    payment_ref  TEXT NOT NULL REFERENCES prepayments(ref),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reversals_payment ON reversals(payment_ref);

-- A settlement group: operations of one account submitted together for
-- settlement.  ``seq`` fixes the submission order inside the account,
-- which the funding rule respects (older groups first).  An operation's
-- approved charge may belong to at most one non-withdrawn group; that
-- invariant is enforced inside transactions.
CREATE TABLE IF NOT EXISTS settlement_groups (
    id           TEXT PRIMARY KEY,
    account_id   TEXT NOT NULL REFERENCES client_accounts(id),
    seq          INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL,
    confirmed_at TEXT,
    withdrawn_at TEXT,
    CHECK (status IN ('pending', 'confirmed', 'withdrawn'))
);
CREATE INDEX IF NOT EXISTS ix_settlement_groups_account
    ON settlement_groups(account_id, seq);

CREATE TABLE IF NOT EXISTS settlement_group_items (
    group_id     TEXT NOT NULL REFERENCES settlement_groups(id) ON DELETE CASCADE,
    op_id        TEXT NOT NULL REFERENCES approved_charges(op_id),
    order_id     TEXT NOT NULL REFERENCES work_orders(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    PRIMARY KEY (group_id, op_id)
);
CREATE INDEX IF NOT EXISTS ix_group_items_op ON settlement_group_items(op_id);

-- A voucher is the immutable result of confirming a funded group.  The
-- amounts it consumed can never be allocated again, and a later reversal
-- that pulls the rug under a consumed payment leaves a gap on that
-- payment instead of rewriting the voucher.
CREATE TABLE IF NOT EXISTS vouchers (
    id          TEXT PRIMARY KEY,
    group_id    TEXT NOT NULL UNIQUE REFERENCES settlement_groups(id),
    account_id  TEXT NOT NULL REFERENCES client_accounts(id),
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_items (
    voucher_id   TEXT NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    op_id        TEXT NOT NULL REFERENCES work_order_operations(id),
    order_id     TEXT NOT NULL REFERENCES work_orders(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    released_at  TEXT NOT NULL,
    PRIMARY KEY (voucher_id, op_id)
);

CREATE TABLE IF NOT EXISTS voucher_payment_uses (
    voucher_id   TEXT NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    payment_ref  TEXT NOT NULL REFERENCES prepayments(ref),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    PRIMARY KEY (voucher_id, payment_ref)
);
CREATE INDEX IF NOT EXISTS ix_payment_uses_ref ON voucher_payment_uses(payment_ref);

-- ---------------------------------------------------------------------
-- Quality control: mandatory inspection items per work order, individual
-- checks, gauge malfunction reports and delivery certificates.
--
-- A check is only *applicable* to a delivery when nothing that invalidates
-- it has happened since the check was recorded.  Invalidation is tracked by
-- per-instrument monotonic epochs: every genuine change of the mounted
-- composition (part/slot/assembly writes, successful restore steps) and every
-- actual start of work bumps the epoch.  A check stores the epoch in force
-- when it was taken; it stays applicable while that epoch is still current.
-- Box-only storage, planning, reservations and rejected writes never bump.
-- ---------------------------------------------------------------------

-- One mandatory inspection item of a work order, with integer inclusive
-- limits.  Registered once per order; an identical replay is idempotent.
CREATE TABLE IF NOT EXISTS inspection_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    item_code  TEXT NOT NULL,
    lower_limit INTEGER NOT NULL,
    upper_limit INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (order_id, item_code),
    CHECK (lower_limit <= upper_limit)
);
CREATE INDEX IF NOT EXISTS ix_inspection_items_order ON inspection_items(order_id);

-- A single measurement.  ``seq`` fixes the recording order and
-- ``measured_at`` the measurement moment; ``epoch`` is the instrument's
-- composition/work epoch in force at recording time.
CREATE TABLE IF NOT EXISTS inspection_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    item_id     INTEGER NOT NULL REFERENCES inspection_items(id) ON DELETE CASCADE,
    gauge_id    TEXT NOT NULL,
    measured_value INTEGER NOT NULL,
    measured_at TEXT NOT NULL,
    epoch       INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_checks_order_item
    ON inspection_checks(order_id, item_id, id);

-- Per-instrument monotonic epoch.  A row is created lazily and only ever
-- incremented, so an epoch number can never go backwards or be reused.
CREATE TABLE IF NOT EXISTS quality_epochs (
    instrument_id TEXT PRIMARY KEY REFERENCES instruments(id) ON DELETE CASCADE,
    epoch         INTEGER NOT NULL DEFAULT 1
);

-- A gauge malfunction report with a unique report number.  The affected
-- window is half-open [valid_from, valid_to) in absolute timezone-aware
-- time; valid_to must not be later than the registration moment.  Multiple
-- overlapping reports per gauge are allowed.
CREATE TABLE IF NOT EXISTS gauge_reports (
    id         TEXT PRIMARY KEY,
    gauge_id   TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_to   TEXT NOT NULL,
    note       TEXT,
    created_at TEXT NOT NULL,
    CHECK (valid_from < valid_to)
);
CREATE INDEX IF NOT EXISTS ix_gauge_reports_gauge ON gauge_reports(gauge_id);

-- One delivery certificate per work order, ever.  It fixes the concrete
-- measurement adopted for every inspection item at delivery time; later
-- re-checks never rewrite it.
CREATE TABLE IF NOT EXISTS delivery_certificates (
    id            TEXT PRIMARY KEY,
    order_id      TEXT NOT NULL UNIQUE REFERENCES work_orders(id),
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_certificate_checks (
    certificate_id TEXT NOT NULL REFERENCES delivery_certificates(id) ON DELETE CASCADE,
    check_id       INTEGER NOT NULL UNIQUE REFERENCES inspection_checks(id),
    item_id        INTEGER NOT NULL REFERENCES inspection_items(id),
    PRIMARY KEY (certificate_id, item_id)
);
CREATE INDEX IF NOT EXISTS ix_cert_checks_check ON delivery_certificate_checks(check_id);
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

    @contextmanager
    def read(self):
        """Consistent multi-statement read: no writer can interleave."""
        with self._lock:
            yield self._conn

    def q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def q1(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def ex(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

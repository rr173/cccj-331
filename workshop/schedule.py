"""修复工序的排程与开工管理。

资源模型
--------
* 工匠：技能集合 + 若干可工作时段（半开区间）。一道工序的操作必须完整
  落在**同一段**可工作时段内（操作不可跨时段拼接）。
* 工位：能力集合 + 若干停用时段。停用时段与工序的“操作+静置”整段都
  不能重叠。
* 工单：属于一把已登记的琴，带最早开工、交付截止与若干有前后依赖的
  工序。工序声明所需技能、工位能力、正整数分钟操作时长与非负静置时长。

排程
----
* 操作由一名具备技能的工匠在一个具备能力的工位连续完成；随后仍在同一
  工位连续静置，静置不占工匠。排程上后继工序的操作开始不早于前序的
  计划静置结束；实际开工时还要求前序已**显式放行**。
* 任一时刻同一工匠至多操作一道工序；同一工位、同一把琴至多被一道工序
  占用（操作与静置都占工位和琴）。所有时段按半开区间 ``[start, end)``
  比较，全部时间使用带时区的绝对时间并精确到分钟。
* 一次至多排 12 道工序，整份方案跨度（最早操作开始到最晚静置结束）
  不超过 7 天。预览不写库、不占资源；确认在一个事务里针对用户看到的
  整份方案重新核对当前条件，任何冲突都让整组不生效。本组工单尚未开工
  的旧预约在确认成功时被整体替换；其他工单的已确认预约与进行中的实作
  是外部占用。

实作
----
开工（start）→ 人工确认操作结束（finish）→ 静置 → 显式放行（release）。
只让时间过去不能伪造完工：每一步都要显式动作。操作结束不得早于约定
操作时长；迟报会把静置结束相应推迟。已开工的工序不可当成未发生：
不能取消、不能被重新排程、不能被配置修改或工单取消释放。开工到放行
期间琴被锁定，既有实物写入口（直接放置、批量放置、交还、报废、组成
修改、复原执行）都不能改变该琴的琴上组成。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .db import Db
from .errors import Conflict, WorkshopError
from .models import (
    CapabilitiesIn,
    CraftsmanIn,
    DowntimeIn,
    ScheduleConfirmIn,
    SchedulePreviewIn,
    SkillsIn,
    WindowIn,
    WorkOrderIn,
    WorkstationIn,
)

MAX_OPS_PER_BATCH = 12
MAX_SPAN = timedelta(days=7)
_SLOTS_PER_PAIR = 6
_MAX_CANDIDATES_PER_OP = 48
_SEARCH_NODE_LIMIT = 100_000

_RESERVABLE_STATUS = ("pending", "scheduled")


def parse_ts(value: str, field_name: str = "时间") -> datetime:
    """Parse an ISO 8601 timestamp; require a zone, truncate to the minute."""
    if not isinstance(value, str):
        raise WorkshopError(f"{field_name}必须是 ISO 8601 字符串")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise WorkshopError(f"{field_name}不是合法的 ISO 8601 时间: {value!r}") from None
    if parsed.tzinfo is None:
        raise WorkshopError(f"{field_name}必须携带时区: {value!r}")
    return parsed.astimezone(timezone.utc).replace(second=0, microsecond=0)


def fmt_ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="minutes")


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """Half-open interval overlap: touching endpoints do not conflict."""
    return a_start < b_end and b_start < a_end


@dataclass
class _Task:
    op_id: str
    order_id: str
    instrument_id: str
    op_key: str
    skill: str
    capability: str
    op_minutes: int
    rest_minutes: int
    earliest: datetime
    due: datetime
    preds: list[str]  # predecessors inside the batch
    lower_bound: datetime  # earliest/now/external predecessors merged

    @property
    def total_minutes(self) -> int:
        return self.op_minutes + self.rest_minutes


@dataclass
class _Assignment:
    op_id: str
    craftsman_id: str
    workstation_id: str
    start: datetime
    op_end: datetime
    rest_end: datetime


@dataclass
class _Resources:
    skills: dict[str, set[str]]
    windows: dict[str, list[tuple[datetime, datetime]]]
    capabilities: dict[str, set[str]]
    downtimes: dict[str, list[tuple[datetime, datetime]]]


# An occupation segment: (dimension, resource key, start, end, reference).
_Segment = tuple[str, str, datetime, datetime, dict[str, Any]]


class SchedulingMixin:
    """Scheduling behaviour; mixed into ``Workshop`` alongside the registry
    and workflow mixins, which provide ``now``, ``_require`` and ``_new_id``."""

    db: Db

    def _now_min(self) -> datetime:
        return parse_ts(self.now(), "当前时间")

    def _bump_epoch(self, instrument_id: str) -> None:
        """Advance the quality epoch when work actually starts.  Overridden by
        the quality mixin; a scheduling-only service has no quality tables."""
        return None

    # ------------------------------------------------------- row lookups
    def _order_row(self, order_id: str) -> Any:
        return self._require(
            "SELECT * FROM work_orders WHERE id = ?",
            (order_id,),
            f"工单不存在: {order_id}",
        )

    def _op_row(self, op_id: str) -> Any:
        return self._require(
            "SELECT * FROM work_order_operations WHERE id = ?",
            (op_id,),
            f"工序不存在: {op_id}",
        )

    def _run_of(self, op_id: str) -> Any | None:
        return self.db.q1("SELECT * FROM operation_runs WHERE op_id = ?", (op_id,))

    def _active_reservation(self, op_id: str) -> Any | None:
        return self.db.q1(
            "SELECT * FROM operation_reservations WHERE op_id = ? AND status = 'active'",
            (op_id,),
        )

    def _deps_of(self, op_id: str) -> list[str]:
        return [
            r["depends_on_op_id"]
            for r in self.db.q(
                "SELECT depends_on_op_id FROM operation_dependencies WHERE op_id = ? "
                "ORDER BY depends_on_op_id",
                (op_id,),
            )
        ]

    def _dependents_of(self, op_id: str) -> list[str]:
        return [
            r["op_id"]
            for r in self.db.q(
                "SELECT op_id FROM operation_dependencies WHERE depends_on_op_id = ? "
                "ORDER BY op_id",
                (op_id,),
            )
        ]

    # ============================================================ resources
    def create_craftsman(self, body: CraftsmanIn) -> dict[str, Any]:
        with self.db.tx():
            if self.db.q1("SELECT id FROM craftsmen WHERE id = ?", (body.id,)):
                raise Conflict(f"工匠已存在: {body.id}")
            self.db.ex(
                "INSERT INTO craftsmen (id, label, created_at) VALUES (?, ?, ?)",
                (body.id, body.label, self.now()),
            )
            for skill in sorted({s.strip() for s in body.skills if s.strip()}):
                self.db.ex(
                    "INSERT INTO craftsman_skills (craftsman_id, skill) VALUES (?, ?)",
                    (body.id, skill),
                )
        return self.get_craftsman(body.id)

    def get_craftsman(self, craftsman_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM craftsmen WHERE id = ?", (craftsman_id,), f"工匠不存在: {craftsman_id}"
        )
        return {
            "id": row["id"],
            "label": row["label"],
            "created_at": row["created_at"],
            "skills": sorted(self._craftsman_skills(craftsman_id)),
            "windows": self._craftsman_window_rows(craftsman_id),
        }

    def list_craftsmen(self) -> list[dict[str, Any]]:
        return [
            self.get_craftsman(r["id"])
            for r in self.db.q("SELECT id FROM craftsmen ORDER BY id")
        ]

    def _craftsman_skills(self, craftsman_id: str) -> set[str]:
        return {
            r["skill"]
            for r in self.db.q(
                "SELECT skill FROM craftsman_skills WHERE craftsman_id = ?", (craftsman_id,)
            )
        }

    def _craftsman_window_rows(self, craftsman_id: str) -> list[dict[str, Any]]:
        return [
            {"id": r["id"], "start": r["start_ts"], "end": r["end_ts"]}
            for r in self.db.q(
                "SELECT * FROM craftsman_windows WHERE craftsman_id = ? ORDER BY start_ts",
                (craftsman_id,),
            )
        ]

    def replace_craftsman_skills(self, craftsman_id: str, body: SkillsIn) -> dict[str, Any]:
        new_skills = {s.strip() for s in body.skills if s.strip()}
        with self.db.tx():
            self._require(
                "SELECT id FROM craftsmen WHERE id = ?", (craftsman_id,), f"工匠不存在: {craftsman_id}"
            )
            conflicts = []
            for r in self._pending_reservations(craftsman_id=craftsman_id):
                op = self._op_row(r["op_id"])
                if op["skill"] not in new_skills:
                    conflicts.append(
                        {
                            "op_id": op["id"],
                            "required_skill": op["skill"],
                            "op_start": r["op_start"],
                        }
                    )
            if conflicts:
                raise Conflict(
                    "技能修改与未开工预约冲突，已拒绝",
                    details={"conflicts": conflicts},
                )
            self.db.ex("DELETE FROM craftsman_skills WHERE craftsman_id = ?", (craftsman_id,))
            for skill in sorted(new_skills):
                self.db.ex(
                    "INSERT INTO craftsman_skills (craftsman_id, skill) VALUES (?, ?)",
                    (craftsman_id, skill),
                )
        return self.get_craftsman(craftsman_id)

    def add_craftsman_window(self, craftsman_id: str, body: WindowIn) -> dict[str, Any]:
        start = parse_ts(body.start, "时段开始")
        end = parse_ts(body.end, "时段结束")
        if start >= end:
            raise WorkshopError("时段开始必须早于结束")
        with self.db.tx():
            self._require(
                "SELECT id FROM craftsmen WHERE id = ?", (craftsman_id,), f"工匠不存在: {craftsman_id}"
            )
            self.db.ex(
                "INSERT INTO craftsman_windows (craftsman_id, start_ts, end_ts) "
                "VALUES (?, ?, ?)",
                (craftsman_id, fmt_ts(start), fmt_ts(end)),
            )
        return self.get_craftsman(craftsman_id)

    def delete_craftsman_window(self, craftsman_id: str, window_id: int) -> dict[str, Any]:
        with self.db.tx():
            row = self._require(
                "SELECT * FROM craftsman_windows WHERE id = ? AND craftsman_id = ?",
                (window_id, craftsman_id),
                f"可工作时段不存在: {window_id}",
            )
            remaining = [
                (parse_ts(w["start_ts"]), parse_ts(w["end_ts"]))
                for w in self._craftsman_window_rows(craftsman_id)
                if w["id"] != window_id
            ]
            conflicts = []
            for r in self._pending_reservations(craftsman_id=craftsman_id):
                op_start = parse_ts(r["op_start"])
                op_end = parse_ts(r["op_end"])
                if not any(ws <= op_start and op_end <= we for ws, we in remaining):
                    conflicts.append({"op_id": r["op_id"], "op_start": r["op_start"]})
            if conflicts:
                raise Conflict(
                    f"删除时段 {row['start_ts']}~{row['end_ts']} 会让未开工预约失去工匠可用时段，已拒绝",
                    details={"conflicts": conflicts},
                )
            self.db.ex("DELETE FROM craftsman_windows WHERE id = ?", (window_id,))
        return self.get_craftsman(craftsman_id)

    def create_workstation(self, body: WorkstationIn) -> dict[str, Any]:
        with self.db.tx():
            if self.db.q1("SELECT id FROM workstations WHERE id = ?", (body.id,)):
                raise Conflict(f"工位已存在: {body.id}")
            self.db.ex(
                "INSERT INTO workstations (id, label, created_at) VALUES (?, ?, ?)",
                (body.id, body.label, self.now()),
            )
            for capability in sorted({c.strip() for c in body.capabilities if c.strip()}):
                self.db.ex(
                    "INSERT INTO workstation_capabilities (workstation_id, capability) "
                    "VALUES (?, ?)",
                    (body.id, capability),
                )
        return self.get_workstation(body.id)

    def get_workstation(self, workstation_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM workstations WHERE id = ?",
            (workstation_id,),
            f"工位不存在: {workstation_id}",
        )
        return {
            "id": row["id"],
            "label": row["label"],
            "created_at": row["created_at"],
            "capabilities": sorted(
                r["capability"]
                for r in self.db.q(
                    "SELECT capability FROM workstation_capabilities WHERE workstation_id = ?",
                    (workstation_id,),
                )
            ),
            "downtimes": [
                {"id": r["id"], "start": r["start_ts"], "end": r["end_ts"]}
                for r in self.db.q(
                    "SELECT * FROM workstation_downtimes WHERE workstation_id = ? "
                    "ORDER BY start_ts",
                    (workstation_id,),
                )
            ],
        }

    def list_workstations(self) -> list[dict[str, Any]]:
        return [
            self.get_workstation(r["id"])
            for r in self.db.q("SELECT id FROM workstations ORDER BY id")
        ]

    def replace_workstation_capabilities(
        self, workstation_id: str, body: CapabilitiesIn
    ) -> dict[str, Any]:
        new_caps = {c.strip() for c in body.capabilities if c.strip()}
        with self.db.tx():
            self._require(
                "SELECT id FROM workstations WHERE id = ?",
                (workstation_id,),
                f"工位不存在: {workstation_id}",
            )
            conflicts = []
            for r in self._pending_reservations(workstation_id=workstation_id):
                op = self._op_row(r["op_id"])
                if op["capability"] not in new_caps:
                    conflicts.append(
                        {
                            "op_id": op["id"],
                            "required_capability": op["capability"],
                            "op_start": r["op_start"],
                        }
                    )
            if conflicts:
                raise Conflict(
                    "工位能力修改与未开工预约冲突，已拒绝",
                    details={"conflicts": conflicts},
                )
            self.db.ex(
                "DELETE FROM workstation_capabilities WHERE workstation_id = ?",
                (workstation_id,),
            )
            for capability in sorted(new_caps):
                self.db.ex(
                    "INSERT INTO workstation_capabilities (workstation_id, capability) "
                    "VALUES (?, ?)",
                    (workstation_id, capability),
                )
        return self.get_workstation(workstation_id)

    def add_workstation_downtime(
        self, workstation_id: str, body: DowntimeIn
    ) -> dict[str, Any]:
        start = parse_ts(body.start, "停用开始")
        end = parse_ts(body.end, "停用结束")
        if start >= end:
            raise WorkshopError("停用开始必须早于结束")
        with self.db.tx():
            self._require(
                "SELECT id FROM workstations WHERE id = ?",
                (workstation_id,),
                f"工位不存在: {workstation_id}",
            )
            conflicts = []
            for r in self._pending_reservations(workstation_id=workstation_id):
                if _overlaps(
                    start, end, parse_ts(r["op_start"]), parse_ts(r["rest_end"])
                ):
                    conflicts.append(
                        {
                            "op_id": r["op_id"],
                            "op_start": r["op_start"],
                            "rest_end": r["rest_end"],
                        }
                    )
            if conflicts:
                raise Conflict(
                    "停用时段与未开工预约冲突，已拒绝",
                    details={"conflicts": conflicts},
                )
            self.db.ex(
                "INSERT INTO workstation_downtimes (workstation_id, start_ts, end_ts) "
                "VALUES (?, ?, ?)",
                (workstation_id, fmt_ts(start), fmt_ts(end)),
            )
        return self.get_workstation(workstation_id)

    def delete_workstation_downtime(
        self, workstation_id: str, downtime_id: int
    ) -> dict[str, Any]:
        with self.db.tx():
            self._require(
                "SELECT id FROM workstation_downtimes WHERE id = ? AND workstation_id = ?",
                (downtime_id, workstation_id),
                f"停用时段不存在: {downtime_id}",
            )
            self.db.ex("DELETE FROM workstation_downtimes WHERE id = ?", (downtime_id,))
        return self.get_workstation(workstation_id)

    def _pending_reservations(
        self, craftsman_id: str | None = None, workstation_id: str | None = None
    ) -> list[Any]:
        """Active (not yet started) reservations touching one resource."""
        sql = "SELECT * FROM operation_reservations WHERE status = 'active'"
        params: list[Any] = []
        if craftsman_id is not None:
            sql += " AND craftsman_id = ?"
            params.append(craftsman_id)
        if workstation_id is not None:
            sql += " AND workstation_id = ?"
            params.append(workstation_id)
        return self.db.q(sql, tuple(params))

    # =========================================================== work orders
    def create_work_order(self, body: WorkOrderIn) -> dict[str, Any]:
        self._require(
            "SELECT id FROM instruments WHERE id = ?",
            (body.instrument_id,),
            f"琴不存在: {body.instrument_id}",
        )
        earliest = parse_ts(body.earliest_start, "最早开工")
        due = parse_ts(body.due, "交付截止")
        if earliest >= due:
            raise WorkshopError("交付截止必须晚于最早开工")
        keys = [op.key for op in body.operations]
        if len(set(keys)) != len(keys):
            raise Conflict("工单内工序 key 重复")
        known = set(keys)
        for op in body.operations:
            for required in op.requires:
                if required not in known:
                    raise Conflict(f"工序 {op.key} 依赖未知工序 {required}")
                if required == op.key:
                    raise Conflict(f"工序 {op.key} 不能依赖自身")
        self._assert_acyclic(body.operations)
        with self.db.tx():
            order_id = body.id or self._new_id("WO", "work_orders")
            if self.db.q1("SELECT id FROM work_orders WHERE id = ?", (order_id,)):
                raise Conflict(f"工单已存在: {order_id}")
            self.db.ex(
                "INSERT INTO work_orders (id, instrument_id, earliest_start, due, "
                "status, created_at) VALUES (?, ?, ?, ?, 'open', ?)",
                (order_id, body.instrument_id, fmt_ts(earliest), fmt_ts(due), self.now()),
            )
            key_to_id: dict[str, str] = {}
            for seq, op in enumerate(body.operations, start=1):
                op_id = self._new_id("OP", "work_order_operations")
                key_to_id[op.key] = op_id
                self.db.ex(
                    "INSERT INTO work_order_operations (id, order_id, seq, op_key, "
                    "skill, capability, op_minutes, rest_minutes, cancelled) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (
                        op_id,
                        order_id,
                        seq,
                        op.key,
                        op.skill,
                        op.capability,
                        op.op_minutes,
                        op.rest_minutes,
                    ),
                )
            for op in body.operations:
                for required in op.requires:
                    self.db.ex(
                        "INSERT INTO operation_dependencies (op_id, depends_on_op_id) "
                        "VALUES (?, ?)",
                        (key_to_id[op.key], key_to_id[required]),
                    )
        return self.get_work_order(order_id)

    @staticmethod
    def _assert_acyclic(operations: Iterable[Any]) -> None:
        requires = {op.key: list(op.requires) for op in operations}
        indegree = {key: 0 for key in requires}
        followers: dict[str, list[str]] = {key: [] for key in requires}
        for key, preds in requires.items():
            for pred in preds:
                indegree[key] += 1
                followers[pred].append(key)
        ready = [key for key, degree in indegree.items() if degree == 0]
        seen = 0
        while ready:
            current = ready.pop()
            seen += 1
            for follower in followers[current]:
                indegree[follower] -= 1
                if indegree[follower] == 0:
                    ready.append(follower)
        if seen != len(requires):
            raise Conflict("工序依赖关系成环，无法排出前后次序")

    def get_work_order(self, order_id: str) -> dict[str, Any]:
        row = self._order_row(order_id)
        now = self._now_min()
        operations = [
            self._op_view(op, now)
            for op in self.db.q(
                "SELECT * FROM work_order_operations WHERE order_id = ? ORDER BY seq",
                (order_id,),
            )
        ]
        return {
            "id": row["id"],
            "instrument_id": row["instrument_id"],
            "earliest_start": row["earliest_start"],
            "due": row["due"],
            "status": row["status"],
            "created_at": row["created_at"],
            "operations": operations,
        }

    def list_work_orders(self, instrument_id: str | None = None) -> list[dict[str, Any]]:
        if instrument_id is not None:
            rows = self.db.q(
                "SELECT id FROM work_orders WHERE instrument_id = ? ORDER BY id",
                (instrument_id,),
            )
        else:
            rows = self.db.q("SELECT id FROM work_orders ORDER BY id")
        return [self.get_work_order(r["id"]) for r in rows]

    def cancel_work_order(self, order_id: str) -> dict[str, Any]:
        with self.db.tx():
            row = self._order_row(order_id)
            if row["status"] == "cancelled":
                return self.get_work_order(order_id)
            if row["status"] == "completed":
                raise Conflict("工单已完成，不能取消")
            ops = self.db.q(
                "SELECT * FROM work_order_operations WHERE order_id = ?", (order_id,)
            )
            busy = [
                op["id"]
                for op in ops
                if (run := self._run_of(op["id"])) is not None
                and run["released_at"] is None
            ]
            if busy:
                raise Conflict(
                    "工单有已开工未放行的工序，实作占用不能通过取消工单释放",
                    details={"operations": busy},
                )
            for op in ops:
                if op["cancelled"] or self._run_of(op["id"]) is not None:
                    continue
                self.db.ex(
                    "UPDATE work_order_operations SET cancelled = 1 WHERE id = ?",
                    (op["id"],),
                )
                self.db.ex(
                    "UPDATE operation_reservations SET status = 'cancelled' "
                    "WHERE op_id = ? AND status = 'active'",
                    (op["id"],),
                )
            self.db.ex(
                "UPDATE work_orders SET status = 'cancelled' WHERE id = ?", (order_id,)
            )
        return self.get_work_order(order_id)

    # ------------------------------------------------------------- solving
    def _schedulable_ops(self, order_ids: list[str]) -> list[Any]:
        """Unstarted, uncancelled operations of the given orders."""
        ops: list[Any] = []
        for order_id in order_ids:
            self._order_row(order_id)
            for op in self.db.q(
                "SELECT * FROM work_order_operations WHERE order_id = ? AND cancelled = 0 "
                "ORDER BY seq",
                (order_id,),
            ):
                if self._run_of(op["id"]) is None:
                    ops.append(op)
        return ops

    def _load_resources(self) -> _Resources:
        skills: dict[str, set[str]] = {}
        windows: dict[str, list[tuple[datetime, datetime]]] = {}
        for row in self.db.q("SELECT id FROM craftsmen"):
            skills[row["id"]] = set()
            windows[row["id"]] = []
        for row in self.db.q("SELECT * FROM craftsman_skills"):
            skills[row["craftsman_id"]].add(row["skill"])
        for row in self.db.q("SELECT * FROM craftsman_windows ORDER BY start_ts"):
            windows[row["craftsman_id"]].append(
                (parse_ts(row["start_ts"]), parse_ts(row["end_ts"]))
            )
        capabilities: dict[str, set[str]] = {}
        downtimes: dict[str, list[tuple[datetime, datetime]]] = {}
        for row in self.db.q("SELECT id FROM workstations"):
            capabilities[row["id"]] = set()
            downtimes[row["id"]] = []
        for row in self.db.q("SELECT * FROM workstation_capabilities"):
            capabilities[row["workstation_id"]].add(row["capability"])
        for row in self.db.q("SELECT * FROM workstation_downtimes ORDER BY start_ts"):
            downtimes[row["workstation_id"]].append(
                (parse_ts(row["start_ts"]), parse_ts(row["end_ts"]))
            )
        return _Resources(skills, windows, capabilities, downtimes)

    def _run_estimated_release(self, op: Any, run: Any, now: datetime) -> datetime:
        """Best-known moment when an unfinished run frees its workstation."""
        start = parse_ts(run["actual_op_start"])
        if run["actual_op_end"] is None:
            est_op_end = max(now, start + timedelta(minutes=op["op_minutes"]))
            return est_op_end + timedelta(minutes=op["rest_minutes"])
        return parse_ts(run["rest_end"])

    def _occupations(self, exclude_op_ids: set[str], now: datetime) -> list[_Segment]:
        """Occupancy from other confirmed reservations and unfinished runs."""
        segments: list[_Segment] = []
        for r in self.db.q("SELECT * FROM operation_reservations WHERE status = 'active'"):
            if r["op_id"] in exclude_op_ids:
                continue
            op = self._op_row(r["op_id"])
            order = self._order_row(op["order_id"])
            start, op_end, rest_end = (
                parse_ts(r["op_start"]),
                parse_ts(r["op_end"]),
                parse_ts(r["rest_end"]),
            )
            ref = {"kind": "reservation", "op_id": r["op_id"]}
            segments.append(("craftsman", r["craftsman_id"], start, op_end, ref))
            segments.append(("workstation", r["workstation_id"], start, rest_end, ref))
            segments.append(("instrument", order["instrument_id"], start, rest_end, ref))
        for run in self.db.q("SELECT * FROM operation_runs WHERE released_at IS NULL"):
            op = self._op_row(run["op_id"])
            order = self._order_row(op["order_id"])
            start = parse_ts(run["actual_op_start"])
            ref = {"kind": "run", "op_id": run["op_id"]}
            if run["actual_op_end"] is None:
                est_op_end = max(now, start + timedelta(minutes=op["op_minutes"]))
                est_rest = est_op_end + timedelta(minutes=op["rest_minutes"])
                segments.append(("craftsman", run["craftsman_id"], start, est_op_end, ref))
                segments.append(("workstation", run["workstation_id"], start, est_rest, ref))
                segments.append(("instrument", order["instrument_id"], start, est_rest, ref))
            else:
                rest_end = parse_ts(run["rest_end"])
                segments.append(("workstation", run["workstation_id"], start, rest_end, ref))
                segments.append(("instrument", order["instrument_id"], start, rest_end, ref))
        return segments

    def _build_tasks(self, ops: list[Any], now: datetime) -> dict[str, _Task]:
        in_batch = {op["id"] for op in ops}
        tasks: dict[str, _Task] = {}
        for op in ops:
            order = self._order_row(op["order_id"])
            lower = max(parse_ts(order["earliest_start"]), now)
            preds: list[str] = []
            for dep_id in self._deps_of(op["id"]):
                if dep_id in in_batch:
                    preds.append(dep_id)
                    continue
                dep_run = self._run_of(dep_id)
                if dep_run is not None and dep_run["released_at"] is None:
                    dep_op = self._op_row(dep_id)
                    lower = max(lower, self._run_estimated_release(dep_op, dep_run, now))
            tasks[op["id"]] = _Task(
                op_id=op["id"],
                order_id=op["order_id"],
                instrument_id=order["instrument_id"],
                op_key=op["op_key"],
                skill=op["skill"],
                capability=op["capability"],
                op_minutes=op["op_minutes"],
                rest_minutes=op["rest_minutes"],
                earliest=parse_ts(order["earliest_start"]),
                due=parse_ts(order["due"]),
                preds=preds,
                lower_bound=lower,
            )
        return tasks

    @staticmethod
    def _fit_windows(
        windows: list[tuple[datetime, datetime]], start: datetime, duration: timedelta
    ) -> datetime | None:
        """Earliest start >= ``start`` fully covered by ONE window."""
        for win_start, win_end in windows:
            if win_end <= start:
                continue
            candidate = max(win_start, start)
            if candidate + duration <= win_end:
                return candidate
        return None

    def _find_slot(
        self,
        task: _Task,
        start: datetime,
        craftsman_id: str,
        workstation_id: str,
        resources: _Resources,
        segments: list[_Segment],
    ) -> datetime | None:
        """Earliest feasible start for one (craftsman, workstation) pair."""
        op_span = timedelta(minutes=task.op_minutes)
        total_span = timedelta(minutes=task.total_minutes)
        latest = task.due - total_span
        current = start
        while True:
            if current > latest:
                return None
            fitted = self._fit_windows(
                resources.windows.get(craftsman_id, []), current, op_span
            )
            if fitted is None or fitted > latest:
                return None
            current = fitted
            bumped = False
            for down_start, down_end in resources.downtimes.get(workstation_id, []):
                if _overlaps(current, current + total_span, down_start, down_end):
                    current = down_end
                    bumped = True
                    break
            if bumped:
                continue
            for dim, key, seg_start, seg_end, _ref in segments:
                if dim == "craftsman" and key == craftsman_id:
                    if _overlaps(current, current + op_span, seg_start, seg_end):
                        current = seg_end
                        bumped = True
                        break
                elif dim == "workstation" and key == workstation_id:
                    if _overlaps(current, current + total_span, seg_start, seg_end):
                        current = seg_end
                        bumped = True
                        break
                elif dim == "instrument" and key == task.instrument_id:
                    if _overlaps(current, current + total_span, seg_start, seg_end):
                        current = seg_end
                        bumped = True
                        break
            if bumped:
                continue
            return current

    def _assignment_segments(self, assignment: _Assignment, task: _Task) -> list[_Segment]:
        ref = {"kind": "candidate", "op_id": assignment.op_id}
        return [
            ("craftsman", assignment.craftsman_id, assignment.start, assignment.op_end, ref),
            ("workstation", assignment.workstation_id, assignment.start, assignment.rest_end, ref),
            ("instrument", task.instrument_id, assignment.start, assignment.rest_end, ref),
        ]

    def _candidates(
        self,
        task: _Task,
        lower_bound: datetime,
        resources: _Resources,
        segments: list[_Segment],
    ) -> list[_Assignment]:
        craftsmen = [c for c, owned in resources.skills.items() if task.skill in owned]
        workstations = [
            w for w, owned in resources.capabilities.items() if task.capability in owned
        ]
        found: list[_Assignment] = []
        for craftsman_id in sorted(craftsmen):
            for workstation_id in sorted(workstations):
                start = lower_bound
                for _ in range(_SLOTS_PER_PAIR):
                    slot = self._find_slot(
                        task, start, craftsman_id, workstation_id, resources, segments
                    )
                    if slot is None:
                        break
                    found.append(
                        _Assignment(
                            op_id=task.op_id,
                            craftsman_id=craftsman_id,
                            workstation_id=workstation_id,
                            start=slot,
                            op_end=slot + timedelta(minutes=task.op_minutes),
                            rest_end=slot + timedelta(minutes=task.total_minutes),
                        )
                    )
                    start = slot + timedelta(minutes=1)
        found.sort(key=lambda a: (a.start, a.craftsman_id, a.workstation_id))
        return found[:_MAX_CANDIDATES_PER_OP]

    def _solve(
        self,
        tasks: dict[str, _Task],
        resources: _Resources,
        base_segments: list[_Segment],
    ) -> dict[str, _Assignment] | None:
        """Backtracking search for ANY feasible complete assignment."""
        assigned: dict[str, _Assignment] = {}
        segments = list(base_segments)
        nodes = [0]

        def dfs() -> bool:
            nodes[0] += 1
            if nodes[0] > _SEARCH_NODE_LIMIT:
                return False
            if len(assigned) == len(tasks):
                return True
            ready = [
                task
                for task in tasks.values()
                if task.op_id not in assigned
                and all(pred in assigned for pred in task.preds)
            ]
            task = min(ready, key=lambda t: (t.due, t.op_id))
            lower = task.lower_bound
            for pred in task.preds:
                lower = max(lower, assigned[pred].rest_end)
            for candidate in self._candidates(task, lower, resources, segments):
                if assigned:
                    span_lo = min(
                        min(a.start for a in assigned.values()), candidate.start
                    )
                    span_hi = max(
                        max(a.rest_end for a in assigned.values()), candidate.rest_end
                    )
                    if span_hi - span_lo > MAX_SPAN:
                        continue
                added = self._assignment_segments(candidate, task)
                assigned[task.op_id] = candidate
                segments.extend(added)
                if dfs():
                    return True
                del assigned[task.op_id]
                del segments[len(segments) - len(added):]
            return False

        return assigned if dfs() else None

    def _diagnose(
        self,
        tasks: dict[str, _Task],
        resources: _Resources,
        base_segments: list[_Segment],
    ) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []
        for task in tasks.values():
            if not any(task.skill in owned for owned in resources.skills.values()):
                issues.append(
                    {
                        "op_id": task.op_id,
                        "code": "no_skilled_craftsman",
                        "message": f"工序 {task.op_id} 需要技能 {task.skill}，没有工匠具备",
                    }
                )
            if not any(task.capability in owned for owned in resources.capabilities.values()):
                issues.append(
                    {
                        "op_id": task.op_id,
                        "code": "no_capable_workstation",
                        "message": f"工序 {task.op_id} 需要工位能力 {task.capability}，没有工位具备",
                    }
                )
            if issues and issues[-1]["op_id"] == task.op_id:
                continue
            feasible_alone = False
            for craftsman_id, owned in resources.skills.items():
                if task.skill not in owned:
                    continue
                for workstation_id, caps in resources.capabilities.items():
                    if task.capability not in caps:
                        continue
                    if (
                        self._find_slot(
                            task,
                            task.lower_bound,
                            craftsman_id,
                            workstation_id,
                            resources,
                            base_segments,
                        )
                        is not None
                    ):
                        feasible_alone = True
                        break
                if feasible_alone:
                    break
            if not feasible_alone:
                issues.append(
                    {
                        "op_id": task.op_id,
                        "code": "no_feasible_slot",
                        "message": (
                            f"工序 {task.op_id} 在工单时间窗 "
                            f"{fmt_ts(task.earliest)}~{fmt_ts(task.due)} 内找不到满足"
                            "技能、工位能力、可用时段、停用与外部占用的位置"
                        ),
                    }
                )
        if not issues:
            span_lo = min(t.lower_bound for t in tasks.values())
            span_hi = max(t.due for t in tasks.values())
            if span_hi - span_lo > MAX_SPAN:
                issues.append(
                    {
                        "code": "span_exceeded",
                        "message": "各工序时间窗分布超过 7 天排程跨度上限，无法放进同一份方案",
                    }
                )
            else:
                issues.append(
                    {
                        "code": "resource_contention",
                        "message": "各工序单独可行，但在组内与外部资源竞争下无法同时满足",
                    }
                )
        return issues

    # ------------------------------------------------- preview and confirm
    def _batch_tasks(self, order_ids: list[str]) -> tuple[list[str], dict[str, _Task], datetime]:
        unique_ids = list(dict.fromkeys(order_ids))
        ops = self._schedulable_ops(unique_ids)
        if not ops:
            raise Conflict("所选工单没有未开工的可排工序")
        if len(ops) > MAX_OPS_PER_BATCH:
            raise Conflict(
                f"一次至多排 {MAX_OPS_PER_BATCH} 道工序，本次 {len(ops)} 道",
                details={"operations": len(ops)},
            )
        now = self._now_min()
        return unique_ids, self._build_tasks(ops, now), now

    def schedule_preview(self, body: SchedulePreviewIn) -> dict[str, Any]:
        order_ids, tasks, now = self._batch_tasks(body.order_ids)
        resources = self._load_resources()
        segments = self._occupations(set(tasks), now)
        solution = self._solve(tasks, resources, segments)
        if solution is None:
            return {
                "feasible": False,
                "order_ids": order_ids,
                "reservations": [],
                "issues": self._diagnose(tasks, resources, segments),
            }
        reservations = [
            self._reservation_view(tasks[a.op_id], a)
            for a in sorted(solution.values(), key=lambda x: (x.start, x.op_id))
        ]
        span_lo = min(a.start for a in solution.values())
        span_hi = max(a.rest_end for a in solution.values())
        return {
            "feasible": True,
            "order_ids": order_ids,
            "reservations": reservations,
            "span_minutes": int((span_hi - span_lo).total_seconds() // 60),
            "issues": [],
        }

    @staticmethod
    def _reservation_view(task: _Task, assignment: _Assignment) -> dict[str, Any]:
        return {
            "op_id": task.op_id,
            "order_id": task.order_id,
            "op_key": task.op_key,
            "craftsman_id": assignment.craftsman_id,
            "workstation_id": assignment.workstation_id,
            "start": fmt_ts(assignment.start),
            "op_end": fmt_ts(assignment.op_end),
            "rest_end": fmt_ts(assignment.rest_end),
        }

    def schedule_confirm(self, body: ScheduleConfirmIn) -> dict[str, Any]:
        submitted: dict[str, Any] = {}
        for reservation in body.reservations:
            if reservation.op_id in submitted:
                raise Conflict(f"方案中工序重复: {reservation.op_id}")
            submitted[reservation.op_id] = reservation
        with self.db.tx():
            order_ids, tasks, now = self._batch_tasks(body.order_ids)
            missing = sorted(set(tasks) - set(submitted))
            extra = sorted(set(submitted) - set(tasks))
            if missing or extra:
                raise Conflict(
                    "方案必须恰好覆盖所选工单的全部未开工工序，不得只交付部分预约",
                    details={"missing": missing, "extra": extra},
                )
            resources = self._load_resources()
            errors: list[dict[str, Any]] = []
            assignments: dict[str, _Assignment] = {}
            for op_id, reservation in submitted.items():
                task = tasks[op_id]
                start = parse_ts(reservation.start, "开工时间")
                assignments[op_id] = _Assignment(
                    op_id=op_id,
                    craftsman_id=reservation.craftsman_id,
                    workstation_id=reservation.workstation_id,
                    start=start,
                    op_end=start + timedelta(minutes=task.op_minutes),
                    rest_end=start + timedelta(minutes=task.total_minutes),
                )
                self._check_assignment_static(task, assignments[op_id], resources, errors)
            # dependencies: inside the batch and against external predecessors
            for op_id, assignment in assignments.items():
                task = tasks[op_id]
                if assignment.start < task.lower_bound:
                    errors.append(
                        {
                            "op_id": op_id,
                            "code": "before_lower_bound",
                            "message": (
                                f"开工时间早于允许下界 {fmt_ts(task.lower_bound)}"
                                "（工单最早开工、当前时刻与外部前序占用的最大值）"
                            ),
                        }
                    )
                for pred in task.preds:
                    if assignment.start < assignments[pred].rest_end:
                        errors.append(
                            {
                                "op_id": op_id,
                                "code": "dependency_violated",
                                "message": (
                                    f"开工早于前序 {pred} 的计划静置结束 "
                                    f"{fmt_ts(assignments[pred].rest_end)}"
                                ),
                            }
                        )
            # external occupancy
            external = self._occupations(set(tasks), now)
            for op_id, assignment in assignments.items():
                for segment in self._assignment_segments(assignment, tasks[op_id]):
                    for other in external:
                        if (
                            segment[0] == other[0]
                            and segment[1] == other[1]
                            and _overlaps(segment[2], segment[3], other[2], other[3])
                        ):
                            errors.append(
                                {
                                    "op_id": op_id,
                                    "code": "external_conflict",
                                    "message": (
                                        f"{segment[0]} {segment[1]} 在 "
                                        f"{fmt_ts(other[2])}~{fmt_ts(other[3])} 被"
                                        f"{other[4]['kind']} {other[4]['op_id']} 占用"
                                    ),
                                }
                            )
            # pairwise inside the batch
            flat: list[tuple[_Segment, str]] = []
            for op_id, assignment in assignments.items():
                for segment in self._assignment_segments(assignment, tasks[op_id]):
                    flat.append((segment, op_id))
            for i in range(len(flat)):
                for j in range(i + 1, len(flat)):
                    seg_a, op_a = flat[i]
                    seg_b, op_b = flat[j]
                    if seg_a[0] != seg_b[0] or seg_a[1] != seg_b[1]:
                        continue
                    if _overlaps(seg_a[2], seg_a[3], seg_b[2], seg_b[3]):
                        errors.append(
                            {
                                "code": "batch_conflict",
                                "message": (
                                    f"方案内部 {seg_a[0]} {seg_a[1]} 上工序 {op_a} "
                                    f"与 {op_b} 时段重叠"
                                ),
                            }
                        )
            span_lo = min(a.start for a in assignments.values())
            span_hi = max(a.rest_end for a in assignments.values())
            if span_hi - span_lo > MAX_SPAN:
                errors.append(
                    {
                        "code": "span_exceeded",
                        "message": "方案跨度超过 7 天上限",
                    }
                )
            if errors:
                raise Conflict(
                    "方案与当前条件冲突，整组预约未生效",
                    details={"conflicts": errors},
                )
            group_row = self.db.q1(
                "SELECT COALESCE(MAX(id), 0) + 1 AS n FROM operation_reservations"
            )
            group_id = f"SG-{group_row['n']}"
            for op_id in tasks:
                self.db.ex(
                    "UPDATE operation_reservations SET status = 'replaced' "
                    "WHERE op_id = ? AND status = 'active'",
                    (op_id,),
                )
            for op_id, assignment in assignments.items():
                self.db.ex(
                    "INSERT INTO operation_reservations (group_id, op_id, craftsman_id, "
                    "workstation_id, op_start, op_end, rest_end, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                    (
                        group_id,
                        op_id,
                        assignment.craftsman_id,
                        assignment.workstation_id,
                        fmt_ts(assignment.start),
                        fmt_ts(assignment.op_end),
                        fmt_ts(assignment.rest_end),
                        self.now(),
                    ),
                )
        reservations = [
            self._reservation_view(tasks[op_id], assignments[op_id])
            for op_id in sorted(assignments, key=lambda i: (assignments[i].start, i))
        ]
        return {"group_id": group_id, "order_ids": order_ids, "reservations": reservations}

    def _check_assignment_static(
        self,
        task: _Task,
        assignment: _Assignment,
        resources: _Resources,
        errors: list[dict[str, Any]],
    ) -> None:
        op_id = task.op_id
        if assignment.craftsman_id not in resources.skills:
            errors.append(
                {"op_id": op_id, "code": "unknown_craftsman", "message": "工匠不存在"}
            )
            return
        if assignment.workstation_id not in resources.capabilities:
            errors.append(
                {"op_id": op_id, "code": "unknown_workstation", "message": "工位不存在"}
            )
            return
        if task.skill not in resources.skills[assignment.craftsman_id]:
            errors.append(
                {
                    "op_id": op_id,
                    "code": "skill_missing",
                    "message": f"工匠 {assignment.craftsman_id} 不具备技能 {task.skill}",
                }
            )
        if task.capability not in resources.capabilities[assignment.workstation_id]:
            errors.append(
                {
                    "op_id": op_id,
                    "code": "capability_missing",
                    "message": f"工位 {assignment.workstation_id} 不具备能力 {task.capability}",
                }
            )
        if assignment.start < task.earliest:
            errors.append(
                {
                    "op_id": op_id,
                    "code": "before_earliest",
                    "message": f"开工早于工单最早开工 {fmt_ts(task.earliest)}",
                }
            )
        if assignment.rest_end > task.due:
            errors.append(
                {
                    "op_id": op_id,
                    "code": "after_due",
                    "message": f"静置结束晚于交付截止 {fmt_ts(task.due)}",
                }
            )
        fitted = self._fit_windows(
            resources.windows[assignment.craftsman_id],
            assignment.start,
            timedelta(minutes=task.op_minutes),
        )
        if fitted != assignment.start:
            errors.append(
                {
                    "op_id": op_id,
                    "code": "outside_working_window",
                    "message": "操作时段没有被任何一段工匠可工作时段完整覆盖",
                }
            )
        for down_start, down_end in resources.downtimes[assignment.workstation_id]:
            if _overlaps(assignment.start, assignment.rest_end, down_start, down_end):
                errors.append(
                    {
                        "op_id": op_id,
                        "code": "workstation_down",
                        "message": (
                            f"与工位停用时段 {fmt_ts(down_start)}~{fmt_ts(down_end)} 重叠"
                        ),
                    }
                )

    # ------------------------------------------------------------ execution
    def start_operation(self, op_id: str) -> dict[str, Any]:
        with self.db.tx():
            op = self._op_row(op_id)
            if op["cancelled"]:
                raise Conflict("工序已取消，不能开工")
            if self._run_of(op_id) is not None:
                raise Conflict("工序已开工，已开工的工序不可当成未发生")
            reservation = self._active_reservation(op_id)
            if reservation is None:
                raise Conflict("工序没有已确认的预约，不能开工")
            now = self._now_min()
            op_start = parse_ts(reservation["op_start"])
            if now < op_start:
                raise Conflict(
                    f"未到预约开工时间 {reservation['op_start']}",
                    details={"scheduled_start": reservation["op_start"]},
                )
            blockers = self._start_blockers(op, reservation, now)
            if blockers:
                raise Conflict(
                    "工序当前受阻，禁止开工",
                    code="OPERATION_BLOCKED",
                    details={"blockers": blockers},
                )
            self.db.ex(
                "INSERT INTO operation_runs (op_id, reservation_id, craftsman_id, "
                "workstation_id, actual_op_start, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    op_id,
                    reservation["id"],
                    reservation["craftsman_id"],
                    reservation["workstation_id"],
                    fmt_ts(now),
                    self.now(),
                ),
            )
            # Actually starting work invalidates prior QC checks even when the
            # mounted composition itself is not touched.
            order = self._order_row(op["order_id"])
            self._bump_epoch(order["instrument_id"])
            self.db.ex(
                "UPDATE operation_reservations SET status = 'started' WHERE id = ?",
                (reservation["id"],),
            )
        return self.get_operation(op_id)

    def _start_blockers(self, op: Any, reservation: Any, now: datetime) -> list[dict[str, Any]]:
        """Live re-check of dependencies and resource seizure at start time."""
        blockers: list[dict[str, Any]] = []
        order = self._order_row(op["order_id"])
        for dep_id in self._deps_of(op["id"]):
            dep = self._op_row(dep_id)
            if dep["cancelled"]:
                continue
            dep_run = self._run_of(dep_id)
            if dep_run is None or dep_run["released_at"] is None:
                blockers.append(
                    {
                        "type": "dependency",
                        "op_id": dep_id,
                        "detail": f"前序工序 {dep_id} 尚未放行",
                    }
                )
        for run in self.db.q("SELECT * FROM operation_runs WHERE released_at IS NULL"):
            if run["op_id"] == op["id"]:
                continue
            run_op = self._op_row(run["op_id"])
            run_order = self._order_row(run_op["order_id"])
            if (
                run["craftsman_id"] == reservation["craftsman_id"]
                and run["actual_op_end"] is None
            ):
                blockers.append(
                    {
                        "type": "craftsman_busy",
                        "craftsman_id": run["craftsman_id"],
                        "by_op": run["op_id"],
                        "detail": f"工匠正在操作工序 {run['op_id']}",
                    }
                )
            if run["workstation_id"] == reservation["workstation_id"]:
                blockers.append(
                    {
                        "type": "workstation_busy",
                        "workstation_id": run["workstation_id"],
                        "by_op": run["op_id"],
                        "detail": f"工位被工序 {run['op_id']} 占用（未放行）",
                    }
                )
            if run_order["instrument_id"] == order["instrument_id"]:
                blockers.append(
                    {
                        "type": "instrument_busy",
                        "instrument_id": run_order["instrument_id"],
                        "by_op": run["op_id"],
                        "detail": f"琴被工序 {run['op_id']} 占用（未放行）",
                    }
                )
        return blockers

    def finish_operation(self, op_id: str) -> dict[str, Any]:
        with self.db.tx():
            op = self._op_row(op_id)
            run = self._require_run(op_id)
            if run["actual_op_end"] is not None:
                raise Conflict("操作结束已确认过，不能重复确认")
            now = self._now_min()
            earliest_end = parse_ts(run["actual_op_start"]) + timedelta(
                minutes=op["op_minutes"]
            )
            if now < earliest_end:
                raise Conflict(
                    f"操作结束不得早于约定操作时长，最早结束于 {fmt_ts(earliest_end)}",
                    details={"earliest_end": fmt_ts(earliest_end)},
                )
            rest_end = now + timedelta(minutes=op["rest_minutes"])
            self.db.ex(
                "UPDATE operation_runs SET actual_op_end = ?, rest_end = ? WHERE op_id = ?",
                (fmt_ts(now), fmt_ts(rest_end), op_id),
            )
        return self.get_operation(op_id)

    def release_operation(self, op_id: str) -> dict[str, Any]:
        with self.db.tx():
            op = self._op_row(op_id)
            run = self._require_run(op_id)
            if run["released_at"] is not None:
                raise Conflict("工序已放行")
            if run["actual_op_end"] is None:
                raise Conflict("操作结束尚未经人工确认，不能放行")
            now = self._now_min()
            rest_end = parse_ts(run["rest_end"])
            if now < rest_end:
                raise Conflict(
                    f"静置未结束，最早放行时间 {fmt_ts(rest_end)}",
                    details={"earliest_release": fmt_ts(rest_end)},
                )
            self.db.ex(
                "UPDATE operation_runs SET released_at = ? WHERE op_id = ?",
                (fmt_ts(now), op_id),
            )
            remaining = self.db.q1(
                "SELECT COUNT(*) AS n FROM work_order_operations o "
                "WHERE o.order_id = ? AND o.cancelled = 0 AND NOT EXISTS ("
                "  SELECT 1 FROM operation_runs r WHERE r.op_id = o.id "
                "  AND r.released_at IS NOT NULL"
                ")",
                (op["order_id"],),
            )["n"]
            if remaining == 0:
                self.db.ex(
                    "UPDATE work_orders SET status = 'completed' WHERE id = ?",
                    (op["order_id"],),
                )
        return self.get_operation(op_id)

    def _require_run(self, op_id: str) -> Any:
        run = self._run_of(op_id)
        if run is None:
            raise Conflict("工序尚未开工")
        return run

    def cancel_operation(self, op_id: str) -> dict[str, Any]:
        with self.db.tx():
            op = self._op_row(op_id)
            if op["cancelled"]:
                return self.get_operation(op_id)
            if self._run_of(op_id) is not None:
                raise Conflict("已开工的工序不可当成未发生，不能取消")
            dependents = [
                dep_id
                for dep_id in self._dependents_of(op_id)
                if not self._op_row(dep_id)["cancelled"]
            ]
            if dependents:
                raise Conflict(
                    "存在未取消的后继工序，请先取消后继或取消整个工单",
                    details={"dependents": dependents},
                )
            self.db.ex(
                "UPDATE work_order_operations SET cancelled = 1 WHERE id = ?", (op_id,)
            )
            self.db.ex(
                "UPDATE operation_reservations SET status = 'cancelled' "
                "WHERE op_id = ? AND status = 'active'",
                (op_id,),
            )
        return self.get_operation(op_id)

    # -------------------------------------------------------------- queries
    def _basic_status(self, op: Any, now: datetime) -> str:
        if op["cancelled"]:
            return "cancelled"
        run = self._run_of(op["id"])
        if run is not None:
            if run["released_at"] is not None:
                return "completed"
            if run["actual_op_end"] is None:
                return "operating"
            if now < parse_ts(run["rest_end"]):
                return "resting"
            return "awaiting_release"
        if self._active_reservation(op["id"]) is not None:
            return "scheduled"
        return "pending"

    def _op_view(self, op: Any, now: datetime) -> dict[str, Any]:
        order = self._order_row(op["order_id"])
        run = self._run_of(op["id"])
        reservation = None if run is not None else self._active_reservation(op["id"])
        blockers: list[dict[str, Any]] = []
        if op["cancelled"]:
            status = "cancelled"
        elif run is not None:
            if run["released_at"] is not None:
                status = "completed"
            elif run["actual_op_end"] is None:
                status = "operating"
            elif now < parse_ts(run["rest_end"]):
                status = "resting"
            else:
                status = "awaiting_release"
        elif reservation is not None:
            blockers = self._reservation_blockers(op, order, reservation, now)
            status = "blocked" if blockers else "scheduled"
        else:
            status = "pending"
        return {
            "id": op["id"],
            "order_id": op["order_id"],
            "instrument_id": order["instrument_id"],
            "op_key": op["op_key"],
            "seq": op["seq"],
            "skill": op["skill"],
            "capability": op["capability"],
            "op_minutes": op["op_minutes"],
            "rest_minutes": op["rest_minutes"],
            "status": status,
            "blockers": blockers,
            "depends_on": self._deps_of(op["id"]),
            "dependents": self._dependents_of(op["id"]),
            "reservation": (
                {
                    "group_id": reservation["group_id"],
                    "craftsman_id": reservation["craftsman_id"],
                    "workstation_id": reservation["workstation_id"],
                    "op_start": reservation["op_start"],
                    "op_end": reservation["op_end"],
                    "rest_end": reservation["rest_end"],
                }
                if reservation is not None
                else None
            ),
            "run": (
                {
                    "craftsman_id": run["craftsman_id"],
                    "workstation_id": run["workstation_id"],
                    "actual_op_start": run["actual_op_start"],
                    "actual_op_end": run["actual_op_end"],
                    "rest_end": run["rest_end"],
                    "released_at": run["released_at"],
                }
                if run is not None
                else None
            ),
        }

    def _reservation_blockers(
        self, op: Any, order: Any, reservation: Any, now: datetime
    ) -> list[dict[str, Any]]:
        """Why a scheduled operation cannot start right now / as planned."""
        blockers: list[dict[str, Any]] = []
        for dep_id in self._deps_of(op["id"]):
            dep = self._op_row(dep_id)
            if dep["cancelled"]:
                continue
            dep_run = self._run_of(dep_id)
            if dep_run is None or dep_run["released_at"] is None:
                blockers.append(
                    {
                        "type": "dependency",
                        "op_id": dep_id,
                        "predecessor_status": self._basic_status(dep, now),
                        "detail": f"前序工序 {dep_id} 尚未放行",
                    }
                )
        op_start = parse_ts(reservation["op_start"])
        op_end = parse_ts(reservation["op_end"])
        rest_end = parse_ts(reservation["rest_end"])
        for run in self.db.q("SELECT * FROM operation_runs WHERE released_at IS NULL"):
            if run["op_id"] == op["id"]:
                continue
            run_op = self._op_row(run["op_id"])
            run_order = self._order_row(run_op["order_id"])
            run_start = parse_ts(run["actual_op_start"])
            if run["actual_op_end"] is None:
                est_op_end = max(now, run_start + timedelta(minutes=run_op["op_minutes"]))
                est_rest = est_op_end + timedelta(minutes=run_op["rest_minutes"])
                if run["craftsman_id"] == reservation["craftsman_id"] and _overlaps(
                    op_start, op_end, run_start, est_op_end
                ):
                    blockers.append(
                        {
                            "type": "craftsman_busy",
                            "craftsman_id": run["craftsman_id"],
                            "by_op": run["op_id"],
                            "until": fmt_ts(est_op_end),
                            "detail": f"工序 {run['op_id']} 实作延误，侵占工匠时段",
                        }
                    )
                held_until = est_rest
            else:
                held_until = parse_ts(run["rest_end"])
            if run["workstation_id"] == reservation["workstation_id"] and _overlaps(
                op_start, rest_end, run_start, held_until
            ):
                blockers.append(
                    {
                        "type": "workstation_busy",
                        "workstation_id": run["workstation_id"],
                        "by_op": run["op_id"],
                        "until": fmt_ts(held_until),
                        "detail": f"工序 {run['op_id']} 实作延误，侵占工位时段",
                    }
                )
            if run_order["instrument_id"] == order["instrument_id"] and _overlaps(
                op_start, rest_end, run_start, held_until
            ):
                blockers.append(
                    {
                        "type": "instrument_busy",
                        "instrument_id": run_order["instrument_id"],
                        "by_op": run["op_id"],
                        "until": fmt_ts(held_until),
                        "detail": f"工序 {run['op_id']} 实作延误，侵占琴的占用时段",
                    }
                )
        return blockers

    def get_operation(self, op_id: str) -> dict[str, Any]:
        op = self._op_row(op_id)
        return self._op_view(op, self._now_min())

    def list_operations(
        self, status: str | None = None, instrument_id: str | None = None
    ) -> list[dict[str, Any]]:
        now = self._now_min()
        views = []
        for op in self.db.q("SELECT * FROM work_order_operations ORDER BY id"):
            view = self._op_view(op, now)
            if status is not None and view["status"] != status:
                continue
            if instrument_id is not None and view["instrument_id"] != instrument_id:
                continue
            views.append(view)
        return views

    # ----------------------------------------------------- instrument locks
    def _locked_instrument_ids(self) -> set[str]:
        """Instruments seized by a started-but-unreleased operation."""
        return {
            row["instrument_id"]
            for row in self.db.q(
                "SELECT DISTINCT wo.instrument_id FROM operation_runs r "
                "JOIN work_order_operations o ON o.id = r.op_id "
                "JOIN work_orders wo ON wo.id = o.order_id "
                "WHERE r.released_at IS NULL"
            )
        }

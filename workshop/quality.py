"""按工单的质检与交付。

必检项目
    为已有工单一次登记一个或多个必检项目及各自的整数合格上下限（边界值
    算合格）；同工单同内容重送幂等，异内容 409。

检查
    每次检查提交工单、项目、量具编号和整数实测值，服务记录测量时刻与先后
    顺序（自增序号）。只有工单本身具备交付前提（未取消、至少一道工序已显
    式放行、其余未取消工序全部放行、该琴没有已开工未放行的工序）时才允许
    记录检查和登记交付。

适用性（何时先前检查作废）
    每把琴维护一个单调递增的“质检纪元”。下列**实际变更**会让纪元 +1：
    琴上在装实物、槽位、在装实物之间总成关系的任何改变，以及任何一次实际
    开工。拆下再原样装回、属于后来中止的复原申请但已提交的拆装步骤，都因
    真实写入过而推进纪元。只收纳盒中备件、试排/预约、报错且未留下实际变
    更的操作不推进纪元。检查记录其发生时的纪元；纪元落后即不再适用。

量具失准
    质检员按唯一报告编号登记量具及受影响的半开时间段
    ``[valid_from, valid_to)``，终点不得晚于登记时刻；同一量具可有多份
    重叠报告。命中任一报告区间的检查不能用于新的交付。

交付凭据
    柜台每次登记交付都在事务内核对当前状态：每个必检项目的**最近一次**
    检查必须适用（纪元一致、未命中失准报告）且合格（含边界）。凭据固定
    该次工单、琴和各项目实际采用的测量记录；同工单只登记一次，重复请求
    返回原凭据。事后复测不改写历史凭据；失准追溯只统计凭据实际采用过的
    测量。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .db import Db
from .errors import Conflict, NotFound, WorkshopError
from .models import GaugeReportIn, InspectionCheckIn, InspectionItemsIn


def _parse_aware_ts(value: str, field_name: str) -> datetime:
    """Parse an ISO 8601 timestamp; a timezone is mandatory."""
    if not isinstance(value, str):
        raise WorkshopError(f"{field_name}必须是 ISO 8601 字符串")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise WorkshopError(f"{field_name}不是合法的 ISO 8601 时间: {value!r}") from None
    if parsed.tzinfo is None:
        raise WorkshopError(f"{field_name}必须携带时区: {value!r}")
    return parsed.astimezone(timezone.utc)


def _norm_ts(value: str, field_name: str = "时间") -> str:
    """Normalize an aware timestamp to a fixed-shape UTC ISO string."""
    return _parse_aware_ts(value, field_name).isoformat(timespec="microseconds")


class QualityMixin:
    """质检/交付行为；混入 ``Workshop``，由其提供 ``db``、``now``、
    ``_require`` 与 ``_new_id``。"""

    db: Db

    # ============================================================ epochs
    def _bump_epoch(self, instrument_id: str) -> None:
        """Advance the instrument's quality epoch after a genuine change.

        Called inside an open write transaction, exactly once per logical
        operation even when the operation moves several units.
        """
        row = self.db.q1(
            "SELECT epoch FROM quality_epochs WHERE instrument_id = ?",
            (instrument_id,),
        )
        if row is None:
            self.db.ex(
                "INSERT INTO quality_epochs (instrument_id, epoch) VALUES (?, 1)",
                (instrument_id,),
            )
        else:
            self.db.ex(
                "UPDATE quality_epochs SET epoch = epoch + 1 WHERE instrument_id = ?",
                (instrument_id,),
            )

    def _current_epoch(self, instrument_id: str) -> int:
        row = self.db.q1(
            "SELECT epoch FROM quality_epochs WHERE instrument_id = ?",
            (instrument_id,),
        )
        return int(row["epoch"]) if row is not None else 1

    # ===================================================== eligibility gate
    def _order_row(self, order_id: str) -> Any:
        return self._require(
            "SELECT * FROM work_orders WHERE id = ?",
            (order_id,),
            f"工单不存在: {order_id}",
        )

    def _delivery_blockers(self, order: Any) -> list[dict[str, Any]]:
        """Machine-readable reasons the work order cannot take checks/delivery."""
        blockers: list[dict[str, Any]] = []
        if order["status"] == "cancelled":
            blockers.append({"type": "order_cancelled", "detail": "工单已取消"})
            return blockers

        released = self.db.q(
            "SELECT r.op_id FROM operation_runs r "
            "JOIN work_order_operations o ON o.id = r.op_id "
            "WHERE o.order_id = ? AND r.released_at IS NOT NULL",
            (order["id"],),
        )
        if not released:
            blockers.append(
                {
                    "type": "no_released_operation",
                    "detail": "至少一道工序显式放行后才能质检交付",
                }
            )
        for op in self.db.q(
            "SELECT id, op_key FROM work_order_operations "
            "WHERE order_id = ? AND cancelled = 0 ORDER BY seq",
            (order["id"],),
        ):
            run = self.db.q1(
                "SELECT released_at FROM operation_runs WHERE op_id = ?",
                (op["id"],),
            )
            if run is None or run["released_at"] is None:
                blockers.append(
                    {
                        "type": "operation_not_released",
                        "op_id": op["id"],
                        "op_key": op["op_key"],
                        "detail": f"工序 {op['op_key']} 尚未显式放行",
                    }
                )
        # Any started-but-unreleased operation on this instrument, including
        # operations of other work orders, keeps the instrument open.
        for run in self.db.q(
            "SELECT r.op_id FROM operation_runs r "
            "JOIN work_order_operations o ON o.id = r.op_id "
            "JOIN work_orders w ON w.id = o.order_id "
            "WHERE w.instrument_id = ? AND r.released_at IS NULL",
            (order["instrument_id"],),
        ):
            blockers.append(
                {
                    "type": "instrument_work_open",
                    "op_id": run["op_id"],
                    "detail": f"琴上工序 {run['op_id']} 已开工尚未放行",
                }
            )
        return blockers

    def _assert_delivery_ready(self, order: Any) -> None:
        blockers = self._delivery_blockers(order)
        if blockers:
            raise Conflict(
                f"工单 {order['id']} 当前不具备质检交付前提",
                code="NOT_DELIVERABLE",
                details={"blockers": blockers},
            )

    # ========================================================== item views
    def _gauge_report_ids_hitting(self, gauge_id: str, measured_at: str) -> list[str]:
        return [
            r["id"]
            for r in self.db.q(
                "SELECT id FROM gauge_reports WHERE gauge_id = ? "
                "AND valid_from <= ? AND valid_to > ? ORDER BY id",
                (gauge_id, measured_at, measured_at),
            )
        ]

    def _evaluate_check(
        self, check: Any, item: Any, current_epoch: int
    ) -> dict[str, Any]:
        within_limits = (
            item["lower_limit"] <= check["measured_value"] <= item["upper_limit"]
        )
        hit_reports = self._gauge_report_ids_hitting(
            check["gauge_id"], check["measured_at"]
        )
        stale = int(check["epoch"]) != current_epoch
        if stale:
            reason = "stale"
        elif hit_reports:
            reason = "gauge_inaccurate"
        elif not within_limits:
            reason = "out_of_tolerance"
        else:
            reason = "qualified"
        return {
            "id": check["id"],
            "item_id": item["id"],
            "item_code": item["item_code"],
            "gauge_id": check["gauge_id"],
            "measured_value": check["measured_value"],
            "measured_at": check["measured_at"],
            "epoch": check["epoch"],
            "current_epoch": current_epoch,
            "within_limits": bool(within_limits),
            "gauge_report_ids": hit_reports,
            "stale": stale,
            "applicable": not stale and not hit_reports,
            "status": reason,
        }

    def _item_rows(self, order_id: str) -> list[Any]:
        return self.db.q(
            "SELECT * FROM inspection_items WHERE order_id = ? ORDER BY id",
            (order_id,),
        )

    def _latest_check(self, order_id: str, item_id: int) -> Any | None:
        return self.db.q1(
            "SELECT * FROM inspection_checks WHERE order_id = ? AND item_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (order_id, item_id),
        )

    def _quality_status(self, order: Any) -> dict[str, Any]:
        blockers = self._delivery_blockers(order)
        current_epoch = self._current_epoch(order["instrument_id"])
        certificate = self.db.q1(
            "SELECT id FROM delivery_certificates WHERE order_id = ?",
            (order["id"],),
        )
        items_view: list[dict[str, Any]] = []
        all_good = True
        for item in self._item_rows(order["id"]):
            latest = self._latest_check(order["id"], item["id"])
            count = self.db.q1(
                "SELECT COUNT(*) AS n FROM inspection_checks WHERE item_id = ?",
                (item["id"],),
            )["n"]
            if latest is None:
                evaluation = None
                reason = "no_check"
                good = False
            else:
                evaluation = self._evaluate_check(latest, item, current_epoch)
                reason = evaluation["status"]
                good = evaluation["status"] == "qualified"
            all_good = all_good and good
            items_view.append(
                {
                    "item_id": item["id"],
                    "item_code": item["item_code"],
                    "lower_limit": item["lower_limit"],
                    "upper_limit": item["upper_limit"],
                    "latest_check": evaluation,
                    "check_count": count,
                    "applicable_qualified": good,
                    "needs_recheck": not good,
                    "reason": None if good else reason,
                }
            )
        if not items_view:
            all_good = False
        return {
            "order_id": order["id"],
            "instrument_id": order["instrument_id"],
            "current_epoch": current_epoch,
            "delivery_blockers": blockers,
            "can_deliver": not blockers and all_good,
            "delivered": certificate is not None,
            "certificate_id": certificate["id"] if certificate else None,
            "items": items_view,
        }

    # ======================================================= registration
    def register_inspection_items(
        self, order_id: str, body: InspectionItemsIn
    ) -> tuple[dict[str, Any], bool]:
        self._order_row(order_id)
        codes = [item.item_code for item in body.items]
        if len(set(codes)) != len(codes):
            raise Conflict("同一次登记中必检项目重复")
        wanted = {(i.item_code, i.lower_limit, i.upper_limit) for i in body.items}
        with self.db.tx():
            existing = self._item_rows(order_id)
            if existing:
                current = {(r["item_code"], r["lower_limit"], r["upper_limit"]) for r in existing}
                if current == wanted:
                    return self.get_quality_status(order_id), False
                raise Conflict(
                    f"工单 {order_id} 已登记过不同的必检项目，不能改写",
                    details={"existing": sorted(current), "submitted": sorted(wanted)},
                )
            for item in body.items:
                self.db.ex(
                    "INSERT INTO inspection_items (order_id, item_code, lower_limit, "
                    "upper_limit, created_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        order_id,
                        item.item_code,
                        item.lower_limit,
                        item.upper_limit,
                        self.now(),
                    ),
                )
        return self.get_quality_status(order_id), True

    def get_quality_status(self, order_id: str) -> dict[str, Any]:
        with self.db.read():
            order = self._order_row(order_id)
            return self._quality_status(order)

    # ============================================================== checks
    def record_inspection_check(
        self, order_id: str, body: InspectionCheckIn
    ) -> dict[str, Any]:
        with self.db.tx():
            order = self._order_row(order_id)
            self._assert_delivery_ready(order)
            item = self.db.q1(
                "SELECT * FROM inspection_items WHERE order_id = ? AND item_code = ?",
                (order_id, body.item_code),
            )
            if item is None:
                raise Conflict(
                    f"工单 {order_id} 未登记必检项目 {body.item_code}",
                    code="UNKNOWN_ITEM",
                )
            measured_at = _norm_ts(self.now(), "当前时间")
            epoch = self._current_epoch(order["instrument_id"])
            cur = self.db.ex(
                "INSERT INTO inspection_checks (order_id, item_id, gauge_id, "
                "measured_value, measured_at, epoch, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    item["id"],
                    body.gauge_id,
                    body.measured_value,
                    measured_at,
                    epoch,
                    self.now(),
                ),
            )
            check = self.db.q1(
                "SELECT * FROM inspection_checks WHERE id = ?", (cur.lastrowid,)
            )
            return self._evaluate_check(check, item, epoch)

    # ============================================================ delivery
    def _certificate_view(self, cert_id: str) -> dict[str, Any]:
        cert = self.db.q1(
            "SELECT * FROM delivery_certificates WHERE id = ?", (cert_id,)
        )
        if cert is None:
            raise NotFound(f"交付凭据不存在: {cert_id}")
        measurements = []
        for row in self.db.q(
            "SELECT cc.check_id, i.item_code, i.lower_limit, i.upper_limit, "
            "k.gauge_id, k.measured_value, k.measured_at, k.epoch "
            "FROM delivery_certificate_checks cc "
            "JOIN inspection_items i ON i.id = cc.item_id "
            "JOIN inspection_checks k ON k.id = cc.check_id "
            "WHERE cc.certificate_id = ? ORDER BY i.id",
            (cert_id,),
        ):
            measurements.append(
                {
                    "item_code": row["item_code"],
                    "lower_limit": row["lower_limit"],
                    "upper_limit": row["upper_limit"],
                    "check_id": row["check_id"],
                    "gauge_id": row["gauge_id"],
                    "measured_value": row["measured_value"],
                    "measured_at": row["measured_at"],
                    "epoch": row["epoch"],
                }
            )
        return {
            "id": cert["id"],
            "order_id": cert["order_id"],
            "instrument_id": cert["instrument_id"],
            "created_at": cert["created_at"],
            "measurements": measurements,
        }

    def register_delivery(self, order_id: str) -> tuple[dict[str, Any], bool]:
        with self.db.tx():
            order = self._order_row(order_id)
            existing = self.db.q1(
                "SELECT id FROM delivery_certificates WHERE order_id = ?",
                (order_id,),
            )
            if existing is not None:
                return self._certificate_view(existing["id"]), False
            self._assert_delivery_ready(order)
            items = self._item_rows(order_id)
            if not items:
                raise Conflict(
                    f"工单 {order_id} 尚未登记必检项目，不能登记交付",
                    code="NO_INSPECTION_ITEMS",
                )
            current_epoch = self._current_epoch(order["instrument_id"])
            adopted: list[tuple[Any, Any]] = []
            recheck: list[dict[str, Any]] = []
            for item in items:
                latest = self._latest_check(order_id, item["id"])
                if latest is None:
                    recheck.append({"item_code": item["item_code"], "reason": "no_check"})
                    continue
                evaluation = self._evaluate_check(latest, item, current_epoch)
                if evaluation["status"] == "qualified":
                    adopted.append((item, latest))
                else:
                    recheck.append(
                        {"item_code": item["item_code"], "reason": evaluation["status"]}
                    )
            if recheck:
                raise Conflict(
                    f"工单 {order_id} 尚有必检项目缺少适用且合格的检查",
                    code="RECHECK_REQUIRED",
                    details={"recheck": recheck},
                )
            cert_id = self._new_id("CERT", "delivery_certificates")
            self.db.ex(
                "INSERT INTO delivery_certificates (id, order_id, instrument_id, "
                "created_at) VALUES (?, ?, ?, ?)",
                (cert_id, order_id, order["instrument_id"], self.now()),
            )
            for item, check in adopted:
                self.db.ex(
                    "INSERT INTO delivery_certificate_checks (certificate_id, "
                    "check_id, item_id) VALUES (?, ?, ?)",
                    (cert_id, check["id"], item["id"]),
                )
            return self._certificate_view(cert_id), True

    def get_delivery_certificate(self, order_id: str) -> dict[str, Any]:
        with self.db.read():
            cert = self.db.q1(
                "SELECT id FROM delivery_certificates WHERE order_id = ?",
                (order_id,),
            )
            if cert is None:
                raise NotFound(f"工单 {order_id} 尚未登记交付凭据")
            return self._certificate_view(cert["id"])

    # ========================================================= gauge reports
    def register_gauge_report(self, body: GaugeReportIn) -> dict[str, Any]:
        valid_from = _parse_aware_ts(body.valid_from, "失准起点")
        valid_to = _parse_aware_ts(body.valid_to, "失准终点")
        if not valid_from < valid_to:
            raise Conflict("失准时间段必须是非空半开区间（起点早于终点）")
        now = _parse_aware_ts(self.now(), "当前时间")
        if valid_to > now:
            raise Conflict(
                "失准报告终点不得晚于登记时刻",
                details={"valid_to": _norm_ts(body.valid_to, "失准终点"), "now": self.now()},
            )
        with self.db.tx():
            report_id = self._new_id("GR", "gauge_reports")
            self.db.ex(
                "INSERT INTO gauge_reports (id, gauge_id, valid_from, valid_to, "
                "note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    report_id,
                    body.gauge_id,
                    valid_from.isoformat(timespec="microseconds"),
                    valid_to.isoformat(timespec="microseconds"),
                    body.note,
                    self.now(),
                ),
            )
        return self.get_gauge_report(report_id)

    def _gauge_report_view(self, row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "gauge_id": row["gauge_id"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "note": row["note"],
            "created_at": row["created_at"],
        }

    def list_gauge_reports(self, gauge_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.read():
            if gauge_id is not None:
                rows = self.db.q(
                    "SELECT * FROM gauge_reports WHERE gauge_id = ? ORDER BY id",
                    (gauge_id,),
                )
            else:
                rows = self.db.q("SELECT * FROM gauge_reports ORDER BY id")
            return [self._gauge_report_view(r) for r in rows]

    def get_gauge_report(self, report_id: str) -> dict[str, Any]:
        with self.db.read():
            row = self.db.q1(
                "SELECT * FROM gauge_reports WHERE id = ?", (report_id,)
            )
            if row is None:
                raise NotFound(f"量具失准报告不存在: {report_id}")
            return self._gauge_report_view(row)

    def gauge_report_impact(self, report_id: str) -> dict[str, Any]:
        """Historical deliveries whose certificate actually adopted a
        measurement hit by this report, with the affected items."""
        with self.db.read():
            report = self.db.q1(
                "SELECT * FROM gauge_reports WHERE id = ?", (report_id,)
            )
            if report is None:
                raise NotFound(f"量具失准报告不存在: {report_id}")
            rows = self.db.q(
                "SELECT DISTINCT cc.certificate_id, cc.check_id, cc.item_id, "
                "i.item_code, k.gauge_id, k.measured_value, k.measured_at, "
                "c.order_id, c.instrument_id, c.created_at AS delivered_at "
                "FROM gauge_reports g "
                "JOIN inspection_checks k ON k.gauge_id = g.gauge_id "
                "JOIN delivery_certificate_checks cc ON cc.check_id = k.id "
                "JOIN inspection_items i ON i.id = cc.item_id "
                "JOIN delivery_certificates c ON c.id = cc.certificate_id "
                "WHERE g.id = ? AND g.valid_from <= k.measured_at "
                "AND k.measured_at < g.valid_to "
                "ORDER BY c.id, i.id",
                (report_id,),
            )
            deliveries: dict[str, dict[str, Any]] = {}
            for row in rows:
                delivery = deliveries.setdefault(
                    row["certificate_id"],
                    {
                        "certificate_id": row["certificate_id"],
                        "order_id": row["order_id"],
                        "instrument_id": row["instrument_id"],
                        "delivered_at": row["delivered_at"],
                        "affected_items": [],
                    },
                )
                delivery["affected_items"].append(
                    {
                        "item_code": row["item_code"],
                        "check_id": row["check_id"],
                        "gauge_id": row["gauge_id"],
                        "measured_value": row["measured_value"],
                        "measured_at": row["measured_at"],
                    }
                )
            return {
                "report_id": report_id,
                "gauge_id": report["gauge_id"],
                "valid_from": report["valid_from"],
                "valid_to": report["valid_to"],
                "affected_deliveries": list(deliveries.values()),
            }

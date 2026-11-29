"""修复工序的结账：委托账户、批准费用、预付款、冲正、结算组与凭证。

模型
----
* 委托账户 client account：一个委托人的付款账户。财务为既有工单一次
  登记它属于哪个账户、哪些工序获准收费及固定金额（整数分，只增不改）。
* 预付款 prepayment：按银行流水号登记的入账，属于一个账户；要么覆盖
  该账户全部工单（account 范围），要么仅覆盖入账时列出的该账户工单
  （orders 范围）。同号同内容重送不产生第二笔入账；同号异内容拒绝。
* 冲正 reversal：独立流水号，引用原入账，可分次，累计不超过原入账。
  有效冲正即使影响此前承诺也照记；净入账低于该流水已结清金额的差额
  记为该流水的资金缺口，不转嫁给其他入账，也不改写已确认凭证。
* 结算组 settlement group：同一账户的一组工序（允许跨工单）。一道工序
  的批准费用同一时刻只能归属一个未撤回的组；结清后不得再结算。只有
  实际显式放行且有批准费用的工序才能进组——预约、操作结束、静置计时
  结束和取消都不能代替放行。
* 凭证 voucher：确认备足组的产物，逐道列出工序费用、放行事实和所用
  各笔流水及金额；永久保留，用掉的金额不再参与分配。

备足（funded）判定
------------------
组内金额必须全部有款才算备足，可拆用多笔合格款项；未备足的组继续等待，
不占用任何资金。账户内按提交顺序照顾旧组：逐组选入能与此前选入的所有
组一起足额覆盖的组，无法覆盖的跳过，继续看后面的组。覆盖性用最大流
判定（工序费用为需求、款项可用额为容量、款项-工单适配为边），因此未
确认组的资金来源可以整体重配：不会因为某次先用了通用款，就漏掉仍可
用专款替换的可行安排。入账、冲正、提交、撤回、确认之后都按这一规则
重新反映当前状态。

确认
----
只能确认当前备足的组。确认时可选任一仍能保证其他备足组全额兑现的分
配（显式给出各流水金额，或由系统用全体备足组的联合可行分配自动选定）。
所有写操作都在 BEGIN IMMEDIATE 事务内完成，并发请求被串行化；全部
事实落库，重启后继续。
"""

from __future__ import annotations

from collections import deque
from typing import Any

from .db import Db
from .errors import Conflict, WorkshopError
from .models import (
    BillingIn,
    ClientAccountIn,
    ConfirmGroupIn,
    PaymentIn,
    ReversalIn,
    SettlementGroupIn,
)

_INF = 1 << 62


class _Dinic:
    """Small Dinic max-flow with recoverable per-edge flows."""

    def __init__(self, n: int):
        self.n = n
        # adjacency: g[u] = [[to, residual_cap, reverse_index], ...]
        self.g: list[list[list[int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> tuple[int, int]:
        self.g[u].append([v, cap, len(self.g[v])])
        self.g[v].append([u, 0, len(self.g[u]) - 1])
        return u, len(self.g[u]) - 1

    def flow_on(self, handle: tuple[int, int]) -> int:
        """Net flow pushed through the edge added earlier."""
        u, idx = handle
        to, _cap, rev = self.g[u][idx]
        return self.g[to][rev][1]

    def max_flow(self, source: int, sink: int) -> int:
        total = 0
        n = self.n
        while True:
            level = [-1] * n
            level[source] = 0
            queue: deque[int] = deque([source])
            while queue:
                u = queue.popleft()
                for to, cap, _rev in self.g[u]:
                    if cap > 0 and level[to] < 0:
                        level[to] = level[u] + 1
                        queue.append(to)
            if level[sink] < 0:
                return total
            ptr = [0] * n

            def dfs(u: int, f: int) -> int:
                if u == sink:
                    return f
                while ptr[u] < len(self.g[u]):
                    edge = self.g[u][ptr[u]]
                    to, cap, rev = edge
                    if cap > 0 and level[to] == level[u] + 1:
                        pushed = dfs(to, min(f, cap))
                        if pushed > 0:
                            edge[1] -= pushed
                            self.g[to][rev][1] += pushed
                            return pushed
                    ptr[u] += 1
                return 0

            while True:
                pushed = dfs(source, _INF)
                if pushed == 0:
                    break
                total += pushed


class SettlementMixin:
    """Settlement behaviour; mixed into ``Workshop`` which provides
    ``db``, ``now``, ``_require`` and ``_new_id``."""

    db: Db

    # ------------------------------------------------------------ row views
    def _account_row(self, account_id: str) -> Any:
        return self._require(
            "SELECT * FROM client_accounts WHERE id = ?",
            (account_id,),
            f"委托账户不存在: {account_id}",
        )

    def _group_row(self, group_id: str) -> Any:
        return self._require(
            "SELECT * FROM settlement_groups WHERE id = ?",
            (group_id,),
            f"结算组不存在: {group_id}",
        )

    def _payment_row(self, ref: str) -> Any:
        return self._require(
            "SELECT * FROM prepayments WHERE ref = ?",
            (ref,),
            f"入账流水不存在: {ref}",
        )

    def _settled_cents(self, payment_ref: str) -> int:
        row = self.db.q1(
            "SELECT COALESCE(SUM(amount_cents), 0) AS s "
            "FROM voucher_payment_uses WHERE payment_ref = ?",
            (payment_ref,),
        )
        return int(row["s"])

    def _payment_orders(self, ref: str) -> list[str]:
        return [
            r["order_id"]
            for r in self.db.q(
                "SELECT order_id FROM prepayment_orders WHERE ref = ? ORDER BY order_id",
                (ref,),
            )
        ]

    def _payment_view(self, row: Any) -> dict[str, Any]:
        settled = self._settled_cents(row["ref"])
        net = row["amount_cents"] - row["reversed_cents"]
        return {
            "ref": row["ref"],
            "account_id": row["account_id"],
            "scope": row["scope"],
            "order_ids": self._payment_orders(row["ref"]),
            "amount_cents": row["amount_cents"],
            "reversed_cents": row["reversed_cents"],
            "net_cents": net,
            "settled_cents": settled,
            "available_cents": max(0, net - settled),
            "gap_cents": max(0, settled - net),
            "reversals": [
                {
                    "ref": r["ref"],
                    "amount_cents": r["amount_cents"],
                    "created_at": r["created_at"],
                }
                for r in self.db.q(
                    "SELECT * FROM reversals WHERE payment_ref = ? ORDER BY created_at, ref",
                    (row["ref"],),
                )
            ],
            "created_at": row["created_at"],
        }

    # ============================================================ accounts
    def create_client_account(self, body: ClientAccountIn) -> dict[str, Any]:
        with self.db.tx():
            account_id = body.id or self._new_id("ACCT", "client_accounts")
            if self.db.q1(
                "SELECT id FROM client_accounts WHERE id = ?", (account_id,)
            ):
                raise Conflict(f"委托账户已存在: {account_id}")
            self.db.ex(
                "INSERT INTO client_accounts (id, label, created_at) VALUES (?, ?, ?)",
                (account_id, body.label, self.now()),
            )
        return self.get_client_account(account_id)

    def list_client_accounts(self) -> list[dict[str, Any]]:
        with self.db.read():
            return [
                self.get_client_account(r["id"])
                for r in self.db.q("SELECT id FROM client_accounts ORDER BY id")
            ]

    def get_client_account(self, account_id: str) -> dict[str, Any]:
        with self.db.read():
            row = self._account_row(account_id)
            payments = [
                self._payment_view(r)
                for r in self.db.q(
                    "SELECT * FROM prepayments WHERE account_id = ? "
                    "ORDER BY created_at, ref",
                    (account_id,),
                )
            ]
            funded = self._funded_group_ids(account_id)
            groups = [
                self._group_view(r, funded)
                for r in self.db.q(
                    "SELECT * FROM settlement_groups WHERE account_id = ? ORDER BY seq",
                    (account_id,),
                )
            ]
            vouchers = [
                self._voucher_view(r["id"])
                for r in self.db.q(
                    "SELECT id FROM vouchers WHERE account_id = ? "
                    "ORDER BY created_at, id",
                    (account_id,),
                )
            ]
            return {
                "id": row["id"],
                "label": row["label"],
                "created_at": row["created_at"],
                "totals": {
                    "received_cents": sum(p["amount_cents"] for p in payments),
                    "reversed_cents": sum(p["reversed_cents"] for p in payments),
                    "settled_cents": sum(p["settled_cents"] for p in payments),
                    "available_cents": sum(p["available_cents"] for p in payments),
                    "gap_cents": sum(p["gap_cents"] for p in payments),
                },
                "payments": payments,
                "groups": groups,
                "vouchers": vouchers,
            }

    # ============================================================= billing
    def register_billing(self, order_id: str, body: BillingIn) -> tuple[dict, bool]:
        """Register the paying account and approved charges for a work order.

        One-time registration: an identical replay returns the existing
        record, a different one is rejected.
        """
        self._account_row(body.account_id)
        self._require(
            "SELECT id FROM work_orders WHERE id = ?",
            (order_id,),
            f"工单不存在: {order_id}",
        )
        seen: set[str] = set()
        resolved: list[tuple[str, str, int]] = []  # (op_id, op_key, amount)
        for charge in body.charges:
            if charge.op_key in seen:
                raise Conflict(f"批准费用中工序 key 重复: {charge.op_key}")
            seen.add(charge.op_key)
            op = self.db.q1(
                "SELECT * FROM work_order_operations WHERE order_id = ? AND op_key = ?",
                (order_id, charge.op_key),
            )
            if op is None:
                raise Conflict(
                    f"工单 {order_id} 没有工序 {charge.op_key}，无法登记批准费用"
                )
            resolved.append((op["id"], charge.op_key, charge.amount_cents))
        with self.db.tx():
            existing = self.db.q1(
                "SELECT * FROM work_order_billing WHERE order_id = ?", (order_id,)
            )
            if existing is not None:
                current = {
                    (r["op_id"], r["amount_cents"])
                    for r in self.db.q(
                        "SELECT op_id, amount_cents FROM approved_charges "
                        "WHERE order_id = ?",
                        (order_id,),
                    )
                }
                same = existing["account_id"] == body.account_id and current == {
                    (op_id, amount) for op_id, _key, amount in resolved
                }
                if same:
                    return self.get_billing(order_id), False
                raise Conflict(
                    f"工单 {order_id} 已登记过不同的委托账户或批准费用，不能改写"
                )
            self.db.ex(
                "INSERT INTO work_order_billing (order_id, account_id, created_at) "
                "VALUES (?, ?, ?)",
                (order_id, body.account_id, self.now()),
            )
            for op_id, _key, amount in resolved:
                self.db.ex(
                    "INSERT INTO approved_charges (op_id, order_id, account_id, "
                    "amount_cents, created_at) VALUES (?, ?, ?, ?, ?)",
                    (op_id, order_id, body.account_id, amount, self.now()),
                )
        return self.get_billing(order_id), True

    def get_billing(self, order_id: str) -> dict[str, Any]:
        with self.db.read():
            row = self._require(
                "SELECT * FROM work_order_billing WHERE order_id = ?",
                (order_id,),
                f"工单 {order_id} 尚未登记委托账户与批准费用",
            )
            charges = []
            for charge in self.db.q(
                "SELECT c.*, o.op_key FROM approved_charges c "
                "JOIN work_order_operations o ON o.id = c.op_id "
                "WHERE c.order_id = ? ORDER BY o.seq",
                (order_id,),
            ):
                group = self.db.q1(
                    "SELECT g.id, g.status FROM settlement_group_items i "
                    "JOIN settlement_groups g ON g.id = i.group_id "
                    "WHERE i.op_id = ? AND g.status != 'withdrawn'",
                    (charge["op_id"],),
                )
                charges.append(
                    {
                        "op_id": charge["op_id"],
                        "op_key": charge["op_key"],
                        "amount_cents": charge["amount_cents"],
                        "group_id": group["id"] if group else None,
                        "settled": bool(group and group["status"] == "confirmed"),
                    }
                )
            return {
                "order_id": order_id,
                "account_id": row["account_id"],
                "created_at": row["created_at"],
                "charges": charges,
            }

    # ============================================================= payment
    def register_payment(self, body: PaymentIn) -> tuple[dict, bool]:
        scope = "account" if body.order_ids is None else "orders"
        order_ids = sorted(set(body.order_ids or []))
        with self.db.tx():
            self._account_row(body.account_id)
            for order_id in order_ids:
                billing = self.db.q1(
                    "SELECT * FROM work_order_billing WHERE order_id = ?", (order_id,)
                )
                if billing is None:
                    raise Conflict(
                        f"工单 {order_id} 尚未登记委托账户，不能列为专款覆盖对象"
                    )
                if billing["account_id"] != body.account_id:
                    raise Conflict(
                        f"工单 {order_id} 不属于账户 {body.account_id}，"
                        "专款只能覆盖该账户的工单"
                    )
            existing = self.db.q1(
                "SELECT * FROM prepayments WHERE ref = ?", (body.ref,)
            )
            if existing is not None:
                same = (
                    existing["account_id"] == body.account_id
                    and existing["amount_cents"] == body.amount_cents
                    and existing["scope"] == scope
                    and (scope == "account" or self._payment_orders(body.ref) == order_ids)
                )
                if same:
                    return self._payment_view(existing), False
                raise Conflict(
                    f"流水号 {body.ref} 已登记过不同内容的入账，已拒绝",
                    code="REFERENCE_CONFLICT",
                )
            self.db.ex(
                "INSERT INTO prepayments (ref, account_id, amount_cents, scope, "
                "reversed_cents, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (body.ref, body.account_id, body.amount_cents, scope, self.now()),
            )
            for order_id in order_ids:
                self.db.ex(
                    "INSERT INTO prepayment_orders (ref, order_id) VALUES (?, ?)",
                    (body.ref, order_id),
                )
        return self.get_payment(body.ref), True

    def get_payment(self, ref: str) -> dict[str, Any]:
        with self.db.read():
            return self._payment_view(self._payment_row(ref))

    def register_reversal(self, payment_ref: str, body: ReversalIn) -> tuple[dict, bool]:
        with self.db.tx():
            payment = self._payment_row(payment_ref)
            existing = self.db.q1(
                "SELECT * FROM reversals WHERE ref = ?", (body.ref,)
            )
            if existing is not None:
                same = (
                    existing["payment_ref"] == payment_ref
                    and existing["amount_cents"] == body.amount_cents
                )
                if same:
                    return self.get_payment(payment_ref), False
                raise Conflict(
                    f"冲正流水号 {body.ref} 已登记过不同内容，已拒绝",
                    code="REFERENCE_CONFLICT",
                )
            if payment["reversed_cents"] + body.amount_cents > payment["amount_cents"]:
                raise Conflict(
                    f"累计冲正 {payment['reversed_cents'] + body.amount_cents} 分"
                    f"超过原入账 {payment['amount_cents']} 分，已拒绝",
                    details={
                        "payment_ref": payment_ref,
                        "amount_cents": payment["amount_cents"],
                        "reversed_cents": payment["reversed_cents"],
                    },
                )
            # 有效冲正即使影响此前承诺也须入账：这里不检查已结清金额，
            # 净入账低于已结清金额的差额在查询时体现为该流水的资金缺口。
            self.db.ex(
                "INSERT INTO reversals (ref, payment_ref, amount_cents, created_at) "
                "VALUES (?, ?, ?, ?)",
                (body.ref, payment_ref, body.amount_cents, self.now()),
            )
            self.db.ex(
                "UPDATE prepayments SET reversed_cents = reversed_cents + ? "
                "WHERE ref = ?",
                (body.amount_cents, payment_ref),
            )
        return self.get_payment(payment_ref), True

    # ----------------------------------------------------- funding machine
    def _account_funds(self, account_id: str) -> list[dict[str, Any]]:
        """Payments of the account with their currently allocatable amounts."""
        funds = []
        for row in self.db.q(
            "SELECT * FROM prepayments WHERE account_id = ? ORDER BY created_at, ref",
            (account_id,),
        ):
            settled = self._settled_cents(row["ref"])
            net = row["amount_cents"] - row["reversed_cents"]
            funds.append(
                {
                    "ref": row["ref"],
                    "available": max(0, net - settled),
                    # None = covers every order of the account
                    "orders": (
                        None
                        if row["scope"] == "account"
                        else set(self._payment_orders(row["ref"]))
                    ),
                }
            )
        return funds

    def _pending_group_items(self, account_id: str) -> list[dict[str, Any]]:
        """Pending groups in submission order, each with its items."""
        groups = []
        for row in self.db.q(
            "SELECT * FROM settlement_groups WHERE account_id = ? AND status = 'pending' "
            "ORDER BY seq",
            (account_id,),
        ):
            items = [
                {
                    "op_id": i["op_id"],
                    "order_id": i["order_id"],
                    "amount": i["amount_cents"],
                }
                for i in self.db.q(
                    "SELECT * FROM settlement_group_items WHERE group_id = ? "
                    "ORDER BY op_id",
                    (row["id"],),
                )
            ]
            groups.append(
                {
                    "id": row["id"],
                    "seq": row["seq"],
                    "items": items,
                    "total": sum(i["amount"] for i in items),
                }
            )
        return groups

    @staticmethod
    def _build_flow(
        items: list[dict[str, Any]], funds: list[dict[str, Any]]
    ) -> tuple[_Dinic, int, int, list[tuple[int, int, tuple[int, int]]]]:
        """Network: source -> item (demand), item -> payment (if the payment
        may cover the item's order), payment -> sink (available amount)."""
        n = 2 + len(items) + len(funds)
        source, sink = 0, n - 1
        dinic = _Dinic(n)
        for i, item in enumerate(items):
            dinic.add_edge(source, 1 + i, item["amount"])
        for j, fund in enumerate(funds):
            dinic.add_edge(1 + len(items) + j, sink, fund["available"])
        arcs: list[tuple[int, int, tuple[int, int]]] = []
        for i, item in enumerate(items):
            for j, fund in enumerate(funds):
                if fund["orders"] is None or item["order_id"] in fund["orders"]:
                    handle = dinic.add_edge(
                        1 + i, 1 + len(items) + j, item["amount"]
                    )
                    arcs.append((i, j, handle))
        return dinic, source, sink, arcs

    def _coverable(self, items: list[dict[str, Any]], funds: list[dict[str, Any]]) -> bool:
        """True when the items can be fully covered by the funds together."""
        total = sum(i["amount"] for i in items)
        if total == 0:
            return True
        dinic, source, sink, _arcs = self._build_flow(items, funds)
        return dinic.max_flow(source, sink) == total

    def _funded_group_ids(self, account_id: str) -> set[str]:
        """Groups selected by the account's funding rule, in submission
        order: take a group when it can be fully covered together with all
        previously selected groups; skip it otherwise and look further."""
        funds = self._account_funds(account_id)
        selected_items: list[dict[str, Any]] = []
        funded: set[str] = set()
        for group in self._pending_group_items(account_id):
            candidate = selected_items + group["items"]
            if self._coverable(candidate, funds):
                funded.add(group["id"])
                selected_items = candidate
        return funded

    # ============================================================= groups
    def submit_settlement_group(self, body: SettlementGroupIn) -> tuple[dict, bool]:
        op_ids = list(body.op_ids)
        if len(set(op_ids)) != len(op_ids):
            raise Conflict("结算组内工序重复")
        with self.db.tx():
            self._account_row(body.account_id)
            if body.id is not None:
                existing = self.db.q1(
                    "SELECT * FROM settlement_groups WHERE id = ?", (body.id,)
                )
                if existing is not None:
                    current = {
                        r["op_id"]
                        for r in self.db.q(
                            "SELECT op_id FROM settlement_group_items WHERE group_id = ?",
                            (body.id,),
                        )
                    }
                    if existing["account_id"] == body.account_id and current == set(op_ids):
                        return self.get_settlement_group(body.id), False
                    raise Conflict(
                        f"结算组 {body.id} 已存在且内容不同，已拒绝",
                        code="REFERENCE_CONFLICT",
                    )
            items = []
            for op_id in op_ids:
                self._require(
                    "SELECT id FROM work_order_operations WHERE id = ?",
                    (op_id,),
                    f"工序不存在: {op_id}",
                )
                charge = self.db.q1(
                    "SELECT * FROM approved_charges WHERE op_id = ?", (op_id,)
                )
                if charge is None:
                    raise Conflict(f"工序 {op_id} 没有批准费用，不能结算")
                if charge["account_id"] != body.account_id:
                    raise Conflict(
                        f"工序 {op_id} 的批准费用不属于账户 {body.account_id}"
                    )
                run = self.db.q1(
                    "SELECT released_at FROM operation_runs WHERE op_id = ?", (op_id,)
                )
                if run is None or run["released_at"] is None:
                    raise Conflict(
                        f"工序 {op_id} 尚未实际显式放行，不能结算；"
                        "预约、操作结束、静置计时结束和取消均不能代替放行",
                        code="NOT_RELEASED",
                        details={"op_id": op_id},
                    )
                holder = self.db.q1(
                    "SELECT g.id FROM settlement_group_items i "
                    "JOIN settlement_groups g ON g.id = i.group_id "
                    "WHERE i.op_id = ? AND g.status != 'withdrawn'",
                    (op_id,),
                )
                if holder is not None:
                    raise Conflict(
                        f"工序 {op_id} 的批准费用已归属未撤回的结算组 {holder['id']}",
                        details={"op_id": op_id, "group_id": holder["id"]},
                    )
                items.append(
                    {
                        "op_id": op_id,
                        "order_id": charge["order_id"],
                        "amount": charge["amount_cents"],
                    }
                )
            group_id = body.id or self._new_id("SET", "settlement_groups")
            seq = self.db.q1(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM settlement_groups "
                "WHERE account_id = ?",
                (body.account_id,),
            )["n"]
            self.db.ex(
                "INSERT INTO settlement_groups (id, account_id, seq, status, created_at) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (group_id, body.account_id, seq, self.now()),
            )
            for item in items:
                self.db.ex(
                    "INSERT INTO settlement_group_items (group_id, op_id, order_id, "
                    "amount_cents) VALUES (?, ?, ?, ?)",
                    (group_id, item["op_id"], item["order_id"], item["amount"]),
                )
        return self.get_settlement_group(group_id), True

    def withdraw_settlement_group(self, group_id: str) -> dict[str, Any]:
        with self.db.tx():
            group = self._group_row(group_id)
            if group["status"] == "confirmed":
                raise Conflict("结算组已确认，凭证永久保留，不能撤回")
            if group["status"] == "pending":
                self.db.ex(
                    "UPDATE settlement_groups SET status = 'withdrawn', "
                    "withdrawn_at = ? WHERE id = ?",
                    (self.now(), group_id),
                )
        return self.get_settlement_group(group_id)

    def confirm_settlement_group(
        self, group_id: str, body: ConfirmGroupIn
    ) -> dict[str, Any]:
        with self.db.tx():
            group = self._group_row(group_id)
            if group["status"] == "confirmed":
                voucher = self._voucher_of_group(group_id)
                if body.allocations is not None:
                    wanted = sorted(
                        (a.payment_ref, a.amount_cents) for a in body.allocations
                    )
                    actual = sorted(
                        (u["payment_ref"], u["amount_cents"])
                        for u in voucher["payment_uses"]
                    )
                    if wanted != actual:
                        raise Conflict(
                            "结算组已确认，所给分配与既有凭证不符",
                            details={"voucher_id": voucher["id"]},
                        )
                return voucher
            if group["status"] == "withdrawn":
                raise Conflict("结算组已撤回，不能确认")
            account_id = group["account_id"]
            funds = self._account_funds(account_id)
            groups = self._pending_group_items(account_id)
            # 按账户内提交顺序重放资金规则，找出当前备足组集合
            selected: list[dict[str, Any]] = []
            selected_items: list[dict[str, Any]] = []
            for pending in groups:
                candidate = selected_items + pending["items"]
                if self._coverable(candidate, funds):
                    selected.append(pending)
                    selected_items = candidate
            target = next((g for g in selected if g["id"] == group_id), None)
            if target is None:
                raise Conflict(
                    "结算组当前未备足，不能确认；未备足的组继续等待，不占用任何资金",
                    code="GROUP_NOT_FUNDED",
                    details={"group_id": group_id},
                )
            if body.allocations is None:
                uses = self._auto_allocation(target, selected, funds)
            else:
                uses = self._checked_allocation(target, selected, funds, body)
            voucher_id = self._new_id("V", "vouchers")
            self.db.ex(
                "INSERT INTO vouchers (id, group_id, account_id, total_cents, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (voucher_id, group_id, account_id, target["total"], self.now()),
            )
            for item in target["items"]:
                released_at = self.db.q1(
                    "SELECT released_at FROM operation_runs WHERE op_id = ?",
                    (item["op_id"],),
                )["released_at"]
                self.db.ex(
                    "INSERT INTO voucher_items (voucher_id, op_id, order_id, "
                    "amount_cents, released_at) VALUES (?, ?, ?, ?, ?)",
                    (voucher_id, item["op_id"], item["order_id"], item["amount"],
                     released_at),
                )
            for payment_ref, amount in sorted(uses.items()):
                self.db.ex(
                    "INSERT INTO voucher_payment_uses (voucher_id, payment_ref, "
                    "amount_cents) VALUES (?, ?, ?)",
                    (voucher_id, payment_ref, amount),
                )
            self.db.ex(
                "UPDATE settlement_groups SET status = 'confirmed', confirmed_at = ? "
                "WHERE id = ?",
                (self.now(), group_id),
            )
        return self._voucher_view(voucher_id)

    def _auto_allocation(
        self,
        target: dict[str, Any],
        selected: list[dict[str, Any]],
        funds: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Joint feasible allocation over all funded groups; the target's
        share is committed, which by construction leaves every other funded
        group fully coverable."""
        items: list[dict[str, Any]] = []
        owner: list[str] = []
        for group in selected:
            for item in group["items"]:
                items.append(item)
                owner.append(group["id"])
        dinic, source, sink, arcs = self._build_flow(items, funds)
        total = sum(i["amount"] for i in items)
        if dinic.max_flow(source, sink) != total:  # pragma: no cover
            raise Conflict("资金状态已变化，请重试")
        uses: dict[str, int] = {}
        for i, j, handle in arcs:
            if owner[i] != target["id"]:
                continue
            amount = dinic.flow_on(handle)
            if amount > 0:
                ref = funds[j]["ref"]
                uses[ref] = uses.get(ref, 0) + amount
        return uses

    def _checked_allocation(
        self,
        target: dict[str, Any],
        selected: list[dict[str, Any]],
        funds: list[dict[str, Any]],
        body: ConfirmGroupIn,
    ) -> dict[str, int]:
        """Validate an explicit per-payment allocation for the target group:
        it must exactly cover the group, stay within each payment's
        availability, and still let every other funded group be honoured."""
        allocations = body.allocations or []
        if not allocations:
            raise WorkshopError("allocations 不能为空；省略时由系统自动分配")
        refs = [a.payment_ref for a in allocations]
        if len(set(refs)) != len(refs):
            raise Conflict("分配中流水号重复")
        by_ref = {f["ref"]: f for f in funds}
        chosen: dict[str, int] = {}
        for allocation in allocations:
            fund = by_ref.get(allocation.payment_ref)
            if fund is None:
                raise Conflict(
                    f"流水 {allocation.payment_ref} 不是该账户的入账",
                    details={"payment_ref": allocation.payment_ref},
                )
            if allocation.amount_cents > fund["available"]:
                raise Conflict(
                    f"流水 {allocation.payment_ref} 可用 {fund['available']} 分，"
                    f"不足以分出 {allocation.amount_cents} 分",
                    details={"payment_ref": allocation.payment_ref},
                )
            chosen[allocation.payment_ref] = allocation.amount_cents
        if sum(chosen.values()) != target["total"]:
            raise Conflict(
                f"分配合计 {sum(chosen.values())} 分与结算组金额 "
                f"{target['total']} 分不一致"
            )
        capped = [
            {**fund, "available": chosen.get(fund["ref"], 0)} for fund in funds
        ]
        if not self._coverable(target["items"], capped):
            raise Conflict("所列款项的覆盖范围无法足额支付本组工序")
        remaining = [
            {**fund, "available": fund["available"] - chosen.get(fund["ref"], 0)}
            for fund in funds
        ]
        others_items = [
            item
            for group in selected
            if group["id"] != target["id"]
            for item in group["items"]
        ]
        if not self._coverable(others_items, remaining):
            raise Conflict("该分配会让其他备足组无法全额兑现，已拒绝")
        return chosen

    # -------------------------------------------------------------- queries
    def _voucher_of_group(self, group_id: str) -> dict[str, Any]:
        row = self.db.q1("SELECT id FROM vouchers WHERE group_id = ?", (group_id,))
        if row is None:  # pragma: no cover - confirmed groups always have one
            raise Conflict(f"结算组 {group_id} 没有凭证")
        return self._voucher_view(row["id"])

    def _voucher_view(self, voucher_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM vouchers WHERE id = ?",
            (voucher_id,),
            f"凭证不存在: {voucher_id}",
        )
        items = []
        for item in self.db.q(
            "SELECT i.*, o.op_key FROM voucher_items i "
            "JOIN work_order_operations o ON o.id = i.op_id "
            "WHERE i.voucher_id = ? ORDER BY i.op_id",
            (voucher_id,),
        ):
            items.append(
                {
                    "op_id": item["op_id"],
                    "op_key": item["op_key"],
                    "order_id": item["order_id"],
                    "amount_cents": item["amount_cents"],
                    "released_at": item["released_at"],
                }
            )
        return {
            "id": row["id"],
            "group_id": row["group_id"],
            "account_id": row["account_id"],
            "total_cents": row["total_cents"],
            "created_at": row["created_at"],
            "items": items,
            "payment_uses": [
                {"payment_ref": u["payment_ref"], "amount_cents": u["amount_cents"]}
                for u in self.db.q(
                    "SELECT * FROM voucher_payment_uses WHERE voucher_id = ? "
                    "ORDER BY payment_ref",
                    (voucher_id,),
                )
            ],
        }

    def get_voucher(self, voucher_id: str) -> dict[str, Any]:
        with self.db.read():
            return self._voucher_view(voucher_id)

    def _group_view(self, row: Any, funded: set[str]) -> dict[str, Any]:
        items = []
        for item in self.db.q(
            "SELECT i.*, o.op_key, "
            "(SELECT released_at FROM operation_runs r WHERE r.op_id = i.op_id) "
            "AS released_at "
            "FROM settlement_group_items i "
            "JOIN work_order_operations o ON o.id = i.op_id "
            "WHERE i.group_id = ? ORDER BY o.order_id, o.seq",
            (row["id"],),
        ):
            items.append(
                {
                    "op_id": item["op_id"],
                    "op_key": item["op_key"],
                    "order_id": item["order_id"],
                    "amount_cents": item["amount_cents"],
                    "released_at": item["released_at"],
                }
            )
        voucher = self.db.q1(
            "SELECT id FROM vouchers WHERE group_id = ?", (row["id"],)
        )
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "seq": row["seq"],
            "status": row["status"],
            "funded": (row["id"] in funded) if row["status"] == "pending" else None,
            "total_cents": sum(i["amount_cents"] for i in items),
            "items": items,
            "voucher_id": voucher["id"] if voucher else None,
            "created_at": row["created_at"],
            "confirmed_at": row["confirmed_at"],
            "withdrawn_at": row["withdrawn_at"],
        }

    def get_settlement_group(self, group_id: str) -> dict[str, Any]:
        with self.db.read():
            row = self._group_row(group_id)
            return self._group_view(row, self._funded_group_ids(row["account_id"]))

"""States, milestones, authorizations, plans, requests and execution.

A restored instrument must equal the milestone's *mounted composition*
(part -> slot), not merely the set of part ids.  Units live in the workshop and
outside the target stay in the workshop; units that left the workshop (handed
back or scrapped) can never be pretended back into stock.

Planning
--------
The planner simulates the move sequence against an in-memory copy of the
physical ledger.  It only emits a step when the resulting ledger is legal, so
the returned steps are guaranteed executable in the returned order.  When a
milestone is impossible it returns ``blocked: true`` with machine-readable
reasons instead of a fake plan.

Execution
---------
A request stores the plan computed at creation.  The first execution runs that
frozen plan, so if the workshop changed in the meantime the first mismatching
step stops the run (earlier steps stay applied, later steps are not attempted).
A stopped request re-executes from the *actual* state by replanning.  Every
execution re-validates every involved unit and the client's confirmed
authorization.  Each run stores an immutable certificate.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .db import Db
from .errors import Conflict, Forbidden, NotFound, WorkshopError
from .models import (
    AuthorizationIn,
    ExecuteIn,
    MilestoneIn,
    PlanIn,
    RequestIn,
    StateIn,
    StepIn,
)
from .registry import Placement, RegistryMixin
from .quality import QualityMixin
from .schedule import SchedulingMixin
from .settlement import SettlementMixin

MAX_UNITS_PER_REQUEST = 30


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: Any) -> str:
    return hashlib.sha256(_dumps(value).encode("utf-8")).hexdigest()


def _sorted_mounted(mounted: dict[str, str]) -> list[dict[str, str]]:
    return [{"part_id": p, "slot_id": s} for p, s in sorted(mounted.items())]


class WorkflowMixin(RegistryMixin):
    db: Db

    def _new_id(self, prefix: str, table: str) -> str:
        n = 1
        while self.db.q1(f"SELECT 1 FROM {table} WHERE id = ?", (f"{prefix}-{n}",)):
            n += 1
        return f"{prefix}-{n}"

    # --------------------------------------------------------------- states
    def _freeze_state(self, instrument_id: str, label: str, mounted: dict[str, str]) -> str:
        self._check_size(mounted, "状态")
        state_id = self._new_id("STATE", "states")
        self.db.ex(
            "INSERT INTO states (id, instrument_id, label, created_at) VALUES (?, ?, ?, ?)",
            (state_id, instrument_id, label, self.now()),
        )
        for part_id, slot_id in mounted.items():
            self.db.ex(
                "INSERT INTO state_items (state_id, part_id, slot_id) VALUES (?, ?, ?)",
                (state_id, part_id, slot_id),
            )
        return state_id

    def create_state(self, instrument_id: str, body: StateIn) -> dict[str, Any]:
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (instrument_id,)):
            raise NotFound(f"琴不存在: {instrument_id}")
        if body.items:
            mounted: dict[str, str] = {}
            for item in body.items:
                if item.slot_id is None:
                    raise WorkshopError("琴状态只能登记槽位上的实物")
                if item.part_id in mounted:
                    raise Conflict(f"状态中实物重复: {item.part_id}")
                mounted[item.part_id] = item.slot_id
            layout = {
                part_id: {"instrument_id": instrument_id, "slot_id": slot_id, "box_id": None}
                for part_id, slot_id in mounted.items()
            }
            self._check_size(mounted, "状态")
            self._validate_layout(layout)
        else:
            mounted = self.mounted_map(instrument_id)
        with self.db.tx():
            state_id = self._freeze_state(instrument_id, body.label, mounted)
        return self.get_state(state_id)

    def _check_size(self, units: Any, label: str) -> None:
        if len(units) > MAX_UNITS_PER_REQUEST:
            raise Conflict(
                f"{label}涉及 {len(units)} 件实物，超过单次上限 {MAX_UNITS_PER_REQUEST}"
            )

    def get_state(self, state_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM states WHERE id = ?", (state_id,), f"状态不存在: {state_id}"
        )
        return {
            "id": row["id"],
            "instrument_id": row["instrument_id"],
            "label": row["label"],
            "created_at": row["created_at"],
            "items": _sorted_mounted(
                {
                    r["part_id"]: r["slot_id"]
                    for r in self.db.q(
                        "SELECT part_id, slot_id FROM state_items WHERE state_id = ?",
                        (state_id,),
                    )
                }
            ),
        }

    # ----------------------------------------------------------- milestones
    def create_milestone(self, instrument_id: str, body: MilestoneIn) -> dict[str, Any]:
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (instrument_id,)):
            raise NotFound(f"琴不存在: {instrument_id}")

        if body.state_id is not None:
            state = self._require(
                "SELECT * FROM states WHERE id = ?", (body.state_id,), "状态不存在"
            )
            if state["instrument_id"] != instrument_id:
                raise Conflict("状态属于另一把琴")
            mounted = {
                r["part_id"]: r["slot_id"]
                for r in self.db.q(
                    "SELECT part_id, slot_id FROM state_items WHERE state_id = ?",
                    (body.state_id,),
                )
            }
        else:
            mounted = self.mounted_map(instrument_id)

        for placement in body.placements:
            if placement.slot_id is None:
                raise WorkshopError("里程碑的琴上位置只能指向槽位")
            if placement.part_id in mounted and mounted[placement.part_id] != placement.slot_id:
                raise Conflict(f"实物 {placement.part_id} 同时登记到多个槽位")
            mounted[placement.part_id] = placement.slot_id

        boxed: dict[str, str] = {}
        out: dict[str, str] = {}
        for item in body.inventory:
            if item.part_id in mounted:
                raise Conflict(f"实物 {item.part_id} 同时出现在琴上与清单中")
            if item.part_id in boxed or item.part_id in out:
                raise Conflict(f"清单中实物重复: {item.part_id}")
            if item.status != "active":
                out[item.part_id] = item.status
            elif item.slot_id is not None:
                mounted[item.part_id] = item.slot_id
            elif item.box_id is not None:
                boxed[item.part_id] = item.box_id
            else:  # pragma: no cover - the model validator rejects this
                raise WorkshopError("在库清单项必须给出位置")

        involved = set(mounted) | set(boxed) | set(out)
        self._check_size(involved, "里程碑")
        for part_id in involved:
            self._unit(part_id)
        for box_id in boxed.values():
            self.ensure_box(box_id)

        layout = {
            part_id: {"instrument_id": instrument_id, "slot_id": slot_id, "box_id": None}
            for part_id, slot_id in mounted.items()
        }
        for part_id, box_id in boxed.items():
            layout[part_id] = {"instrument_id": None, "slot_id": None, "box_id": box_id}
        self._validate_layout(layout)

        with self.db.tx():
            state_id = self._freeze_state(instrument_id, body.label, mounted)
            milestone_id = self._new_id("MILE", "milestones")
            self.db.ex(
                "INSERT INTO milestones (id, instrument_id, label, state_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (milestone_id, instrument_id, body.label, state_id, self.now()),
            )
            for part_id, slot_id in mounted.items():
                self.db.ex(
                    "INSERT INTO milestone_items (milestone_id, part_id, status, slot_id, box_id) "
                    "VALUES (?, ?, 'active', ?, NULL)",
                    (milestone_id, part_id, slot_id),
                )
            for part_id, box_id in boxed.items():
                self.db.ex(
                    "INSERT INTO milestone_items (milestone_id, part_id, status, slot_id, box_id) "
                    "VALUES (?, ?, 'active', NULL, ?)",
                    (milestone_id, part_id, box_id),
                )
            for part_id, status in out.items():
                self.db.ex(
                    "INSERT INTO milestone_items (milestone_id, part_id, status, slot_id, box_id) "
                    "VALUES (?, ?, ?, NULL, NULL)",
                    (milestone_id, part_id, status),
                )
        return self.get_milestone(milestone_id)

    def get_milestone(self, milestone_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM milestones WHERE id = ?",
            (milestone_id,),
            f"里程碑不存在: {milestone_id}",
        )
        items = [
            dict(r)
            for r in self.db.q(
                "SELECT part_id, status, slot_id, box_id FROM milestone_items "
                "WHERE milestone_id = ? ORDER BY part_id",
                (milestone_id,),
            )
        ]
        return {
            "id": row["id"],
            "instrument_id": row["instrument_id"],
            "label": row["label"],
            "state_id": row["state_id"],
            "created_at": row["created_at"],
            "state": self.get_state(row["state_id"]),
            "items": items,
        }

    def _milestone_target(self, milestone: dict[str, Any]) -> dict[str, dict[str, str]]:
        mounted: dict[str, str] = {}
        boxed: dict[str, str] = {}
        out: dict[str, str] = {}
        for item in milestone["items"]:
            if item["status"] != "active":
                out[item["part_id"]] = item["status"]
            elif item["slot_id"] is not None:
                mounted[item["part_id"]] = item["slot_id"]
            elif item["box_id"] is not None:
                boxed[item["part_id"]] = item["box_id"]
        return {"mounted": mounted, "boxed": boxed, "out": out}

    # --------------------------------------------------------- permissions
    def create_authorization(self, body: AuthorizationIn) -> dict[str, Any]:
        if body.confirm and not body.confirmed_by:
            raise Forbidden("确认委托授权必须记录委托人")
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (body.instrument_id,)):
            raise NotFound(f"琴不存在: {body.instrument_id}")
        if not self.db.q1("SELECT id FROM states WHERE id = ?", (body.base_state_id,)):
            raise NotFound(f"状态不存在: {body.base_state_id}")
        state = self.db.q1("SELECT * FROM states WHERE id = ?", (body.base_state_id,))
        if state["instrument_id"] != body.instrument_id:
            raise Conflict("授权的基准状态属于另一把琴")
        if body.total_units is not None and body.total_units > MAX_UNITS_PER_REQUEST:
            raise Conflict(f"授权实物数超过单次上限 {MAX_UNITS_PER_REQUEST}")
        with self.db.tx():
            auth_id = self._new_id("AUTH", "authorizations")
            self.db.ex(
                "INSERT INTO authorizations (id, client, instrument_id, base_state_id, "
                "confirmed_by, status, total_units, confirmed_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    auth_id,
                    body.client,
                    body.instrument_id,
                    body.base_state_id,
                    body.confirmed_by if body.confirm else None,
                    "confirmed" if body.confirm else "draft",
                    body.total_units,
                    self.now() if body.confirm else None,
                    self.now(),
                ),
            )
        return self.get_authorization(auth_id)

    def get_authorization(self, authorization_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM authorizations WHERE id = ?",
            (authorization_id,),
            f"授权不存在: {authorization_id}",
        )
        return {
            "id": row["id"],
            "client": row["client"],
            "instrument_id": row["instrument_id"],
            "base_state_id": row["base_state_id"],
            "confirmed_by": row["confirmed_by"],
            "status": row["status"],
            "total_units": row["total_units"],
            "confirmed_at": row["confirmed_at"],
            "created_at": row["created_at"],
            "parts": sorted(self._auth_part_set(authorization_id)),
            "steps": [
                json.loads(r["step_json"])
                for r in self.db.q(
                    "SELECT step_json FROM authorization_steps WHERE authorization_id = ? "
                    "ORDER BY seq",
                    (authorization_id,),
                )
            ],
        }

    def _draft_authorization(self, authorization_id: str) -> Any:
        row = self._require(
            "SELECT * FROM authorizations WHERE id = ?", (authorization_id,), "授权不存在"
        )
        if row["status"] != "draft":
            raise Conflict("授权已确认，不能再修改")
        return row

    def add_authorization_item(self, authorization_id: str, part_id: str) -> dict[str, Any]:
        with self.db.tx():
            self._draft_authorization(authorization_id)
            self._unit(part_id)
            self.db.ex(
                "INSERT OR IGNORE INTO authorization_items (authorization_id, part_id) "
                "VALUES (?, ?)",
                (authorization_id, part_id),
            )
        return self.get_authorization(authorization_id)

    def add_authorization_step(self, authorization_id: str, step: StepIn) -> dict[str, Any]:
        with self.db.tx():
            auth = self._draft_authorization(authorization_id)
            normalized = self._normalize_step(auth["instrument_id"], step)
            # The step is bound to the authorization's explicit base state:
            # install/replace targets must be slots of that same instrument
            # (checked in _normalize_step), and every identity is re-validated
            # against the live ledger at execution time.
            base_state = self.get_state(auth["base_state_id"])
            if base_state["instrument_id"] != auth["instrument_id"]:
                raise Conflict("授权基准状态不属于对应琴")
            seq = self.db.q1(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM authorization_steps "
                "WHERE authorization_id = ?",
                (authorization_id,),
            )["s"]
            self.db.ex(
                "INSERT INTO authorization_steps (seq, authorization_id, step_json) "
                "VALUES (?, ?, ?)",
                (seq + 1, authorization_id, _dumps(normalized)),
            )
        return self.get_authorization(authorization_id)

    def _normalize_step(self, instrument_id: str, step: StepIn) -> dict[str, Any]:
        parts = list(dict.fromkeys(step.parts))
        for part_id in parts:
            self._unit(part_id)
        placements = [p.model_dump() for p in step.placements]
        seen_slots: set[str] = set()
        for placement in placements:
            if placement["slot_id"] is not None:
                slot = self._require(
                    "SELECT * FROM slots WHERE id = ?",
                    (placement["slot_id"],),
                    f"槽位不存在: {placement['slot_id']}",
                )
                if slot["instrument_id"] != instrument_id:
                    raise Conflict("步骤目标槽位不属于授权对应的琴")
                if placement["slot_id"] in seen_slots:
                    raise Conflict(f"步骤中槽位重复: {placement['slot_id']}")
                seen_slots.add(placement["slot_id"])
            else:
                self.ensure_box(placement["box_id"])
        if step.box_id is not None:
            self.ensure_box(step.box_id)
        if not parts:
            raise Conflict(f"{step.kind} 步骤必须列出实物身份")
        if step.kind in ("remove", "transfer") and step.box_id is None:
            raise Conflict(f"{step.kind} 步骤必须给出目标盒")
        if step.kind in ("install", "replace_assembly") and not placements:
            raise Conflict(f"{step.kind} 步骤必须给出目标槽位")
        if step.kind == "replace_assembly" and len(parts) < 2:
            raise Conflict("replace_assembly 步骤必须同时列出拆下与装上的总成实物")
        return {
            "kind": step.kind,
            "parts": parts,
            "placements": placements,
            "box_id": step.box_id,
        }

    def confirm_authorization(self, authorization_id: str, confirmed_by: str) -> dict[str, Any]:
        with self.db.tx():
            auth = self._require(
                "SELECT * FROM authorizations WHERE id = ?", (authorization_id,), "授权不存在"
            )
            if auth["status"] == "confirmed":
                raise Conflict("授权已经确认")
            if auth["status"] == "revoked":
                raise Conflict("授权已被撤销")
            parts = self._auth_part_set(authorization_id)
            if not parts:
                raise Conflict("授权清单为空，不能确认")
            if auth["total_units"] is not None and auth["total_units"] != len(parts):
                raise Conflict(f"授权声明 {auth['total_units']} 件，实际清单 {len(parts)} 件")
            # Every identity named by a confirmed step must be on the list:
            # otherwise the step could touch an unconfirmed physical unit.
            for row in self.db.q(
                "SELECT step_json FROM authorization_steps WHERE authorization_id = ? "
                "ORDER BY seq",
                (authorization_id,),
            ):
                step = json.loads(row["step_json"])
                named = set(step["parts"])
                named.update(p["part_id"] for p in step["placements"])
                unnamed = sorted(named - parts)
                if unnamed:
                    raise Conflict(
                        "授权步骤涉及未列入清单的实物: " + ", ".join(unnamed)
                    )
            # A step must name a target that exists; free-form targets would
            # let a confirmed step point anywhere.
            for row in self.db.q(
                "SELECT step_json FROM authorization_steps WHERE authorization_id = ?",
                (authorization_id,),
            ):
                step = json.loads(row["step_json"])
                if step["kind"] in ("remove", "transfer") and not step.get("box_id"):
                    raise Conflict(f"{step['kind']} 步骤缺少目标盒")
                if step["kind"] in ("install", "replace_assembly") and not step.get(
                    "placements"
                ):
                    raise Conflict(f"{step['kind']} 步骤缺少目标槽位")
            self.db.ex(
                "UPDATE authorizations SET status = 'confirmed', confirmed_by = ?, "
                "confirmed_at = ? WHERE id = ?",
                (confirmed_by, self.now(), authorization_id),
            )
        return self.get_authorization(authorization_id)

    def revoke_authorization(self, authorization_id: str) -> dict[str, Any]:
        with self.db.tx():
            auth = self._require(
                "SELECT * FROM authorizations WHERE id = ?", (authorization_id,), "授权不存在"
            )
            if auth["status"] == "revoked":
                return self.get_authorization(authorization_id)
            self.db.ex(
                "UPDATE authorizations SET status = 'revoked', confirmed_at = ? WHERE id = ?",
                (self.now(), authorization_id),
            )
        return self.get_authorization(authorization_id)

    def _auth_part_set(self, authorization_id: str) -> set[str]:
        return {
            r["part_id"]
            for r in self.db.q(
                "SELECT part_id FROM authorization_items WHERE authorization_id = ?",
                (authorization_id,),
            )
        }

    def _auth_kinds(self, authorization_id: str) -> set[str]:
        """Execution step kinds the confirmation permits.

        ``replace_assembly`` covers a remove followed by an install, so it
        permits both primitive kinds as well.
        """
        kinds: set[str] = set()
        for row in self.db.q(
            "SELECT step_json FROM authorization_steps WHERE authorization_id = ?",
            (authorization_id,),
        ):
            kind = json.loads(row["step_json"])["kind"]
            if kind == "replace_assembly":
                kinds.update({"replace_assembly", "remove", "install"})
            else:
                kinds.add(kind)
        return kinds

    # ------------------------------------------------------------- planning
    def _depth(self, part_id: str) -> int:
        return len(self._ancestors(part_id))

    def _compute_plan(
        self,
        instrument_id: str,
        milestone: dict[str, Any],
        storage_box_id: str | None,
        *,
        purpose: str = "restore",
    ) -> dict[str, Any]:
        live = self.all_placements()
        target = self._milestone_target(milestone)
        target_mounted = target["mounted"]
        target_boxed = target["boxed"]
        target_out = target["out"]

        issues: list[dict[str, Any]] = []
        steps: list[dict[str, Any]] = []

        # Physical units this run must touch or keep mounted.  Units that left
        # the workshop are historical records in the milestone, not part of the
        # repair workload, so they do not count toward the 30-unit cap nor
        # require a fresh permission for this run.
        involved = (
            set(target_mounted)
            | set(target_boxed)
            | {p for p, i in live.items() if i["instrument_id"] == instrument_id}
        )
        if len(involved) > MAX_UNITS_PER_REQUEST:
            raise Conflict(
                f"本次涉及 {len(involved)} 件实物，超过单次上限 {MAX_UNITS_PER_REQUEST}"
            )

        # ---- static checks ------------------------------------------------
        for part_id in sorted(involved):
            if not self.db.q1("SELECT id FROM parts WHERE id = ?", (part_id,)):
                issues.append({"code": "unknown_part", "part_id": part_id})
        for part_id, status in sorted(target_out.items()):
            row = self.db.q1("SELECT status FROM parts WHERE id = ?", (part_id,))
            if row is None:
                continue
            if row["status"] != status:
                issues.append(
                    {
                        "code": "status_mismatch",
                        "part_id": part_id,
                        "required_status": status,
                        "actual_status": row["status"],
                    }
                )
            # A unit recorded as handed back / scrapped must not be sitting in
            # the workshop: that would be pretending it is still in stock.
            if part_id in live:
                issues.append(
                    {
                        "code": "should_be_out_of_workshop",
                        "part_id": part_id,
                        "required_status": status,
                        "actual_placement": live[part_id],
                    }
                )
        for part_id in sorted(set(target_mounted) | set(target_boxed)):
            info = live.get(part_id)
            if info is None:
                issues.append({"code": "not_in_workshop", "part_id": part_id})
                continue
            unit = self._unit(part_id)
            if unit.status != "active":
                issues.append(
                    {"code": "part_not_active", "part_id": part_id, "status": unit.status}
                )
            if info["instrument_id"] not in (None, instrument_id):
                issues.append(
                    {
                        "code": "mounted_on_other_instrument",
                        "part_id": part_id,
                        "instrument_id": info["instrument_id"],
                    }
                )
        # A target that mounts a component without its owner is impossible.
        for part_id in sorted(target_mounted):
            owner = self._parent_of(part_id)
            if owner is not None and owner not in target_mounted:
                issues.append(
                    {
                        "code": "owner_not_mounted_in_target",
                        "part_id": part_id,
                        "owner_id": owner,
                    }
                )
            owner_slot = target_mounted.get(owner) if owner else None
            if owner_slot is not None and not self._slot_within(
                target_mounted[part_id], owner_slot
            ):
                issues.append(
                    {
                        "code": "target_subpart_outside_owner_slot",
                        "part_id": part_id,
                        "owner_id": owner,
                        "owner_slot": owner_slot,
                        "slot_id": target_mounted[part_id],
                    }
                )
        if issues:
            return self._plan_result(
                instrument_id, milestone, storage_box_id, purpose, [], issues, target
            )

        # ---- simulate -----------------------------------------------------
        layout: dict[str, Placement] = {p: dict(i) for p, i in live.items()}
        mounted_now = {
            p: i["slot_id"] for p, i in layout.items() if i["instrument_id"] == instrument_id
        }

        # Phase 1: clear everything on this instrument that is not wanted.
        # A component is removed together with its owner group, but a component
        # whose owner stays mounted and which merely needs a different slot is
        # relocated in phase 2 instead of being boxed and reinstalled.
        leaving = {p for p in mounted_now if p not in target_mounted}
        roots = [p for p in leaving if self._parent_of(p) not in leaving]
        roots.sort(key=lambda p: (self._depth(p), p))
        for root in roots:
            group = [p for p in [root] + self._subtree(root) if p in leaving]
            if not group:
                continue
            # A descendant that must stay mounted would be stranded: the
            # milestone demands a component on the instrument while its owner
            # goes into a box.
            stranded = [
                p
                for p in [root] + self._subtree(root)
                if p in target_mounted
            ]
            if stranded:
                issues.append(
                    {
                        "code": "owner_leaves_child_stays",
                        "part_id": root,
                        "children_on_instrument": sorted(stranded),
                        "detail": "目标要求父总成离琴却把子件留在琴上",
                    }
                )
                continue
            box_targets = {target_boxed[p] for p in group if p in target_boxed}
            target_box = box_targets.pop() if len(box_targets) == 1 else None
            box = target_box if target_box is not None else storage_box_id
            if box is None:
                issues.append(
                    {
                        "code": "no_storage_box",
                        "part_id": root,
                        "detail": "拆除总成必须指定存放盒",
                    }
                )
                continue
            steps.append(
                {
                    "kind": "remove",
                    "parts": group,
                    "from_slots": {p: mounted_now[p] for p in group},
                    "box_id": box,
                }
            )
            for part_id in group:
                layout[part_id] = {"instrument_id": None, "slot_id": None, "box_id": box}

        if issues:
            return self._plan_result(
                instrument_id, milestone, storage_box_id, purpose, steps, issues, target
            )

        # Phase 2: install wanted units, owners before children; relocate a
        # target unit that currently sits in another target unit's slot.
        pending = set(target_mounted)
        installed: set[str] = set()
        guard = 0
        max_iterations = len(pending) * 4 + 8
        while pending:
            guard += 1
            if guard > max_iterations:
                issues.append(
                    {"code": "plan_stalled", "detail": "无法为剩余部件排出合法安装次序"}
                )
                break
            progressed = False
            for part_id in sorted(pending, key=lambda p: (self._depth(p), p)):
                owner = self._parent_of(part_id)
                if owner is not None and owner in pending:
                    continue
                current = layout.get(part_id)
                want = target_mounted[part_id]
                if (
                    current is not None
                    and current["instrument_id"] == instrument_id
                    and current["slot_id"] == want
                ):
                    pending.discard(part_id)
                    installed.add(part_id)
                    progressed = True
                    continue
                occupant = next(
                    (
                        p
                        for p, info in layout.items()
                        if info["slot_id"] == want and p != part_id
                    ),
                    None,
                )
                if occupant is not None:
                    # The occupant is either a target unit that still has to
                    # move (handled by the loop) or a stale unit; never remove
                    # a wanted unit behind the plan's back.
                    if occupant in target_mounted:
                        continue
                    box = storage_box_id
                    if box is None:
                        issues.append(
                            {
                                "code": "no_storage_box",
                                "part_id": occupant,
                                "detail": f"槽位 {want} 的占位件无处存放",
                            }
                        )
                        continue
                    steps.append(
                        {
                            "kind": "remove",
                            "parts": [occupant],
                            "from_slots": {occupant: want},
                            "box_id": box,
                        }
                    )
                    layout[occupant] = {
                        "instrument_id": None,
                        "slot_id": None,
                        "box_id": box,
                    }
                    involved.add(occupant)
                slot = self._require(
                    "SELECT * FROM slots WHERE id = ?", (want,), f"槽位不存在: {want}"
                )
                steps.append(
                    {
                        "kind": "install",
                        "parts": [part_id],
                        "to_slot": want,
                        "from": current,
                    }
                )
                layout[part_id] = {
                    "instrument_id": slot["instrument_id"],
                    "slot_id": want,
                    "box_id": None,
                }
                pending.discard(part_id)
                installed.add(part_id)
                progressed = True
                break
            if not progressed:
                # A cycle of units waiting on each other's slots: park the
                # shallowest pending unit together with its currently mounted
                # descendants, because a component can never stay mounted when
                # its owner leaves the instrument.
                part_id = min(pending, key=lambda p: (self._depth(p), p))
                current = layout.get(part_id)
                box = storage_box_id
                if box is None or current is None:
                    issues.append(
                        {
                            "code": "slot_cycle_without_storage",
                            "part_id": part_id,
                            "detail": "槽位互换需要指定临时存放盒",
                        }
                    )
                    break
                park = [
                    p
                    for p in [part_id] + self._subtree(part_id)
                    if p in layout and layout[p]["instrument_id"] is not None
                ]
                if not park:
                    park = [part_id]
                steps.append(
                    {
                        "kind": "remove",
                        "parts": park,
                        "from_slots": {p: layout[p]["slot_id"] for p in park},
                        "box_id": box,
                    }
                )
                for p in park:
                    layout[p] = {"instrument_id": None, "slot_id": None, "box_id": box}

        # Phase 3: boxed target units.
        for part_id in sorted(target_boxed):
            want_box = target_boxed[part_id]
            current = layout.get(part_id)
            if current is not None and current["box_id"] == want_box:
                continue
            steps.append(
                {"kind": "transfer", "parts": [part_id], "box_id": want_box, "from": current}
            )
            layout[part_id] = {
                "instrument_id": None,
                "slot_id": None,
                "box_id": want_box,
            }

        # ---- verify the simulated end state -------------------------------
        simulated_mounted = {
            p: i["slot_id"]
            for p, i in layout.items()
            if i["instrument_id"] == instrument_id
        }
        if simulated_mounted != target_mounted:
            issues.append(
                {
                    "code": "simulation_mismatch",
                    "missing": sorted(set(target_mounted) - set(simulated_mounted)),
                    "extra": sorted(set(simulated_mounted) - set(target_mounted)),
                }
            )
        for part_id, box_id in target_boxed.items():
            info = layout.get(part_id)
            if info is None or info["box_id"] != box_id:
                issues.append(
                    {
                        "code": "simulation_box_mismatch",
                        "part_id": part_id,
                        "expected_box": box_id,
                        "actual": info,
                    }
                )
        try:
            self._validate_layout(layout)
        except WorkshopError as exc:
            issues.append({"code": "layout_invalid", "detail": exc.message})

        return self._plan_result(
            instrument_id, milestone, storage_box_id, purpose, steps, issues, target
        )

    def _plan_result(
        self,
        instrument_id: str,
        milestone: dict[str, Any],
        storage_box_id: str | None,
        purpose: str,
        steps: list[dict[str, Any]],
        issues: list[dict[str, Any]],
        target: dict[str, Any],
    ) -> dict[str, Any]:
        for index, step in enumerate(steps):
            step["id"] = f"s{index + 1}"
            step.setdefault("requires", [])
        removal_by_part: dict[str, str] = {}
        install_by_part: dict[str, str] = {}
        install_from_slot: dict[str, str] = {}
        removed_from_slot: dict[str, list[str]] = {}
        for step in steps:
            if step["kind"] == "remove":
                for part_id in step["parts"]:
                    removal_by_part[part_id] = step["id"]
                    slot = step["from_slots"].get(part_id)
                    if slot is not None:
                        removed_from_slot.setdefault(slot, []).append(step["id"])
            elif step["kind"] == "install":
                install_by_part[step["parts"][0]] = step["id"]
                origin = (step.get("from") or {}).get("slot_id")
                if origin is not None:
                    install_from_slot[step["parts"][0]] = origin
        for step in steps:
            if step["kind"] == "install":
                part_id = step["parts"][0]
                owner = self._parent_of(part_id)
                if owner is not None and owner in install_by_part:
                    step["requires"].append(install_by_part[owner])
                if part_id in removal_by_part:
                    step["requires"].append(removal_by_part[part_id])
                # Anything removed from the destination slot must go first.
                for removal_id in removed_from_slot.get(step["to_slot"], []):
                    step["requires"].append(removal_id)
                # If another target unit still occupies this slot, its own
                # install (a slot swap) must complete first.
                swap_source = step["to_slot"]
                for other_id, origin in install_from_slot.items():
                    if origin == swap_source and other_id != part_id:
                        step["requires"].append(install_by_part[other_id])
                step["requires"] = sorted(set(step["requires"]))
            elif step["kind"] == "transfer":
                part_id = step["parts"][0]
                if part_id in removal_by_part:
                    step["requires"].append(removal_by_part[part_id])
                step["requires"] = sorted(set(step["requires"]))

        ordered = self._topo_order(steps)

        # Units this run actually touches or must verify.  Historical "out"
        # entries are certificates, not workload: they are validated by the
        # completion check but need no permission and do not count toward the
        # 30-unit cap.
        involved: set[str] = set()
        for step in steps:
            involved.update(step["parts"])
        involved |= set(target["mounted"]) | set(target["boxed"])
        return {
            "instrument_id": instrument_id,
            "milestone_id": milestone["id"],
            "purpose": purpose,
            "storage_box_id": storage_box_id,
            "steps": ordered,
            "issues": issues,
            "blocked": bool(issues),
            "involved_parts": sorted(involved),
            "target": {
                "mounted": _sorted_mounted(target["mounted"]),
                "boxed": [
                    {"part_id": p, "box_id": b} for p, b in sorted(target["boxed"].items())
                ],
                "out": [
                    {"part_id": p, "status": s} for p, s in sorted(target["out"].items())
                ],
            },
        }

    def _topo_order(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_id = {step["id"]: step for step in steps}
        indegree = {step["id"]: 0 for step in steps}
        dependents: dict[str, list[str]] = {step["id"]: [] for step in steps}
        for step in steps:
            for req in step["requires"]:
                if req not in by_id:
                    raise Conflict(f"计划依赖未知步骤 {req}")
                indegree[step["id"]] += 1
                dependents[req].append(step["id"])
        ready = sorted(sid for sid, deg in indegree.items() if deg == 0)
        order: list[dict[str, Any]] = []
        while ready:
            current = ready.pop(0)
            order.append(by_id[current])
            for follower in sorted(dependents[current]):
                indegree[follower] -= 1
                if indegree[follower] == 0:
                    ready.append(follower)
            ready.sort()
        if len(order) != len(steps):
            raise Conflict("复原步骤的依赖关系成环，无法生成可执行次序")
        return order

    def restore_plan(self, instrument_id: str, body: PlanIn) -> dict[str, Any]:
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (instrument_id,)):
            raise NotFound(f"琴不存在: {instrument_id}")
        milestone = self.get_milestone(body.milestone_id)
        if milestone["instrument_id"] != instrument_id:
            raise Conflict("里程碑属于另一把琴")
        if body.storage_box_id is not None:
            self.ensure_box(body.storage_box_id)
        plan = self._compute_plan(instrument_id, milestone, body.storage_box_id, purpose="preview")
        plan["blocked_reasons"] = plan["issues"]
        return plan

    # -------------------------------------------------------------- requests
    def create_restore_request(self, instrument_id: str, body: RequestIn) -> dict[str, Any]:
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (instrument_id,)):
            raise NotFound(f"琴不存在: {instrument_id}")
        milestone = self.get_milestone(body.milestone_id)
        if milestone["instrument_id"] != instrument_id:
            raise Conflict("里程碑属于另一把琴")
        self.ensure_box(body.storage_box_id)
        auth = self._require(
            "SELECT * FROM authorizations WHERE id = ?",
            (body.authorization_id,),
            "授权不存在",
        )
        if auth["status"] != "confirmed":
            raise Conflict("授权尚未经委托人确认")
        if auth["instrument_id"] not in (None, instrument_id):
            raise Conflict("授权对应的不是这把琴")
        plan = self._compute_plan(
            instrument_id, milestone, body.storage_box_id, purpose="request"
        )
        # A request may be filed against a blocked plan: the requester sees the
        # blockers immediately.  It becomes executable only once the blockers
        # are resolved, which every execution re-checks anyway.
        status = "blocked" if plan["blocked"] else "open"
        with self.db.tx():
            request_id = self._new_id("REQ", "requests")
            self.db.ex(
                "INSERT INTO requests (id, instrument_id, milestone_id, delegate, "
                "authorization_id, storage_box_id, plan_json, plan_hash, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    instrument_id,
                    body.milestone_id,
                    body.delegate,
                    body.authorization_id,
                    body.storage_box_id,
                    _dumps(plan),
                    _hash(plan),
                    status,
                    self.now(),
                ),
            )
        return self.get_restore_request(request_id)

    def get_restore_request(self, request_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM requests WHERE id = ?", (request_id,), f"复原申请不存在: {request_id}"
        )
        plan = json.loads(row["plan_json"])
        plan["blocked_reasons"] = plan.get("issues", [])
        return {
            "id": row["id"],
            "instrument_id": row["instrument_id"],
            "milestone_id": row["milestone_id"],
            "delegate": row["delegate"],
            "authorization_id": row["authorization_id"],
            "storage_box_id": row["storage_box_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "plan": plan,
            "plan_hash": row["plan_hash"],
            "executions": [
                dict(r)
                for r in self.db.q(
                    "SELECT id, status, created_at, finished_at FROM executions "
                    "WHERE request_id = ? ORDER BY created_at",
                    (request_id,),
                )
            ],
        }

    # ------------------------------------------------------------- execution
    def _apply_step(self, step: dict[str, Any], instrument_id: str) -> str:
        """Apply one step against the live ledger; return applied/satisfied.

        Raises ``Conflict`` when reality does not match what the step expects.
        The caller wraps each step in a savepoint so earlier steps survive.
        """
        kind = step["kind"]
        if kind == "remove":
            box_id = step["box_id"]
            if box_id is None:
                raise Conflict("缺少存放盒，无法执行拆除步骤")
            self.ensure_box(box_id)
            for part_id in step["parts"]:
                current = self._placement(part_id)
                if current is None:
                    raise Conflict(f"部件 {part_id} 不在工坊库内（已交还或报废）")
                if current["instrument_id"] is None and current["box_id"] == box_id:
                    continue
                expected = step["from_slots"].get(part_id)
                if current["instrument_id"] != instrument_id:
                    raise Conflict(f"部件 {part_id} 不在琴 {instrument_id} 上，实际位于 {current}")
                if current["slot_id"] != expected:
                    raise Conflict(
                        f"部件 {part_id} 实际在槽位 {current['slot_id']}，步骤期待 {expected}"
                    )
            layout = self.all_placements()
            for part_id in step["parts"]:
                layout[part_id] = {"instrument_id": None, "slot_id": None, "box_id": box_id}
            # Removing an assembly must not strand a mounted descendant.
            group = set(step["parts"])
            for part_id in group:
                for child in self._children(part_id):
                    child_info = layout.get(child)
                    if (
                        child_info is not None
                        and child_info["instrument_id"] == instrument_id
                        and child not in group
                    ):
                        raise Conflict(
                            f"拆下 {part_id} 会让子件 {child} 单独留在琴上"
                        )
            self._validate_layout(layout)
            for part_id in step["parts"]:
                self.db.ex("DELETE FROM placements WHERE part_id = ?", (part_id,))
                self.db.ex(
                    "INSERT INTO placements (part_id, instrument_id, slot_id, box_id) "
                    "VALUES (?, NULL, NULL, ?)",
                    (part_id, box_id),
                )
                self._event(
                    part_id, "placed", {"slot_id": None, "box_id": box_id, "step": step["id"]}
                )
            # A committed teardown changes the mounted composition even when a
            # later step (or the whole request) stops: it must invalidate QC.
            self._bump_epoch(instrument_id)
            return "applied"

        if kind in ("install", "replace_assembly"):
            part_id = step["parts"][0]
            to_slot = step["to_slot"]
            current = self._placement(part_id)
            if current is not None and current["slot_id"] == to_slot:
                return "satisfied"
            if current is None:
                raise Conflict(f"部件 {part_id} 不在工坊库内（已交还或报废）")
            slot = self._require(
                "SELECT * FROM slots WHERE id = ?", (to_slot,), f"槽位不存在: {to_slot}"
            )
            layout = self.all_placements()
            layout[part_id] = {
                "instrument_id": slot["instrument_id"],
                "slot_id": to_slot,
                "box_id": None,
            }
            self._validate_layout(layout)
            self.db.ex("DELETE FROM placements WHERE part_id = ?", (part_id,))
            self.db.ex(
                "INSERT INTO placements (part_id, instrument_id, slot_id, box_id) "
                "VALUES (?, ?, ?, NULL)",
                (part_id, slot["instrument_id"], to_slot),
            )
            self._event(
                part_id, "placed", {"slot_id": to_slot, "box_id": None, "step": step["id"]}
            )
            self._bump_epoch(instrument_id)
            return "applied"

        if kind == "transfer":
            part_id = step["parts"][0]
            box_id = step["box_id"]
            self.ensure_box(box_id)
            current = self._placement(part_id)
            if current is None:
                raise Conflict(f"部件 {part_id} 不在工坊库内（已交还或报废）")
            if current["box_id"] == box_id:
                return "satisfied"
            layout = self.all_placements()
            layout[part_id] = {"instrument_id": None, "slot_id": None, "box_id": box_id}
            self._validate_layout(layout)
            self.db.ex("DELETE FROM placements WHERE part_id = ?", (part_id,))
            self.db.ex(
                "INSERT INTO placements (part_id, instrument_id, slot_id, box_id) "
                "VALUES (?, NULL, NULL, ?)",
                (part_id, box_id),
            )
            self._event(
                part_id, "placed", {"slot_id": None, "box_id": box_id, "step": step["id"]}
            )
            self._bump_epoch(instrument_id)
            return "applied"

        raise Conflict(f"未知步骤类型: {kind}")

    def _select_order(
        self, plan: dict[str, Any], requested: list[str] | None
    ) -> list[dict[str, Any]]:
        steps = plan["steps"]
        if requested is None:
            return steps
        if len(requested) != len(steps) or set(requested) != {s["id"] for s in steps}:
            raise Conflict("给定次序必须恰好包含计划中的全部步骤且不重复")
        by_id = {s["id"]: s for s in steps}
        position = {sid: index for index, sid in enumerate(requested)}
        for step in steps:
            for req in step["requires"]:
                if position[req] > position[step["id"]]:
                    raise Conflict(f"次序不合法：{step['id']} 必须在 {req} 之后")
        # Also reject orders that are legal per declared edges but impossible
        # at run time (e.g. installing a child before its owner is mounted):
        # simulate the state transitions along the requested order.
        self._simulate_order([by_id[sid] for sid in requested], plan["instrument_id"])
        return [by_id[sid] for sid in requested]

    def _simulate_order(self, steps: list[dict[str, Any]], instrument_id: str) -> None:
        """Dry-run steps against the live ledger; raise on any illegal move."""
        layout = self.all_placements()
        for step in steps:
            kind = step["kind"]
            if kind == "remove":
                box_id = step["box_id"]
                for part_id in step["parts"]:
                    current = layout.get(part_id)
                    if current is None:
                        continue  # already removed/satisfied
                    expected = step["from_slots"].get(part_id)
                    if current["instrument_id"] != instrument_id:
                        raise Conflict(
                            f"次序不合法：拆除 {part_id} 时它不在琴上"
                        )
                    if current["slot_id"] != expected:
                        raise Conflict(
                            f"次序不合法：拆除 {part_id} 时它不在槽位 {expected}"
                        )
                    layout[part_id] = {"instrument_id": None, "slot_id": None, "box_id": box_id}
            elif kind in ("install", "replace_assembly"):
                part_id = step["parts"][0]
                slot_id = step["to_slot"]
                current = layout.get(part_id)
                if current is None:
                    raise Conflict(f"次序不合法：安装 {part_id} 时它不在库内")
                slot = self.db.q1("SELECT * FROM slots WHERE id = ?", (slot_id,))
                if slot is None:
                    raise Conflict(f"次序不合法：槽位 {slot_id} 不存在")
                occupant = next(
                    (p for p, info in layout.items() if info["slot_id"] == slot_id), None
                )
                if occupant is not None and occupant != part_id:
                    raise Conflict(
                        f"次序不合法：安装 {part_id} 时槽位 {slot_id} 仍被 {occupant} 占用"
                    )
                layout[part_id] = {
                    "instrument_id": slot["instrument_id"],
                    "slot_id": slot_id,
                    "box_id": None,
                }
            elif kind == "transfer":
                part_id = step["parts"][0]
                if part_id not in layout:
                    raise Conflict(f"次序不合法：转移 {part_id} 时它不在库内")
                layout[part_id] = {
                    "instrument_id": None,
                    "slot_id": None,
                    "box_id": step["box_id"],
                }
        try:
            self._validate_layout(layout)
        except WorkshopError as exc:
            raise Conflict(f"次序不合法：{exc.message}") from exc

    def _verify_completion(
        self, instrument_id: str, target: dict[str, Any], residents_before: set[str]
    ) -> list[dict[str, Any]]:
        problems: list[dict[str, Any]] = []
        expected_mounted = {i["part_id"]: i["slot_id"] for i in target["mounted"]}
        expected_boxed = {i["part_id"]: i["box_id"] for i in target["boxed"]}
        expected_out = {i["part_id"]: i["status"] for i in target["out"]}
        live = self.all_placements()
        mounted_now = {
            p: i["slot_id"] for p, i in live.items() if i["instrument_id"] == instrument_id
        }
        if mounted_now != expected_mounted:
            problems.append(
                {
                    "code": "mounted_mismatch",
                    "missing": sorted(set(expected_mounted) - set(mounted_now)),
                    "extra": sorted(set(mounted_now) - set(expected_mounted)),
                    "moved": sorted(
                        p
                        for p in set(expected_mounted) & set(mounted_now)
                        if mounted_now[p] != expected_mounted[p]
                    ),
                }
            )
        for part_id, box_id in sorted(expected_boxed.items()):
            info = live.get(part_id)
            if info is None or info["box_id"] != box_id:
                problems.append(
                    {
                        "code": "box_mismatch",
                        "part_id": part_id,
                        "expected_box": box_id,
                        "actual": info,
                    }
                )
        out_parts: set[str] = set()
        for part_id, status in sorted(expected_out.items()):
            out_parts.add(part_id)
            row = self.db.q1("SELECT status FROM parts WHERE id = ?", (part_id,))
            info = live.get(part_id)
            if info is not None or row is None or row["status"] != status:
                problems.append(
                    {
                        "code": "out_of_workshop_mismatch",
                        "part_id": part_id,
                        "expected_status": status,
                        "actual_placement": info,
                        "actual_status": row["status"] if row else None,
                    }
                )
        for part_id in sorted(residents_before - out_parts):
            if part_id not in live:
                problems.append({"code": "lost_workshop_unit", "part_id": part_id})
        return problems

    def _guard_execution(
        self, request: Any, body: ExecuteIn
    ) -> dict[str, Any]:
        """Re-validate the client permission and the authorization's scope.

        Unit-level validation happens against the concrete plan afterwards.
        """
        auth = self._require(
            "SELECT * FROM authorizations WHERE id = ?",
            (request["authorization_id"],),
            "授权不存在",
        )
        if auth["status"] != "confirmed":
            raise Forbidden("委托授权已失效，不能执行复原")
        if auth["instrument_id"] not in (None, request["instrument_id"]):
            raise Forbidden("授权不属于这把琴")
        if auth["confirmed_by"] is None:
            raise Forbidden("授权缺少委托人确认记录")
        return {
            "confirmed_by": auth["confirmed_by"],
            "client": auth["client"],
            "allowed_parts": self._auth_part_set(request["authorization_id"]),
            "allowed_kinds": self._auth_kinds(request["authorization_id"]),
        }

    def _check_plan_against_permission(
        self, plan: dict[str, Any], permission: dict[str, Any]
    ) -> None:
        checked: set[str] = set(plan["involved_parts"])
        missing = sorted(
            p for p in checked if not self.db.q1("SELECT id FROM parts WHERE id = ?", (p,))
        )
        if missing:
            raise Conflict("以下实物不存在: " + ", ".join(missing))
        out_ids = {i["part_id"] for i in plan["target"]["out"]}
        for part_id in sorted(checked):
            unit = self._unit(part_id)
            if unit.status != "active" and part_id not in out_ids:
                raise Conflict(
                    f"实物 {part_id} 状态为 {unit.status}，不可假装仍在库，复原受阻"
                )
        # A unit the milestone records as handed back / scrapped must not be
        # sitting in the workshop when the repair runs.
        for part_id in sorted(out_ids):
            if part_id in self.all_placements():
                raise Conflict(
                    f"实物 {part_id} 按里程碑已离库，却仍有工坊位置，不能假装仍在库"
                )
        missing_permits = sorted(checked - permission["allowed_parts"])
        if missing_permits:
            raise Forbidden("以下实物不在委托人确认的清单中: " + ", ".join(missing_permits))
        allowed_kinds = permission["allowed_kinds"]
        if allowed_kinds:
            illegal = sorted({s["kind"] for s in plan["steps"]} - allowed_kinds)
            if illegal:
                raise Forbidden("以下步骤类型未获委托人确认: " + ", ".join(illegal))
        elif plan["steps"]:
            raise Forbidden("委托授权没有确认任何可执行步骤类型")

    def execute_restore_request(self, request_id: str, body: ExecuteIn) -> dict[str, Any]:
        request = self._require(
            "SELECT * FROM requests WHERE id = ?", (request_id,), "复原申请不存在"
        )
        if request["status"] == "completed":
            raise Conflict("该复原申请已完成")
        if body.delegate != request["delegate"]:
            raise Forbidden("执行人必须是申请登记的执行人")
        milestone = self.get_milestone(request["milestone_id"])
        if milestone["instrument_id"] != request["instrument_id"]:
            raise Conflict("里程碑属于另一把琴")
        self.ensure_box(request["storage_box_id"])
        fresh_plan = self._compute_plan(
            request["instrument_id"], milestone, request["storage_box_id"], purpose="execute"
        )
        if fresh_plan["blocked"]:
            raise Conflict(
                "复原当前受阻",
                code="RESTORE_BLOCKED",
                details={"blocked_reasons": fresh_plan["issues"]},
            )
        permission = self._guard_execution(request, body)
        self._check_plan_against_permission(fresh_plan, permission)

        frozen_plan = json.loads(request["plan_json"])
        # The very first run follows the frozen plan so any drift since the
        # request was filed is detected step by step.  A stopped request is
        # resumed by replanning from the actual state.
        use_frozen = (
            not body.replan
            and request["status"] == "open"
            and not frozen_plan.get("blocked")
        )
        plan = frozen_plan if use_frozen else fresh_plan
        if not use_frozen:
            # A resumed plan may differ from what was authorised at filing
            # time; check the concrete plan that will actually run.
            self._check_plan_against_permission(plan, permission)
        order = self._select_order(plan, body.order)
        instrument_id = request["instrument_id"]
        residents_before = set(self.all_placements())
        execution_id = self._new_id("EXEC", "executions")
        log: list[dict[str, Any]] = []
        stopped: dict[str, Any] | None = None
        created_at = self.now()

        with self.db.tx():
            self._assert_instruments_unlocked({instrument_id})
            self.db.ex(
                "INSERT INTO executions (id, request_id, status, log_json, plan_hash, "
                "created_at) VALUES (?, ?, 'stopped', '[]', ?, ?)",
                (execution_id, request_id, _hash(plan), created_at),
            )
            for step in order:
                self.db.ex("SAVEPOINT step")
                try:
                    outcome = self._apply_step(step, instrument_id)
                except WorkshopError as exc:
                    self.db.ex("ROLLBACK TO step")
                    self.db.ex("RELEASE step")
                    stopped = {
                        "step_id": step["id"],
                        "kind": step["kind"],
                        "parts": step.get("parts", []),
                        "reason": exc.message,
                        "code": exc.code,
                    }
                    log.append({"step_id": step["id"], "outcome": "stopped", **stopped})
                    break
                else:
                    self.db.ex("RELEASE step")
                    log.append(
                        {
                            "step_id": step["id"],
                            "kind": step["kind"],
                            "parts": step.get("parts", []),
                            "outcome": outcome,
                        }
                    )

            certificate: dict[str, Any] | None = None
            status = "stopped"
            if stopped is None:
                problems = self._verify_completion(
                    instrument_id, plan["target"], residents_before
                )
                if problems:
                    stopped = {"reason": "目标状态核验失败", "problems": problems}
                else:
                    status = "completed"
                    mounted_now = self.mounted_map(instrument_id)
                    uninvolved = sorted(
                        residents_before
                        - {i["part_id"] for i in plan["target"]["out"]}
                        - set(mounted_now)
                        - {i["part_id"] for i in plan["target"]["boxed"]}
                    )
                    certificate = {
                        "kind": "restore_certificate",
                        "execution_id": execution_id,
                        "request_id": request_id,
                        "instrument_id": instrument_id,
                        "milestone_id": milestone["id"],
                        "milestone_label": milestone["label"],
                        "delegate": body.delegate,
                        "client": permission["client"],
                        "confirmed_by": permission["confirmed_by"],
                        "completed_at": self.now(),
                        "frozen_plan_hash": request["plan_hash"],
                        "executed_plan_hash": _hash(plan),
                        "resumed_from_actual_state": not use_frozen,
                        "steps": log,
                        "mounted": _sorted_mounted(mounted_now),
                        "boxed": [
                            {"part_id": i["part_id"], "box_id": i["box_id"]}
                            for i in plan["target"]["boxed"]
                        ],
                        "out_of_workshop": [
                            {"part_id": i["part_id"], "status": i["status"]}
                            for i in plan["target"]["out"]
                        ],
                        "uninvolved_units_kept": uninvolved,
                    }
                    certificate["signature"] = _hash(certificate)

            finished_at = self.now()
            self.db.ex(
                "UPDATE executions SET status = ?, log_json = ?, certificate_json = ?, "
                "finished_at = ? WHERE id = ?",
                (
                    status,
                    _dumps(log),
                    _dumps(certificate) if certificate else None,
                    finished_at,
                    execution_id,
                ),
            )
            self.db.ex("UPDATE requests SET status = ? WHERE id = ?", (status, request_id))
        return self.get_execution(execution_id)

    def get_execution(self, execution_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM executions WHERE id = ?",
            (execution_id,),
            f"执行记录不存在: {execution_id}",
        )
        return {
            "id": row["id"],
            "request_id": row["request_id"],
            "status": row["status"],
            "plan_hash": row["plan_hash"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "log": json.loads(row["log_json"]),
            "certificate": json.loads(row["certificate_json"])
            if row["certificate_json"]
            else None,
        }

    def list_certificates(self, request_id: str) -> list[dict[str, Any]]:
        self._require("SELECT id FROM requests WHERE id = ?", (request_id,), "复原申请不存在")
        return [
            json.loads(r["certificate_json"])
            for r in self.db.q(
                "SELECT certificate_json FROM executions WHERE request_id = ? "
                "AND certificate_json IS NOT NULL ORDER BY created_at",
                (request_id,),
            )
        ]


class Workshop(QualityMixin, SettlementMixin, SchedulingMixin, WorkflowMixin):
    def __init__(self, db: Db, clock: Any):
        self.db = db
        self._clock = clock

    def now(self) -> str:
        return self._clock()

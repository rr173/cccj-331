"""Parts, instruments, slots, boxes, ownership and placement.

Location model
--------------
* Every part has **at most one** placement row: exactly one slot on exactly one
  instrument, or exactly one box.  A part that left the workshop (handed back
  to the client or scrapped) has no row at all, so it can never be mistaken for
  stock.
* Boxes have unlimited capacity.  Slots are numbered and may nest.
* An *assembly* is a part plus its owned components.  A slot holds at most one
  unit; a component sits in a slot nested beneath its owner's slot.  Two units
  may never share a slot.
* A component may be mounted only while its owner is mounted on the same
  instrument.  Moving an assembly into a box moves the entire subtree in one
  transaction, so children are never left behind on the instrument.
* Slot model compatibility applies to every mounted unit; ownership
  compatibility applies to every parent/child pair.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .db import Db
from .errors import Conflict, NotFound, WorkshopError
from .models import BoxIn, InstrumentIn, PartIn, PlacementIn, SlotIn


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class Unit:
    id: str
    model: str
    label: str
    status: str
    attributes: dict[str, str]
    component_models: set[str]
    parent_id: str | None
    children: list[str] = field(default_factory=list)


Placement = dict[str, Any]


class RegistryMixin:
    db: Db

    # --------------------------------------------------------------- lookups
    def now(self) -> str:  # pragma: no cover - supplied by Workshop
        raise NotImplementedError

    def _locked_instrument_ids(self) -> set[str]:
        """Instruments seized by a started-but-unreleased repair operation.

        The scheduling mixin overrides this with a real query; a bare
        registry has no scheduling tables and therefore no locks.
        """
        return set()

    def _bump_epoch(self, instrument_id: str) -> None:
        """Advance the quality epoch of an instrument after a genuine
        composition/work change.  Overridden by the quality mixin; a bare
        registry has no quality tables.
        """
        return None

    def _assert_instruments_unlocked(self, instrument_ids: set[str]) -> None:
        seized = sorted(set(instrument_ids) & self._locked_instrument_ids())
        if seized:
            raise Conflict(
                f"琴 {', '.join(seized)} 有已开工未放行的工序，"
                "琴上组成被锁定，不能通过实物写入口改变"
            )

    def _require(self, sql: str, params: tuple, message: str) -> Any:
        row = self.db.q1(sql, params)
        if row is None:
            raise NotFound(message)
        return row

    def _unit(self, part_id: str) -> Unit:
        row = self._require(
            "SELECT * FROM parts WHERE id = ?", (part_id,), f"实物不存在: {part_id}"
        )
        return Unit(
            id=row["id"],
            model=row["model"],
            label=row["label"],
            status=row["status"],
            attributes={
                r["name"]: r["value"]
                for r in self.db.q(
                    "SELECT name, value FROM part_attributes WHERE part_id = ?", (part_id,)
                )
            },
            component_models={
                r["model"]
                for r in self.db.q(
                    "SELECT model FROM part_component_models WHERE part_id = ?", (part_id,)
                )
            },
            parent_id=self._parent_of(part_id),
            children=self._children(part_id),
        )

    def _children(self, part_id: str) -> list[str]:
        return [
            r["component_id"]
            for r in self.db.q(
                "SELECT component_id FROM part_components WHERE part_id = ? ORDER BY component_id",
                (part_id,),
            )
        ]

    def _parent_of(self, part_id: str) -> str | None:
        row = self.db.q1(
            "SELECT part_id FROM part_components WHERE component_id = ?", (part_id,)
        )
        return row["part_id"] if row else None

    def _subtree(self, part_id: str) -> list[str]:
        """Root's descendants in depth-first order; raises on an ownership cycle."""
        out: list[str] = []
        stack = [part_id]
        seen = {part_id}
        while stack:
            current = stack.pop()
            for child in self._children(current):
                if child in seen:
                    raise Conflict(f"父子所有关系成环，涉及 {child}")
                seen.add(child)
                out.append(child)
                stack.append(child)
        return out

    def _ancestors(self, part_id: str) -> list[str]:
        out: list[str] = []
        seen = {part_id}
        current = part_id
        while True:
            parent = self._parent_of(current)
            if parent is None:
                return out
            if parent in seen:
                raise Conflict(f"父子所有关系成环，涉及 {parent}")
            seen.add(parent)
            out.append(parent)
            current = parent

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return ancestor in self._ancestors(descendant)

    # ------------------------------------------------------------ placements
    def all_placements(self) -> dict[str, Placement]:
        return {
            r["part_id"]: {
                "instrument_id": r["instrument_id"],
                "slot_id": r["slot_id"],
                "box_id": r["box_id"],
            }
            for r in self.db.q("SELECT * FROM placements")
        }

    def _placement(self, part_id: str) -> Placement | None:
        row = self.db.q1("SELECT * FROM placements WHERE part_id = ?", (part_id,))
        if row is None:
            return None
        return {
            "instrument_id": row["instrument_id"],
            "slot_id": row["slot_id"],
            "box_id": row["box_id"],
        }

    def mounted_map(self, instrument_id: str) -> dict[str, str]:
        return {
            r["part_id"]: r["slot_id"]
            for r in self.db.q(
                "SELECT part_id, slot_id FROM placements WHERE instrument_id = ?",
                (instrument_id,),
            )
        }

    def instrument_placements(self, instrument_id: str) -> list[dict[str, Any]]:
        self._require(
            "SELECT id FROM instruments WHERE id = ?", (instrument_id,), f"琴不存在: {instrument_id}"
        )
        out = []
        for row in self.db.q(
            "SELECT part_id, slot_id FROM placements WHERE instrument_id = ? ORDER BY slot_id, part_id",
            (instrument_id,),
        ):
            unit = self._unit(row["part_id"])
            out.append(
                {
                    "part_id": row["part_id"],
                    "slot_id": row["slot_id"],
                    "model": unit.model,
                    "label": unit.label,
                }
            )
        return out

    def box_contents(self, box_id: str) -> list[str]:
        self.ensure_box(box_id)
        return [
            r["part_id"]
            for r in self.db.q(
                "SELECT part_id FROM placements WHERE box_id = ? ORDER BY part_id", (box_id,)
            )
        ]

    # ----------------------------------------------------------- validation
    def _validate_layout(self, layout: Mapping[str, Placement]) -> None:
        """Validate the *whole* prospective placement ledger.

        Enforces: known parts, active status, existing targets, one instrument
        per unit, slot model compatibility, parent/child compatibility, the
        "parent mounted with child" rule and the one-chain-per-slot rule.
        """
        mounted_by_instrument: dict[str, dict[str, str]] = {}
        for part_id, placement in layout.items():
            unit = self._unit(part_id)
            if unit.status != "active":
                raise Conflict(f"实物 {part_id} 状态为 {unit.status}，不能出现在库内")
            instrument_id = placement.get("instrument_id")
            slot_id = placement.get("slot_id")
            box_id = placement.get("box_id")
            if instrument_id is not None:
                if slot_id is None or box_id is not None:
                    raise Conflict(f"实物 {part_id} 的琴上位置不完整")
                mounted_by_instrument.setdefault(instrument_id, {})[part_id] = slot_id
            elif box_id is not None:
                self.ensure_box(box_id)
            else:
                raise Conflict(f"实物 {part_id} 没有有效位置")

        for instrument_id, mounted in mounted_by_instrument.items():
            self._validate_mounted_layout(instrument_id, mounted, layout)

    def _validate_mounted_layout(
        self,
        instrument_id: str,
        mounted: Mapping[str, str],
        layout: Mapping[str, Placement],
    ) -> None:
        if not self.db.q1("SELECT id FROM instruments WHERE id = ?", (instrument_id,)):
            raise NotFound(f"琴不存在: {instrument_id}")
        slots: dict[str, dict[str, Any]] = {}
        for part_id, slot_id in mounted.items():
            slot = self._require(
                "SELECT * FROM slots WHERE id = ?", (slot_id,), f"槽位不存在: {slot_id}"
            )
            if slot["instrument_id"] != instrument_id:
                raise Conflict(f"槽位 {slot_id} 不属于琴 {instrument_id}")
            slots[slot_id] = dict(slot)

        for part_id, slot_id in mounted.items():
            parent_id = self._parent_of(part_id)
            if parent_id is None:
                continue
            parent_placement = layout.get(parent_id)
            if parent_placement is None or parent_placement.get("instrument_id") != instrument_id:
                raise Conflict(
                    f"部件 {part_id} 的父件 {parent_id} 未装在同一把琴上，子件不能单独在琴上"
                )
            parent = self._unit(parent_id)
            child = self._unit(part_id)
            if parent.component_models and child.model not in parent.component_models:
                raise Conflict(
                    f"部件 {part_id}（型号 {child.model}）不是 {parent_id} 的兼容子件"
                )
            parent_slot = mounted.get(parent_id)
            if parent_slot is not None and not self._slot_within(slot_id, parent_slot):
                raise Conflict(
                    f"子件 {part_id} 位于槽位 {slot_id}，不在父件 {parent_id} "
                    f"所在槽位 {parent_slot} 或其子槽位内"
                )

        # One unit per slot, and a slot's model filter governs its occupant.
        by_slot: dict[str, list[str]] = {}
        for part_id, slot_id in mounted.items():
            by_slot.setdefault(slot_id, []).append(part_id)
        for slot_id, members in by_slot.items():
            if len(members) > 1:
                raise Conflict(
                    f"槽位 {slot_id} 同时容纳多个实物 {sorted(members)}"
                )
            self._check_slot_models(slots[slot_id], self._unit(members[0]))

    def _slot_within(self, slot_id: str, ancestor_slot_id: str) -> bool:
        """True if ``slot_id`` is ``ancestor_slot_id`` or nested beneath it."""
        current: str | None = slot_id
        seen: set[str] = set()
        while current is not None:
            if current == ancestor_slot_id:
                return True
            if current in seen:
                raise Conflict(f"槽位父子关系成环，涉及 {current}")
            seen.add(current)
            row = self.db.q1("SELECT parent_slot_id FROM slots WHERE id = ?", (current,))
            if row is None:
                return False
            current = row["parent_slot_id"]
        return False

    def _check_slot_models(self, slot: Mapping[str, Any], unit: Unit) -> None:
        if slot["accepts_all"]:
            return
        models = {
            r["model"]
            for r in self.db.q("SELECT model FROM slot_models WHERE slot_id = ?", (slot["id"],))
        }
        if models and unit.model not in models:
            raise Conflict(f"部件 {unit.id}（型号 {unit.model}）与槽位 {slot['id']} 不兼容")

    # ---------------------------------------------------------- instruments
    def create_instrument(self, body: InstrumentIn) -> dict[str, Any]:
        with self.db.tx():
            if self.db.q1("SELECT id FROM instruments WHERE id = ?", (body.id,)):
                raise Conflict(f"琴已存在: {body.id}")
            self.db.ex(
                "INSERT INTO instruments (id, label, created_at) VALUES (?, ?, ?)",
                (body.id, body.label, self.now()),
            )
        return self.get_instrument(body.id)

    def get_instrument(self, instrument_id: str) -> dict[str, Any]:
        row = self._require(
            "SELECT * FROM instruments WHERE id = ?", (instrument_id,), f"琴不存在: {instrument_id}"
        )
        return {
            "id": row["id"],
            "label": row["label"],
            "created_at": row["created_at"],
            "slots": self.list_slots(instrument_id),
            "mounted": self.instrument_placements(instrument_id),
        }

    def add_slot(self, instrument_id: str, body: SlotIn) -> dict[str, Any]:
        with self.db.tx():
            self._require(
                "SELECT id FROM instruments WHERE id = ?", (instrument_id,), f"琴不存在: {instrument_id}"
            )
            if body.number is not None:
                slot_id = f"{instrument_id}/S{body.number}"
                parent = body.parent_slot_id
                number = body.number
            else:
                slot_id = body.id  # type: ignore[assignment]
                parent = body.parent_slot_id
                # Slots carry a stable per-instrument ordinal regardless of
                # nesting; nested slots still get their own number.
                max_row = self.db.q1(
                    "SELECT COALESCE(MAX(number), 0) AS n FROM slots WHERE instrument_id = ?",
                    (instrument_id,),
                )
                number = max_row["n"] + 1
            if self.db.q1("SELECT id FROM slots WHERE id = ?", (slot_id,)):
                raise Conflict(f"槽位已存在: {slot_id}")
            if parent is not None:
                parent_row = self._require(
                    "SELECT * FROM slots WHERE id = ?", (parent,), f"父槽位不存在: {parent}"
                )
                if parent_row["instrument_id"] != instrument_id:
                    raise Conflict("子槽位必须与父槽位同属一把琴")
            self.db.ex(
                "INSERT INTO slots (id, instrument_id, number, label, parent_slot_id, accepts_all) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, instrument_id, number, body.label, parent, int(body.accepts_all)),
            )
            for model in body.accepted_models:
                self.db.ex(
                    "INSERT OR IGNORE INTO slot_models (slot_id, model) VALUES (?, ?)",
                    (slot_id, model),
                )
        return self.get_slot(slot_id)

    def get_slot(self, slot_id: str) -> dict[str, Any]:
        row = self._require("SELECT * FROM slots WHERE id = ?", (slot_id,), f"槽位不存在: {slot_id}")
        return {
            "id": row["id"],
            "instrument_id": row["instrument_id"],
            "number": row["number"],
            "label": row["label"],
            "parent_slot_id": row["parent_slot_id"],
            "accepts_all": bool(row["accepts_all"]),
            "accepted_models": [
                r["model"]
                for r in self.db.q(
                    "SELECT model FROM slot_models WHERE slot_id = ? ORDER BY model", (slot_id,)
                )
            ],
            "child_slots": [
                r["id"]
                for r in self.db.q(
                    "SELECT id FROM slots WHERE parent_slot_id = ? ORDER BY id", (slot_id,)
                )
            ],
            "items": [
                r["part_id"]
                for r in self.db.q(
                    "SELECT part_id FROM placements WHERE slot_id = ? ORDER BY part_id", (slot_id,)
                )
            ],
        }

    def list_slots(self, instrument_id: str) -> list[dict[str, Any]]:
        self._require(
            "SELECT id FROM instruments WHERE id = ?", (instrument_id,), f"琴不存在: {instrument_id}"
        )
        return [
            self.get_slot(r["id"])
            for r in self.db.q(
                "SELECT id FROM slots WHERE instrument_id = ? ORDER BY id", (instrument_id,)
            )
        ]

    # ---------------------------------------------------------------- boxes
    def create_box(self, body: BoxIn) -> dict[str, Any]:
        with self.db.tx():
            if self.db.q1("SELECT id FROM boxes WHERE id = ?", (body.id,)):
                raise Conflict(f"盒子已存在: {body.id}")
            if body.is_default:
                self.db.ex("UPDATE boxes SET is_default = 0")
            self.db.ex(
                "INSERT INTO boxes (id, label, is_default, created_at) VALUES (?, ?, ?, ?)",
                (body.id, body.label, int(body.is_default), self.now()),
            )
        return self.get_box(body.id)

    def ensure_box(self, box_id: str) -> None:
        self._require("SELECT id FROM boxes WHERE id = ?", (box_id,), f"盒子不存在: {box_id}")

    def list_boxes(self) -> list[dict[str, Any]]:
        return [self.get_box(r["id"]) for r in self.db.q("SELECT id FROM boxes ORDER BY id")]

    def get_box(self, box_id: str) -> dict[str, Any]:
        row = self._require("SELECT * FROM boxes WHERE id = ?", (box_id,), f"盒子不存在: {box_id}")
        return {
            "id": row["id"],
            "label": row["label"],
            "is_default": bool(row["is_default"]),
            "items": self.box_contents(box_id),
        }

    # ---------------------------------------------------------------- parts
    def create_part(self, body: PartIn) -> dict[str, Any]:
        with self.db.tx():
            if self.db.q1("SELECT id FROM parts WHERE id = ?", (body.id,)):
                raise Conflict(f"实物已存在: {body.id}")
            if body.box_id is not None:
                self.ensure_box(body.box_id)
                target_box = body.box_id
            else:
                row = self.db.q1("SELECT id FROM boxes WHERE is_default = 1 LIMIT 1")
                if row is None:
                    raise Conflict("未设置默认存放盒，请为实物指定 box_id")
                target_box = row["id"]
            self.db.ex(
                "INSERT INTO parts (id, model, label, status, created_at) "
                "VALUES (?, ?, ?, 'active', ?)",
                (body.id, body.model, body.label, self.now()),
            )
            self.db.ex(
                "INSERT INTO placements (part_id, instrument_id, slot_id, box_id) "
                "VALUES (?, NULL, NULL, ?)",
                (body.id, target_box),
            )
            for name, value in body.attributes.items():
                self.db.ex(
                    "INSERT INTO part_attributes (part_id, name, value) VALUES (?, ?, ?)",
                    (body.id, name, value),
                )
            for model in body.component_models:
                self.db.ex(
                    "INSERT INTO part_component_models (part_id, model) VALUES (?, ?)",
                    (body.id, model),
                )
            self._event(body.id, "registered", {"box_id": target_box})
        return self.get_part(body.id)

    def get_part(self, part_id: str) -> dict[str, Any]:
        unit = self._unit(part_id)
        return {
            "id": unit.id,
            "model": unit.model,
            "label": unit.label,
            "status": unit.status,
            "attributes": unit.attributes,
            "component_models": sorted(unit.component_models),
            "parent_id": unit.parent_id,
            "components": unit.children,
            "placement": self._placement(part_id),
            "events": [
                {"type": r["event_type"], "detail": json.loads(r["detail"]), "at": r["created_at"]}
                for r in self.db.q(
                    "SELECT * FROM part_events WHERE part_id = ? ORDER BY id", (part_id,)
                )
            ],
        }

    def add_component(self, part_id: str, component_id: str) -> dict[str, Any]:
        with self.db.tx():
            self._unit(part_id)
            component = self._unit(component_id)
            if component_id == part_id:
                raise Conflict("实物不能以自身为子件")
            if component.parent_id is not None:
                raise Conflict(f"子件 {component_id} 已有父件 {component.parent_id}")
            if part_id in self._subtree(component_id):
                raise Conflict("父子所有关系成环")
            involved = (
                {part_id, component_id}
                | set(self._subtree(part_id))
                | set(self._subtree(component_id))
            )
            self._assert_instruments_unlocked(
                {
                    placement["instrument_id"]
                    for member in involved
                    if (placement := self._placement(member)) is not None
                    and placement["instrument_id"] is not None
                }
            )
            # An assembly relation between mounted units is a genuine change
            # of the instrument's composition, even without a slot move.
            for member in (part_id, component_id):
                placement = self._placement(member)
                if placement is not None and placement["instrument_id"] is not None:
                    self._bump_epoch(placement["instrument_id"])
            self.db.ex(
                "INSERT INTO part_components (part_id, component_id) VALUES (?, ?)",
                (part_id, component_id),
            )
            self._event(component_id, "attached", {"parent_id": part_id})
        return self.get_part(part_id)

    def list_components(self, part_id: str) -> list[dict[str, Any]]:
        self._unit(part_id)
        return [self.get_part(child) for child in self._children(part_id)]

    def _event(self, part_id: str, event_type: str, detail: dict[str, Any]) -> None:
        self.db.ex(
            "INSERT INTO part_events (part_id, event_type, detail, created_at) VALUES (?, ?, ?, ?)",
            (part_id, event_type, _dumps(detail), self.now()),
        )

    def set_part_status(self, part_id: str, status: str) -> dict[str, Any]:
        """Mark units as having left the workshop (handed back or scrapped).

        The owned subtree leaves together; placement rows are deleted so these
        units can never be masqueraded as workshop stock again.
        """
        with self.db.tx():
            unit = self._unit(part_id)
            if status == "active":
                raise Conflict("不能直接把部件改回在库；重新入库需登记位置")
            if unit.status == "scrapped" and status == "handed_back":
                raise Conflict("已报废部件不能改为交还")
            if unit.status == status:
                return self.get_part(part_id)
            members = [part_id] + self._subtree(part_id)
            self._assert_instruments_unlocked(
                {
                    placement["instrument_id"]
                    for member in members
                    if (placement := self._placement(member)) is not None
                    and placement["instrument_id"] is not None
                }
            )
            for member in members:
                placement = self._placement(member)
                if placement is not None and placement["instrument_id"] is not None:
                    self._bump_epoch(placement["instrument_id"])
            for member in members:
                self.db.ex("DELETE FROM placements WHERE part_id = ?", (member,))
                self.db.ex("UPDATE parts SET status = ? WHERE id = ?", (status, member))
                self._event(member, f"left_workshop:{status}", {"status": status})
        return self.get_part(part_id)

    # ----------------------------------------------------------- placement
    def place_part(
        self,
        part_id: str,
        *,
        slot_id: str | None = None,
        box_id: str | None = None,
    ) -> dict[str, Any]:
        """Place one unit.

        * Into a box: the whole owned subtree moves, so no child is left on the
          instrument ("拆总成带着子件整体移到盒里").
        * Onto a slot: only this unit moves.  The layout validator then ensures
          that any mounted child still sits in a slot nested under this one and
          that the owner/child chain remains valid, so a stray child can never
          be stranded by a parent move.
        """
        if (slot_id is None) == (box_id is None):
            raise WorkshopError("必须且只能指定槽位或盒子之一")
        with self.db.tx():
            if slot_id is not None:
                slot = self._require(
                    "SELECT * FROM slots WHERE id = ?", (slot_id,), f"槽位不存在: {slot_id}"
                )
                changes: dict[str, Placement] = {
                    part_id: {
                        "instrument_id": slot["instrument_id"],
                        "slot_id": slot_id,
                        "box_id": None,
                    }
                }
                members = [part_id]
            else:
                self.ensure_box(box_id)  # type: ignore[arg-type]
                members = [part_id] + self._subtree(part_id)
                changes = {
                    member: {"instrument_id": None, "slot_id": None, "box_id": box_id}
                    for member in members
                }
            self._commit_placements(changes)
        return {
            "part_id": part_id,
            "placement": self._placement(part_id),
            "members": [
                {"part_id": member, "placement": self._placement(member)} for member in members
            ],
        }

    def place_batch(self, placements: list[PlacementIn]) -> dict[str, Any]:
        seen: set[str] = set()
        changes: dict[str, Placement] = {}
        for placement in placements:
            if placement.part_id in seen:
                raise Conflict(f"同一实物在清单中出现多次: {placement.part_id}")
            seen.add(placement.part_id)
            self._unit(placement.part_id)
            if placement.slot_id is not None:
                slot = self._require(
                    "SELECT * FROM slots WHERE id = ?",
                    (placement.slot_id,),
                    f"槽位不存在: {placement.slot_id}",
                )
                changes[placement.part_id] = {
                    "instrument_id": slot["instrument_id"],
                    "slot_id": placement.slot_id,
                    "box_id": None,
                }
            else:
                self.ensure_box(placement.box_id)  # type: ignore[arg-type]
                changes[placement.part_id] = {
                    "instrument_id": None,
                    "slot_id": None,
                    "box_id": placement.box_id,
                }
        with self.db.tx():
            self._commit_placements(changes)
        return {
            "placed": [
                {"part_id": p, "placement": self._placement(p)} for p in changes
            ]
        }

    def _commit_placements(self, changes: Mapping[str, Placement]) -> None:
        before = self.all_placements()
        layout = self.all_placements()
        # A started operation seals its instrument: no placement write may
        # change that instrument's mounted composition until release.
        self._assert_instruments_unlocked(
            {
                instrument_id
                for part_id, placement in changes.items()
                for instrument_id in (
                    (layout.get(part_id) or {}).get("instrument_id"),
                    placement["instrument_id"],
                )
                if instrument_id is not None
            }
        )
        for part_id, placement in changes.items():
            layout[part_id] = dict(placement)
        self._validate_layout(layout)
        # Genuine on-instrument changes invalidate prior QC checks.  A move
        # that never touches an instrument (box-to-box storage) does not.
        affected_instruments: set[str] = set()
        for part_id, placement in changes.items():
            old = before.get(part_id)
            old_inst = old["instrument_id"] if old else None
            old_slot = old["slot_id"] if old else None
            if (old_inst, old_slot) != (placement["instrument_id"], placement["slot_id"]):
                if old_inst is not None:
                    affected_instruments.add(old_inst)
                if placement["instrument_id"] is not None:
                    affected_instruments.add(placement["instrument_id"])
        for instrument_id in sorted(affected_instruments):
            self._bump_epoch(instrument_id)
        for part_id, placement in changes.items():
            self.db.ex("DELETE FROM placements WHERE part_id = ?", (part_id,))
            self.db.ex(
                "INSERT INTO placements (part_id, instrument_id, slot_id, box_id) "
                "VALUES (?, ?, ?, ?)",
                (
                    part_id,
                    placement["instrument_id"],
                    placement["slot_id"],
                    placement["box_id"],
                ),
            )
            self._event(
                part_id,
                "placed",
                {"slot_id": placement["slot_id"], "box_id": placement["box_id"]},
            )

    def transfer_to_box(self, part_id: str, box_id: str) -> dict[str, Any]:
        return self.place_part(part_id, box_id=box_id, with_components=True)

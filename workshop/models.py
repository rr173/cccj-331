"""Pydantic request/response models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

PartStatus = Literal["active", "handed_back", "scrapped"]


class AttributeIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=128)


class InstrumentIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)


class SlotIn(BaseModel):
    id: str | None = Field(default=None, max_length=64)
    number: int | None = Field(default=None, ge=1)
    label: str = Field(min_length=1, max_length=128)
    parent_slot_id: str | None = None
    accepts_all: bool = False
    accepted_models: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _identity_and_parent(self) -> "SlotIn":
        if self.id is None and self.number is None:
            raise ValueError("槽位需要编号或显式 id")
        if self.id is not None and self.number is not None:
            raise ValueError("同时给出编号与 id 时无法判断槽位身份")
        if self.parent_slot_id is not None and self.parent_slot_id == self.id:
            raise ValueError("槽位不能以自身为父槽位")
        return self


class BoxIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    is_default: bool = False


class PartIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    attributes: dict[str, str] = Field(default_factory=dict)
    component_models: list[str] = Field(
        default_factory=list,
        description="允许作为直接子件的型号；为空表示不限制型号。",
    )
    box_id: str | None = Field(
        default=None,
        description="入库存放盒；省略时使用默认盒。每件实物从登记起就有位置。",
    )


class ComponentIn(BaseModel):
    component_id: str


class PlacementIn(BaseModel):
    part_id: str
    slot_id: str | None = None
    box_id: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "PlacementIn":
        if (self.slot_id is None) == (self.box_id is None):
            raise ValueError("slot_id 与 box_id 必须且只能给一个")
        return self


class BatchPlacementIn(BaseModel):
    placements: list[PlacementIn] = Field(min_length=1)


class PartBoxIn(BaseModel):
    box_id: str


class PartSlotIn(BaseModel):
    slot_id: str


class PartStatusIn(BaseModel):
    status: PartStatus


class StateIn(BaseModel):
    label: str = Field(min_length=1, max_length=128)
    items: list[PlacementIn] = Field(
        default_factory=list,
        description="仅琴上槽位；为空表示冻结当前琴上组成。",
    )


class MilestoneInventoryIn(BaseModel):
    part_id: str
    slot_id: str | None = None
    box_id: str | None = None
    status: Literal["active", "handed_back", "scrapped"] = "active"

    @model_validator(mode="after")
    def _coherent(self) -> "MilestoneInventoryIn":
        if self.status != "active":
            if self.slot_id is not None or self.box_id is not None:
                raise ValueError("已离库部件不能登记位置")
        elif (self.slot_id is None) == (self.box_id is None):
            raise ValueError("在库部件必须登记槽位或盒子之一")
        return self


class MilestoneIn(BaseModel):
    label: str = Field(min_length=1, max_length=128)
    state_id: str | None = None
    placements: list[PlacementIn] = Field(default_factory=list)
    inventory: list[MilestoneInventoryIn] = Field(default_factory=list)


class AuthorizationIn(BaseModel):
    client: str = Field(min_length=1, max_length=128)
    instrument_id: str
    base_state_id: str
    confirmed_by: str | None = None
    total_units: int | None = Field(default=None, ge=0)
    confirm: bool = False


class AuthorizationConfirmIn(BaseModel):
    confirmed_by: str = Field(min_length=1, max_length=128)


class StepIn(BaseModel):
    kind: Literal["remove", "install", "replace_assembly", "transfer"]
    parts: list[str] = Field(default_factory=list)
    placements: list[PlacementIn] = Field(default_factory=list)
    box_id: str | None = None


class PlanIn(BaseModel):
    milestone_id: str
    storage_box_id: str | None = None
    order: list[str] | None = None


class RequestIn(BaseModel):
    milestone_id: str
    delegate: str = Field(min_length=1, max_length=128)
    authorization_id: str
    storage_box_id: str


class ExecuteIn(BaseModel):
    delegate: str = Field(min_length=1, max_length=128)
    order: list[str] | None = Field(
        default=None,
        description="可执行次序的任一种排列；省略则按计划次序。",
    )
    replan: bool = Field(
        default=False,
        description="从实际状态重新规划并继续（用于中途停住后的续跑）。",
    )


# ---------------------------------------------------------------------------
# 排程与开工管理
# ---------------------------------------------------------------------------


class CraftsmanIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    skills: list[str] = Field(default_factory=list)


class SkillsIn(BaseModel):
    skills: list[str] = Field(default_factory=list)


class WindowIn(BaseModel):
    """一段可工作时段（半开区间，带时区、精确到分钟）。"""

    start: str
    end: str


class WorkstationIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    capabilities: list[str] = Field(default_factory=list)


class CapabilitiesIn(BaseModel):
    capabilities: list[str] = Field(default_factory=list)


class DowntimeIn(BaseModel):
    """一段工位停用时段（半开区间，带时区、精确到分钟）。"""

    start: str
    end: str


class OperationIn(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    skill: str = Field(min_length=1, max_length=64)
    capability: str = Field(min_length=1, max_length=64)
    op_minutes: int = Field(ge=1, description="操作时长，正整数分钟")
    rest_minutes: int = Field(ge=0, description="静置时长，非负整数分钟")
    requires: list[str] = Field(
        default_factory=list, description="同工单内前序工序的 key"
    )


class WorkOrderIn(BaseModel):
    id: str | None = Field(default=None, max_length=64)
    instrument_id: str
    earliest_start: str = Field(description="最早开工，带时区精确到分钟")
    due: str = Field(description="交付截止，带时区精确到分钟")
    operations: list[OperationIn] = Field(min_length=1)


class SchedulePreviewIn(BaseModel):
    order_ids: list[str] = Field(min_length=1)


class ReservationIn(BaseModel):
    op_id: str
    craftsman_id: str
    workstation_id: str
    start: str = Field(description="操作开始时间，带时区精确到分钟")


class ScheduleConfirmIn(BaseModel):
    order_ids: list[str] = Field(min_length=1)
    reservations: list[ReservationIn] = Field(min_length=1)


# ---------------------------------------------------------------------------
# 结算：委托账户、批准费用、预付款、冲正、结算组与凭证
# ---------------------------------------------------------------------------


class ClientAccountIn(BaseModel):
    id: str | None = Field(default=None, max_length=64)
    label: str = Field(min_length=1, max_length=128)


class ChargeIn(BaseModel):
    op_key: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(gt=0, description="批准收费金额，正整数分")


class BillingIn(BaseModel):
    """为一张工单一次登记委托账户与获准收费的工序及固定金额。"""

    account_id: str
    charges: list[ChargeIn] = Field(min_length=1)


class PaymentIn(BaseModel):
    """按银行流水号登记预付款。order_ids 省略/null 表示覆盖该账户全部工单，
    给出列表则仅覆盖列出的该账户工单。"""

    ref: str = Field(min_length=1, max_length=128)
    account_id: str
    amount_cents: int = Field(gt=0, description="实际入账金额，正整数分")
    order_ids: list[str] | None = None


class ReversalIn(BaseModel):
    """银行冲正：独立流水号，引用原入账，正整数分。"""

    ref: str = Field(min_length=1, max_length=128)
    amount_cents: int = Field(gt=0)


class SettlementGroupIn(BaseModel):
    """提交一组工序待结算；可给出 id 以便安全重试。"""

    id: str | None = Field(default=None, max_length=64)
    account_id: str
    op_ids: list[str] = Field(min_length=1)


class AllocationIn(BaseModel):
    payment_ref: str
    amount_cents: int = Field(gt=0)


class ConfirmGroupIn(BaseModel):
    """确认结算组；可选指定各笔流水的使用金额（仍须保证其他备足组全额兑现）。"""

    allocations: list[AllocationIn] | None = None


# ---------------------------------------------------------------------------
# 质检与交付：必检项目、检查、量具失准报告、交付凭据
# ---------------------------------------------------------------------------


class InspectionItemIn(BaseModel):
    """一个必检项目及整数合格上下限；边界值算合格。"""

    item_code: str = Field(min_length=1, max_length=64)
    lower_limit: int
    upper_limit: int

    @model_validator(mode="after")
    def _ordered_limits(self) -> "InspectionItemIn":
        if self.lower_limit > self.upper_limit:
            raise ValueError("合格下限不得大于上限")
        return self


class InspectionItemsIn(BaseModel):
    """为已有工单一次登记一个或多个必检项目。"""

    items: list[InspectionItemIn] = Field(min_length=1)


class InspectionCheckIn(BaseModel):
    """一次检查：工单由路径给出，提交项目、量具编号和整数实测值。"""

    item_code: str = Field(min_length=1, max_length=64)
    gauge_id: str = Field(min_length=1, max_length=64)
    measured_value: int


class GaugeReportIn(BaseModel):
    """量具失准报告；时间段为半开 [valid_from, valid_to)，带时区。"""

    gauge_id: str = Field(min_length=1, max_length=64)
    valid_from: str
    valid_to: str
    note: str | None = Field(default=None, max_length=256)

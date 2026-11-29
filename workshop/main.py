"""FastAPI wiring for the workshop service."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from . import models
from .db import Db
from .errors import WorkshopError
from .workflow import Workshop


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def create_app(
    database_path: str | None = None,
    clock: Callable[[], str] | None = None,
) -> FastAPI:
    path = database_path or os.environ.get("WORKSHOP_DB", "workshop.sqlite3")
    db = Db(path)
    svc = Workshop(db, clock or _utcnow)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            db.close()

    app = FastAPI(title="弦乐器修复工坊业务服务", version="1.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.service = svc

    @app.exception_handler(WorkshopError)
    async def _workshop_error(_: Request, exc: WorkshopError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.to_dict())

    # ------------------------------------------------------ registration
    @app.post("/instruments", status_code=201)
    def create_instrument(body: models.InstrumentIn) -> dict[str, Any]:
        return svc.create_instrument(body)

    @app.get("/instruments/{instrument_id}")
    def get_instrument(instrument_id: str) -> dict[str, Any]:
        return svc.get_instrument(instrument_id)

    @app.post("/instruments/{instrument_id}/slots", status_code=201)
    def add_slot(instrument_id: str, body: models.SlotIn) -> dict[str, Any]:
        return svc.add_slot(instrument_id, body)

    @app.get("/instruments/{instrument_id}/slots")
    def list_slots(instrument_id: str) -> list[dict[str, Any]]:
        return svc.list_slots(instrument_id)

    @app.get("/slots/{slot_id:path}")
    def get_slot(slot_id: str) -> dict[str, Any]:
        return svc.get_slot(slot_id)

    @app.get("/instruments/{instrument_id}/placements")
    def instrument_placements(instrument_id: str) -> list[dict[str, Any]]:
        return svc.instrument_placements(instrument_id)

    @app.post("/parts", status_code=201)
    def create_part(body: models.PartIn) -> dict[str, Any]:
        return svc.create_part(body)

    @app.get("/parts/{part_id}")
    def get_part(part_id: str) -> dict[str, Any]:
        return svc.get_part(part_id)

    @app.post("/parts/{part_id}/components", status_code=201)
    def add_component(part_id: str, body: models.ComponentIn) -> dict[str, Any]:
        return svc.add_component(part_id, body.component_id)

    @app.get("/parts/{part_id}/components")
    def list_components(part_id: str) -> list[dict[str, Any]]:
        return svc.list_components(part_id)

    @app.post("/parts/{part_id}/status")
    def set_part_status(part_id: str, body: models.PartStatusIn) -> dict[str, Any]:
        return svc.set_part_status(part_id, body.status)

    @app.post("/boxes", status_code=201)
    def create_box(body: models.BoxIn) -> dict[str, Any]:
        return svc.create_box(body)

    @app.get("/boxes")
    def list_boxes() -> list[dict[str, Any]]:
        return svc.list_boxes()

    @app.get("/boxes/{box_id}")
    def get_box(box_id: str) -> dict[str, Any]:
        return svc.get_box(box_id)

    # --------------------------------------------------------- placement
    @app.post("/parts/{part_id}/place")
    def place_part(part_id: str, body: models.PlacementIn) -> dict[str, Any]:
        return svc.place_part(part_id, slot_id=body.slot_id, box_id=body.box_id)

    @app.post("/placements/batch")
    def place_batch(body: models.BatchPlacementIn) -> dict[str, Any]:
        return svc.place_batch(body.placements)

    @app.post("/boxes/{box_id}/transfer/{part_id}")
    def transfer_to_box(box_id: str, part_id: str) -> dict[str, Any]:
        return svc.transfer_to_box(part_id, box_id)

    # ------------------------------------------------------- permissions
    @app.post("/authorizations", status_code=201)
    def create_authorization(body: models.AuthorizationIn) -> dict[str, Any]:
        return svc.create_authorization(body)

    @app.get("/authorizations/{authorization_id}")
    def get_authorization(authorization_id: str) -> dict[str, Any]:
        return svc.get_authorization(authorization_id)

    @app.post("/authorizations/{authorization_id}/parts", status_code=201)
    def add_authorization_part(
        authorization_id: str, body: models.ComponentIn
    ) -> dict[str, Any]:
        return svc.add_authorization_item(authorization_id, body.component_id)

    @app.post("/authorizations/{authorization_id}/steps", status_code=201)
    def add_authorization_step(
        authorization_id: str, body: models.StepIn
    ) -> dict[str, Any]:
        return svc.add_authorization_step(authorization_id, body)

    @app.post("/authorizations/{authorization_id}/confirm")
    def confirm_authorization(
        authorization_id: str, body: models.AuthorizationConfirmIn
    ) -> dict[str, Any]:
        return svc.confirm_authorization(authorization_id, body.confirmed_by)

    @app.post("/authorizations/{authorization_id}/revoke")
    def revoke_authorization(authorization_id: str) -> dict[str, Any]:
        return svc.revoke_authorization(authorization_id)

    # ------------------------------------------------------- states/miles
    @app.post("/instruments/{instrument_id}/states", status_code=201)
    def create_state(instrument_id: str, body: models.StateIn) -> dict[str, Any]:
        return svc.create_state(instrument_id, body)

    @app.get("/states/{state_id}")
    def get_state(state_id: str) -> dict[str, Any]:
        return svc.get_state(state_id)

    @app.post("/instruments/{instrument_id}/milestones", status_code=201)
    def create_milestone(instrument_id: str, body: models.MilestoneIn) -> dict[str, Any]:
        return svc.create_milestone(instrument_id, body)

    @app.get("/milestones/{milestone_id}")
    def get_milestone(milestone_id: str) -> dict[str, Any]:
        return svc.get_milestone(milestone_id)

    # -------------------------------------------------------------- restore
    @app.post("/instruments/{instrument_id}/restore-plan")
    def restore_plan(instrument_id: str, body: models.PlanIn) -> dict[str, Any]:
        return svc.restore_plan(instrument_id, body)

    @app.post("/instruments/{instrument_id}/restore-requests", status_code=201)
    def create_restore_request(
        instrument_id: str, body: models.RequestIn
    ) -> dict[str, Any]:
        return svc.create_restore_request(instrument_id, body)

    @app.get("/restore-requests/{request_id}")
    def get_restore_request(request_id: str) -> dict[str, Any]:
        return svc.get_restore_request(request_id)

    @app.post("/restore-requests/{request_id}/execute")
    def execute_restore_request(
        request_id: str, body: models.ExecuteIn
    ) -> dict[str, Any]:
        return svc.execute_restore_request(request_id, body)

    @app.get("/restore-requests/{request_id}/certificates")
    def list_certificates(request_id: str) -> list[dict[str, Any]]:
        return svc.list_certificates(request_id)

    @app.get("/executions/{execution_id}")
    def get_execution(execution_id: str) -> dict[str, Any]:
        return svc.get_execution(execution_id)

    # --------------------------------------------------------- scheduling
    @app.post("/craftsmen", status_code=201)
    def create_craftsman(body: models.CraftsmanIn) -> dict[str, Any]:
        return svc.create_craftsman(body)

    @app.get("/craftsmen")
    def list_craftsmen() -> list[dict[str, Any]]:
        return svc.list_craftsmen()

    @app.get("/craftsmen/{craftsman_id}")
    def get_craftsman(craftsman_id: str) -> dict[str, Any]:
        return svc.get_craftsman(craftsman_id)

    @app.put("/craftsmen/{craftsman_id}/skills")
    def replace_craftsman_skills(
        craftsman_id: str, body: models.SkillsIn
    ) -> dict[str, Any]:
        return svc.replace_craftsman_skills(craftsman_id, body)

    @app.post("/craftsmen/{craftsman_id}/windows", status_code=201)
    def add_craftsman_window(craftsman_id: str, body: models.WindowIn) -> dict[str, Any]:
        return svc.add_craftsman_window(craftsman_id, body)

    @app.delete("/craftsmen/{craftsman_id}/windows/{window_id}")
    def delete_craftsman_window(craftsman_id: str, window_id: int) -> dict[str, Any]:
        return svc.delete_craftsman_window(craftsman_id, window_id)

    @app.post("/workstations", status_code=201)
    def create_workstation(body: models.WorkstationIn) -> dict[str, Any]:
        return svc.create_workstation(body)

    @app.get("/workstations")
    def list_workstations() -> list[dict[str, Any]]:
        return svc.list_workstations()

    @app.get("/workstations/{workstation_id}")
    def get_workstation(workstation_id: str) -> dict[str, Any]:
        return svc.get_workstation(workstation_id)

    @app.put("/workstations/{workstation_id}/capabilities")
    def replace_workstation_capabilities(
        workstation_id: str, body: models.CapabilitiesIn
    ) -> dict[str, Any]:
        return svc.replace_workstation_capabilities(workstation_id, body)

    @app.post("/workstations/{workstation_id}/downtimes", status_code=201)
    def add_workstation_downtime(
        workstation_id: str, body: models.DowntimeIn
    ) -> dict[str, Any]:
        return svc.add_workstation_downtime(workstation_id, body)

    @app.delete("/workstations/{workstation_id}/downtimes/{downtime_id}")
    def delete_workstation_downtime(
        workstation_id: str, downtime_id: int
    ) -> dict[str, Any]:
        return svc.delete_workstation_downtime(workstation_id, downtime_id)

    @app.post("/work-orders", status_code=201)
    def create_work_order(body: models.WorkOrderIn) -> dict[str, Any]:
        return svc.create_work_order(body)

    @app.get("/work-orders")
    def list_work_orders(instrument_id: str | None = None) -> list[dict[str, Any]]:
        return svc.list_work_orders(instrument_id)

    @app.get("/work-orders/{order_id}")
    def get_work_order(order_id: str) -> dict[str, Any]:
        return svc.get_work_order(order_id)

    @app.post("/work-orders/{order_id}/cancel")
    def cancel_work_order(order_id: str) -> dict[str, Any]:
        return svc.cancel_work_order(order_id)

    @app.post("/schedule/preview")
    def schedule_preview(body: models.SchedulePreviewIn) -> dict[str, Any]:
        return svc.schedule_preview(body)

    @app.post("/schedule/confirm")
    def schedule_confirm(body: models.ScheduleConfirmIn) -> dict[str, Any]:
        return svc.schedule_confirm(body)

    @app.get("/operations")
    def list_operations(
        status: str | None = None, instrument_id: str | None = None
    ) -> list[dict[str, Any]]:
        return svc.list_operations(status=status, instrument_id=instrument_id)

    @app.get("/operations/{op_id}")
    def get_operation(op_id: str) -> dict[str, Any]:
        return svc.get_operation(op_id)

    @app.post("/operations/{op_id}/start")
    def start_operation(op_id: str) -> dict[str, Any]:
        return svc.start_operation(op_id)

    @app.post("/operations/{op_id}/finish")
    def finish_operation(op_id: str) -> dict[str, Any]:
        return svc.finish_operation(op_id)

    @app.post("/operations/{op_id}/release")
    def release_operation(op_id: str) -> dict[str, Any]:
        return svc.release_operation(op_id)

    @app.post("/operations/{op_id}/cancel")
    def cancel_operation(op_id: str) -> dict[str, Any]:
        return svc.cancel_operation(op_id)

    # --------------------------------------------------------- settlement
    @app.post("/client-accounts", status_code=201)
    def create_client_account(body: models.ClientAccountIn) -> dict[str, Any]:
        return svc.create_client_account(body)

    @app.get("/client-accounts")
    def list_client_accounts() -> list[dict[str, Any]]:
        return svc.list_client_accounts()

    @app.get("/client-accounts/{account_id}")
    def get_client_account(account_id: str) -> dict[str, Any]:
        return svc.get_client_account(account_id)

    @app.post("/work-orders/{order_id}/billing")
    def register_billing(
        order_id: str, body: models.BillingIn, response: Response
    ) -> dict[str, Any]:
        view, created = svc.register_billing(order_id, body)
        response.status_code = 201 if created else 200
        return view

    @app.get("/work-orders/{order_id}/billing")
    def get_billing(order_id: str) -> dict[str, Any]:
        return svc.get_billing(order_id)

    @app.post("/payments")
    def register_payment(
        body: models.PaymentIn, response: Response
    ) -> dict[str, Any]:
        view, created = svc.register_payment(body)
        response.status_code = 201 if created else 200
        return view

    @app.get("/payments/{ref}")
    def get_payment(ref: str) -> dict[str, Any]:
        return svc.get_payment(ref)

    @app.post("/payments/{ref}/reversals")
    def register_reversal(
        ref: str, body: models.ReversalIn, response: Response
    ) -> dict[str, Any]:
        view, created = svc.register_reversal(ref, body)
        response.status_code = 201 if created else 200
        return view

    @app.post("/settlement-groups")
    def submit_settlement_group(
        body: models.SettlementGroupIn, response: Response
    ) -> dict[str, Any]:
        view, created = svc.submit_settlement_group(body)
        response.status_code = 201 if created else 200
        return view

    @app.get("/settlement-groups/{group_id}")
    def get_settlement_group(group_id: str) -> dict[str, Any]:
        return svc.get_settlement_group(group_id)

    @app.post("/settlement-groups/{group_id}/withdraw")
    def withdraw_settlement_group(group_id: str) -> dict[str, Any]:
        return svc.withdraw_settlement_group(group_id)

    @app.post("/settlement-groups/{group_id}/confirm")
    def confirm_settlement_group(
        group_id: str, body: models.ConfirmGroupIn | None = None
    ) -> dict[str, Any]:
        return svc.confirm_settlement_group(group_id, body or models.ConfirmGroupIn())

    @app.get("/vouchers/{voucher_id}")
    def get_voucher(voucher_id: str) -> dict[str, Any]:
        return svc.get_voucher(voucher_id)

    # ------------------------------------------------------------- quality
    @app.post("/work-orders/{order_id}/inspection-items", status_code=201)
    def register_inspection_items(
        order_id: str, body: models.InspectionItemsIn, response: Response
    ) -> dict[str, Any]:
        view, created = svc.register_inspection_items(order_id, body)
        response.status_code = 201 if created else 200
        return view

    @app.get("/work-orders/{order_id}/quality")
    def get_quality_status(order_id: str) -> dict[str, Any]:
        return svc.get_quality_status(order_id)

    @app.post("/work-orders/{order_id}/inspection-checks", status_code=201)
    def record_inspection_check(
        order_id: str, body: models.InspectionCheckIn
    ) -> dict[str, Any]:
        return svc.record_inspection_check(order_id, body)

    @app.post("/work-orders/{order_id}/delivery")
    def register_delivery(order_id: str, response: Response) -> dict[str, Any]:
        view, created = svc.register_delivery(order_id)
        response.status_code = 201 if created else 200
        return view

    @app.get("/work-orders/{order_id}/delivery")
    def get_delivery_certificate(order_id: str) -> dict[str, Any]:
        return svc.get_delivery_certificate(order_id)

    @app.post("/gauge-reports", status_code=201)
    def register_gauge_report(body: models.GaugeReportIn) -> dict[str, Any]:
        return svc.register_gauge_report(body)

    @app.get("/gauge-reports")
    def list_gauge_reports(gauge_id: str | None = None) -> list[dict[str, Any]]:
        return svc.list_gauge_reports(gauge_id)

    @app.get("/gauge-reports/{report_id}")
    def get_gauge_report(report_id: str) -> dict[str, Any]:
        return svc.get_gauge_report(report_id)

    @app.get("/gauge-reports/{report_id}/impact")
    def gauge_report_impact(report_id: str) -> dict[str, Any]:
        return svc.gauge_report_impact(report_id)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()

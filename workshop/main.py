"""FastAPI wiring for the workshop service."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import FastAPI, Request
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

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()

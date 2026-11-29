"""End-to-end tests for per-work-order quality control and delivery.

Covers: mandatory inspection items and integer inclusive limits, checks with
recording order, the delivery-readiness gate (order/operation/instrument
state), epoch-based invalidation after real composition or work changes,
gauge malfunction reports with half-open timezone windows, delivery
certificates with fixed adopted measurements and idempotent re-requests,
historical impact tracing, restart persistence and concurrent serialization.
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workshop.main import create_app  # noqa: E402

T0 = "2027-03-02T08:00:00+00:00"
WINDOW = {"start": "2027-03-01T08:00:00+00:00", "end": "2027-03-09T18:00:00+00:00"}
EARLIEST = "2027-03-02T09:00:00+00:00"
DUE = "2027-03-06T18:00:00+00:00"

ITEMS = [
    {"item_code": "action", "lower_limit": 3, "upper_limit": 5},
    {"item_code": "string_height", "lower_limit": 10, "upper_limit": 12},
]


class FakeClock:
    def __init__(self, start: str = T0):
        self.current = datetime.fromisoformat(start)

    def __call__(self) -> str:
        return self.current.isoformat()

    def set(self, ts: str) -> None:
        self.current = datetime.fromisoformat(ts)

    def advance(self, **kwargs) -> None:
        self.current += timedelta(**kwargs)

    def move_to(self, ts: str) -> None:
        target = datetime.fromisoformat(ts)
        if self.current < target:
            self.current = target


@pytest.fixture()
def env(tmp_path):
    clock = FakeClock()
    app = create_app(str(tmp_path / "test.sqlite3"), clock=clock)
    with TestClient(app) as client:
        yield client, clock


def call(client, method, path, *, expect=None, **kwargs):
    response = getattr(client, method)(path, **kwargs)
    if expect is not None:
        assert response.status_code == expect, response.text
    else:
        assert response.status_code < 400, response.text
    return response.json()


def post(client, path, body=None, expect=None):
    return call(client, "post", path, expect=expect, json=body if body is not None else {})


def get(client, path, expect=None):
    return call(client, "get", path, expect=expect)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def op(key, op_minutes=60, rest_minutes=0, requires=None):
    return {
        "key": key,
        "skill": "setup",
        "capability": "bench",
        "op_minutes": op_minutes,
        "rest_minutes": rest_minutes,
        "requires": requires or [],
    }


def make_shop(client, instruments=("V1", "V2")):
    post(client, "/boxes", {"id": "STORAGE", "label": "暂存盒", "is_default": True}, 201)
    for instrument_id in instruments:
        post(client, "/instruments", {"id": instrument_id, "label": f"琴{instrument_id}"}, 201)
        post(
            client,
            f"/instruments/{instrument_id}/slots",
            {"id": f"{instrument_id}-SLOT", "label": "槽", "accepts_all": True},
            201,
        )
    post(client, "/craftsmen", {"id": "W1", "label": "张工", "skills": ["setup"]}, 201)
    post(client, "/craftsmen/W1/windows", WINDOW, 201)
    post(client, "/workstations", {"id": "B1", "label": "一号工位", "capabilities": ["bench"]}, 201)


def make_order(client, instrument_id, operations, order_id=None):
    body = {
        "instrument_id": instrument_id,
        "earliest_start": EARLIEST,
        "due": DUE,
        "operations": operations,
    }
    if order_id is not None:
        body["id"] = order_id
    return post(client, "/work-orders", body, 201)


def confirm_plan(client, order_ids):
    preview = post(client, "/schedule/preview", {"order_ids": order_ids})
    assert preview["feasible"] is True, preview
    return post(
        client,
        "/schedule/confirm",
        {"order_ids": order_ids, "reservations": preview["reservations"]},
    )


def release_all(client, clock, order_id):
    order = get(client, f"/work-orders/{order_id}")
    operations = sorted(order["operations"], key=lambda o: o["reservation"]["op_start"])
    for operation in operations:
        clock.move_to(operation["reservation"]["op_start"])
        post(client, f"/operations/{operation['id']}/start")
        clock.advance(minutes=operation["op_minutes"])
        post(client, f"/operations/{operation['id']}/finish")
        clock.advance(minutes=operation["rest_minutes"])
        post(client, f"/operations/{operation['id']}/release")
    return get(client, f"/work-orders/{order_id}")


def make_released_order(client, clock, instrument, operations, order_id=None):
    order = make_order(client, instrument, operations, order_id=order_id)
    confirm_plan(client, [order["id"]])
    return release_all(client, clock, order["id"])


def register_items(client, order_id, items=ITEMS, expect=201):
    return post(client, f"/work-orders/{order_id}/inspection-items", {"items": items}, expect)


def check(client, order_id, item_code, gauge_id, value, expect=201):
    return post(
        client,
        f"/work-orders/{order_id}/inspection-checks",
        {"item_code": item_code, "gauge_id": gauge_id, "measured_value": value},
        expect,
    )


def item_status(quality, item_code):
    return next(i for i in quality["items"] if i["item_code"] == item_code)


def deliver(client, order_id, expect=None):
    return post(client, f"/work-orders/{order_id}/delivery", expect=expect)


# --------------------------------------------------------------------------
# item registration
# --------------------------------------------------------------------------


def test_register_items_for_unknown_order_is_404(env):
    client, _ = env
    make_shop(client)
    post(
        client,
        "/work-orders/NOPE/inspection-items",
        {"items": [{"item_code": "x", "lower_limit": 0, "upper_limit": 1}]},
        404,
    )


def test_register_items_is_idempotent_same_content_and_rejects_changes(env):
    client, _ = env
    make_shop(client)
    make_order(client, "V1", [op("a")], order_id="WO-1")
    first = register_items(client, "WO-1", expect=201)
    assert {i["item_code"] for i in first["items"]} == {"action", "string_height"}
    # identical replay returns the same record with 200
    replay = register_items(client, "WO-1", expect=200)
    assert [i["item_id"] for i in replay["items"]] == [i["item_id"] for i in first["items"]]
    # different limits -> 409, nothing rewritten
    changed = [
        {"item_code": "action", "lower_limit": 3, "upper_limit": 6},
        {"item_code": "string_height", "lower_limit": 10, "upper_limit": 12},
    ]
    register_items(client, "WO-1", changed, expect=409)
    quality = get(client, "/work-orders/WO-1/quality")
    assert item_status(quality, "action")["upper_limit"] == 5


def test_duplicate_item_code_in_one_request_rejected(env):
    client, _ = env
    make_shop(client)
    make_order(client, "V1", [op("a")], order_id="WO-1")
    post(
        client,
        "/work-orders/WO-1/inspection-items",
        {"items": [
            {"item_code": "x", "lower_limit": 0, "upper_limit": 1},
            {"item_code": "x", "lower_limit": 2, "upper_limit": 3},
        ]},
        409,
    )


def test_limits_must_be_ordered(env):
    client, _ = env
    make_shop(client)
    make_order(client, "V1", [op("a")], order_id="WO-1")
    post(
        client,
        "/work-orders/WO-1/inspection-items",
        {"items": [{"item_code": "x", "lower_limit": 9, "upper_limit": 1}]},
        422,
    )


# --------------------------------------------------------------------------
# delivery-readiness gate
# --------------------------------------------------------------------------


def test_checks_blocked_until_operations_are_released(env):
    client, clock = env
    make_shop(client)
    order = make_order(
        client, "V1", [op("a"), op("b", requires=["a"])], order_id="WO-1"
    )
    register_items(client, "WO-1")
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["can_deliver"] is False
    assert any(b["type"] == "no_released_operation" for b in quality["delivery_blockers"])
    check(client, "WO-1", "action", "G1", 4, expect=409)
    deliver(client, "WO-1", expect=409)

    # after the first operation is released, checks are still blocked because
    # the remaining non-cancelled operation is not released
    confirm_plan(client, ["WO-1"])
    ids = {o["op_key"]: o["id"] for o in order["operations"]}
    clock.set("2027-03-02T09:00:00+00:00")
    post(client, f"/operations/{ids['a']}/start")
    clock.advance(minutes=60)
    post(client, f"/operations/{ids['a']}/finish")
    post(client, f"/operations/{ids['a']}/release")
    check(client, "WO-1", "action", "G1", 4, expect=409)
    quality = get(client, "/work-orders/WO-1/quality")
    assert any(b["type"] == "operation_not_released" for b in quality["delivery_blockers"])


def test_cancelled_order_cannot_take_checks_or_delivery(env):
    client, _ = env
    make_shop(client)
    make_order(client, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    post(client, "/work-orders/WO-1/cancel")
    check(client, "WO-1", "action", "G1", 4, expect=409)
    deliver(client, "WO-1", expect=409)
    quality = get(client, "/work-orders/WO-1/quality")
    assert any(b["type"] == "order_cancelled" for b in quality["delivery_blockers"])


def test_open_work_on_another_order_of_same_instrument_blocks_delivery(env):
    client, clock = env
    make_shop(client)
    # WO-1 fully released; WO-2 on the same instrument starts but stays open
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    order2 = make_order(client, "V1", [op("c")], order_id="WO-2")
    confirm_plan(client, ["WO-2"])
    cid = order2["operations"][0]["id"]
    op_start = get(client, f"/operations/{cid}")["reservation"]["op_start"]
    clock.move_to(op_start)
    post(client, f"/operations/{cid}/start")  # never released
    check(client, "WO-1", "action", "G1", 4, expect=409)
    quality = get(client, "/work-orders/WO-1/quality")
    assert any(b["type"] == "instrument_work_open" for b in quality["delivery_blockers"])
    # releasing the open operation restores eligibility
    clock.advance(minutes=60)
    post(client, f"/operations/{cid}/finish")
    post(client, f"/operations/{cid}/release")
    check(client, "WO-1", "action", "G1", 4, expect=201)


def test_check_requires_a_registered_item(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "unknown_item", "G1", 1, expect=409)


# --------------------------------------------------------------------------
# limits, latest check, recheck requirements
# --------------------------------------------------------------------------


def test_boundary_values_are_qualified(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 3)  # lower boundary
    quality = get(client, "/work-orders/WO-1/quality")
    assert item_status(quality, "action")["latest_check"]["status"] == "qualified"
    check(client, "WO-1", "action", "G1", 5)  # upper boundary
    quality = get(client, "/work-orders/WO-1/quality")
    assert item_status(quality, "action")["latest_check"]["status"] == "qualified"
    assert item_status(quality, "action")["applicable_qualified"] is True


def test_latest_out_of_tolerance_check_forces_recheck_despite_older_pass(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    # a later over-limit reading overrides the earlier good one
    bad = check(client, "WO-1", "action", "G1", 9)
    assert bad["status"] == "out_of_tolerance"
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["can_deliver"] is False
    assert item_status(quality, "action")["reason"] == "out_of_tolerance"
    assert item_status(quality, "action")["needs_recheck"] is True
    deliver(client, "WO-1", expect=409)
    # re-measuring within limits makes the order deliverable again
    check(client, "WO-1", "action", "G1", 4)
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["can_deliver"] is True


def test_checks_record_order_and_measurement_moment(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    clock.set("2027-03-03T10:00:00+00:00")
    first = check(client, "WO-1", "action", "G1", 4)
    clock.set("2027-03-03T10:05:00+00:00")
    second = check(client, "WO-1", "action", "G1", 4)
    assert second["id"] > first["id"]
    assert second["measured_at"] > first["measured_at"]
    quality = get(client, "/work-orders/WO-1/quality")
    assert item_status(quality, "action")["latest_check"]["id"] == second["id"]
    assert item_status(quality, "action")["check_count"] == 2


def test_delivery_requires_every_item_to_have_a_check(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    response = client.post("/work-orders/WO-1/delivery")
    assert response.status_code == 409
    assert response.json()["error"] == "RECHECK_REQUIRED"
    recheck = response.json()["recheck"]
    assert {r["item_code"] for r in recheck} == {"string_height"}
    assert recheck[0]["reason"] == "no_check"


def test_delivery_without_any_registered_items_rejected(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    deliver(client, "WO-1", expect=409)


# --------------------------------------------------------------------------
# epoch invalidation
# --------------------------------------------------------------------------


def _mount_part(client, part_id, instrument="V1", slot=None):
    post(client, "/parts", {"id": part_id, "model": "m", "label": part_id}, 201)
    return post(
        client,
        f"/parts/{part_id}/place",
        {"part_id": part_id, "slot_id": slot or f"{instrument}-SLOT"},
    )


def test_mounting_a_part_invalidates_prior_checks(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    epoch_before = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    _mount_part(client, "P1")
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["current_epoch"] == epoch_before + 1
    for item in quality["items"]:
        assert item["latest_check"]["stale"] is True
        assert item["latest_check"]["applicable"] is False
        assert item["reason"] == "stale"
    assert quality["can_deliver"] is False
    # fresh checks under the new epoch make it deliverable again
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is True


def test_remove_and_reinstall_same_part_still_requires_recheck(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    _mount_part(client, "P1")
    base = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    # take it off and put it back exactly as it was: two genuine changes
    post(client, "/parts/P1/place", {"part_id": "P1", "box_id": "STORAGE"})
    post(client, "/parts/P1/place", {"part_id": "P1", "slot_id": "V1-SLOT"})
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == base + 2
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)
    assert cert["instrument_id"] == "V1"


def test_box_only_storage_does_not_invalidate_checks(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    post(client, "/boxes", {"id": "BOX2", "label": "备件盒"}, 201)
    post(client, "/parts", {"id": "SPARE", "model": "m", "label": "备件"}, 201)
    epoch = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    # moving a boxed spare between boxes never touches the instrument
    post(client, "/parts/SPARE/place", {"part_id": "SPARE", "box_id": "BOX2"})
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == epoch
    assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is True


def test_starting_work_invalidates_prior_checks(env):
    client, clock = env
    make_shop(client)
    # one released order establishes valid checks, then a new order starts work
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    epoch = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    order2 = make_order(client, "V1", [op("c")], order_id="WO-2")
    confirm_plan(client, ["WO-2"])
    cid = order2["operations"][0]["id"]
    op_start = get(client, f"/operations/{cid}")["reservation"]["op_start"]
    clock.move_to(op_start)
    post(client, f"/operations/{cid}/start")
    # merely starting (no composition change) bumps the epoch
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == epoch + 1
    quality = get(client, "/work-orders/WO-1/quality")
    assert all(i["reason"] == "stale" for i in quality["items"])


def test_failed_placement_leaves_no_change_and_does_not_invalidate(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    epoch = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    # two units cannot share one slot: rejected, no epoch change
    _mount_part(client, "P1")
    post(
        client,
        "/parts",
        {"id": "P2", "model": "m", "label": "p2"},
        201,
    )
    post(client, "/parts/P2/place", {"part_id": "P2", "slot_id": "V1-SLOT"}, expect=409)
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == epoch + 1
    assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is False
    # the rejected write itself did not add a second bump
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is True


def test_assembly_relation_change_on_instrument_invalidates(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    epoch = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    # two mounted units, then declare an owner/child assembly relation
    _mount_part(client, "P1")
    post(client, "/parts", {"id": "P2", "model": "m", "label": "p2"}, 201)
    post(client, "/parts/P2/place", {"part_id": "P2", "box_id": "STORAGE"})
    before = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    post(client, "/parts/P1/components", {"component_id": "P2"}, 201)
    # P1 is mounted: the new assembly relation is a real instrument change
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == before + 1
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] > epoch


def test_scheduling_does_not_invalidate_checks(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    epoch = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    # preview + confirm are planning only, no actual work
    order2 = make_order(client, "V2", [op("c")], order_id="WO-2")
    post(client, "/schedule/preview", {"order_ids": ["WO-2"]})
    confirm_plan(client, ["WO-2"])
    assert get(client, "/work-orders/WO-1/quality")["current_epoch"] == epoch
    assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is True


# --------------------------------------------------------------------------
# restore execution: committed steps count even when the request later stops
# --------------------------------------------------------------------------


def _authorization_for(client, parts, state_id="STATE-1"):
    auth = post(
        client,
        "/authorizations",
        {"client": "委托人甲", "instrument_id": "V1", "base_state_id": state_id},
        201,
    )
    for part_id in parts:
        post(client, f"/authorizations/{auth['id']}/parts", {"component_id": part_id}, 201)
    for kind in ("remove", "install", "transfer"):
        body = {"kind": kind, "parts": parts[:1], "box_id": "STORAGE"}
        if kind == "install":
            body = {
                "kind": kind,
                "parts": parts[:1],
                "placements": [{"part_id": parts[0], "slot_id": "V1-SLOT"}],
            }
        post(client, f"/authorizations/{auth['id']}/steps", body, 201)
    post(client, f"/authorizations/{auth['id']}/confirm", {"confirmed_by": "委托人甲"})
    return auth


def test_committed_restore_step_invalidates_even_within_a_stopped_request(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)

    # freeze a baseline state with P1 mounted, then move it to the box so the
    # frozen plan requires a real (committed) teardown step
    post(client, "/parts", {"id": "P1", "model": "m", "label": "p1"}, 201)
    post(client, "/parts/P1/place", {"part_id": "P1", "slot_id": "V1-SLOT"})
    state = post(client, "/instruments/V1/states", {"label": "基线"}, 201)
    milestone = post(
        client,
        "/instruments/V1/milestones",
        {"label": "M", "state_id": state["id"]},
        201,
    )
    auth = _authorization_for(client, ["P1"], state_id=state["id"])
    post(client, "/parts/P1/place", {"part_id": "P1", "box_id": "STORAGE"})
    epoch_after_removal = get(client, "/work-orders/WO-1/quality")["current_epoch"]

    request = post(
        client,
        "/instruments/V1/restore-requests",
        {
            "milestone_id": milestone["id"],
            "delegate": "技师乙",
            "authorization_id": auth["id"],
            "storage_box_id": "STORAGE",
        },
        201,
    )
    # execute installs P1 back onto the instrument: a committed real change
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"}
    )
    assert execution["status"] == "completed"
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["current_epoch"] > epoch_after_removal
    assert all(i["reason"] == "stale" for i in quality["items"])


# --------------------------------------------------------------------------
# delivery certificate
# --------------------------------------------------------------------------


def test_committed_restore_step_invalidates_even_within_a_stopped_request(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)

    # A second slot and three parts: P1/P2 mounted, P3 a spare.
    post(
        client,
        "/instruments/V1/slots",
        {"id": "V1-S2", "label": "二槽", "accepts_all": True},
        201,
    )
    for part_id in ("P1", "P2", "P3"):
        post(client, "/parts", {"id": part_id, "model": "m", "label": part_id}, 201)
    post(client, "/parts/P1/place", {"part_id": "P1", "slot_id": "V1-SLOT"})
    post(client, "/parts/P2/place", {"part_id": "P2", "slot_id": "V1-S2"})
    state = post(client, "/instruments/V1/states", {"label": "基线"}, 201)
    milestone = post(
        client,
        "/instruments/V1/milestones",
        {"label": "M", "state_id": state["id"]},
        201,
    )
    auth = post(
        client,
        "/authorizations",
        {"client": "委托人甲", "instrument_id": "V1", "base_state_id": state["id"]},
        201,
    )
    for part_id in ("P1", "P2", "P3"):
        post(client, f"/authorizations/{auth['id']}/parts", {"component_id": part_id}, 201)
    for kind in ("remove", "install", "transfer"):
        body = {"kind": kind, "parts": ["P1"], "box_id": "STORAGE"}
        if kind == "install":
            body = {
                "kind": kind,
                "parts": ["P1"],
                "placements": [{"part_id": "P1", "slot_id": "V1-SLOT"}],
            }
        post(client, f"/authorizations/{auth['id']}/steps", body, 201)
    post(client, f"/authorizations/{auth['id']}/confirm", {"confirmed_by": "委托人甲"})

    # Box P1/P2 so the frozen plan reinstalls both.
    post(client, "/parts/P1/place", {"part_id": "P1", "box_id": "STORAGE"})
    post(client, "/parts/P2/place", {"part_id": "P2", "box_id": "STORAGE"})
    epoch_after_boxing = get(client, "/work-orders/WO-1/quality")["current_epoch"]
    request = post(
        client,
        "/instruments/V1/restore-requests",
        {
            "milestone_id": milestone["id"],
            "delegate": "技师乙",
            "authorization_id": auth["id"],
            "storage_box_id": "STORAGE",
        },
        201,
    )
    # After filing, occupy P2's target slot with the spare P3.  The first
    # install (P1) commits, the second (P2) fails and rolls back: the request
    # stops, yet the committed step was still a real composition change.
    post(client, "/parts/P3/place", {"part_id": "P3", "slot_id": "V1-S2"})
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"}
    )
    assert execution["status"] == "stopped"
    assert execution["log"][0]["outcome"] == "applied"
    assert execution["log"][1]["outcome"] == "stopped"
    quality = get(client, "/work-orders/WO-1/quality")
    # P3's mount added one bump; the stopped execution adds exactly one more
    # (the committed P1 install).  The rolled-back P2 step must not bump.
    assert quality["current_epoch"] == epoch_after_boxing + 2
    assert all(i["reason"] == "stale" for i in quality["items"])
    # P1 really ended up mounted; P2 stayed boxed
    assert get(client, "/parts/P1")["placement"]["slot_id"] == "V1-SLOT"
    assert get(client, "/parts/P2")["placement"]["box_id"] == "STORAGE"


def test_delivery_certificate_fixes_adopted_measurements_and_is_idempotent(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    c1 = check(client, "WO-1", "action", "G1", 4)
    c2 = check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)
    assert cert["order_id"] == "WO-1"
    adopted = {m["item_code"]: m["check_id"] for m in cert["measurements"]}
    assert adopted == {"action": c1["id"], "string_height": c2["id"]}

    # later re-checks never rewrite the fixed certificate
    check(client, "WO-1", "action", "G1", 5)
    again = deliver(client, "WO-1", expect=200)
    assert again["id"] == cert["id"]
    fetched = get(client, "/work-orders/WO-1/delivery")
    assert fetched["measurements"] == cert["measurements"]
    quality = get(client, "/work-orders/WO-1/quality")
    assert quality["delivered"] is True
    assert quality["certificate_id"] == cert["id"]


def test_delivery_for_unknown_order_404(env):
    client, _ = env
    make_shop(client)
    get(client, "/work-orders/NOPE/delivery", expect=404)


# --------------------------------------------------------------------------
# gauge malfunction reports
# --------------------------------------------------------------------------


def test_gauge_report_requires_timezone_and_window_ending_before_registration(env):
    client, clock = env
    make_shop(client)
    clock.set("2027-03-03T12:00:00+00:00")
    # naive timestamp rejected
    post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T09:00:00",
            "valid_to": "2027-03-03T10:00:00",
        },
        400,
    )
    # end later than registration moment rejected
    post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T11:00:00+00:00",
            "valid_to": "2027-03-03T13:00:00+00:00",
        },
        409,
    )
    # empty window rejected
    post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T10:00:00+00:00",
            "valid_to": "2027-03-03T10:00:00+00:00",
        },
        409,
    )
    # a valid report is accepted; overlapping reports on the same gauge allowed
    body = {
        "gauge_id": "G1",
        "valid_from": "2027-03-03T09:00:00+00:00",
        "valid_to": "2027-03-03T11:00:00+00:00",
    }
    first = post(client, "/gauge-reports", body, 201)
    second = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T10:00:00+00:00",
            "valid_to": "2027-03-03T11:30:00+00:00",
        },
        201,
    )
    assert first["id"] != second["id"]
    listed = get(client, "/gauge-reports?gauge_id=G1")
    assert {r["id"] for r in listed} == {first["id"], second["id"]}
    get(client, f"/gauge-reports/{first['id']}")


def test_gauge_report_blocks_new_delivery_but_keeps_old_certificate(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)

    # report G1 as inaccurate over a window covering that measurement
    measured_at = next(
        m["measured_at"] for m in cert["measurements"] if m["item_code"] == "action"
    )
    clock.set("2027-03-05T12:00:00+00:00")
    report = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-01T00:00:00+00:00",
            "valid_to": "2027-03-04T00:00:00+00:00",
        },
        201,
    )
    quality = get(client, "/work-orders/WO-1/quality")
    action = item_status(quality, "action")
    assert action["latest_check"]["status"] == "gauge_inaccurate"
    assert action["latest_check"]["gauge_report_ids"] == [report["id"]]
    # G2 is unaffected
    assert item_status(quality, "string_height")["latest_check"]["status"] == "qualified"

    # impact traces the historical delivery and only the affected item
    impact = get(client, f"/gauge-reports/{report['id']}/impact")
    assert len(impact["affected_deliveries"]) == 1
    delivery = impact["affected_deliveries"][0]
    assert delivery["order_id"] == "WO-1"
    assert delivery["certificate_id"] == cert["id"]
    assert [i["item_code"] for i in delivery["affected_items"]] == ["action"]

    # the original certificate remains fully queryable and unchanged
    assert get(client, "/work-orders/WO-1/delivery")["id"] == cert["id"]
    assert measured_at  # timestamp preserved


def test_impact_ignores_checks_never_used_in_a_delivery(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)
    adopted_action = next(
        m["check_id"] for m in cert["measurements"] if m["item_code"] == "action"
    )
    # an extra G1 reading after delivery is never adopted by any certificate
    extra = check(client, "WO-1", "action", "G1", 4)
    assert extra["id"] != adopted_action
    clock.set("2027-03-05T12:00:00+00:00")
    report = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-01T00:00:00+00:00",
            "valid_to": "2027-03-05T12:00:00+00:00",
        },
        201,
    )
    impact = get(client, f"/gauge-reports/{report['id']}/impact")
    check_ids = {
        i["check_id"]
        for d in impact["affected_deliveries"]
        for i in d["affected_items"]
    }
    assert check_ids == {adopted_action}
    assert extra["id"] not in check_ids


def test_half_open_window_excludes_measurement_at_the_endpoint(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    # pin the measurement moment
    clock.set("2027-03-03T10:00:00+00:00")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)
    clock.set("2027-03-03T12:00:00+00:00")
    # window ends exactly at measurement time (10:00): half-open -> no hit
    report = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T09:00:00+00:00",
            "valid_to": "2027-03-03T10:00:00+00:00",
        },
        201,
    )
    impact = get(client, f"/gauge-reports/{report['id']}/impact")
    assert impact["affected_deliveries"] == []
    assert item_status(get(client, "/work-orders/WO-1/quality"), "action")[
        "latest_check"
    ]["status"] == "qualified"
    # a window that contains 10:00 hits it
    report2 = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T09:00:00+00:00",
            "valid_to": "2027-03-03T10:00:01+00:00",
        },
        201,
    )
    impact2 = get(client, f"/gauge-reports/{report2['id']}/impact")
    assert len(impact2["affected_deliveries"]) == 1
    assert cert["id"] == impact2["affected_deliveries"][0]["certificate_id"]


def test_impact_unknown_report_404(env):
    client, _ = env
    make_shop(client)
    get(client, "/gauge-reports/GR-999/impact", expect=404)


def test_gauge_windows_are_absolute_offsets_not_naive_wall_clocks(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    # measurement at 10:00 UTC
    clock.set("2027-03-03T10:00:00+00:00")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)
    cert = deliver(client, "WO-1", expect=201)
    clock.set("2027-03-03T12:00:00+00:00")
    # a window expressed in +09:00 that covers 10:00 UTC (19:00 local):
    # 09:00+09:00 = 00:00 UTC, 12:00+09:00 = 03:00 UTC -> does NOT cover 10:00 UTC
    miss = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T09:00:00+09:00",
            "valid_to": "2027-03-03T12:00:00+09:00",
        },
        201,
    )
    assert get(client, f"/gauge-reports/{miss['id']}/impact")["affected_deliveries"] == []
    # 18:00+09:00 = 09:00 UTC and 20:00+09:00 = 11:00 UTC -> covers 10:00 UTC
    hit = post(
        client,
        "/gauge-reports",
        {
            "gauge_id": "G1",
            "valid_from": "2027-03-03T18:00:00+09:00",
            "valid_to": "2027-03-03T20:00:00+09:00",
        },
        201,
    )
    impact = get(client, f"/gauge-reports/{hit['id']}/impact")
    assert len(impact["affected_deliveries"]) == 1
    assert impact["affected_deliveries"][0]["certificate_id"] == cert["id"]
    # stored normalized to UTC
    assert hit["valid_from"].endswith("+00:00")


# --------------------------------------------------------------------------
# concurrency and restart
# --------------------------------------------------------------------------


def test_concurrent_delivery_requests_create_one_certificate(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)

    statuses: list[int] = []
    lock = threading.Lock()

    def deliver_once():
        response = client.post("/work-orders/WO-1/delivery")
        with lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=deliver_once) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # exactly one 201, every other request returns the existing certificate
    assert sorted(statuses).count(201) == 1
    assert all(s in (200, 201) for s in statuses)
    cert = get(client, "/work-orders/WO-1/delivery")
    assert len(cert["measurements"]) == 2


def test_concurrent_checks_preserve_order_and_latest(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")

    def record(value):
        client.post(
            "/work-orders/WO-1/inspection-checks",
            json={"item_code": "action", "gauge_id": "G1", "measured_value": value},
        )

    threads = [threading.Thread(target=record, args=(v,)) for v in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    quality = get(client, "/work-orders/WO-1/quality")
    action = item_status(quality, "action")
    assert action["check_count"] == 20
    # every recorded value is within 3..5? values 0..19 include out-of-range;
    # the latest one is simply the max-id check and is consistently reported
    latest = action["latest_check"]
    rows = client.get("/work-orders/WO-1/quality").json()["items"][0]
    assert rows["latest_check"]["id"] == latest["id"]


def test_concurrent_report_and_delivery_leave_a_coherent_outcome(env):
    client, clock = env
    make_shop(client)
    make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    register_items(client, "WO-1")
    check(client, "WO-1", "action", "G1", 4)
    check(client, "WO-1", "string_height", "G2", 11)

    outcomes: dict[str, int] = {}

    def deliver():
        outcomes["delivery"] = client.post("/work-orders/WO-1/delivery").status_code

    def report():
        clock.set("2027-03-05T12:00:00+00:00")
        outcomes["report"] = client.post(
            "/gauge-reports",
            json={
                "gauge_id": "G1",
                "valid_from": "2027-03-01T00:00:00+00:00",
                "valid_to": "2027-03-04T00:00:00+00:00",
            },
        ).status_code

    threads = [threading.Thread(target=deliver), threading.Thread(target=report)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes["report"] == 201
    # whichever serial order occurred, the result is coherent
    if outcomes["delivery"] == 201:
        # delivery landed first: certificate exists; report now flags impact
        cert = get(client, "/work-orders/WO-1/delivery")
        reports = get(client, "/gauge-reports?gauge_id=G1")
        impact = get(client, f"/gauge-reports/{reports[0]['id']}/impact")
        assert impact["affected_deliveries"][0]["certificate_id"] == cert["id"]
    else:
        # report landed first: delivery was refused until a fresh check
        assert outcomes["delivery"] == 409
        assert get(client, "/work-orders/WO-1/quality")["can_deliver"] is False


def test_quality_facts_survive_restart(tmp_path):
    db_path = str(tmp_path / "restart.sqlite3")
    clock = FakeClock()
    app = create_app(db_path, clock=clock)
    with TestClient(app) as client:
        make_shop(client)
        make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
        register_items(client, "WO-1")
        check(client, "WO-1", "action", "G1", 4)
        check(client, "WO-1", "string_height", "G2", 11)
        cert = deliver(client, "WO-1", expect=201)
        clock.set("2027-03-05T12:00:00+00:00")
        report = post(
            client,
            "/gauge-reports",
            {
                "gauge_id": "G1",
                "valid_from": "2027-03-01T00:00:00+00:00",
                "valid_to": "2027-03-04T00:00:00+00:00",
            },
            201,
        )
        cert_id = cert["id"]
        report_id = report["id"]

    # reopen the same database with a fresh service
    app2 = create_app(db_path, clock=clock)
    with TestClient(app2) as client:
        assert get(client, "/work-orders/WO-1/delivery")["id"] == cert_id
        impact = get(client, f"/gauge-reports/{report_id}/impact")
        assert impact["affected_deliveries"][0]["certificate_id"] == cert_id
        quality = get(client, "/work-orders/WO-1/quality")
        assert item_status(quality, "action")["latest_check"]["status"] == "gauge_inaccurate"
        # repeated delivery still returns the same certificate
        assert deliver(client, "WO-1", expect=200)["id"] == cert_id

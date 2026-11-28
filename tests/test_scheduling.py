"""End-to-end tests for repair-operation scheduling and shop-floor execution."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workshop.db import SCHEMA  # noqa: E402
from workshop.main import create_app  # noqa: E402

T0 = "2027-03-02T08:00:00+00:00"  # a Monday morning; "now" in most tests
DAY = timedelta(days=1)


class FakeClock:
    def __init__(self, start: str = T0):
        self.current = datetime.fromisoformat(start)

    def __call__(self) -> str:
        return self.current.isoformat()

    def set(self, ts: str) -> None:
        self.current = datetime.fromisoformat(ts)

    def advance(self, **kwargs) -> None:
        self.current += timedelta(**kwargs)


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


def put(client, path, body, expect=None):
    return call(client, "put", path, expect=expect, json=body)


def delete(client, path, expect=None):
    return call(client, "delete", path, expect=expect)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

WINDOW = {"start": "2027-03-01T08:00:00+00:00", "end": "2027-03-09T18:00:00+00:00"}
EARLIEST = "2027-03-02T09:00:00+00:00"
DUE = "2027-03-06T18:00:00+00:00"


def make_shop(client, instruments=("V1", "V2")):
    """Two instruments, one all-round craftsman and one capable workstation."""
    post(client, "/boxes", {"id": "STORAGE", "label": "暂存盒", "is_default": True}, 201)
    for instrument_id in instruments:
        post(client, "/instruments", {"id": instrument_id, "label": f"琴{instrument_id}"}, 201)
        post(
            client,
            f"/instruments/{instrument_id}/slots",
            {"id": f"{instrument_id}-SLOT", "label": "槽", "accepts_all": True},
            201,
        )
    post(client, "/craftsmen", {"id": "W1", "label": "张工", "skills": ["setup", "varnish"]}, 201)
    post(client, "/craftsmen/W1/windows", WINDOW, 201)
    post(client, "/workstations", {"id": "B1", "label": "一号工位", "capabilities": ["bench", "spray"]}, 201)


def make_order(client, instrument_id, operations, earliest=EARLIEST, due=DUE, order_id=None):
    body = {
        "instrument_id": instrument_id,
        "earliest_start": earliest,
        "due": due,
        "operations": operations,
    }
    if order_id is not None:
        body["id"] = order_id
    return post(client, "/work-orders", body, 201)


def op(key, op_minutes=60, rest_minutes=0, requires=None, skill="setup", capability="bench"):
    return {
        "key": key,
        "skill": skill,
        "capability": capability,
        "op_minutes": op_minutes,
        "rest_minutes": rest_minutes,
        "requires": requires or [],
    }


def confirm_plan(client, order_ids, preview=None):
    """Preview then confirm verbatim; return the confirm response payload."""
    if preview is None:
        preview = post(client, "/schedule/preview", {"order_ids": order_ids})
    assert preview["feasible"] is True, preview
    return post(
        client,
        "/schedule/confirm",
        {"order_ids": order_ids, "reservations": preview["reservations"]},
    )


def op_ids(order):
    return {o["op_key"]: o["id"] for o in order["operations"]}


def op_view(client, order_id, key):
    order = get(client, f"/work-orders/{order_id}")
    ids = op_ids(order)
    return get(client, f"/operations/{ids[key]}")


# --------------------------------------------------------------------------
# scheduling feasibility
# --------------------------------------------------------------------------


def test_preview_returns_feasible_plan_and_reserves_nothing(env):
    client, _ = env
    make_shop(client)
    order = make_order(
        client,
        "V1",
        [op("a", 60, 30), op("b", 45, 0, requires=["a"])],
    )
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    assert preview["feasible"] is True
    by_key = {r["op_key"]: r for r in preview["reservations"]}
    assert by_key["a"]["start"] == "2027-03-02T09:00+00:00"
    # successor starts only after the predecessor's planned rest end
    assert by_key["b"]["start"] >= "2027-03-02T10:30+00:00"
    assert preview["span_minutes"] <= 7 * 24 * 60
    # preview is a dry run: nothing was reserved
    for view in get(client, f"/work-orders/{order['id']}")["operations"]:
        assert view["status"] == "pending"
        assert view["reservation"] is None


def test_preview_infeasible_without_skilled_craftsman(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0, skill="gilding")])
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    assert preview["feasible"] is False
    assert {i["code"] for i in preview["issues"]} >= {"no_skilled_craftsman"}


def test_preview_infeasible_when_due_is_too_tight(env):
    client, _ = env
    make_shop(client)
    order = make_order(
        client,
        "V1",
        [op("a", 120, 30)],
        earliest="2027-03-02T09:00:00+00:00",
        due="2027-03-02T10:00:00+00:00",
    )
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    assert preview["feasible"] is False
    assert preview["issues"]


def test_preview_respects_downtime_and_windows(env):
    client, _ = env
    make_shop(client)
    # workstation down 09:00-10:30 on the first day
    post(
        client,
        "/workstations/B1/downtimes",
        {"start": "2027-03-02T09:00:00+00:00", "end": "2027-03-02T10:30:00+00:00"},
        201,
    )
    order = make_order(client, "V1", [op("a", 60, 0)], due="2027-03-02T18:00:00+00:00")
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    assert preview["feasible"] is True
    assert preview["reservations"][0]["start"] >= "2027-03-02T10:30+00:00"


def test_confirm_persists_and_reschedule_replaces_whole_batch(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0), op("b", 60, 0, requires=["a"])])
    first = confirm_plan(client, [order["id"]])
    assert first["group_id"]
    views = get(client, f"/work-orders/{order['id']}")["operations"]
    assert {v["status"] for v in views} == {"scheduled", "blocked"}
    old_group = first["group_id"]

    # reschedule the same batch: the old reservations are replaced as a whole
    second = confirm_plan(client, [order["id"]])
    assert second["group_id"] != old_group
    views = get(client, f"/work-orders/{order['id']}")["operations"]
    assert all(v["reservation"]["group_id"] == second["group_id"] for v in views)


def test_confirm_requires_the_whole_batch(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0), op("b", 60, 0)])
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    partial = preview["reservations"][:1]
    response = client.post(
        "/schedule/confirm",
        json={"order_ids": [order["id"]], "reservations": partial},
    )
    assert response.status_code == 409
    assert response.json()["missing"]
    # nothing was reserved: the batch is all-or-nothing
    assert all(
        v["status"] == "pending" for v in get(client, f"/work-orders/{order['id']}")["operations"]
    )


def test_confirm_conflicting_with_another_group_is_atomic(env):
    client, _ = env
    make_shop(client)
    order_a = make_order(client, "V1", [op("a", 120, 0)])
    order_b = make_order(client, "V2", [op("b", 120, 0)])
    confirm_plan(client, [order_a["id"]])  # takes W1/B1 from 09:00 to 11:00
    preview_b = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    assert preview_b["feasible"] is True
    assert preview_b["reservations"][0]["start"] >= "2027-03-02T11:00+00:00"
    # hand-crafted overlapping plan for B must be rejected wholesale
    overlapping = [dict(preview_b["reservations"][0], start="2027-03-02T10:00:00+00:00")]
    response = client.post(
        "/schedule/confirm",
        json={"order_ids": [order_b["id"]], "reservations": overlapping},
    )
    assert response.status_code == 409
    assert response.json()["conflicts"]
    assert all(
        v["status"] == "pending" for v in get(client, f"/work-orders/{order_b['id']}")["operations"]
    )


def test_half_open_intervals_allow_back_to_back(env):
    client, _ = env
    make_shop(client)
    order_a = make_order(client, "V1", [op("a", 60, 0)])
    order_b = make_order(client, "V2", [op("b", 60, 0)])
    confirm_plan(client, [order_a["id"]])  # 09:00-10:00
    view_b = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    # touching endpoints do not conflict: B may start exactly at 10:00
    assert view_b["reservations"][0]["start"] == "2027-03-02T10:00+00:00"
    confirm_plan(client, [order_b["id"]], preview=view_b)


def test_rest_occupies_workstation_but_not_craftsman(env):
    client, _ = env
    make_shop(client, instruments=("V1", "V2", "V3"))
    post(client, "/workstations", {"id": "B2", "label": "二号工位", "capabilities": ["bench"]}, 201)
    post(client, "/craftsmen", {"id": "W2", "label": "李工", "skills": ["setup"]}, 201)
    post(client, "/craftsmen/W2/windows", WINDOW, 201)
    # A: operate 09:00-10:00 on B1, then rest on B1 until 10:30
    order_a = make_order(client, "V1", [op("a", 60, 30)])
    confirm_plan(client, [order_a["id"]])
    # same craftsman W1, other workstation at 10:00: fine (rest frees the craftsman)
    order_b = make_order(client, "V2", [op("b", 60, 0)])
    preview_b = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    plan_b = [
        dict(
            preview_b["reservations"][0],
            craftsman_id="W1",
            workstation_id="B2",
            start="2027-03-02T10:00:00+00:00",
        )
    ]
    post(client, "/schedule/confirm", {"order_ids": [order_b["id"]], "reservations": plan_b})
    # same workstation B1 at 10:00 collides with the rest; 10:30 is fine
    order_c = make_order(client, "V3", [op("c", 30, 0)], earliest="2027-03-02T09:00:00+00:00")
    preview_c = post(client, "/schedule/preview", {"order_ids": [order_c["id"]]})
    base = dict(preview_c["reservations"][0], craftsman_id="W2", workstation_id="B1")
    clash = [dict(base, start="2027-03-02T10:00:00+00:00")]
    response = client.post(
        "/schedule/confirm", json={"order_ids": [order_c["id"]], "reservations": clash}
    )
    assert response.status_code == 409
    ok = [dict(base, start="2027-03-02T10:30:00+00:00")]
    post(client, "/schedule/confirm", {"order_ids": [order_c["id"]], "reservations": ok})


def test_batch_size_and_span_limits(env):
    client, _ = env
    make_shop(client)
    big = make_order(client, "V1", [op(f"o{i}", 15, 0) for i in range(13)])
    response = client.post("/schedule/preview", json={"order_ids": [big["id"]]})
    assert response.status_code == 409
    assert "12" in response.json()["message"]
    # twelve operations are accepted
    dozen = make_order(client, "V2", [op(f"o{i}", 15, 0) for i in range(12)])
    preview = post(client, "/schedule/preview", {"order_ids": [dozen["id"]]})
    assert preview["feasible"] is True
    # two orders whose windows cannot fit into one 7-day span
    post(
        client,
        "/craftsmen/W1/windows",
        {"start": "2027-03-10T08:00:00+00:00", "end": "2027-03-10T18:00:00+00:00"},
        201,
    )
    early = make_order(
        client, "V1", [op("x", 30, 0)],
        earliest="2027-03-02T09:00:00+00:00", due="2027-03-02T10:00:00+00:00",
    )
    late = make_order(
        client, "V2", [op("y", 30, 0)],
        earliest="2027-03-10T09:00:00+00:00", due="2027-03-10T10:00:00+00:00",
    )
    preview = post(client, "/schedule/preview", {"order_ids": [early["id"], late["id"]]})
    assert preview["feasible"] is False
    assert {i["code"] for i in preview["issues"]} == {"span_exceeded"}


def test_naive_timestamps_are_rejected(env):
    client, _ = env
    make_shop(client)
    response = client.post(
        "/work-orders",
        json={
            "instrument_id": "V1",
            "earliest_start": "2027-03-02T09:00:00",
            "due": DUE,
            "operations": [op("a")],
        },
    )
    assert response.status_code == 400
    assert "时区" in response.json()["message"]
    response = client.post(
        "/craftsmen/W1/windows",
        json={"start": "2027-03-03T08:00:00", "end": "2027-03-03T12:00:00+00:00"},
    )
    assert response.status_code == 400


def test_timezone_offsets_describe_the_same_instant(env):
    client, clock = env
    clock.set("2027-03-01T00:00:00+00:00")  # before the order's window
    make_shop(client)
    # 09:00 at +08:00 is 01:00 UTC; the window 00:30-02:00 UTC covers it
    post(client, "/craftsmen", {"id": "W2", "label": "李工", "skills": ["setup"]}, 201)
    post(
        client,
        "/craftsmen/W2/windows",
        {"start": "2027-03-02T00:30:00+00:00", "end": "2027-03-02T02:00:00+00:00"},
        201,
    )
    order = make_order(
        client,
        "V1",
        [op("a", 60, 0)],
        earliest="2027-03-02T09:00:00+08:00",
        due="2027-03-02T11:00:00+08:00",
    )
    preview = post(client, "/schedule/preview", {"order_ids": [order["id"]]})
    assert preview["feasible"] is True
    assert preview["reservations"][0]["start"] == "2027-03-02T01:00+00:00"


# --------------------------------------------------------------------------
# execution: start / finish / release
# --------------------------------------------------------------------------


def started_order(client, clock, operations=None, instrument="V1"):
    """Confirm an order and start its first operation at its scheduled start."""
    operations = operations or [op("a", 60, 30)]
    order = make_order(client, instrument, operations)
    plan = confirm_plan(client, [order["id"]])
    first = min(plan["reservations"], key=lambda r: r["start"])
    clock.set(first["start"])
    return order, first


def test_start_finish_release_happy_path(env):
    client, clock = env
    make_shop(client)
    order, first = started_order(client, clock)
    op_id = first["op_id"]
    view = post(client, f"/operations/{op_id}/start")
    assert view["status"] == "operating"
    assert view["run"]["actual_op_start"] == "2027-03-02T09:00+00:00"
    # finishing earlier than the contracted duration is rejected
    clock.advance(minutes=45)
    response = client.post(f"/operations/{op_id}/finish")
    assert response.status_code == 409
    assert "最早结束于" in response.json()["message"]
    clock.advance(minutes=15)  # exactly 60 minutes of operation
    view = post(client, f"/operations/{op_id}/finish")
    assert view["status"] == "resting"
    assert view["run"]["rest_end"] == "2027-03-02T10:30+00:00"
    # the rest period must elapse before release
    response = client.post(f"/operations/{op_id}/release")
    assert response.status_code == 409
    assert "静置未结束" in response.json()["message"]
    clock.advance(minutes=30)
    view = post(client, f"/operations/{op_id}/release")
    assert view["status"] == "completed"
    assert get(client, f"/work-orders/{order['id']}")["status"] == "completed"


def test_cannot_start_before_the_scheduled_start(env):
    client, clock = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0)])
    plan = confirm_plan(client, [order["id"]])
    op_id = plan["reservations"][0]["op_id"]
    clock.set("2027-03-02T08:59:00+00:00")
    response = client.post(f"/operations/{op_id}/start")
    assert response.status_code == 409
    assert "未到预约开工时间" in response.json()["message"]


def test_time_passing_alone_does_not_complete_anything(env):
    client, clock = env
    make_shop(client)
    _, first = started_order(client, clock)
    op_id = first["op_id"]
    post(client, f"/operations/{op_id}/start")
    clock.advance(days=3)  # time passes, nobody reports anything
    assert get(client, f"/operations/{op_id}")["status"] == "operating"
    response = client.post(f"/operations/{op_id}/release")
    assert response.status_code == 409  # finish was never confirmed
    # a late report is accepted and pushes the rest period out accordingly
    view = post(client, f"/operations/{op_id}/finish")
    assert view["run"]["rest_end"] > "2027-03-05T00:00+00:00"


def test_successor_waits_for_release_not_just_finish(env):
    client, clock = env
    make_shop(client)
    order, first = started_order(
        client, clock, [op("a", 60, 30), op("b", 30, 0, requires=["a"])]
    )
    ids = op_ids(get(client, f"/work-orders/{order['id']}"))
    post(client, f"/operations/{ids['a']}/start")
    clock.advance(minutes=60)
    post(client, f"/operations/{ids['a']}/finish")
    # operation ended but rest is still running: successor stays blocked
    view = get(client, f"/operations/{ids['b']}")
    assert view["status"] == "blocked"
    assert any(b["type"] == "dependency" for b in view["blockers"])
    # even at the successor's scheduled start, an unreleased predecessor blocks it
    clock.advance(minutes=30)  # 10:30: a's rest elapsed, b's slot begins
    response = client.post(f"/operations/{ids['b']}/start")
    assert response.status_code == 409
    assert response.json()["blockers"]
    post(client, f"/operations/{ids['a']}/release")
    view = post(client, f"/operations/{ids['b']}/start")
    assert view["status"] == "operating"


def test_delayed_report_blocks_followers_and_allows_reschedule(env):
    client, clock = env
    make_shop(client)
    # order A on V1 takes the craftsman 09:00-10:00 (+30 rest on B1)
    order_a, first = started_order(client, clock, [op("a", 60, 30)], instrument="V1")
    # order C on V2 booked right after: same craftsman and workstation 10:30
    order_c = make_order(client, "V2", [op("c", 60, 0)])
    plan_c = confirm_plan(client, [order_c["id"]])
    c_start = plan_c["reservations"][0]["start"]
    assert c_start == "2027-03-02T10:30+00:00"
    c_op = plan_c["reservations"][0]["op_id"]

    post(client, f"/operations/{first['op_id']}/start")
    clock.set("2027-03-02T10:35:00+00:00")  # the craftsman keeps working, no report
    # the delay eats into C's reserved slot: C shows concrete blockers
    view = get(client, f"/operations/{c_op}")
    assert view["status"] == "blocked"
    kinds = {b["type"] for b in view["blockers"]}
    assert "craftsman_busy" in kinds and "workstation_busy" in kinds
    response = client.post(f"/operations/{c_op}/start")
    assert response.status_code == 409
    # the running execution is preserved: it can still finish and release
    post(client, f"/operations/{first['op_id']}/finish")
    view = get(client, f"/operations/{first['op_id']}")
    rest_end = view["run"]["rest_end"]
    assert rest_end == "2027-03-02T11:05+00:00"  # late report pushed the rest out
    clock.set(rest_end)
    post(client, f"/operations/{first['op_id']}/release")
    # the affected order can be rescheduled past the overrun
    new_plan = post(client, "/schedule/preview", {"order_ids": [order_c["id"]]})
    assert new_plan["feasible"] is True
    assert new_plan["reservations"][0]["start"] >= "2027-03-02T11:05+00:00"
    confirm_plan(client, [order_c["id"]], preview=new_plan)
    clock.set(new_plan["reservations"][0]["start"])
    view = post(client, f"/operations/{c_op}/start")
    assert view["status"] == "operating"


def test_started_operation_cannot_be_cancelled_or_rescheduled(env):
    client, clock = env
    make_shop(client)
    order, first = started_order(client, clock)
    op_id = first["op_id"]
    post(client, f"/operations/{op_id}/start")
    response = client.post(f"/operations/{op_id}/cancel")
    assert response.status_code == 409
    assert "不可当成未发生" in response.json()["message"]
    # the started operation is no longer part of the schedulable batch
    response = client.post("/schedule/preview", json={"order_ids": [order["id"]]})
    assert response.status_code == 409  # nothing left to schedule
    # cancelling the whole order cannot seize the running execution either
    response = client.post(f"/work-orders/{order['id']}/cancel")
    assert response.status_code == 409
    assert "实作占用" in response.json()["message"]


def test_cancel_releases_reserved_capacity(env):
    client, _ = env
    make_shop(client)
    order_a = make_order(client, "V1", [op("a", 480, 0)])  # blocks W1 09:00-17:00
    plan = confirm_plan(client, [order_a["id"]])
    op_id = plan["reservations"][0]["op_id"]
    order_b = make_order(client, "V2", [op("b", 480, 0)])
    preview = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    assert preview["reservations"][0]["start"] >= "2027-03-02T17:00+00:00"
    post(client, f"/operations/{op_id}/cancel")
    assert get(client, f"/operations/{op_id}")["status"] == "cancelled"
    preview = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    assert preview["reservations"][0]["start"] == "2027-03-02T09:00+00:00"


def test_cancel_work_order_cancels_pending_operations(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0), op("b", 60, 0, requires=["a"])])
    confirm_plan(client, [order["id"]])
    view = post(client, f"/work-orders/{order['id']}/cancel")
    assert view["status"] == "cancelled"
    assert all(o["status"] == "cancelled" for o in view["operations"])


def test_operation_with_successors_cannot_be_cancelled_first(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 60, 0), op("b", 60, 0, requires=["a"])])
    ids = op_ids(get(client, f"/work-orders/{order['id']}"))
    response = client.post(f"/operations/{ids['a']}/cancel")
    assert response.status_code == 409
    assert response.json()["dependents"] == [ids["b"]]
    # cancel the successor first, then the predecessor is allowed
    post(client, f"/operations/{ids['b']}/cancel")
    post(client, f"/operations/{ids['a']}/cancel")
    assert get(client, f"/operations/{ids['a']}")["status"] == "cancelled"


# --------------------------------------------------------------------------
# configuration changes vs. pending reservations
# --------------------------------------------------------------------------


def test_config_changes_conflicting_with_reservations_are_rejected(env):
    client, _ = env
    make_shop(client)
    order = make_order(client, "V1", [op("a", 120, 0, skill="varnish", capability="spray")])
    confirm_plan(client, [order["id"]])  # 09:00-11:00 on W1/B1

    windows = get(client, "/craftsmen/W1")["windows"]
    response = client.delete(f"/craftsmen/W1/windows/{windows[0]['id']}")
    assert response.status_code == 409
    assert response.json()["conflicts"]

    response = client.put("/craftsmen/W1/skills", json={"skills": ["setup"]})
    assert response.status_code == 409

    response = client.put("/workstations/B1/capabilities", json={"capabilities": ["bench"]})
    assert response.status_code == 409

    response = client.post(
        "/workstations/B1/downtimes",
        json={"start": "2027-03-02T10:00:00+00:00", "end": "2027-03-02T12:00:00+00:00"},
    )
    assert response.status_code == 409
    # non-conflicting changes still work
    put(client, "/craftsmen/W1/skills", {"skills": ["setup", "varnish", "polish"]})
    post(
        client,
        "/craftsmen/W1/windows",
        {"start": "2027-03-10T08:00:00+00:00", "end": "2027-03-10T12:00:00+00:00"},
        201,
    )
    assert "polish" in get(client, "/craftsmen/W1")["skills"]


def test_started_run_survives_config_changes(env):
    client, clock = env
    make_shop(client)
    order, first = started_order(client, clock)
    op_id = first["op_id"]
    post(client, f"/operations/{op_id}/start")
    # the reservation already started: window removal is no longer blocked by it
    windows = get(client, "/craftsmen/W1")["windows"]
    delete(client, f"/craftsmen/W1/windows/{windows[0]['id']}")
    put(client, "/craftsmen/W1/skills", {"skills": []})
    # the run itself is unaffected and can complete normally
    clock.advance(minutes=60)
    post(client, f"/operations/{op_id}/finish")
    clock.advance(minutes=30)
    assert post(client, f"/operations/{op_id}/release")["status"] == "completed"


# --------------------------------------------------------------------------
# interaction with the legacy physical write entries
# --------------------------------------------------------------------------


def prepare_restore_request(client):
    """A restore request on V1 that can be executed once the lock lifts."""
    post(client, "/parts", {"id": "BR-1", "model": "bridge", "label": "琴桥"}, 201)
    post(client, f"/parts/BR-1/place", {"part_id": "BR-1", "slot_id": "V1-SLOT"})
    state = post(client, "/instruments/V1/states", {"label": "交付"}, 201)
    milestone = post(
        client, "/instruments/V1/milestones", {"label": "M", "state_id": state["id"]}, 201
    )
    post(client, f"/parts/BR-1/place", {"part_id": "BR-1", "box_id": "STORAGE"})
    auth = post(
        client,
        "/authorizations",
        {"client": "委托人", "instrument_id": "V1", "base_state_id": state["id"]},
        201,
    )
    post(client, f"/authorizations/{auth['id']}/parts", {"component_id": "BR-1"}, 201)
    post(
        client,
        f"/authorizations/{auth['id']}/steps",
        {"kind": "install", "parts": ["BR-1"], "placements": [{"part_id": "BR-1", "slot_id": "V1-SLOT"}]},
        201,
    )
    post(client, f"/authorizations/{auth['id']}/confirm", {"confirmed_by": "委托人"})
    return post(
        client,
        "/instruments/V1/restore-requests",
        {
            "milestone_id": milestone["id"],
            "delegate": "技师",
            "authorization_id": auth["id"],
            "storage_box_id": "STORAGE",
        },
        201,
    )


def test_started_operation_locks_the_instrument_against_legacy_writes(env):
    client, clock = env
    make_shop(client)
    post(client, "/instruments/V1/slots", {"id": "V1-S2", "label": "副槽", "accepts_all": True}, 201)
    post(client, "/parts", {"id": "BR-1", "model": "bridge", "label": "琴桥"}, 201)
    post(client, "/parts", {"id": "BR-2", "model": "bridge", "label": "琴桥2"}, 201)
    post(client, "/parts/BR-1/place", {"part_id": "BR-1", "slot_id": "V1-SLOT"})

    _, first = started_order(client, clock, [op("a", 60, 0)], instrument="V1")
    post(client, f"/operations/{first['op_id']}/start")

    # every legacy write entry that would change V1's composition is refused
    assert client.post(
        "/parts/BR-2/place", json={"part_id": "BR-2", "slot_id": "V1-S2"}
    ).status_code == 409  # direct placement onto the locked instrument
    assert client.post(
        "/placements/batch",
        json={"placements": [{"part_id": "BR-2", "slot_id": "V1-S2"}]},
    ).status_code == 409  # batch placement
    assert client.post(
        "/parts/BR-1/place", json={"part_id": "BR-1", "box_id": "STORAGE"}
    ).status_code == 409  # unmounting from the locked instrument
    assert client.post("/parts/BR-1/status", json={"status": "handed_back"}).status_code == 409
    assert client.post("/parts/BR-1/status", json={"status": "scrapped"}).status_code == 409
    assert client.post(
        "/parts/BR-1/components", json={"component_id": "BR-2"}
    ).status_code == 409  # composition change involving a mounted part

    # other instruments are unaffected
    assert client.post(
        "/parts/BR-2/place", json={"part_id": "BR-2", "slot_id": "V2-SLOT"}
    ).status_code < 400

    # after release the legacy entries work again
    clock.advance(minutes=60)
    post(client, f"/operations/{first['op_id']}/finish")
    post(client, f"/operations/{first['op_id']}/release")
    assert client.post(
        "/parts/BR-1/place", json={"part_id": "BR-1", "box_id": "STORAGE"}
    ).status_code < 400


def test_restore_execution_is_blocked_while_instrument_is_locked(env):
    client, clock = env
    make_shop(client)
    request = prepare_restore_request(client)

    _, first = started_order(client, clock, [op("a", 60, 0)], instrument="V1")
    post(client, f"/operations/{first['op_id']}/start")
    assert client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师"}
    ).status_code == 409

    clock.advance(minutes=60)
    post(client, f"/operations/{first['op_id']}/finish")
    post(client, f"/operations/{first['op_id']}/release")
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师"}
    )
    assert execution["status"] == "completed"


def test_instrument_lock_blocks_boxing_mounted_parts(env):
    client, clock = env
    make_shop(client)
    post(client, "/parts", {"id": "BR-1", "model": "bridge", "label": "琴桥"}, 201)
    post(client, "/parts/BR-1/place", {"part_id": "BR-1", "slot_id": "V1-SLOT"})
    _, first = started_order(client, clock, [op("a", 60, 0)], instrument="V1")
    post(client, f"/operations/{first['op_id']}/start")
    # removing a part from the locked instrument is also a composition change
    assert client.post(
        "/parts/BR-1/place", json={"part_id": "BR-1", "box_id": "STORAGE"}
    ).status_code == 409
    assert client.post("/parts/BR-1/status", json={"status": "handed_back"}).status_code == 409


# --------------------------------------------------------------------------
# concurrency
# --------------------------------------------------------------------------


def test_concurrent_confirms_for_the_same_capacity_exactly_one_wins(env):
    client, _ = env
    make_shop(client)
    order_a = make_order(client, "V1", [op("a", 240, 0)])
    order_b = make_order(client, "V2", [op("b", 240, 0)])
    # both groups preview fine before either confirms (previews hold nothing)
    plan_a = post(client, "/schedule/preview", {"order_ids": [order_a["id"]]})
    plan_b = post(client, "/schedule/preview", {"order_ids": [order_b["id"]]})
    assert plan_a["reservations"][0]["start"] == plan_b["reservations"][0]["start"]

    results: dict[str, int] = {}

    def confirm(name, order_id, plan):
        response = client.post(
            "/schedule/confirm",
            json={"order_ids": [order_id], "reservations": plan["reservations"]},
        )
        results[name] = response.status_code

    threads = [
        threading.Thread(target=confirm, args=("a", order_a["id"], plan_a)),
        threading.Thread(target=confirm, args=("b", order_b["id"], plan_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results.values()) == [200, 409]
    scheduled = get(client, "/operations", expect=200)
    active = [o for o in scheduled if o["status"] in ("scheduled", "blocked")]
    # exactly one group holds the slot; the loser kept no partial reservation
    assert len(active) == 1


def test_concurrent_start_and_legacy_write_keep_the_lock(env):
    client, clock = env
    make_shop(client)
    post(client, "/parts", {"id": "BR-1", "model": "bridge", "label": "琴桥"}, 201)
    order, first = started_order(client, clock, [op("a", 60, 0)], instrument="V1")
    op_id = first["op_id"]

    outcomes: dict[str, int] = {}

    def start():
        outcomes["start"] = client.post(f"/operations/{op_id}/start").status_code

    def place():
        outcomes["place"] = client.post(
            "/parts/BR-1/place", json={"part_id": "BR-1", "slot_id": "V1-SLOT"}
        ).status_code

    threads = [threading.Thread(target=start), threading.Thread(target=place)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # the start always wins the instrument; the placement may only succeed
    # if it ran strictly before the start committed
    assert outcomes["start"] == 200
    if outcomes["place"] < 400:
        # placement landed first: then the start must have seen a free
        # instrument, which is fine, but the lock must hold afterwards
        pass
    # a second placement attempt after the start must fail
    post(client, "/parts", {"id": "BR-2", "model": "bridge", "label": "b2"}, 201)
    assert client.post(
        "/parts/BR-2/place", json={"part_id": "BR-2", "slot_id": "V1-SLOT"}
    ).status_code == 409


# --------------------------------------------------------------------------
# persistence across restarts and old databases
# --------------------------------------------------------------------------


def test_restart_keeps_confirmed_facts(tmp_path):
    db_path = str(tmp_path / "restart.sqlite3")
    clock = FakeClock()
    app = create_app(db_path, clock=clock)
    with TestClient(app) as client:
        make_shop(client)
        order = make_order(client, "V1", [op("a", 60, 30)])
        plan = confirm_plan(client, [order["id"]])
        op_id = plan["reservations"][0]["op_id"]
        clock.set("2027-03-02T09:00:00+00:00")
        post(client, f"/operations/{op_id}/start")

    # reopen the same database: the run is still in flight
    app2 = create_app(db_path, clock=clock)
    with TestClient(app2) as client2:
        view = get(client2, f"/operations/{op_id}")
        assert view["status"] == "operating"
        assert view["run"]["actual_op_start"] == "2027-03-02T09:00+00:00"
        clock.advance(minutes=60)
        post(client2, f"/operations/{op_id}/finish")
        clock.advance(minutes=30)
        assert post(client2, f"/operations/{op_id}/release")["status"] == "completed"


def test_service_opens_a_previous_version_database(tmp_path):
    """A database written by the pre-scheduling schema still opens."""
    db_path = str(tmp_path / "old.sqlite3")
    old_schema = SCHEMA.split("CREATE TABLE IF NOT EXISTS craftsmen")[0]
    assert "operation_runs" not in old_schema
    conn = sqlite3.connect(db_path)
    conn.executescript(old_schema)
    conn.execute(
        "INSERT INTO instruments (id, label, created_at) VALUES ('V1', '旧琴', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO boxes (id, label, is_default, created_at) "
        "VALUES ('STORAGE', '盒', 1, '2026-01-01')"
    )
    conn.commit()
    conn.close()

    app = create_app(db_path, clock=FakeClock())
    with TestClient(app) as client:
        assert get(client, "/instruments/V1")["label"] == "旧琴"
        # the new scheduling tables exist and work on the old file
        post(client, "/craftsmen", {"id": "W1", "label": "张工", "skills": ["setup"]}, 201)
        post(client, "/craftsmen/W1/windows", WINDOW, 201)
        post(client, "/workstations", {"id": "B1", "label": "工位", "capabilities": ["bench"]}, 201)
        order = make_order(client, "V1", [op("a", 60, 0)])
        assert post(client, "/schedule/preview", {"order_ids": [order["id"]]})["feasible"]


# --------------------------------------------------------------------------
# queries
# --------------------------------------------------------------------------


def test_operation_listing_distinguishes_all_states(env):
    client, clock = env
    make_shop(client)
    order = make_order(
        client,
        "V1",
        [
            op("run", 60, 30),
            op("wait", 30, 0, requires=["run"]),
            op("free", 30, 0),
        ],
    )
    plan = confirm_plan(client, [order["id"]])
    ids = op_ids(get(client, f"/work-orders/{order['id']}"))
    clock.set("2027-03-02T09:00:00+00:00")
    post(client, f"/operations/{ids['run']}/start")
    post(client, f"/operations/{ids['free']}/cancel")

    by_status = {}
    for view in get(client, "/operations", expect=200):
        by_status.setdefault(view["status"], []).append(view["op_key"])
    assert by_status["operating"] == ["run"]
    assert "wait" in by_status["blocked"]  # dependency blocker is reported
    assert by_status["cancelled"] == ["free"]

    clock.advance(minutes=60)
    post(client, f"/operations/{ids['run']}/finish")
    assert get(client, f"/operations/{ids['run']}")["status"] == "resting"
    clock.advance(minutes=30)
    assert get(client, f"/operations/{ids['run']}")["status"] == "awaiting_release"
    filtered = get(client, "/operations?status=awaiting_release")
    assert [v["op_key"] for v in filtered] == ["run"]
    post(client, f"/operations/{ids['run']}/release")
    assert get(client, f"/operations/{ids['run']}")["status"] == "completed"
    by_instrument = get(client, "/operations?instrument_id=V1")
    assert len(by_instrument) == 3

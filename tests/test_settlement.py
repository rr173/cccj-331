"""End-to-end tests for settlement: client accounts, approved charges,
prepayments, reversals, settlement groups and vouchers."""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workshop.main import create_app  # noqa: E402

T0 = "2027-03-02T08:00:00+00:00"  # a Monday morning; "now" in most tests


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
# shop-floor helpers
# --------------------------------------------------------------------------

WINDOW = {"start": "2027-03-01T08:00:00+00:00", "end": "2027-03-09T18:00:00+00:00"}
EARLIEST = "2027-03-02T09:00:00+00:00"
DUE = "2027-03-06T18:00:00+00:00"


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


def op(key, op_minutes=60, rest_minutes=0, requires=None):
    return {
        "key": key,
        "skill": "setup",
        "capability": "bench",
        "op_minutes": op_minutes,
        "rest_minutes": rest_minutes,
        "requires": requires or [],
    }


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
    """Drive every operation of the order through start/finish/release."""
    order = get(client, f"/work-orders/{order_id}")
    ops = sorted(order["operations"], key=lambda o: o["reservation"]["op_start"])
    for operation in ops:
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


def op_ids(order):
    return {o["op_key"]: o["id"] for o in order["operations"]}


def make_account(client, label="委托人", account_id=None):
    body = {"label": label}
    if account_id is not None:
        body["id"] = account_id
    return post(client, "/client-accounts", body, 201)


def make_billing(client, order_id, account_id, charges, expect=201):
    """charges: {op_key: amount_cents}"""
    return post(
        client,
        f"/work-orders/{order_id}/billing",
        {
            "account_id": account_id,
            "charges": [
                {"op_key": key, "amount_cents": amount}
                for key, amount in charges.items()
            ],
        },
        expect,
    )


def submit_group(client, account_id, ids, group_id=None, expect=201):
    body = {"account_id": account_id, "op_ids": ids}
    if group_id is not None:
        body["id"] = group_id
    return post(client, "/settlement-groups", body, expect)


def group_of(view, group_id):
    return next(g for g in view["groups"] if g["id"] == group_id)


def payment_of(view, ref):
    return next(p for p in view["payments"] if p["ref"] == ref)


# --------------------------------------------------------------------------
# billing registration
# --------------------------------------------------------------------------


def test_billing_registration_once_and_idempotent(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_order(client, "V1", [op("a"), op("b")])

    billing = make_billing(client, order["id"], account["id"], {"a": 100, "b": 200})
    assert billing["account_id"] == account["id"]
    by_key = {c["op_key"]: c for c in billing["charges"]}
    assert by_key["a"]["amount_cents"] == 100
    assert by_key["b"]["amount_cents"] == 200
    assert by_key["a"]["settled"] is False
    assert by_key["a"]["group_id"] is None

    # identical replay returns the same record without changing anything
    replay = make_billing(client, order["id"], account["id"], {"a": 100, "b": 200}, expect=200)
    assert replay == billing
    # a different registration is rejected: billing is written once
    make_billing(client, order["id"], account["id"], {"a": 100, "b": 201}, expect=409)
    other = make_account(client, "别人")
    make_billing(client, order["id"], other["id"], {"a": 100, "b": 200}, expect=409)


def test_billing_validation(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_order(client, "V1", [op("a")])
    # unknown account / unknown order / unknown op key
    make_billing(client, order["id"], "NOPE", {"a": 100}, expect=404)
    make_billing(client, "WO-NOPE", account["id"], {"a": 100}, expect=404)
    make_billing(client, order["id"], account["id"], {"zzz": 100}, expect=409)
    # amounts must be positive integer cents
    response = client.post(
        f"/work-orders/{order['id']}/billing",
        json={"account_id": account["id"], "charges": [{"op_key": "a", "amount_cents": 0}]},
    )
    assert response.status_code == 422
    response = client.post(
        f"/work-orders/{order['id']}/billing",
        json={"account_id": account["id"], "charges": [{"op_key": "a", "amount_cents": -5}]},
    )
    assert response.status_code == 422
    response = client.post(
        f"/work-orders/{order['id']}/billing",
        json={"account_id": account["id"], "charges": [{"op_key": "a", "amount_cents": 10.5}]},
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------
# payments
# --------------------------------------------------------------------------


def test_payment_scopes_and_idempotent_references(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    other = make_account(client, "乙")
    order1 = make_order(client, "V1", [op("a")], order_id="WO-1")
    order2 = make_order(client, "V2", [op("b")], order_id="WO-2")
    order3 = make_order(client, "V1", [op("c")], order_id="WO-3")
    make_billing(client, order1["id"], account["id"], {"a": 100})
    make_billing(client, order2["id"], account["id"], {"b": 200})
    make_billing(client, order3["id"], other["id"], {"c": 300})

    # account-wide payment covers every order of the account
    general = post(
        client,
        "/payments",
        {"ref": "PAY-G", "account_id": account["id"], "amount_cents": 1000},
        201,
    )
    assert general["scope"] == "account"
    assert general["order_ids"] == []
    assert general["available_cents"] == 1000
    assert general["gap_cents"] == 0

    # restricted payment covers only the listed orders of the account
    dedicated = post(
        client,
        "/payments",
        {
            "ref": "PAY-D",
            "account_id": account["id"],
            "amount_cents": 500,
            "order_ids": [order1["id"]],
        },
        201,
    )
    assert dedicated["scope"] == "orders"
    assert dedicated["order_ids"] == [order1["id"]]

    # restricted payments must name orders of the same account
    post(
        client,
        "/payments",
        {
            "ref": "PAY-X1",
            "account_id": account["id"],
            "amount_cents": 10,
            "order_ids": [order3["id"]],
        },
        409,
    )
    # orders without billing cannot be named
    order4 = make_order(client, "V2", [op("d")], order_id="WO-4")
    post(
        client,
        "/payments",
        {
            "ref": "PAY-X2",
            "account_id": account["id"],
            "amount_cents": 10,
            "order_ids": [order4["id"]],
        },
        409,
    )
    # unknown account
    post(client, "/payments", {"ref": "PAY-X3", "account_id": "NOPE", "amount_cents": 10}, 404)

    # same reference + same content: no second deposit
    replay = post(
        client,
        "/payments",
        {"ref": "PAY-G", "account_id": account["id"], "amount_cents": 1000},
        200,
    )
    assert replay["ref"] == "PAY-G"
    view = get(client, f"/client-accounts/{account['id']}")
    assert view["totals"]["received_cents"] == 1500
    assert len(view["payments"]) == 2

    # same reference + different content: rejected
    post(
        client,
        "/payments",
        {"ref": "PAY-G", "account_id": account["id"], "amount_cents": 1001},
        409,
    )
    post(
        client,
        "/payments",
        {"ref": "PAY-D", "account_id": account["id"], "amount_cents": 500},
        409,
    )
    post(
        client,
        "/payments",
        {
            "ref": "PAY-D",
            "account_id": account["id"],
            "amount_cents": 500,
            "order_ids": [order2["id"]],
        },
        409,
    )


# --------------------------------------------------------------------------
# settlement requires actual release
# --------------------------------------------------------------------------


def test_only_explicit_release_counts_for_settlement(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_order(client, "V1", [op("a", 60, 30)])
    make_billing(client, order["id"], account["id"], {"a": 500})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    op_id = op_ids(get(client, f"/work-orders/{order['id']}"))["a"]

    # pending (not even scheduled): cannot settle
    response = submit_group(client, account["id"], [op_id], expect=409)
    assert response["error"] == "NOT_RELEASED"

    confirm_plan(client, [order["id"]])
    # scheduled: a reservation is not a release
    submit_group(client, account["id"], [op_id], expect=409)

    view = get(client, f"/operations/{op_id}")
    clock.move_to(view["reservation"]["op_start"])
    post(client, f"/operations/{op_id}/start")
    # operating: not released
    submit_group(client, account["id"], [op_id], expect=409)

    clock.advance(minutes=60)
    post(client, f"/operations/{op_id}/finish")
    # operation finished: still not a release
    submit_group(client, account["id"], [op_id], expect=409)

    clock.advance(minutes=30)
    # rest time elapsed on its own: still not a release
    submit_group(client, account["id"], [op_id], expect=409)

    post(client, f"/operations/{op_id}/release")
    group = submit_group(client, account["id"], [op_id], expect=201)
    assert group["status"] == "pending"
    assert group["funded"] is True
    assert group["total_cents"] == 500
    assert group["items"][0]["released_at"] is not None


def test_settlement_requires_approved_charge(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_released_order(client, clock, "V1", [op("a"), op("b")])
    make_billing(client, order["id"], account["id"], {"a": 100})
    ids = op_ids(order)
    # op b has no approved charge
    response = submit_group(client, account["id"], [ids["b"]], expect=409)
    assert "批准费用" in response["message"]
    submit_group(client, account["id"], [ids["a"], ids["b"]], expect=409)
    # unknown operation
    submit_group(client, account["id"], ["OP-NOPE"], expect=404)


# --------------------------------------------------------------------------
# group membership, withdrawal, confirmation
# --------------------------------------------------------------------------


def test_group_membership_withdraw_and_resubmit(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    make_billing(client, order1["id"], account["id"], {"a": 100})
    make_billing(client, order2["id"], account["id"], {"b": 200})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    ids = {**op_ids(order1), **op_ids(order2)}

    # a group may span work orders of the same account
    group1 = submit_group(client, account["id"], [ids["a"]], group_id="G1")
    assert group1["id"] == "G1"
    # the approved charge of an op belongs to at most one non-withdrawn group
    submit_group(client, account["id"], [ids["a"]], group_id="G2", expect=409)
    submit_group(client, account["id"], [ids["a"], ids["b"]], group_id="G2", expect=409)

    # withdrawing the pending group frees the operations for a new group
    withdrawn = post(client, "/settlement-groups/G1/withdraw")
    assert withdrawn["status"] == "withdrawn"
    assert withdrawn["withdrawn_at"] is not None
    # withdraw is idempotent
    post(client, "/settlement-groups/G1/withdraw")["status"] == "withdrawn"
    # a withdrawn group can never be confirmed
    post(client, "/settlement-groups/G1/confirm", expect=409)

    group2 = submit_group(client, account["id"], [ids["a"], ids["b"]], group_id="G2")
    assert group2["total_cents"] == 300
    assert group2["funded"] is True

    # confirming produces a voucher listing charges, release facts, payments
    voucher = post(client, "/settlement-groups/G2/confirm")
    assert voucher["group_id"] == "G2"
    assert voucher["total_cents"] == 300
    assert {i["op_key"] for i in voucher["items"]} == {"a", "b"}
    assert all(i["released_at"] for i in voucher["items"])
    assert voucher["payment_uses"] == [{"payment_ref": "PAY-1", "amount_cents": 300}]

    # re-confirming the same group does not charge twice
    again = post(client, "/settlement-groups/G2/confirm")
    assert again["id"] == voucher["id"]
    view = get(client, f"/client-accounts/{account['id']}")
    assert payment_of(view, "PAY-1")["settled_cents"] == 300
    assert len(view["vouchers"]) == 1

    # a confirmed group cannot be withdrawn; settled ops can never re-enter
    post(client, "/settlement-groups/G2/withdraw", expect=409)
    submit_group(client, account["id"], [ids["a"]], group_id="G3", expect=409)

    # confirmed voucher stays queryable
    fetched = get(client, f"/vouchers/{voucher['id']}")
    assert fetched["total_cents"] == 300
    group_view = get(client, "/settlement-groups/G2")
    assert group_view["status"] == "confirmed"
    assert group_view["voucher_id"] == voucher["id"]


def test_group_submit_idempotent_replay(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_released_order(client, clock, "V1", [op("a")])
    make_billing(client, order["id"], account["id"], {"a": 100})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 100}, 201)
    op_id = op_ids(order)["a"]

    first = submit_group(client, account["id"], [op_id], group_id="G1")
    replay = submit_group(client, account["id"], [op_id], group_id="G1", expect=200)
    assert replay["id"] == first["id"]
    # same id with different content is rejected
    submit_group(client, account["id"], [], group_id="G1", expect=422)
    other = make_released_order(client, clock, "V2", [op("b")])
    make_billing(client, other["id"], account["id"], {"b": 50})
    submit_group(
        client, account["id"], [op_id, op_ids(other)["b"]], group_id="G1", expect=409
    )
    view = get(client, f"/client-accounts/{account['id']}")
    assert len([g for g in view["groups"] if g["status"] == "pending"]) == 1


# --------------------------------------------------------------------------
# funding rule
# --------------------------------------------------------------------------


def test_funding_priority_skips_groups_that_do_not_fit(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    order3 = make_released_order(client, clock, "V1", [op("c")], order_id="WO-3")
    make_billing(client, order1["id"], account["id"], {"a": 600})
    make_billing(client, order2["id"], account["id"], {"b": 500})
    make_billing(client, order3["id"], account["id"], {"c": 400})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)

    g1 = submit_group(client, account["id"], [op_ids(order1)["a"]], group_id="G1")
    g2 = submit_group(client, account["id"], [op_ids(order2)["b"]], group_id="G2")
    g3 = submit_group(client, account["id"], [op_ids(order3)["c"]], group_id="G3")
    # older groups first: G1 (600) fits; G2 (500) does not fit together with
    # G1 and is skipped; G3 (400) still fits with G1
    assert (g1["funded"], g2["funded"], g3["funded"]) == (True, False, True)

    # only funded groups can be confirmed
    response = post(client, "/settlement-groups/G2/confirm", expect=409)
    assert response["error"] == "GROUP_NOT_FUNDED"

    voucher1 = post(client, "/settlement-groups/G1/confirm")
    assert voucher1["total_cents"] == 600
    # after G1 settled 600, G3 still fits in the remaining 400, G2 does not
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G2")["funded"] is False
    assert group_of(view, "G3")["funded"] is True
    voucher3 = post(client, "/settlement-groups/G3/confirm")
    assert voucher3["total_cents"] == 400

    # the skipped group waits without occupying funds; new money revives it
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G2")["funded"] is False
    post(client, "/payments", {"ref": "PAY-2", "account_id": account["id"], "amount_cents": 500}, 201)
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G2")["funded"] is True
    voucher2 = post(client, "/settlement-groups/G2/confirm")
    assert voucher2["payment_uses"] == [{"payment_ref": "PAY-2", "amount_cents": 500}]


def test_dedicated_money_can_replace_general_money(env):
    """The funding check must find the feasible arrangement, not a greedy
    one: G1 alone could eat the general note, but then G2 (which the
    dedicated note cannot cover) would be starved."""
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    make_billing(client, order1["id"], account["id"], {"a": 100})
    make_billing(client, order2["id"], account["id"], {"b": 50})
    post(client, "/payments", {"ref": "GEN", "account_id": account["id"], "amount_cents": 100}, 201)
    post(
        client,
        "/payments",
        {"ref": "DED", "account_id": account["id"], "amount_cents": 50,
         "order_ids": [order1["id"]]},
        201,
    )
    g1 = submit_group(client, account["id"], [op_ids(order1)["a"]], group_id="G1")
    g2 = submit_group(client, account["id"], [op_ids(order2)["b"]], group_id="G2")
    assert g1["funded"] is True and g2["funded"] is True

    # confirming G2 must spend general money (the dedicated note cannot
    # cover order2), leaving G1 coverable by dedicated + general
    voucher2 = post(client, "/settlement-groups/G2/confirm")
    assert voucher2["payment_uses"] == [{"payment_ref": "GEN", "amount_cents": 50}]
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G1")["funded"] is True
    voucher1 = post(client, "/settlement-groups/G1/confirm")
    assert voucher1["payment_uses"] == [
        {"payment_ref": "DED", "amount_cents": 50},
        {"payment_ref": "GEN", "amount_cents": 50},
    ]
    view = get(client, f"/client-accounts/{account['id']}")
    assert payment_of(view, "GEN")["settled_cents"] == 100
    assert payment_of(view, "DED")["settled_cents"] == 50


def test_confirm_with_explicit_allocation(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    make_billing(client, order1["id"], account["id"], {"a": 100})
    make_billing(client, order2["id"], account["id"], {"b": 50})
    post(client, "/payments", {"ref": "GEN", "account_id": account["id"], "amount_cents": 100}, 201)
    post(
        client,
        "/payments",
        {"ref": "DED", "account_id": account["id"], "amount_cents": 50,
         "order_ids": [order1["id"]]},
        201,
    )
    submit_group(client, account["id"], [op_ids(order1)["a"]], group_id="G1")
    submit_group(client, account["id"], [op_ids(order2)["b"]], group_id="G2")

    # an allocation that would starve the other funded group is rejected
    post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "GEN", "amount_cents": 100}]},
        409,
    )
    # sum must equal the group total
    post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "DED", "amount_cents": 40}]},
        409,
    )
    # a payment cannot be used beyond its availability
    post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "DED", "amount_cents": 60},
                         {"payment_ref": "GEN", "amount_cents": 40}]},
        409,
    )
    # unknown / foreign payment reference
    post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "NOPE", "amount_cents": 100}]},
        409,
    )
    # empty allocation list is invalid
    post(client, "/settlement-groups/G1/confirm", {"allocations": []}, 400)

    # a valid explicit allocation is honoured verbatim
    voucher = post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "DED", "amount_cents": 50},
                         {"payment_ref": "GEN", "amount_cents": 50}]},
    )
    assert voucher["payment_uses"] == [
        {"payment_ref": "DED", "amount_cents": 50},
        {"payment_ref": "GEN", "amount_cents": 50},
    ]
    # replaying the confirm with the same allocation returns the voucher
    again = post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "DED", "amount_cents": 50},
                         {"payment_ref": "GEN", "amount_cents": 50}]},
    )
    assert again["id"] == voucher["id"]
    # replaying with a different allocation is rejected, no second charge
    post(
        client,
        "/settlement-groups/G1/confirm",
        {"allocations": [{"payment_ref": "GEN", "amount_cents": 100}]},
        409,
    )
    view = get(client, f"/client-accounts/{account['id']}")
    assert payment_of(view, "GEN")["settled_cents"] == 50
    # the other funded group is still fully honourable
    assert group_of(view, "G2")["funded"] is True
    voucher2 = post(client, "/settlement-groups/G2/confirm")
    assert voucher2["payment_uses"] == [{"payment_ref": "GEN", "amount_cents": 50}]


# --------------------------------------------------------------------------
# reversals and gaps
# --------------------------------------------------------------------------


def test_reversals_accumulate_create_gap_and_are_capped(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_released_order(client, clock, "V1", [op("a")])
    make_billing(client, order["id"], account["id"], {"a": 600})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    submit_group(client, account["id"], [op_ids(order)["a"]], group_id="G1")
    voucher = post(client, "/settlement-groups/G1/confirm")
    assert voucher["payment_uses"] == [{"payment_ref": "PAY-1", "amount_cents": 600}]

    # a valid reversal is booked even though it breaks the earlier promise
    payment = post(
        client, "/payments/PAY-1/reversals", {"ref": "REV-1", "amount_cents": 500}, 201
    )
    assert payment["reversed_cents"] == 500
    assert payment["net_cents"] == 500
    assert payment["settled_cents"] == 600
    # net below the settled amount: the difference is a gap on THIS payment
    assert payment["gap_cents"] == 100
    assert payment["available_cents"] == 0

    # cumulative reversals may not exceed the original deposit
    post(client, "/payments/PAY-1/reversals", {"ref": "REV-2", "amount_cents": 600}, 409)
    payment = post(
        client, "/payments/PAY-1/reversals", {"ref": "REV-2", "amount_cents": 500}, 201
    )
    assert payment["reversed_cents"] == 1000
    assert payment["net_cents"] == 0
    assert payment["gap_cents"] == 600

    # reversal references are idempotent too
    same = post(
        client, "/payments/PAY-1/reversals", {"ref": "REV-1", "amount_cents": 500}, 200
    )
    assert same["reversed_cents"] == 1000
    post(client, "/payments/PAY-1/reversals", {"ref": "REV-1", "amount_cents": 400}, 409)
    post(client, "/payments/NOPE/reversals", {"ref": "REV-9", "amount_cents": 1}, 404)

    # the gap stays on the original payment; the voucher is never rewritten
    fetched = get(client, f"/vouchers/{voucher['id']}")
    assert fetched["payment_uses"] == [{"payment_ref": "PAY-1", "amount_cents": 600}]
    assert fetched["total_cents"] == 600
    # fresh money is a new payment and does not absorb the old gap
    post(client, "/payments", {"ref": "PAY-2", "account_id": account["id"], "amount_cents": 700}, 201)
    view = get(client, f"/client-accounts/{account['id']}")
    assert payment_of(view, "PAY-1")["gap_cents"] == 600
    assert payment_of(view, "PAY-2")["available_cents"] == 700
    assert view["totals"]["gap_cents"] == 600


def test_reversal_changes_which_groups_are_funded(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    make_billing(client, order1["id"], account["id"], {"a": 600})
    make_billing(client, order2["id"], account["id"], {"b": 400})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    submit_group(client, account["id"], [op_ids(order1)["a"]], group_id="G1")
    submit_group(client, account["id"], [op_ids(order2)["b"]], group_id="G2")
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G1")["funded"] is True
    assert group_of(view, "G2")["funded"] is True

    post(client, "/payments/PAY-1/reversals", {"ref": "REV-1", "amount_cents": 400}, 201)
    view = get(client, f"/client-accounts/{account['id']}")
    assert group_of(view, "G1")["funded"] is True   # 600 <= 600
    assert group_of(view, "G2")["funded"] is False  # 600 + 400 > 600

    post(client, "/payments/PAY-1/reversals", {"ref": "REV-2", "amount_cents": 200}, 201)
    view = get(client, f"/client-accounts/{account['id']}")
    # only 400 left: the older G1 no longer fits, the later G2 does
    assert group_of(view, "G1")["funded"] is False
    assert group_of(view, "G2")["funded"] is True
    post(client, "/settlement-groups/G1/confirm", expect=409)
    voucher2 = post(client, "/settlement-groups/G2/confirm")
    assert voucher2["total_cents"] == 400


# --------------------------------------------------------------------------
# cross-account isolation
# --------------------------------------------------------------------------


def test_accounts_do_not_mix(env):
    client, clock = env
    make_shop(client)
    account_a = make_account(client, "甲")
    account_b = make_account(client, "乙")
    order1 = make_released_order(client, clock, "V1", [op("a")], order_id="WO-1")
    order2 = make_released_order(client, clock, "V2", [op("b")], order_id="WO-2")
    make_billing(client, order1["id"], account_a["id"], {"a": 100})
    make_billing(client, order2["id"], account_b["id"], {"b": 200})
    post(client, "/payments", {"ref": "PAY-A", "account_id": account_a["id"], "amount_cents": 1000}, 201)

    # an op's approved charge cannot join another account's group
    submit_group(client, account_b["id"], [op_ids(order1)["a"]], expect=409)
    submit_group(
        client, account_a["id"], [op_ids(order1)["a"], op_ids(order2)["b"]], expect=409
    )
    # account B has no money: its group waits unfunded
    group_b = submit_group(client, account_b["id"], [op_ids(order2)["b"]], group_id="GB")
    assert group_b["funded"] is False
    post(client, "/settlement-groups/GB/confirm", expect=409)
    # account A settles its own
    group_a = submit_group(client, account_a["id"], [op_ids(order1)["a"]], group_id="GA")
    assert group_a["funded"] is True
    post(client, "/settlement-groups/GA/confirm")
    view_b = get(client, f"/client-accounts/{account_b['id']}")
    assert view_b["totals"]["available_cents"] == 0


# --------------------------------------------------------------------------
# concurrency and restart
# --------------------------------------------------------------------------


def test_concurrent_submits_and_confirms_are_serialized(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_released_order(client, clock, "V1", [op("a")])
    make_billing(client, order["id"], account["id"], {"a": 600})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    op_id = op_ids(order)["a"]

    # racing groups for the same approved charge: exactly one wins
    submit_results: dict[str, int] = {}

    def submit(name):
        submit_results[name] = client.post(
            "/settlement-groups",
            json={"id": name, "account_id": account["id"], "op_ids": [op_id]},
        ).status_code

    threads = [threading.Thread(target=submit, args=(f"G{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(submit_results.values()) == [201, 409, 409, 409]

    # racing confirms of the winning group: one voucher, one charge
    winner = next(name for name, code in submit_results.items() if code == 201)
    confirm_results: list[int] = []

    def confirm():
        confirm_results.append(
            client.post(f"/settlement-groups/{winner}/confirm", json={}).status_code
        )

    threads = [threading.Thread(target=confirm) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert confirm_results == [200, 200, 200]
    view = get(client, f"/client-accounts/{account['id']}")
    assert len(view["vouchers"]) == 1
    assert payment_of(view, "PAY-1")["settled_cents"] == 600


def test_concurrent_confirm_and_reversal_keep_a_coherent_state(env):
    client, clock = env
    make_shop(client)
    account = make_account(client)
    order = make_released_order(client, clock, "V1", [op("a")])
    make_billing(client, order["id"], account["id"], {"a": 600})
    post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
    submit_group(client, account["id"], [op_ids(order)["a"]], group_id="G1")

    outcomes: dict[str, int] = {}

    def confirm():
        outcomes["confirm"] = client.post("/settlement-groups/G1/confirm", json={}).status_code

    def reverse():
        outcomes["reverse"] = client.post(
            "/payments/PAY-1/reversals", json={"ref": "REV-1", "amount_cents": 500}
        ).status_code

    threads = [threading.Thread(target=confirm), threading.Thread(target=reverse)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # the reversal always applies; the confirm is only valid if it landed
    # first — either serial order must leave a coherent state
    assert outcomes["reverse"] == 201
    view = get(client, f"/client-accounts/{account['id']}")
    payment = payment_of(view, "PAY-1")
    assert payment["reversed_cents"] == 500
    if outcomes["confirm"] == 200:
        # confirm landed first: the reversal then bites into settled money
        assert payment["settled_cents"] == 600
        assert payment["gap_cents"] == 100
        assert len(view["vouchers"]) == 1
    else:
        # reversal landed first: the group was no longer fundable
        assert outcomes["confirm"] == 409
        assert payment["settled_cents"] == 0
        assert payment["available_cents"] == 500
        assert view["vouchers"] == []


def test_restart_keeps_settlement_facts(tmp_path):
    db_path = str(tmp_path / "restart.sqlite3")
    clock = FakeClock()
    app = create_app(db_path, clock=clock)
    with TestClient(app) as client:
        make_shop(client)
        account = make_account(client)
        order = make_released_order(client, clock, "V1", [op("a"), op("b")])
        make_billing(client, order["id"], account["id"], {"a": 600, "b": 400})
        post(client, "/payments", {"ref": "PAY-1", "account_id": account["id"], "amount_cents": 1000}, 201)
        ids = op_ids(order)
        submit_group(client, account["id"], [ids["a"]], group_id="G1")
        submit_group(client, account["id"], [ids["b"]], group_id="G2")
        voucher = post(client, "/settlement-groups/G1/confirm")
        post(client, "/payments/PAY-1/reversals", {"ref": "REV-1", "amount_cents": 500}, 201)
        before = get(client, f"/client-accounts/{account['id']}")
        voucher_id = voucher["id"]

    # a brand-new service object on the same database file continues
    app2 = create_app(db_path, clock=clock)
    with TestClient(app2) as client2:
        after = get(client2, f"/client-accounts/{account['id']}")
        assert after == before
        payment = payment_of(after, "PAY-1")
        assert payment["gap_cents"] == 100
        assert payment["settled_cents"] == 600
        assert group_of(after, "G1")["status"] == "confirmed"
        # G2 was fundable before the reversal; now only 0 is left
        assert group_of(after, "G2")["funded"] is False
        assert get(client2, f"/vouchers/{voucher_id}")["total_cents"] == 600
        # and the service keeps working: new money revives G2
        post(client2, "/payments", {"ref": "PAY-2", "account_id": account["id"], "amount_cents": 400}, 201)
        assert get(client2, "/settlement-groups/G2")["funded"] is True
        post(client2, "/settlement-groups/G2/confirm")
        final = get(client2, f"/client-accounts/{account['id']}")
        assert len(final["vouchers"]) == 2

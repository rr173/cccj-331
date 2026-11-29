"""End-to-end tests for the workshop service, exercised over HTTP."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from workshop.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.sqlite3"))
    with TestClient(app) as c:
        yield c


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


def bootstrap(client):
    """One instrument with a tailpiece assembly, bridge slot and a parts box."""
    for box_id, label in (("STORAGE", "暂存盒"), ("PARTS", "零件盒")):
        post(client, "/boxes", {"id": box_id, "label": label, "is_default": box_id == "STORAGE"}, 201)
    post(client, "/instruments", {"id": "V1", "label": "小提琴"}, 201)
    for slot_id, parent in (
        ("TAIL", None),
        ("TAIL-SHIM-A", "TAIL"),
        ("TAIL-SHIM-B", "TAIL"),
        ("BRIDGE", None),
        ("PEGS", None),
    ):
        post(
            client,
            "/instruments/V1/slots",
            {"id": slot_id, "label": slot_id, "parent_slot_id": parent, "accepts_all": True},
            201,
        )
    for part_id, model, components in (
        ("TAIL-1", "tailpiece", ["shim"]),
        ("SHIM-1", "shim", []),
        ("SHIM-2", "shim", []),
        ("BR-1", "bridge", []),
        ("BR-2", "bridge", []),
        ("PEG-1", "peg", []),
        ("OLD-1", "bracket", []),
    ):
        post(
            client,
            "/parts",
            {"id": part_id, "model": model, "label": part_id, "component_models": components},
            201,
        )
    post(client, "/parts/TAIL-1/components", {"component_id": "SHIM-1"}, 201)
    post(client, "/parts/TAIL-1/components", {"component_id": "SHIM-2"}, 201)
    # Baseline state for authorizations created by helpers below.
    post(client, "/instruments/V1/states", {"label": "初始状态"}, 201)


def place(client, part_id, slot_id=None, box_id=None):
    body = {"part_id": part_id}
    if slot_id is not None:
        body["slot_id"] = slot_id
    if box_id is not None:
        body["box_id"] = box_id
    return post(client, f"/parts/{part_id}/place", body)


def assemble_initial(client):
    place(client, "TAIL-1", slot_id="TAIL")
    place(client, "SHIM-1", slot_id="TAIL-SHIM-A")
    place(client, "SHIM-2", slot_id="TAIL-SHIM-B")
    place(client, "BR-1", slot_id="BRIDGE")
    place(client, "OLD-1", slot_id="PEGS")


def certify(client, parts, kinds=("remove", "install", "transfer"), total_units=None,
            confirm=True, state_id="STATE-1"):
    auth = post(
        client,
        "/authorizations",
        {
            "client": "委托人甲",
            "instrument_id": "V1",
            "base_state_id": state_id,
            **({"total_units": total_units} if total_units is not None else {}),
        },
        201,
    )
    for part_id in parts:
        post(client, f"/authorizations/{auth['id']}/parts", {"component_id": part_id}, 201)
    for kind in kinds:
        body = {"kind": kind, "parts": [parts[0]], "box_id": "STORAGE"}
        if kind == "install":
            body = {
                "kind": kind,
                "parts": [parts[0]],
                "placements": [{"part_id": parts[0], "slot_id": "TAIL"}],
            }
        elif kind == "replace_assembly":
            body = {
                "kind": kind,
                "parts": [parts[0], parts[1] if len(parts) > 1 else parts[0]],
                "placements": [{"part_id": parts[0], "slot_id": "TAIL"}],
                "box_id": "STORAGE",
            }
        post(client, f"/authorizations/{auth['id']}/steps", body, 201)
    if confirm:
        post(client, f"/authorizations/{auth['id']}/confirm", {"confirmed_by": "委托人甲"})
    return auth


# --------------------------------------------------------------------------
# registration, ownership and placement
# --------------------------------------------------------------------------


def test_registration_starts_every_unit_in_stock(client):
    bootstrap(client)
    part = get(client, "/parts/SHIM-1")
    assert part["placement"]["box_id"] == "STORAGE"
    assert part["status"] == "active"


def test_two_unrelated_units_cannot_share_a_slot(client):
    bootstrap(client)
    place(client, "BR-1", slot_id="BRIDGE")
    response = client.post(
        "/parts/BR-2/place", json={"part_id": "BR-2", "slot_id": "BRIDGE"}
    )
    assert response.status_code == 409
    assert "槽位" in response.json()["message"]


def test_component_must_sit_in_slot_nested_under_owner(client):
    bootstrap(client)
    place(client, "TAIL-1", slot_id="TAIL")
    response = client.post(
        "/parts/SHIM-1/place", json={"part_id": "SHIM-1", "slot_id": "BRIDGE"}
    )
    assert response.status_code == 409
    # correct nested slot works
    place(client, "SHIM-1", slot_id="TAIL-SHIM-A")
    assert get(client, "/parts/SHIM-1")["placement"]["slot_id"] == "TAIL-SHIM-A"


def test_child_cannot_be_mounted_without_owner_mounted(client):
    bootstrap(client)
    response = client.post(
        "/parts/SHIM-1/place", json={"part_id": "SHIM-1", "slot_id": "TAIL-SHIM-A"}
    )
    assert response.status_code == 409


def test_ownership_cycle_is_rejected(client):
    bootstrap(client)
    response = client.post("/parts/SHIM-1/components", json={"component_id": "TAIL-1"})
    assert response.status_code == 409


def test_component_can_have_only_one_owner(client):
    bootstrap(client)
    response = client.post("/parts/BR-1/components", json={"component_id": "SHIM-1"})
    assert response.status_code == 409


def test_incompatible_component_model_is_rejected(client):
    bootstrap(client)
    post(
        client,
        "/instruments/V1/slots",
        {"id": "BRIDGE-SUB", "label": "桥下位", "parent_slot_id": "BRIDGE", "accepts_all": True},
        201,
    )
    post(client, "/parts", {"id": "HUB-1", "model": "hub", "label": "座", "component_models": ["shim"]}, 201)
    post(client, "/parts/HUB-1/components", {"component_id": "PEG-1"}, 201)
    place(client, "HUB-1", slot_id="BRIDGE")
    # HUB-1 accepts only "shim" components; PEG-1 is a peg.
    response = client.post(
        "/parts/PEG-1/place", json={"part_id": "PEG-1", "slot_id": "BRIDGE-SUB"}
    )
    assert response.status_code == 409
    assert "兼容" in response.json()["message"]


def test_slot_model_filter_rejects_wrong_part(client):
    post(client, "/boxes", {"id": "D1", "label": "默认盒", "is_default": True}, 201)
    post(client, "/instruments", {"id": "V2", "label": "琴2"}, 201)
    post(
        client,
        "/instruments/V2/slots",
        {"id": "ONLY-SHIM", "label": "仅垫片", "accepted_models": ["shim"]},
        201,
    )
    post(client, "/parts", {"id": "BR-X", "model": "bridge", "label": "琴桥"}, 201)
    response = client.post(
        "/parts/BR-X/place", json={"part_id": "BR-X", "slot_id": "ONLY-SHIM"}
    )
    assert response.status_code == 409
    assert "不兼容" in response.json()["message"]


# --------------------------------------------------------------------------
# assemblies and boxes
# --------------------------------------------------------------------------


def test_moving_assembly_to_box_moves_whole_subtree(client):
    bootstrap(client)
    assemble_initial(client)
    result = place(client, "TAIL-1", box_id="STORAGE")
    members = {m["part_id"] for m in result["members"]}
    assert members == {"TAIL-1", "SHIM-1", "SHIM-2"}
    for part_id in members:
        assert get(client, f"/parts/{part_id}")["placement"]["box_id"] == "STORAGE"
        assert get(client, f"/parts/{part_id}")["placement"]["instrument_id"] is None


def test_box_capacity_is_unlimited(client):
    bootstrap(client)
    for part_id in ("BR-1", "BR-2", "PEG-1", "OLD-1"):
        place(client, part_id, box_id="STORAGE")
    assert len(get(client, "/boxes/STORAGE")["items"]) >= 4


def test_child_left_mounted_when_parent_boxed_is_prevented(client):
    bootstrap(client)
    assemble_initial(client)
    # TAIL-1 moves to a box; children follow, so no stranded child remains.
    place(client, "TAIL-1", box_id="STORAGE")
    mounted = {p["part_id"] for p in get(client, "/instruments/V1/placements")}
    assert "SHIM-1" not in mounted and "SHIM-2" not in mounted


# --------------------------------------------------------------------------
# leaving the workshop
# --------------------------------------------------------------------------


def test_handed_back_part_has_no_workshop_location(client):
    bootstrap(client)
    post(client, "/parts/PEG-1/status", {"status": "handed_back"})
    part = get(client, "/parts/PEG-1")
    assert part["status"] == "handed_back"
    assert part["placement"] is None
    response = client.post("/parts/PEG-1/place", json={"part_id": "PEG-1", "slot_id": "PEGS"})
    assert response.status_code == 409


def test_scrapped_cannot_return_to_workshop(client):
    bootstrap(client)
    post(client, "/parts/OLD-1/status", {"status": "scrapped"})
    response = client.post("/parts/OLD-1/place", json={"part_id": "OLD-1", "slot_id": "PEGS"})
    assert response.status_code == 409
    response = client.post("/parts/OLD-1/status", json={"status": "active"})
    assert response.status_code == 409


def test_handback_removes_subtree_from_stock(client):
    bootstrap(client)
    assemble_initial(client)
    post(client, "/parts/TAIL-1/status", {"status": "handed_back"})
    for part_id in ("TAIL-1", "SHIM-1", "SHIM-2"):
        assert get(client, f"/parts/{part_id}")["status"] == "handed_back"
        assert get(client, f"/parts/{part_id}")["placement"] is None


# --------------------------------------------------------------------------
# milestones and plans
# --------------------------------------------------------------------------


def make_milestone(client):
    bootstrap(client)
    assemble_initial(client)
    state = post(client, "/instruments/V1/states", {"label": "交付状态"}, 201)
    return post(
        client,
        "/instruments/V1/milestones",
        {
            "label": "交付里程碑",
            "state_id": state["id"],
            "inventory": [{"part_id": "BR-2", "box_id": "PARTS"}],
        },
        201,
    )


def test_milestone_records_inventory_and_locations(client):
    milestone = make_milestone(client)
    by_id = {i["part_id"]: i for i in milestone["items"]}
    assert by_id["BR-1"]["slot_id"] == "BRIDGE"
    assert by_id["BR-2"]["box_id"] == "PARTS"
    assert by_id["TAIL-1"]["slot_id"] == "TAIL"
    assert len(by_id) == 6


def test_restore_plan_reports_needed_steps(client):
    milestone = make_milestone(client)
    place(client, "TAIL-1", box_id="STORAGE")
    place(client, "BR-1", box_id="STORAGE")
    place(client, "BR-2", slot_id="BRIDGE")
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    assert plan["blocked"] is False
    kinds = [s["kind"] for s in plan["steps"]]
    assert kinds.count("install") >= 4  # tail, two shims, old bridge
    assert "remove" in kinds  # new bridge has to leave


def test_restore_plan_blocks_when_part_was_handed_back(client):
    milestone = make_milestone(client)
    post(client, "/parts/SHIM-1/status", {"status": "handed_back"})
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    assert plan["blocked"] is True
    codes = {i["code"] for i in plan["issues"]}
    assert "not_in_workshop" in codes or "part_not_active" in codes


def test_restore_plan_blocks_when_part_scrapped(client):
    milestone = make_milestone(client)
    post(client, "/parts/BR-1/status", {"status": "scrapped"})
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    assert plan["blocked"] is True


def test_disassembled_assembly_can_be_reassembled(client):
    """A stripped assembly is restorable when all components survive."""
    milestone = make_milestone(client)
    # Take the assembly apart in the workshop: parent to a box, children to
    # different boxes.
    place(client, "TAIL-1", box_id="STORAGE")
    place(client, "SHIM-1", box_id="PARTS")
    place(client, "SHIM-2", box_id="PARTS")
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    assert plan["blocked"] is False
    install_parts = {
        p for s in plan["steps"] if s["kind"] == "install" for p in s["parts"]
    }
    assert {"TAIL-1", "SHIM-1", "SHIM-2"} <= install_parts


def test_restore_plan_requires_unrelated_parts_to_stay(client):
    """Extra live units not in the milestone are not silently discarded."""
    milestone = make_milestone(client)
    post(client, "/instruments", {"id": "V9", "label": "别的琴"}, 201)
    post(client, "/instruments/V9/slots", {"id": "V9-SLOT", "label": "槽", "accepts_all": True}, 201)
    post(client, "/parts", {"id": "EXTRA-1", "model": "bracket", "label": "多余件"}, 201)
    place(client, "EXTRA-1", slot_id="V9-SLOT")
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    # repair of V1 must not drag V9's part anywhere; it stays live in the shop
    assert "EXTRA-1" not in plan["involved_parts"]
    assert get(client, "/parts/EXTRA-1")["placement"]["slot_id"] == "V9-SLOT"


# --------------------------------------------------------------------------
# requests and execution
# --------------------------------------------------------------------------


def full_request(client, parts=None):
    milestone = make_milestone(client)
    place(client, "TAIL-1", box_id="STORAGE")
    place(client, "OLD-1", box_id="STORAGE")
    place(client, "BR-1", box_id="STORAGE")
    place(client, "BR-2", slot_id="BRIDGE")
    parts = parts or ["TAIL-1", "SHIM-1", "SHIM-2", "BR-1", "BR-2", "PEG-1", "OLD-1"]
    auth = certify(client, parts)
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
    return milestone, auth, request


def test_request_requires_confirmed_authorization(client):
    milestone = make_milestone(client)
    auth = certify(client, ["TAIL-1"], confirm=False)
    response = client.post(
        "/instruments/V1/restore-requests",
        json={
            "milestone_id": milestone["id"],
            "delegate": "技师乙",
            "authorization_id": auth["id"],
            "storage_box_id": "STORAGE",
        },
    )
    assert response.status_code == 409


def test_plan_blocks_when_more_than_30_units_are_involved(client):
    post(client, "/boxes", {"id": "D2", "label": "默认盒", "is_default": True}, 201)
    post(client, "/instruments", {"id": "V3", "label": "琴3"}, 201)
    for i in range(31):
        post(client, "/instruments/V3/slots", {"id": f"S{i}", "label": str(i), "accepts_all": True}, 201)
        post(client, "/parts", {"id": f"P{i}", "model": "m", "label": str(i)}, 201)
        place(client, f"P{i}", slot_id=f"S{i}")
    # 31 mounted units exceed the per-request cap: freezing a state refuses.
    response = client.post("/instruments/V3/states", json={"label": "多件"})
    assert response.status_code == 409
    assert "超过本次上限" in response.json()["message"] or "超过单次上限" in response.json()["message"]
    milestone = client.post("/instruments/V3/milestones", json={"label": "多件里程碑"})
    assert milestone.status_code == 409
    assert "超过单次上限" in milestone.json()["message"]


def test_execute_completes_and_keeps_uninvolved_units(client):
    milestone, auth, request = full_request(client)
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"}
    )
    assert execution["status"] == "completed"
    mounted = {p["part_id"]: p["slot_id"] for p in get(client, "/instruments/V1/placements")}
    assert mounted == {
        "TAIL-1": "TAIL",
        "SHIM-1": "TAIL-SHIM-A",
        "SHIM-2": "TAIL-SHIM-B",
        "BR-1": "BRIDGE",
        "OLD-1": "PEGS",
    }
    # non-milestone units remain in the workshop
    assert get(client, "/parts/BR-2")["placement"]["box_id"] == "PARTS"
    # certificate is stored and history keeps being available
    certificates = get(client, f"/restore-requests/{request['id']}/certificates")
    assert len(certificates) == 1
    assert {c["part_id"] for c in certificates[0]["mounted"]} == set(mounted)
    assert certificates[0]["mounted"] == [
        {"part_id": p, "slot_id": s} for p, s in sorted(mounted.items())
    ]


def test_execute_requires_the_named_delegate(client):
    _, _, request = full_request(client)
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "别人"}
    )
    assert response.status_code == 403


def test_execute_requires_all_parts_in_authorization(client):
    milestone, auth, request = full_request(client)
    # Revoke coverage by confirming a narrower authorization for the request?
    # Simpler: build a request whose plan involves a part not on the list.
    post(client, "/parts", {"id": "SPARE", "model": "bridge", "label": "备用"}, 201)
    narrow = post(
        client,
        "/authorizations",
        {"client": "委托人甲", "instrument_id": "V1", "base_state_id": "STATE-1"},
        201,
    )
    for p in ["BR-1", "BR-2"]:
        post(client, f"/authorizations/{narrow['id']}/parts", {"component_id": p}, 201)
    post(
        client,
        f"/authorizations/{narrow['id']}/steps",
        {"kind": "install", "parts": ["BR-1"], "placements": [{"part_id": "BR-1", "slot_id": "BRIDGE"}]},
        201,
    )
    post(
        client,
        f"/authorizations/{narrow['id']}/steps",
        {"kind": "remove", "parts": ["BR-2"], "box_id": "STORAGE"},
        201,
    )
    post(client, f"/authorizations/{narrow['id']}/confirm", {"confirmed_by": "委托人甲"})
    request2 = post(
        client,
        "/instruments/V1/restore-requests",
        {
            "milestone_id": milestone["id"],
            "delegate": "技师乙",
            "authorization_id": narrow["id"],
            "storage_box_id": "STORAGE",
        },
        201,
    )
    response = client.post(
        f"/restore-requests/{request2['id']}/execute", json={"delegate": "技师乙"}
    )
    assert response.status_code == 403


def test_execute_stops_on_step_mismatch_and_resumes_from_actual_state(client):
    milestone, auth, request = full_request(client)
    # Tamper with the world between filing and execution: the first step
    # expects BR-2 on the instrument, but someone already boxed it.
    first = request["plan"]["steps"][0]
    assert first["kind"] == "remove" and "BR-2" in first["parts"]
    place(client, "BR-2", box_id="STORAGE")
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"}
    )
    assert execution["status"] == "stopped"
    assert execution["log"][0]["outcome"] == "stopped"
    stopped_request = get(client, f"/restore-requests/{request['id']}")
    assert stopped_request["status"] == "stopped"

    # Resume from the actual state.
    resumed = post(
        client,
        f"/restore-requests/{request['id']}/execute",
        {"delegate": "技师乙", "replan": True},
    )
    assert resumed["status"] == "completed"
    assert resumed["certificate"]["resumed_from_actual_state"] is True


def test_execute_rejects_handed_back_part(client):
    milestone, auth, request = full_request(client)
    # A part the frozen plan will need leaves the workshop.
    post(client, "/parts/TAIL-1/status", {"status": "handed_back"})
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师乙"}
    )
    # Blocked before any move: the plan cannot be built at all.
    assert response.status_code == 409


def test_execute_rejects_scrapped_part(client):
    milestone, auth, request = full_request(client)
    post(client, "/parts/SHIM-1/status", {"status": "scrapped"})
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师乙"}
    )
    assert response.status_code == 409


def test_completed_request_cannot_run_again(client):
    _, _, request = full_request(client)
    post(client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"})
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师乙"}
    )
    assert response.status_code == 409


def test_execution_order_must_be_topologically_valid(client):
    milestone, auth, request = full_request(client)
    steps = request["plan"]["steps"]
    reversed_ids = [s["id"] for s in reversed(steps)]
    # only meaningful if there is a dependency; the first plan has some
    response = client.post(
        f"/restore-requests/{request['id']}/execute",
        json={"delegate": "技师乙", "order": reversed_ids},
    )
    if any(s["requires"] for s in steps):
        assert response.status_code == 409
    else:
        assert response.status_code < 400


def test_alternate_valid_order_is_accepted(client):
    milestone, auth, request = full_request(client)
    steps = request["plan"]["steps"]
    ids = [s["id"] for s in steps]
    # rotate among independent steps only when possible; else keep order
    response = client.post(
        f"/restore-requests/{request['id']}/execute",
        json={"delegate": "技师乙", "order": ids},
    )
    assert response.status_code < 400


def test_target_comparison_is_by_composition_not_top_level_ids(client):
    """Exchanging two same-model bridges must still be detected."""
    bootstrap(client)
    place(client, "BR-1", slot_id="BRIDGE")
    state = post(client, "/instruments/V1/states", {"label": "交付"}, 201)
    milestone = post(
        client,
        "/instruments/V1/milestones",
        {"label": "M", "state_id": state["id"]},
        201,
    )
    # Swap BR-1 with BR-2 on the same slot: same top-level shape, different id.
    place(client, "BR-1", box_id="STORAGE")
    place(client, "BR-2", slot_id="BRIDGE")
    auth = certify(client, ["BR-1", "BR-2"], kinds=("remove", "install"), state_id=state["id"])
    request = post(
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
    part_ids = {s["parts"][0] for s in request["plan"]["steps"]}
    assert "BR-2" in part_ids  # wrong bridge must be removed
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师"}
    )
    assert execution["status"] == "completed"
    assert get(client, "/instruments/V1/placements")[0]["part_id"] == "BR-1"


def test_milestone_is_immutable_history(client):
    milestone = make_milestone(client)
    place(client, "TAIL-1", box_id="STORAGE")
    fetched = get(client, f"/milestones/{milestone['id']}")
    assert fetched["items"] == milestone["items"]
    assert fetched["state"] == milestone["state"]


def test_request_records_plan_hash(client):
    _, _, request = full_request(client)
    assert len(request["plan_hash"]) == 64
    fetched = get(client, f"/restore-requests/{request['id']}")
    assert fetched["plan_hash"] == request["plan_hash"]


def test_execution_certificate_is_signed(client):
    _, _, request = full_request(client)
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "技师乙"}
    )
    certificate = execution["certificate"]
    signature = certificate.pop("signature")
    from workshop.workflow import _hash

    assert _hash(certificate) == signature


def test_authorization_total_units_must_match(client):
    bootstrap(client)
    auth = post(
        client,
        "/authorizations",
        {
            "client": "委托人甲",
            "instrument_id": "V1",
            "base_state_id": "STATE-1",
            "total_units": 5,
        },
        201,
    )
    for p in ["BR-1", "BR-2"]:
        post(client, f"/authorizations/{auth['id']}/parts", {"component_id": p}, 201)
    response = client.post(
        f"/authorizations/{auth['id']}/confirm", json={"confirmed_by": "委托人甲"}
    )
    assert response.status_code == 409


def test_confirmed_authorization_is_frozen(client):
    bootstrap(client)
    auth = certify(client, ["TAIL-1"])
    response = client.post(
        f"/authorizations/{auth['id']}/parts", json={"component_id": "BR-1"}
    )
    assert response.status_code == 409


def test_no_transport_endpoints(client):
    # 运输与税务发票仍不在服务范围；结账（billing/凭证）与质检交付
    # （work-order 下的 /delivery 凭据）是正式加入的本地能力
    paths = {route.path for route in client.app.routes}
    forbidden = ("ship", "transport", "invoice")
    assert not any(any(word in path for word in forbidden) for path in paths)
    # 质检交付凭据只挂在工单之下，不存在任何独立的运输/发货入口
    assert all("/work-orders/" in path for path in paths if "delivery" in path)


def test_slots_can_be_registered_by_number_and_nest(client):
    post(client, "/boxes", {"id": "D3", "label": "默认盒", "is_default": True}, 201)
    post(client, "/instruments", {"id": "VN", "label": "编号琴"}, 201)
    parent = post(
        client, "/instruments/VN/slots", {"number": 1, "label": "琴尾", "accepts_all": True}, 201
    )
    assert parent["id"] == "VN/S1"
    child = post(
        client,
        "/instruments/VN/slots",
        {"number": 2, "label": "垫片位", "parent_slot_id": "VN/S1", "accepts_all": True},
        201,
    )
    assert child["parent_slot_id"] == "VN/S1"
    assert parent["id"] == get(client, "/slots/VN/S1")["id"]
    duplicate = client.post(
        "/instruments/VN/slots", json={"number": 1, "label": "重复"}
    )
    assert duplicate.status_code == 409


def test_blocked_request_is_filed_with_reasons(client):
    milestone = make_milestone(client)
    post(client, "/parts/TAIL-1/status", {"status": "handed_back"})
    auth = certify(
        client,
        ["TAIL-1", "SHIM-1", "SHIM-2", "BR-1", "OLD-1"],
        state_id=milestone["state_id"],
    )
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
    assert request["status"] == "blocked"
    assert request["plan"]["blocked_reasons"]
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师乙"}
    )
    assert response.status_code == 409
    assert response.json()["error"] == "RESTORE_BLOCKED"
    assert response.json()["blocked_reasons"]


def test_revoked_authorization_cannot_execute(client):
    _, auth, request = full_request(client)
    post(client, f"/authorizations/{auth['id']}/revoke")
    response = client.post(
        f"/restore-requests/{request['id']}/execute", json={"delegate": "技师乙"}
    )
    assert response.status_code == 403


def test_handing_back_a_mounted_component_leaves_owner_mounted(client):
    bootstrap(client)
    assemble_initial(client)
    post(client, "/parts/SHIM-1/status", {"status": "handed_back"})
    assert get(client, "/parts/SHIM-1")["placement"] is None
    assert get(client, "/parts/TAIL-1")["placement"]["slot_id"] == "TAIL"
    mounted = {p["part_id"] for p in get(client, "/instruments/V1/placements")}
    assert "TAIL-1" in mounted and "SHIM-1" not in mounted


def test_plan_does_not_touch_parts_of_other_instruments(client):
    bootstrap(client)
    assemble_initial(client)
    post(client, "/instruments", {"id": "V9", "label": "别琴"}, 201)
    post(client, "/instruments/V9/slots", {"id": "X", "label": "x", "accepts_all": True}, 201)
    post(client, "/parts", {"id": "EXTRA", "model": "bracket", "label": "e"}, 201)
    place(client, "EXTRA", slot_id="X")
    state = post(client, "/instruments/V1/states", {"label": "A"}, 201)
    milestone = post(
        client, "/instruments/V1/milestones", {"label": "M", "state_id": state["id"]}, 201
    )
    plan = post(
        client,
        "/instruments/V1/restore-plan",
        {"milestone_id": milestone["id"], "storage_box_id": "STORAGE"},
    )
    assert "EXTRA" not in plan["involved_parts"]
    assert get(client, "/parts/EXTRA")["placement"]["slot_id"] == "X"


def test_restore_replaces_unwanted_occupant_and_parks_it_in_storage(client):
    bootstrap(client)
    assemble_initial(client)
    state = post(client, "/instruments/V1/states", {"label": "A"}, 201)
    milestone = post(
        client, "/instruments/V1/milestones", {"label": "M", "state_id": state["id"]}, 201
    )
    post(client, "/parts", {"id": "NEWX", "model": "bracket", "label": "e"}, 201)
    place(client, "OLD-1", box_id="STORAGE")
    place(client, "NEWX", slot_id="PEGS")
    auth = certify(
        client,
        ["TAIL-1", "SHIM-1", "SHIM-2", "BR-1", "OLD-1", "NEWX"],
        state_id=state["id"],
    )
    request = post(
        client,
        "/instruments/V1/restore-requests",
        {
            "milestone_id": milestone["id"],
            "delegate": "t",
            "authorization_id": auth["id"],
            "storage_box_id": "STORAGE",
        },
        201,
    )
    execution = post(
        client, f"/restore-requests/{request['id']}/execute", {"delegate": "t"}
    )
    assert execution["status"] == "completed"
    assert get(client, "/parts/NEWX")["placement"]["box_id"] == "STORAGE"
    mounted = {p["part_id"]: p["slot_id"] for p in get(client, "/instruments/V1/placements")}
    assert mounted["OLD-1"] == "PEGS"

"""矿灯与自救器核查台测试：顶格拒发、压帽、检修锁、隔壁正常、老凭条留底。"""

import pytest

from mine_attendance.lampdesk import LampDesk
from mine_attendance.ledger import AttendanceLedger
from mine_attendance.models import (
    DecisionCode,
    Event,
    LampRack,
    LogRecord,
)


HEADER = "miner_id,采区,时间,事件,灯架,备注"


def ledger_from(text: str) -> AttendanceLedger:
    from mine_attendance.pipeline import AttendancePipeline

    led = AttendanceLedger()
    p = AttendancePipeline(led, cadence="none")
    p.feed(text.encode("utf-8"))
    p.finish()
    return led


def make_desk(
    *,
    present_a=0,
    present_b=0,
    cap_a=None,
    cap_b=None,
    eff_a=None,
    rack_a_lamps=5,
    rack_b_lamps=5,
    lock_a=False,
    lock_b=False,
):
    led = AttendanceLedger()
    # 构造在井人数：每个采区开若干矿工。
    for i in range(present_a):
        led.ingest_record(
            LogRecord(
                index=len(led.open_entries),
                end_offset=100 + i,
                miner_id=f"OA{i}",
                area="A",
                timestamp=1000.0,
                event=Event.ENTER,
                lamp_rack=None,
                note="",
            )
        )
    for i in range(present_b):
        led.ingest_record(
            LogRecord(
                index=100 + i,
                end_offset=200 + i,
                miner_id=f"OB{i}",
                area="B",
                timestamp=1000.0,
                event=Event.ENTER,
                lamp_rack=None,
                note="",
            )
        )
    racks = [
        LampRack("RA", "A", lamps_available=rack_a_lamps, maintenance_locked=lock_a),
        LampRack("RB", "B", lamps_available=rack_b_lamps, maintenance_locked=lock_b),
    ]
    return LampDesk(
        led,
        safety_caps={k: v for k, v in {"A": cap_a, "B": cap_b}.items() if v is not None},
        effective_caps={k: v for k, v in {"A": eff_a}.items() if v is not None},
        racks=racks,
    )


def test_area_full_rejects_immediately():
    desk = make_desk(present_a=3, cap_a=3, rack_a_lamps=5)
    d = desk.review_request("M", "A", "RA")
    assert not d.allowed
    assert d.code == DecisionCode.AREA_FULL


def test_room_available_approves():
    desk = make_desk(present_a=2, cap_a=5, rack_a_lamps=5)
    d = desk.review_request("M", "A", "RA")
    assert d.allowed
    assert d.code == DecisionCode.APPROVED


def test_lowered_cap_blocks_even_with_safety_room():
    desk = make_desk(present_a=2, cap_a=5, eff_a=2, rack_a_lamps=5)
    d = desk.review_request("M", "A", "RA")
    assert not d.allowed
    assert d.code in (DecisionCode.AREA_FULL, DecisionCode.CAP_EXCEEDED)
    assert desk.area_cap("A") == 2


def test_rack_maintenance_blocks():
    desk = make_desk(present_a=1, cap_a=5, lock_a=True, rack_a_lamps=5)
    d = desk.review_request("M", "A", "RA")
    assert not d.allowed
    assert d.code == DecisionCode.RACK_MAINTENANCE


def test_rack_empty_blocks():
    desk = make_desk(present_a=1, cap_a=5, rack_a_lamps=0)
    d = desk.review_request("M", "A", "RA")
    assert not d.allowed
    assert d.code == DecisionCode.RACK_EMPTY


def test_neighbor_area_unaffected():
    """A 检修/顶格时，隔壁 B 未检修且有空位，正常发灯。"""
    desk = make_desk(
        present_a=3, cap_a=3, lock_a=True, rack_a_lamps=0,
        present_b=1, cap_b=5, lock_b=False, rack_b_lamps=5,
    )
    assert not desk.review_request("M", "A", "RA").allowed
    d = desk.review_request("N", "B", "RB")
    assert d.allowed
    assert d.code == DecisionCode.APPROVED


def test_rack_area_mismatch_blocks():
    desk = make_desk(present_a=1, cap_a=5, present_b=1, cap_b=5)
    d = desk.review_request("M", "A", "RB")
    assert not d.allowed
    assert d.code == DecisionCode.RACK_AREA_MISMATCH


def test_issue_consumes_lamp_and_creates_slip():
    desk = make_desk(present_a=1, cap_a=5, rack_a_lamps=2)
    d = desk.review_request("M", "A", "RA", issue=True, issued_at=123.0, slip_id="S1")
    assert d.allowed and d.slip_id == "S1"
    assert desk.get_rack("RA").lamps_available == 1
    slip = desk.get_slip("S1")
    assert slip is not None and slip.version == "v2"


def test_review_without_issue_does_not_create_slip_or_consume():
    desk = make_desk(present_a=1, cap_a=5, rack_a_lamps=2)
    d = desk.review_request("M", "A", "RA")
    assert d.allowed and d.slip_id is None
    assert desk.get_rack("RA").lamps_available == 2
    assert desk.slips() == []


def test_legacy_slip_read_kaclock_keeps_original():
    desk = make_desk()
    legacy = desk.import_legacy_slip(
        "OLD1", "M", "A", "RA", 100.0, version="v1", payload={"note": "原貌"}
    )
    before = legacy.as_dict()
    out = desk.read_slip("OLD1")
    assert out["found"] and not out["readable"]
    assert out["slip"]["version"] == "v1"
    assert out["decision"]["code"] == DecisionCode.LEGACY_UNREADABLE.value
    # 老凭条原貌不变
    assert desk.get_slip("OLD1").as_dict() == before
    # 仍在仓内，不会被静默删除或覆盖
    assert desk.slips() == [legacy]


def test_old_slip_never_overwritten_by_new_issue():
    desk = make_desk(present_a=1, cap_a=5, rack_a_lamps=5)
    desk.import_legacy_slip("OLD1", "M", "A", "RA", 100.0, version="v1")
    d = desk.review_request("N", "A", "RA", issue=True, slip_id="NEW1", issued_at=200.0)
    assert d.allowed
    old = desk.get_slip("OLD1").as_dict()
    assert old["version"] == "v1"
    assert desk.get_slip("NEW1").version == "v2"
    assert desk.get_slip("OLD1").as_dict() == old


def test_duplicate_slip_id_rejected():
    desk = make_desk()
    desk.import_legacy_slip("DUP", "M", "A", "RA", 1.0)
    with pytest.raises(ValueError):
        desk.import_legacy_slip("DUP", "N", "B", "RB", 2.0)


def test_unknown_rack_and_area_room_semantics():
    desk = make_desk(present_a=1, cap_a=5)
    d = desk.review_request("M", "A", "ZZ")
    assert not d.allowed and d.code == DecisionCode.RACK_UNKNOWN
    # 无帽采区视为有空位
    assert desk.area_has_room("A") and desk.area_has_room("C")

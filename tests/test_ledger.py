"""账本与管道测试：残行挂起、偏移续读工时不翻倍、幂等、各切法一致。"""

import random

import pytest

from mine_attendance.ledger import AttendanceLedger
from mine_attendance.pipeline import AttendancePipeline, resume_ledger


HEADER = "miner_id,采区,时间,事件,灯架,备注"

LOG = HEADER + "\n" + (
    'M1,A,1000,下井,LA,"早班\n交接"\n'
    'M1,A,4000,升井,LA,"正常"\n'
    'M2,A,2000,下井,LA,"应急"\n'
    'M3,B,1000,下井,LB,""\n'
    'M3,B,1000,升井,LB,"瞬间"\n'
    'M4,B,3000,下井,LB,"折行\n备注""引号"\n'
    'M4,B,9000,升井,LB,"正常"\n'
    'M5,A,5000,下井,LA,"仍旧在井"\n'
)


def run(raw: bytes, cuts, cadence="none", persist=None, batch_size=64):
    led = AttendanceLedger()
    p = AttendancePipeline(
        led, cadence=cadence, persist=persist, batch_size=batch_size
    )
    prev = 0
    for c in cuts:
        p.feed(raw[prev:c])
        prev = c
    p.feed(raw[prev:])
    p.finish()
    return led, p


def full(raw: bytes):
    return run(raw, [], cadence="none")


def test_basic_hours():
    raw = LOG.encode("utf-8")
    led, p = full(raw)
    assert led.record_count == 8  # 表头不计
    assert led.hours_for("M1") == 3000
    assert led.hours_for("M2") == 0  # 没有升井
    assert led.hours_for("M3") == 0  # 瞬间（0 秒，不计正工时但算完成）
    assert led.hours_for("M4") == 6000
    assert led.present_in_area("A") == 2  # M2、M5
    assert led.present_in_area("B") == 0  # M3、M4 已升井
    assert led.total_present == 2


def test_every_split_matches_whole():
    raw = LOG.encode("utf-8")
    ref_led, _ = full(raw)
    ref = ref_led.snapshot()
    n = len(raw)
    for cut in range(n + 1):
        led, _ = run(raw, [cut])
        assert led.snapshot() == ref, f"split {cut}"
    rng = random.Random(1)
    for _ in range(100):
        cuts = sorted(rng.sample(range(n + 1), rng.randint(0, min(n, 10))))
        led, _ = run(raw, cuts)
        assert led.snapshot() == ref, f"cuts {cuts}"


def test_byte_by_byte_matches_whole():
    raw = LOG.encode("utf-8")
    ref_led, _ = full(raw)
    led, _ = run(raw, list(range(1, len(raw) + 1)))
    assert led.snapshot() == ref_led.snapshot()


def test_pending_row_held_then_released():
    raw = LOG.encode("utf-8")
    led = AttendanceLedger()
    p = AttendancePipeline(led, cadence="none")
    # 喂到“早班\n交接”这条记录中途
    cut = raw.index("3000,下井".encode("utf-8"))  # M1 升井尚未到达
    p.feed(raw[:cut])
    assert 0 < led.record_count < 8
    before = led.snapshot()
    p.feed(raw[cut:])
    p.finish()
    assert led.record_count == 8
    assert led.hours_for("M1") == 3000
    assert before["record_count"] < 8


def _simulate_disconnect_and_resume(raw: bytes, cut: int, cadence: str) -> AttendanceLedger:
    """第一次连接喂到 cut，落盘检查点；断流后从检查点重连续读。"""
    led = AttendanceLedger()
    saved = {}

    def persist(state):
        # 模拟落盘：保存检查点与账本快照（访问 state.ledger 触发物化）。
        saved["checkpoint"] = state.checkpoint
        saved["ledger"] = state.ledger

    p = AttendancePipeline(led, cadence=cadence, persist=persist, batch_size=1)
    p.feed(raw[:cut])
    # 模拟断流：不 finish（残行丢失，但稳定行的检查点与快照已经落盘）。
    # 重连：从落盘检查点续读。
    cp = saved["checkpoint"]
    restored = resume_ledger(saved["ledger"])
    p2 = AttendancePipeline(
        restored,
        cadence=cadence,
        resume_checkpoint=cp,
        replay_from=cp,
    )
    p2.feed(raw[cp:])
    p2.finish()
    return restored


@pytest.mark.parametrize("cadence", ["per_line", "per_chunk", "per_batch"])
def test_resume_from_checkpoint_never_doubles_hours(cadence):
    raw = LOG.encode("utf-8")
    whole_led, _ = full(raw)
    # 在若干记录中间断开，检查续读后工时与整段一致。
    ends = []
    probe = AttendancePipeline(AttendanceLedger(), cadence="none")
    for i in range(len(raw)):
        pass
    # 直接取所有换行后偏移作为断点候选。
    nl = [i + 1 for i, b in enumerate(raw) if b == 0x0A]
    for cut in nl[:-1]:
        resumed = _simulate_disconnect_and_resume(raw, cut, cadence)
        assert resumed.hours_for("M1") == whole_led.hours_for("M1")
        assert resumed.hours_for("M2") == whole_led.hours_for("M2")
        assert resumed.hours_for("M3") == whole_led.hours_for("M3")
        assert resumed.hours_for("M4") == whole_led.hours_for("M4")
        assert resumed.total_hours == whole_led.total_hours
        assert resumed.present_in_area("A") == whole_led.present_in_area("A")
        assert resumed.present_in_area("B") == whole_led.present_in_area("B")


def test_replay_overlap_does_not_double_count():
    """上游从错误的老偏移重发一段（重叠）：已结算工时不翻倍。"""
    raw = LOG.encode("utf-8")
    whole_led, _ = full(raw)
    cp = 200  # 在若干记录之后
    led = AttendanceLedger()
    saved = {}

    def persist(state):
        saved["cp"] = state.checkpoint
        saved["ledger"] = state.ledger

    p = AttendancePipeline(led, cadence="per_line", persist=persist)
    p.feed(raw[:cp])
    settled_cp = saved["cp"]
    restored = resume_ledger(saved["ledger"])
    # 重连时从 settled_cp 之前 100 字节重放（模拟基站重发重叠段）。
    replay_from = max(0, settled_cp - 100)
    p2 = AttendancePipeline(
        restored,
        cadence="per_line",
        resume_checkpoint=settled_cp,
        replay_from=replay_from,
    )
    p2.feed(raw[replay_from:])
    p2.finish()
    assert restored.total_hours == whole_led.total_hours
    assert restored.record_count == whole_led.record_count
    assert restored.hours_for("M1") == whole_led.hours_for("M1")


def test_duplicate_enter_ignored_duplicate_exit_ignored():
    text = (
        HEADER + "\n"
        "M1,A,1000,下井,LA,备注\n"
        "M1,A,2000,下井,LA,重复进门\n"
        "M1,A,4000,升井,LA,备注\n"
        "M1,A,5000,升井,LA,重复出门\n"
    )
    led, _ = full(text.encode())
    assert led.hours_for("M1") == 3000
    assert led.stats.duplicate_enters == 1
    assert led.stats.orphan_exits == 1


def test_no_header_positional_layout():
    text = (
        "M1,A,1000,下井,LA,备注\n"
        "M1,A,4000,升井,LA,正常\n"
    )
    led, _ = full(text.encode())
    assert led.hours_for("M1") == 3000
    assert led.record_count == 2


def test_replay_full_stream_from_zero_never_doubles():
    """基站从头灌一遍：整段重放，靠水位丢弃已结算记录，工时不翻倍。"""
    from mine_attendance.pipeline import replay_full_stream

    raw = LOG.encode("utf-8")
    whole_led, _ = full(raw)

    # 第一次连接：结算前 60% 后“断流”（落盘完整快照）。
    led = AttendanceLedger()
    saved = {}

    def persist(state):
        saved["ledger"] = state.ledger

    p = AttendancePipeline(led, cadence="per_line", persist=persist)
    cut = int(len(raw) * 0.6)
    p.feed(raw[:cut])

    restored = resume_ledger(saved["ledger"])
    # 基站没记偏移，从头再灌一遍。
    p2 = replay_full_stream(restored, raw, from_offset=0)
    assert restored.total_hours == whole_led.total_hours
    assert restored.record_count == whole_led.record_count
    assert restored.snapshot()["hours_by_miner"] == whole_led.snapshot()["hours_by_miner"]
    # 确有重放丢弃，且重读字节被记录。
    assert p2.stats.duplicates_dropped > 0
    assert p2.stats.bytes_reread > 0


def test_resume_inside_multiline_quoted_record_holds_partial():
    """断点落在一段“折行备注”记录中途：残行挂起，检查点停在上一整条记录末。"""
    from mine_attendance.pipeline import replay_full_stream

    raw = LOG.encode("utf-8")
    whole_led, _ = full(raw)
    # 断点取在第一条数据记录（M1 下井，“早班\n交接”）内部。
    first_note = raw.index("早班".encode("utf-8"))
    cut = first_note + 2  # 落在备注字段文本中途
    led = AttendanceLedger()
    saved = {}

    def persist(state):
        saved["ledger"] = state.ledger

    p = AttendancePipeline(led, cadence="per_line", persist=persist)
    p.feed(raw[:cut])
    restored = resume_ledger(saved["ledger"])
    # 检查点只在整条记录结束时推进；残行不结算、不计工时。
    assert restored.open_entry("M1") is None
    # 从头重放整段，结果与整段解析一致。
    p2 = replay_full_stream(restored, raw, from_offset=0, cadence="per_line")
    assert restored.total_hours == whole_led.total_hours
    assert restored.record_count == whole_led.record_count
    assert restored.hours_for("M1") == whole_led.hours_for("M1")
    assert p2.stats.duplicates_dropped > 0


def test_snapshot_roundtrip_mid_stream():
    raw = LOG.encode("utf-8")
    led = AttendanceLedger()
    p = AttendancePipeline(led, cadence="none")
    half = len(raw) // 2
    p.feed(raw[:half])
    snap = led.snapshot()
    restored = resume_ledger(snap)
    p2 = AttendancePipeline(
        restored, cadence="none", resume_checkpoint=restored.settled_offset
    )
    p2.feed(raw[restored.settled_offset:])
    p2.finish()
    whole_led, _ = full(raw)
    assert restored.snapshot()["hours_by_miner"] == whole_led.snapshot()["hours_by_miner"]
    assert restored.snapshot()["record_count"] == whole_led.snapshot()["record_count"]

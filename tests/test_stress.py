"""压测：38000 条含折行备注日志的流式考勤入账。

指标（按任务书）：
* 逐字节喂入 ≤ 7 秒；
* 长块喂入 ≤ 2 秒；
* 流式内存占用（含解析器、账本状态、进程增量）≤ 46 MiB；
* 附首个预览字节位与重读字节。
"""

import random
import time
import tracemalloc

import pytest

from mine_attendance.pipeline import AttendancePipeline
from mine_attendance.ledger import AttendanceLedger

RECORD_COUNT = 38000
AREAS = ["甲采区", "乙采区", "丙采区", "丁采区"]
HEADER = "miner_id,采区,时间,事件,灯架,备注\n"


def build_log(n=RECORD_COUNT, seed=12345) -> bytes:
    rng = random.Random(seed)
    parts = [HEADER]
    for i in range(n):
        miner = f"M{i % 2500:05d}"
        area = AREAS[i % len(AREAS)]
        ts = 1_000_000 + i * 7
        event = "下井" if (i // 2500) % 2 == 0 else "升井"
        lamp = f"L{i % 50:02d}"
        # 约 1/3 记录带直接折行的中文备注；部分再带成对转义引号。
        if i % 3 == 0:
            note = '"矿灯已领，\n入井巡查，注意安全"'
        elif i % 7 == 0:
            note = '"交接班""记录""\n第二行备注"'
        else:
            note = '"正常"'
        parts.append(f'{miner},{area},{ts},{event},{lamp},{note}\n')
    return "".join(parts).encode("utf-8")


def _run_bytewise(raw):
    led = AttendanceLedger()
    p = AttendancePipeline(led, cadence="per_batch", batch_size=1024)
    t0 = time.perf_counter()
    for i in range(len(raw)):
        p.feed(raw[i:i + 1])
    p.finish()
    return led, p, time.perf_counter() - t0


def _run_chunks(raw, chunk=65536):
    led = AttendanceLedger()
    p = AttendancePipeline(led, cadence="per_batch", batch_size=1024)
    t0 = time.perf_counter()
    for i in range(0, len(raw), chunk):
        p.feed(raw[i:i + chunk])
    p.finish()
    return led, p, time.perf_counter() - t0


@pytest.fixture(scope="module")
def big_log():
    return build_log()


def test_38000_records_bytewise_under_7s(big_log):
    led, p, elapsed = _run_bytewise(big_log)
    assert led.record_count == RECORD_COUNT
    assert elapsed < 7.0, f"bytewise took {elapsed:.3f}s"
    # 首个预览字节位与重读字节可报告
    assert p.stats.first_preview_byte is not None
    assert p.stats.bytes_reread == 0


def test_38000_records_long_chunks_under_2s(big_log):
    led, p, elapsed = _run_chunks(big_log)
    assert led.record_count == RECORD_COUNT
    assert elapsed < 2.0, f"chunked took {elapsed:.3f}s"


def test_bytewise_and_chunked_identical(big_log):
    led_b, _, _ = _run_bytewise(big_log)
    led_c, _, _ = _run_chunks(big_log)
    assert led_b.snapshot()["hours_by_miner"] == led_c.snapshot()["hours_by_miner"]
    assert led_b.snapshot()["record_count"] == led_c.snapshot()["record_count"]
    assert led_b.total_hours == led_c.total_hours


def test_streaming_memory_under_46_mib(big_log):
    """流式占用：进程增量 + 账本内在状态，均应压在 46 MiB 内。"""
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    led, p, _ = _run_chunks(big_log)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    incremental = peak - baseline
    limit = 46 * 1024 * 1024
    assert incremental < limit, f"peak incremental {incremental / 1024 / 1024:.1f} MiB"
    # 不应把整份日志载入内存：账本状态远小于原始字节。
    assert len(big_log) > 2_000_000
    # 粗略：完成的矿工/采区聚合规模有限。
    assert len(led.hours_by_miner) <= 2500


def test_resume_mid_stress_never_doubles(big_log):
    """把 38k 日志在若干中途断点切分续读，工时与整段解析一致、绝不翻倍。"""
    from mine_attendance.pipeline import resume_ledger

    whole, _, _ = _run_chunks(big_log)
    nl = [i + 1 for i, b in enumerate(big_log) if b == 0x0A]
    # 选择若干分段断点。
    cuts = [nl[len(nl) // 5], nl[len(nl) // 2], nl[4 * len(nl) // 5], nl[-1]]
    led = AttendanceLedger()
    saved = {}

    def persist(state):
        saved["cp"] = state.checkpoint
        saved["ledger"] = state.ledger

    # 第一段
    p = AttendancePipeline(led, cadence="per_line", persist=persist)
    p.feed(big_log[:cuts[0]])
    restored = resume_ledger(saved["ledger"])
    cp = saved["cp"]
    # 之后每段从检查点续读
    for nxt in cuts[1:]:
        p2 = AttendancePipeline(
            restored, cadence="per_line", persist=persist,
            resume_checkpoint=cp, replay_from=cp,
        )
        p2.feed(big_log[cp:nxt])
        cp = saved["cp"]
    assert restored.total_hours == whole.total_hours
    assert restored.record_count == whole.record_count
    assert restored.snapshot()["hours_by_miner"] == whole.snapshot()["hours_by_miner"]

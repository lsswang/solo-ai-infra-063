#!/usr/bin/env python3
"""压测与报告脚本：38000 条含折行备注日志的流式考勤入账。

运行::

    python -m benchmarks.stress_report

输出逐字节耗时、长块耗时、流式内存峰值、首个预览字节位与重读字节，以及
逐字节/长块两种切法工时完全一致的自检结论。
"""

from __future__ import annotations

import os
import sys
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mine_attendance.ledger import AttendanceLedger          # noqa: E402
from mine_attendance.pipeline import AttendancePipeline      # noqa: E402

RECORD_COUNT = 38000
MIB = 1024 * 1024


def build_log(n: int = RECORD_COUNT) -> bytes:
    areas = ["甲采区", "乙采区", "丙采区", "丁采区"]
    parts = ["miner_id,采区,时间,事件,灯架,备注\n"]
    for i in range(n):
        miner = f"M{i % 2500:05d}"
        area = areas[i % len(areas)]
        ts = 1_000_000 + i * 7
        # 每个矿工按“下井/升井”成对循环，产生真实工时。
        event = "下井" if (i // 2500) % 2 == 0 else "升井"
        lamp = f"L{i % 50:02d}"
        if i % 3 == 0:
            note = '"矿灯已领，\n入井巡查，注意安全"'
        elif i % 7 == 0:
            note = '"交接班""记录""\n第二行备注"'
        else:
            note = '"正常"'
        parts.append(f"{miner},{area},{ts},{event},{lamp},{note}\n")
    return "".join(parts).encode("utf-8")


def timed_run(raw: bytes, chunk: int | None):
    """只计时，不跟踪内存（避免 tracemalloc 干扰吞吐测量）。"""
    led = AttendanceLedger()
    pipeline = AttendancePipeline(led, cadence="per_batch", batch_size=1024)
    t0 = time.perf_counter()
    if chunk is None:
        for i in range(len(raw)):
            pipeline.feed(raw[i:i + 1])
    else:
        for i in range(0, len(raw), chunk):
            pipeline.feed(raw[i:i + chunk])
    pipeline.finish()
    return led, pipeline, time.perf_counter() - t0


def memory_run(raw: bytes, chunk: int | None):
    """在 tracemalloc 下跑一次，返回峰值增量字节。"""
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    led = AttendanceLedger()
    pipeline = AttendancePipeline(led, cadence="per_batch", batch_size=1024)
    if chunk is None:
        for i in range(len(raw)):
            pipeline.feed(raw[i:i + 1])
    else:
        for i in range(0, len(raw), chunk):
            pipeline.feed(raw[i:i + chunk])
    pipeline.finish()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak - base


def main() -> int:
    raw = build_log()
    print(f"日志字节数: {len(raw):,}  记录数: {RECORD_COUNT:,}")

    led_b, p_b, t_b = timed_run(raw, None)
    led_c, p_c, t_c = timed_run(raw, 65536)

    peak_b = memory_run(raw, None)
    peak_c = memory_run(raw, 65536)

    same = (
        led_b.snapshot()["hours_by_miner"] == led_c.snapshot()["hours_by_miner"]
        and led_b.snapshot()["record_count"] == led_c.snapshot()["record_count"]
    )

    print("\n=== 流式考勤压测报告 ===")
    print(f"逐字节耗时 : {t_b:8.3f} s   (上限 7 s)  -> {'PASS' if t_b < 7 else 'FAIL'}")
    print(f"长块耗时   : {t_c:8.3f} s   (上限 2 s)  -> {'PASS' if t_c < 2 else 'FAIL'}")
    peak = max(peak_b, peak_c)
    print(
        f"流式内存峰值: {peak / MIB:8.2f} MiB (上限 46 MiB) -> "
        f"{'PASS' if peak < 46 * MIB else 'FAIL'}"
    )
    print(f"首预览字节位: 逐字节={p_b.stats.first_preview_byte} "
          f"长块={p_c.stats.first_preview_byte}")
    print(f"重读字节    : 逐字节={p_b.stats.bytes_reread} 长块={p_c.stats.bytes_reread}")
    print(f"记录数      : 逐字节={led_b.record_count} 长块={led_c.record_count}")
    print(f"总工时      : {led_b.total_hours:.1f} s (两种切法一致={same})")
    print(f"在井人数    : {led_b.total_present}")
    print(f"各切法一致  : {'PASS' if same else 'FAIL'}")

    ok = t_b < 7 and t_c < 2 and peak < 46 * MIB and same
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

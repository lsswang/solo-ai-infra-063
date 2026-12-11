"""流式考勤摄入管道：解析 → 预览 → 结算 → 检查点/快照落盘。

把 ``StreamingCSVParser`` 与 ``AttendanceLedger`` 串起来，并处理：

* 每收齐一行立即预览（``on_line`` 回调）并累加工时；
* 残行留给后续字节；
* 断流后凭落盘检查点 ``resume_checkpoint`` 续读；
* 落盘节奏可选：``per_line``（每行同步落盘，重读代价最低）、``per_chunk``、
  ``per_batch``（按条数合批，吞吐最高）、``none``。无论节奏如何，重放都以
  ``end_offset`` 水位去重，绝不重复累计已结算工时；
* 允许物理重放起点 ``replay_from`` 早于检查点（例如上游重发一段），重读字节
  数会被统计，重复记录被丢弃；
* 记录首条预览的字节位、断流重读字节位，便于审计。

落盘回调签名 ``persist(PersistState) -> None``；state 内含账本快照与检查点。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional

from .csvstream import StreamingCSVParser
from .ledger import AttendanceLedger
from .models import LogRecord

Cadence = str  # "per_line" | "per_chunk" | "per_batch" | "none"


@dataclass
class PersistState:
    """一次落盘的完整状态。

    ``ledger`` 快照是惰性物化的：只在真正需要序列化（访问 ``ledger`` /
    ``as_dict()``）时才复制账本状态。这样 ``per_line`` 节奏下，若落盘方只
    登记检查点（WAL 式追加），就不会每行都做 O(状态规模) 的深拷贝，从而把
    逐行落盘的开销压到接近 O(1)；若需要完整快照，访问 ``ledger`` 即可。
    """

    checkpoint: int
    record_count: int
    _ledger_obj: object = None
    _ledger_cache: dict | None = None
    replay_from: int = 0
    bytes_reread: int = 0
    last_record: dict | None = None

    @property
    def ledger(self) -> dict:
        if self._ledger_cache is None:
            if self._ledger_obj is not None:
                self._ledger_cache = self._ledger_obj.snapshot()  # type: ignore[attr-defined]
            else:
                self._ledger_cache = {}
        return self._ledger_cache

    @ledger.setter
    def ledger(self, value: dict) -> None:
        self._ledger_cache = value

    def as_dict(self) -> dict:
        return {
            "checkpoint": self.checkpoint,
            "record_count": self.record_count,
            "ledger": self.ledger,
            "replay_from": self.replay_from,
            "bytes_reread": self.bytes_reread,
            "last_record": self.last_record,
        }


@dataclass
class PipelineStats:
    fed_bytes: int = 0
    feed_calls: int = 0
    records_previewed: int = 0
    persist_calls: int = 0
    duplicates_dropped: int = 0
    first_preview_byte: Optional[int] = None
    last_checkpoint: int = 0
    replay_from: int = 0
    bytes_reread: int = 0

    def as_dict(self) -> dict:
        return {
            "fed_bytes": self.fed_bytes,
            "feed_calls": self.feed_calls,
            "records_previewed": self.records_previewed,
            "persist_calls": self.persist_calls,
            "duplicates_dropped": self.duplicates_dropped,
            "first_preview_byte": self.first_preview_byte,
            "last_checkpoint": self.last_checkpoint,
            "replay_from": self.replay_from,
            "bytes_reread": self.bytes_reread,
        }


class AttendancePipeline:
    """解析与结算的一体化流式管道。

    参数
    ----
    ledger:
        账本；断流续读时传入从快照恢复的账本。
    on_line:
        每收齐一行（首次结算的记录）回调，用于即时预览。
    persist:
        落盘回调 ``persist(PersistState)``；可为 None。
    cadence:
        ``"per_line"`` 每收齐一行落盘；``"per_chunk"`` 每喂入一块后落盘；
        ``"per_batch"`` 每累计 ``batch_size`` 行落盘；``"none"`` 不自动落盘。
    batch_size:
        ``per_batch`` 的批大小。
    resume_checkpoint:
        可信的已结算水位（从落盘快照恢复）。默认取 ``ledger.settled_offset``。
    replay_from:
        物理字节重放起点，可早于 ``resume_checkpoint``。解析器从这里开始，
        结束偏移早于水位线的记录按重复丢弃。
    """

    def __init__(
        self,
        ledger: Optional[AttendanceLedger] = None,
        *,
        on_line: Optional[Callable[[LogRecord], None]] = None,
        persist: Optional[Callable[[PersistState], None]] = None,
        cadence: Cadence = "per_line",
        batch_size: int = 64,
        resume_checkpoint: Optional[int] = None,
        replay_from: Optional[int] = None,
        delimiter: str = ",",
        quote: str = '"',
    ) -> None:
        self.ledger = ledger if ledger is not None else AttendanceLedger()
        self.on_line = on_line
        self._persist = persist
        self.cadence = cadence
        self.batch_size = max(1, batch_size)

        cp = (
            int(resume_checkpoint)
            if resume_checkpoint is not None
            else self.ledger.settled_offset
        )
        self.resume_checkpoint = cp
        # 物理重放起点：默认从检查点干净续读。
        rf = int(replay_from) if replay_from is not None else cp
        if rf > cp:
            # 不允许跳过尚未结算的字节。
            rf = cp
        self.replay_from = rf
        bytes_reread = cp - rf

        self.stats = PipelineStats(
            last_checkpoint=cp,
            replay_from=rf,
            bytes_reread=bytes_reread,
        )
        self._pending_since_persist = 0

        self.parser = StreamingCSVParser(
            self._on_parsed,
            delimiter=delimiter,
            quote=quote,
            start_offset=rf,
            start_record_index=self.ledger.record_count,
        )

    # ------------------------------------------------------------------ 回调
    def _on_parsed(self, fields: List[str]) -> None:
        end_offset = self.parser.checkpoint
        if end_offset <= self.ledger.settled_offset:
            # 续读/重放命中已结算区域：丢弃，绝不二次累加工时。
            self.ledger.stats.duplicate_records += 1
            self.stats.duplicates_dropped += 1
            return
        record = self.ledger.ingest_fields(fields, end_offset)
        if record is None:
            # 表头或坏行：可能已推进水位，按落盘节奏决定是否落盘。
            self._maybe_persist()
            return
        self.stats.records_previewed += 1
        if self.stats.first_preview_byte is None:
            self.stats.first_preview_byte = end_offset
        if self.on_line is not None:
            self.on_line(record)
        self._maybe_persist()

    # ------------------------------------------------------------------ 喂入
    def feed(self, chunk: bytes) -> int:
        """喂入一块字节，返回本块新增的预览记录数。"""
        before = self.stats.records_previewed
        self.stats.fed_bytes += len(chunk)
        self.stats.feed_calls += 1
        self.parser.feed(chunk)
        if self.cadence == "per_chunk":
            self._persist_now()
        self.stats.last_checkpoint = self.parser.checkpoint
        return self.stats.records_previewed - before

    def finish(self) -> int:
        """结束输入并做最终落盘。返回末行新增记录数。"""
        before = self.stats.records_previewed
        self.parser.finish()
        self.stats.last_checkpoint = self.parser.checkpoint
        self._persist_now()
        return self.stats.records_previewed - before

    # ------------------------------------------------------------------ 落盘
    def _maybe_persist(self) -> None:
        self._pending_since_persist += 1
        if self._persist is None:
            return
        if self.cadence == "per_line":
            self._persist_now()
        elif self.cadence == "per_batch":
            if self._pending_since_persist >= self.batch_size:
                self._persist_now()

    def _persist_now(self) -> None:
        if self._persist is None:
            return
        state = PersistState(
            checkpoint=self.parser.checkpoint,
            record_count=self.ledger.record_count,
            _ledger_obj=self.ledger,
            replay_from=self.replay_from,
            bytes_reread=self.stats.bytes_reread,
            last_record=(
                self.ledger.last_record.as_dict()
                if self.ledger.last_record is not None
                else None
            ),
        )
        self._persist(state)
        self.stats.persist_calls += 1
        self._pending_since_persist = 0

    # ------------------------------------------------------------------ 结果
    def current_checkpoint(self) -> int:
        return self.parser.checkpoint

    def result(self) -> dict:
        return {
            "checkpoint": self.parser.checkpoint,
            "record_count": self.ledger.record_count,
            "first_preview_byte": self.stats.first_preview_byte,
            "pipeline": self.stats.as_dict(),
            "attendance": self.ledger.summary(),
        }


def resume_ledger(snapshot: dict, *, schema: Optional[object] = None) -> AttendanceLedger:
    """从落盘快照恢复账本（``snapshot`` 为 ``ledger.snapshot()`` 的结果）。"""
    return AttendanceLedger.from_snapshot(snapshot, schema=schema)


def replay_full_stream(
    ledger: AttendanceLedger,
    raw: bytes,
    *,
    from_offset: int = 0,
    on_line: Optional[Callable[[LogRecord], None]] = None,
    persist: Optional[Callable[[PersistState], None]] = None,
    cadence: Cadence = "per_batch",
    batch_size: int = 1024,
) -> AttendancePipeline:
    """断流后从 ``from_offset`` 重放整段字节。

    典型“基站从头灌一遍”场景：``from_offset=0`` 全部重放，但水位取账本当前
    的 ``settled_offset``——已结算记录全部按重复丢弃，绝不二次累计工时；仅
    水位之后的新记录会被结算。用法::

        restored = resume_ledger(snapshot)
        pipeline = replay_full_stream(restored, raw, from_offset=0)
        pipeline.feed(raw)   # 或分块喂
        pipeline.finish()
    """
    pipeline = AttendancePipeline(
        ledger,
        on_line=on_line,
        persist=persist,
        cadence=cadence,
        batch_size=batch_size,
        resume_checkpoint=ledger.settled_offset,
        replay_from=from_offset,
    )
    pipeline.feed(raw)
    pipeline.finish()
    return pipeline

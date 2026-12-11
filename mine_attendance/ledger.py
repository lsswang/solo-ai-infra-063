"""可断流续读的在井工时账本。

核心保证
========
1. **幂等去重**：每条记录带全局序号 ``index`` 与字节结束偏移 ``end_offset``。
   任何 ``end_offset <= 已结算水位`` 的记录都会被丢弃，绝不重复计入工时。
2. **检查点续读**：账本维护 ``checkpoint``（最后一条已结算记录结束处的绝对
   字节偏移）与 ``record_count``。断流后从 ``checkpoint`` 续读，已结算工时
   不会被二次累加。
3. **残行挂起**：解析器只把完整记录交给账本；残行留在解析器内，等后续字节。
4. **崩溃安全**：``snapshot()`` 生成可序列化状态（含水位、检查点、开放下井
   与已结算工时）。落盘节奏（逐行/按块/按批）由调用方选择，但重放时一律以
   ``end_offset`` 水位去重。

工时结算模型
------------
* ``ENTER``：若该矿工没有开放的下井记录，则开启一条（记录进入时间/采区/
  灯架）。若已有开放记录（重复进门），按“迟到幂等”忽略，不重置进入时间。
* ``EXIT``：若存在开放记录，结算 ``exit_ts - enter_ts`` 的正值工时，累加到
  该矿工与采区，清除开放记录。若无开放记录（重复出门/孤立的出门），忽略。
* 同一矿工可先后多次下井，每次进出成对结算，工时逐次累加。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .models import Event, LogRecord, OpenEntry
from .schema import FieldParseError, Schema, build_record


@dataclass
class LedgerStats:
    """统计与诊断信息。"""

    received_records: int = 0  # 账本看到的记录数（含重复/被丢弃）
    accepted_records: int = 0  # 实际结算的记录数
    duplicate_records: int = 0  # 因水位去重被丢弃的记录数
    skipped_records: int = 0  # 字段解析失败被跳过的记录数
    enters: int = 0
    exits: int = 0
    orphan_exits: int = 0
    duplicate_enters: int = 0

    def as_dict(self) -> dict:
        return {
            "received_records": self.received_records,
            "accepted_records": self.accepted_records,
            "duplicate_records": self.duplicate_records,
            "skipped_records": self.skipped_records,
            "enters": self.enters,
            "exits": self.exits,
            "orphan_exits": self.orphan_exits,
            "duplicate_enters": self.duplicate_enters,
        }


@dataclass
class AttendanceLedger:
    """在井工时账本（可断流续读、幂等）。"""

    schema: Optional[Schema] = None
    # 水位：已结算记录的 ``end_offset`` 最大值
    settled_offset: int = 0
    record_count: int = 0
    # 矿工 -> 开放下井
    open_entries: Dict[str, OpenEntry] = field(default_factory=dict)
    # 矿工 -> 累计工时（秒）
    hours_by_miner: Dict[str, float] = field(default_factory=dict)
    # 采区 -> 累计工时（秒）
    hours_by_area: Dict[str, float] = field(default_factory=dict)
    # 采区 -> 当前在井人数
    present_by_area: Dict[str, int] = field(default_factory=dict)
    # 已结算的完成下井次数
    completed_shifts: int = 0
    stats: LedgerStats = field(default_factory=LedgerStats)
    # 最近一次的记录（便于预览）
    last_record: Optional[LogRecord] = None
    # 记录序号 -> 该记录结束偏移（可选审计轨迹，默认不保存以省内存）
    keep_trail: bool = False
    trail: List[Tuple[int, int]] = field(default_factory=list)
    # 表头是否已消费（续读时从快照恢复）
    header_consumed: bool = False

    # ---------------------------------------------------------------- 结算入口
    def ingest_fields(self, fields: List[str], end_offset: int) -> Optional[LogRecord]:
        """把一条已收齐记录的原始字段结算入账。

        返回被接受（首次结算）的记录；重复或解析失败的返回 ``None``。
        字段解析失败不推进水位——该偏移仍可被后续重读命中；但为了避免同一
        坏行无限重读，调用方可在 ``finish`` 时以 ``checkpoint`` 为准。
        """
        self.stats.received_records += 1

        # 第一条记录判定表头。
        if not self.header_consumed:
            self.header_consumed = True
            inferred = Schema.infer(fields)
            if inferred is not None:
                self.schema = inferred
                # 这一条是表头：不结算，但推进水位以免重读。
                if end_offset > self.settled_offset:
                    self.settled_offset = end_offset
                self.stats.skipped_records += 1
                return None
            # 不是表头：按位置映射，首条即数据。
            if self.schema is None:
                self.schema = Schema.positional()

        if self.schema is None:
            self.schema = Schema.positional()

        try:
            record = build_record(fields, self.schema, self.record_count, end_offset)
        except FieldParseError:
            self.stats.skipped_records += 1
            return None

        return self.ingest_record(record)

    def ingest_record(self, record: LogRecord) -> Optional[LogRecord]:
        """结算一条已解析的记录；按 ``end_offset`` 水位幂等去重。"""
        if record.end_offset <= self.settled_offset:
            self.stats.duplicate_records += 1
            return None

        self._apply(record)
        if record.end_offset > self.settled_offset:
            self.settled_offset = record.end_offset
        self.record_count += 1
        self.stats.accepted_records += 1
        self.last_record = record
        if self.keep_trail:
            self.trail.append((record.index, record.end_offset))
        return record

    def _apply(self, record: LogRecord) -> None:
        if record.event is Event.ENTER:
            self.stats.enters += 1
            if record.miner_id in self.open_entries:
                # 已在下井：重复进门，忽略（不重置进入时间）。
                self.stats.duplicate_enters += 1
                return
            self.open_entries[record.miner_id] = OpenEntry(
                miner_id=record.miner_id,
                area=record.area,
                lamp_rack=record.lamp_rack,
                enter_timestamp=record.timestamp,
                enter_index=record.index,
            )
            self.present_by_area[record.area] = (
                self.present_by_area.get(record.area, 0) + 1
            )
            return

        # EXIT
        self.stats.exits += 1
        entry = self.open_entries.pop(record.miner_id, None)
        if entry is None:
            self.stats.orphan_exits += 1
            return
        duration = record.timestamp - entry.enter_timestamp
        if duration > 0:
            self.hours_by_miner[record.miner_id] = (
                self.hours_by_miner.get(record.miner_id, 0.0) + duration
            )
            # 工时归属采区：采用下井时登记的采区（更符合“在该采区作业”）。
            self.hours_by_area[entry.area] = (
                self.hours_by_area.get(entry.area, 0.0) + duration
            )
        self.completed_shifts += 1
        # 人数递减（以入场采区为准；若升井报告采区不同，也先减入场采区）。
        area = entry.area
        if area in self.present_by_area:
            self.present_by_area[area] = max(0, self.present_by_area[area] - 1)

    # ---------------------------------------------------------------- 查询接口
    def hours_for(self, miner_id: str) -> float:
        return self.hours_by_miner.get(miner_id, 0.0)

    def area_hours(self, area: str) -> float:
        return self.hours_by_area.get(area, 0.0)

    def present_in_area(self, area: str) -> int:
        return self.present_by_area.get(area, 0)

    @property
    def total_hours(self) -> float:
        return sum(self.hours_by_miner.values())

    @property
    def total_present(self) -> int:
        return len(self.open_entries)

    def open_entry(self, miner_id: str) -> Optional[OpenEntry]:
        return self.open_entries.get(miner_id)

    def summary(self) -> dict:
        """考勤汇总：各采区在井人数与工时、总览。"""
        areas = set(self.present_by_area) | set(self.hours_by_area)
        return {
            "checkpoint": self.settled_offset,
            "record_count": self.record_count,
            "total_present": self.total_present,
            "total_hours": self.total_hours,
            "completed_shifts": self.completed_shifts,
            "areas": {
                a: {
                    "present": self.present_in_area(a),
                    "hours": self.hours_by_area.get(a, 0.0),
                    "open": self._open_in_area(a),
                }
                for a in sorted(areas)
            },
            "miners_hours": dict(self.hours_by_miner),
            "stats": self.stats.as_dict(),
        }

    def _open_in_area(self, area: str) -> int:
        return sum(1 for e in self.open_entries.values() if e.area == area)

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> dict:
        """可 JSON 序列化的账本快照，用于落盘。"""
        schema_snap = None
        if self.schema is not None:
            schema_snap = {
                "columns": dict(self.schema.columns),
                "has_header": self.schema.has_header,
                "delimiter": self.schema.delimiter,
                "quote": self.schema.quote,
                "extra_to_note": self.schema.extra_to_note,
            }
        return {
            "version": 2,
            "settled_offset": self.settled_offset,
            "record_count": self.record_count,
            "completed_shifts": self.completed_shifts,
            "header_consumed": self.header_consumed,
            "schema": schema_snap,
            "open_entries": {k: v.to_dict() for k, v in self.open_entries.items()},
            "hours_by_miner": dict(self.hours_by_miner),
            "hours_by_area": dict(self.hours_by_area),
            "present_by_area": dict(self.present_by_area),
            "stats": self.stats.as_dict(),
            "trail": list(self.trail) if self.keep_trail else [],
        }

    def restore(self, snap: Mapping[str, Any]) -> None:
        """从 ``snapshot()`` 恢复账本状态。"""
        self.settled_offset = int(snap.get("settled_offset", 0))
        self.record_count = int(snap.get("record_count", 0))
        self.completed_shifts = int(snap.get("completed_shifts", 0))
        self.header_consumed = bool(snap.get("header_consumed", False))
        schema_snap = snap.get("schema")
        if schema_snap:
            self.schema = Schema(
                columns={str(k): int(v) for k, v in schema_snap["columns"].items()},
                has_header=bool(schema_snap.get("has_header", False)),
                delimiter=schema_snap.get("delimiter", ","),
                quote=schema_snap.get("quote", '"'),
                extra_to_note=bool(schema_snap.get("extra_to_note", True)),
            )
        self.open_entries = {
            str(k): OpenEntry.from_dict(v)
            for k, v in (snap.get("open_entries") or {}).items()
        }
        self.hours_by_miner = {
            str(k): float(v) for k, v in (snap.get("hours_by_miner") or {}).items()
        }
        self.hours_by_area = {
            str(k): float(v) for k, v in (snap.get("hours_by_area") or {}).items()
        }
        self.present_by_area = {
            str(k): int(v) for k, v in (snap.get("present_by_area") or {}).items()
        }
        st = snap.get("stats") or {}
        self.stats = LedgerStats(**{
            k: int(st.get(k, 0)) for k in LedgerStats().as_dict().keys()
        })
        if snap.get("trail"):
            self.keep_trail = True
            self.trail = [(int(a), int(b)) for a, b in snap["trail"]]
        # schema 不持久化：续读时由首条新记录重新推断或由调用方设置。

    @classmethod
    def from_snapshot(
        cls,
        snap: Mapping[str, Any],
        schema: Optional[Schema] = None,
    ) -> "AttendanceLedger":
        ledger = cls(schema=schema)
        ledger.restore(snap)
        return ledger

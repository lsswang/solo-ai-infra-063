"""领域模型：井下考勤日志记录、事件、区域与矿灯/自救器凭条。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Tuple


class Event(str, Enum):
    """进出事件。"""

    ENTER = "enter"
    EXIT = "exit"

    @property
    def is_enter(self) -> bool:
        return self is Event.ENTER

    @property
    def is_exit(self) -> bool:
        return self is Event.EXIT


@dataclass(frozen=True)
class LogRecord:
    """一条已解析的井下定位逗号日志记录。

    字段
    ----
    index:
        该记录在整条流中的全局序号（从 0 开始，跨断流续读保持连续）。
    end_offset:
        记录终止符之后一个字节的绝对流偏移，用作幂等去重与检查点。
    miner_id / area:
        矿工标识与采区。
    timestamp:
        事件时间（秒）。可以是纪元秒或由日期时间解析得到的秒值。
    event:
        进/出事件。
    lamp_rack:
        领灯/还灯的灯架编号（可空）。
    note:
        备注（可能含折行与转义引号，已还原）。
    raw:
        原始字段元组（留底，不可变）。
    """

    index: int
    end_offset: int
    miner_id: str
    area: str
    timestamp: float
    event: Event
    lamp_rack: Optional[str]
    note: str
    raw: Tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "end_offset": self.end_offset,
            "miner_id": self.miner_id,
            "area": self.area,
            "timestamp": self.timestamp,
            "event": self.event.value,
            "lamp_rack": self.lamp_rack,
            "note": self.note,
        }


@dataclass
class OpenEntry:
    """一名尚未升井矿工的开放下井记录（用于工时结算）。"""

    miner_id: str
    area: str
    lamp_rack: Optional[str]
    enter_timestamp: float
    enter_index: int

    def to_dict(self) -> dict:
        return {
            "miner_id": self.miner_id,
            "area": self.area,
            "lamp_rack": self.lamp_rack,
            "enter_timestamp": self.enter_timestamp,
            "enter_index": self.enter_index,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "OpenEntry":
        return cls(
            miner_id=str(d["miner_id"]),
            area=str(d["area"]),
            lamp_rack=None if d.get("lamp_rack") is None else str(d["lamp_rack"]),
            enter_timestamp=float(d["enter_timestamp"]),
            enter_index=int(d["enter_index"]),
        )


# ---- 矿灯 / 自救器核查台 ---------------------------------------------------
class RackStatus(str, Enum):
    AVAILABLE = "available"
    MAINTENANCE = "maintenance"  # 充电架检修锁：暂停发灯
    EMPTY = "empty"


@dataclass
class LampRack:
    """充电架（灯架）。"""

    rack_id: str
    area: str
    lamps_available: int = 0
    maintenance_locked: bool = False

    @property
    def status(self) -> RackStatus:
        if self.maintenance_locked:
            return RackStatus.MAINTENANCE
        if self.lamps_available <= 0:
            return RackStatus.EMPTY
        return RackStatus.AVAILABLE


class DecisionCode(str, Enum):
    APPROVED = "approved"
    AREA_FULL = "area_full"  # 采区人数顶格
    CAP_EXCEEDED = "cap_exceeded"  # 压低人数帽后超出
    RACK_MAINTENANCE = "rack_maintenance"  # 灯架检修锁
    RACK_EMPTY = "rack_empty"  # 灯架无灯
    RACK_AREA_MISMATCH = "rack_area_mismatch"
    RACK_UNKNOWN = "rack_unknown"
    AREA_UNKNOWN = "area_unknown"
    LEGACY_UNREADABLE = "legacy_unreadable"


@dataclass(frozen=True)
class Decision:
    """复核结论。``allowed`` 为真表示正常发灯。"""

    allowed: bool
    code: DecisionCode
    message: str
    area: str
    miner_id: str
    lamp_rack: Optional[str] = None
    slip_id: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "code": self.code.value,
            "message": self.message,
            "area": self.area,
            "miner_id": self.miner_id,
            "lamp_rack": self.lamp_rack,
            "slip_id": self.slip_id,
        }


@dataclass(frozen=True)
class Slip:
    """已签发的下井凭条（冻结不可变，留底原貌）。"""

    slip_id: str
    miner_id: str
    area: str
    lamp_rack: Optional[str]
    issued_at: float
    version: str = "v1"
    payload: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "slip_id": self.slip_id,
            "miner_id": self.miner_id,
            "area": self.area,
            "lamp_rack": self.lamp_rack,
            "issued_at": self.issued_at,
            "version": self.version,
            "payload": dict(self.payload),
        }

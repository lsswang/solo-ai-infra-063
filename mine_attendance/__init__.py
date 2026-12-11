"""井下定位逗号日志流式考勤与矿灯核查台。

模块
====
* :mod:`mine_attendance.csvstream` —— 流式复杂逗号日志状态机；
* :mod:`mine_attendance.schema` —— 表头/字段与事件、时间解析；
* :mod:`mine_attendance.models` —— 记录、事件、灯架、凭条与结论；
* :mod:`mine_attendance.ledger` —— 可断流续读、幂等的在井工时账本；
* :mod:`mine_attendance.pipeline` —— 解析 + 结算 + 检查点/快照落盘管道；
* :mod:`mine_attendance.lampdesk` —— 矿灯与自救器领退核查台。
"""

from .csvstream import StreamingCSVParser, parse_all
from .ledger import AttendanceLedger, LedgerStats
from .lampdesk import LampDesk
from .models import (
    Decision,
    DecisionCode,
    Event,
    LampRack,
    LogRecord,
    OpenEntry,
    RackStatus,
    Slip,
)
from .pipeline import (
    AttendancePipeline,
    PersistState,
    PipelineStats,
    replay_full_stream,
    resume_ledger,
)
from .schema import (
    Schema,
    build_record,
    parse_event,
    parse_timestamp,
)

__all__ = [
    "StreamingCSVParser",
    "parse_all",
    "AttendanceLedger",
    "LedgerStats",
    "LampDesk",
    "Decision",
    "DecisionCode",
    "Event",
    "LampRack",
    "LogRecord",
    "OpenEntry",
    "RackStatus",
    "Slip",
    "AttendancePipeline",
    "PersistState",
    "PipelineStats",
    "replay_full_stream",
    "resume_ledger",
    "Schema",
    "build_record",
    "parse_event",
    "parse_timestamp",
]

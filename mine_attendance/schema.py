"""日志模式与字段解析。

支持带表头与无表头两种输入。表头通过中英文别名推断各列角色；无表头时按
位置映射，可用 ``columns`` 显式指定。时间支持纪元秒数值与常见日期时间格
式；进出事件支持中英文多种写法。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .models import Event, LogRecord

# 角色名
MINER = "miner"
AREA = "area"
TIMESTAMP = "timestamp"
EVENT = "event"
LAMP = "lamp_rack"
NOTE = "note"

ROLE_ALIASES: Dict[str, Tuple[str, ...]] = {
    MINER: (
        "miner_id", "minerid", "miner", "person_id", "person", "worker",
        "worker_id", "user_id", "card_id", "id", "矿工", "矿工号", "矿工编号",
        "人员", "人员编号", "工号", "编号", "姓名", "员工", "员工号",
    ),
    AREA: (
        "area", "zone", "section", "district", "panel", "working_area",
        "采区", "区域", "工作面", "巷道", "队", "班组", "队组", "地点",
        "位置", "矿区", "井区",
    ),
    TIMESTAMP: (
        "timestamp", "time", "ts", "datetime", "date", "event_time",
        "log_time", "occurred_at", "时间", "日期", "打卡时间", "事件时间",
        "发生时间", "时刻", "记录时间",
    ),
    EVENT: (
        "event", "direction", "inout", "in_out", "action", "type", "status",
        "事件", "进出", "方向", "进出入", "类型", "状态", "动作", "类别",
    ),
    LAMP: (
        "lamp_rack", "lamp", "rack", "rack_id", "lamp_id", "lamp_no",
        "lamp_number", "light", "灯架", "灯架号", "矿灯", "矿灯号", "灯号",
        "灯具", "灯位", "充电架", "灯柜",
    ),
    NOTE: (
        "note", "notes", "remark", "remarks", "comment", "comments",
        "memo", "message", "memo_text", "备注", "说明", "附注", "注释",
        "摘要", "描述", "内容",
    ),
}

_NORMALIZE_RE = re.compile(r"[^0-9a-z一-鿿]+")
_ROLES = (MINER, AREA, TIMESTAMP, EVENT, LAMP, NOTE)

_ENTER_TOKENS = {
    "enter", "entered", "in", "into", "down", "downhole", "ingress",
    "下井", "入井", "进井", "进", "下", "进入", "进坑", "入坑",
    "1", "i", "e", "yes", "y", "true", "+", "签到", "上班",
}
_EXIT_TOKENS = {
    "exit", "exited", "out", "leave", "left", "up", "uphole", "egress",
    "升井", "出井", "上井", "出", "上", "离开", "出坑", "升坑",
    "0", "o", "x", "no", "n", "false", "-", "签退", "下班",
}


def _normalize(name: str) -> str:
    return _NORMALIZE_RE.sub("", name.strip().lower().lstrip("﻿"))


_ALIAS_LOOKUP: Dict[str, str] = {}
for _role, _aliases in ROLE_ALIASES.items():
    for _a in _aliases:
        _ALIAS_LOOKUP[_normalize(_a)] = _role


class FieldParseError(ValueError):
    """单条记录的字段无法解析（被跳过并计入错误统计）。"""


def parse_event(value: str) -> Optional[Event]:
    token = _normalize(value)
    if token in _ENTER_TOKENS:
        return Event.ENTER
    if token in _EXIT_TOKENS:
        return Event.EXIT
    return None


_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%H:%M:%S",
    "%H:%M",
)
_ISO_TZ_RE = re.compile(r"^(.*?)(Z|[+-]\d{2}:\d{2})$")


def parse_timestamp(value: str) -> float:
    """把时间字段解析为秒。

    数值直接作为纪元秒；日期时间转换为以 UTC 为基准的纪元秒（只用于求差，
    时区一致性不影响时长）。带 ``Z``/``+08:00`` 偏移的时间会先归一化。
    """
    s = value.strip()
    if not s:
        raise FieldParseError("空时间")
    # 数值（纪元秒）
    try:
        return float(s)
    except ValueError:
        pass

    norm = s.replace("T", " ")
    m = _ISO_TZ_RE.match(norm)
    tz = None
    if m:
        norm = m.group(1).strip()
        tz = m.group(2)
    for fmt in _TIME_FORMATS:
        try:
            dt = datetime.strptime(norm, fmt)
        except ValueError:
            continue
        if fmt in ("%H:%M:%S", "%H:%M"):
            # 仅时间：以 1970-01-01 为基准；求差仍有效（跨天除外）。
            epoch = datetime(1970, 1, 1, dt.hour, dt.minute, dt.second)
            return calendar.timegm(epoch.timetuple()) + dt.microsecond / 1e6
        if tz and tz not in ("Z",):
            # 手工加偏移
            sign = 1 if tz[0] == "+" else -1
            hh, mm = int(tz[1:3]), int(tz[4:6])
            offset = sign * (hh * 3600 + mm * 60)
            return calendar.timegm(dt.timetuple()) + dt.microsecond / 1e6 - offset
        return calendar.timegm(dt.timetuple()) + dt.microsecond / 1e6
    raise FieldParseError(f"无法解析时间: {value!r}")


@dataclass
class Schema:
    """列角色到索引的映射。"""

    columns: Dict[str, int]
    has_header: bool = False
    delimiter: str = ","
    quote: str = '"'
    extra_to_note: bool = True

    # ------------------------------------------------------------------ 推断
    @classmethod
    def infer(cls, fields: Sequence[str]) -> Optional["Schema"]:
        """若 ``fields`` 看起来像表头，返回 schema；否则返回 None。"""
        if len(fields) < 3:
            return None
        normed = [_normalize(f) for f in fields]
        # 跳过完全重复/空白列
        roles: Dict[str, List[int]] = {}
        matches = 0
        for i, n in enumerate(normed):
            role = _ALIAS_LOOKUP.get(n)
            if role is None:
                # 允许“人员编号(矿工号)”这类复合列名包含别名
                for alias, r in _ALIAS_LOOKUP.items():
                    if alias and alias in n:
                        role = r
                        break
            if role is not None:
                roles.setdefault(role, []).append(i)
                if role in (EVENT, TIMESTAMP):
                    matches += 1
                else:
                    matches += 1
        # 至少命中两个不同角色，且包含时间或事件之一，才判定为表头。
        if len(roles) < 2:
            return None
        if EVENT not in roles and TIMESTAMP not in roles:
            return None
        columns: Dict[str, int] = {}
        for role in _ROLES:
            idxs = roles.get(role)
            if idxs:
                columns[role] = idxs[0]
        # 未被识别的列若出现在备注之前，不强行并入。
        return cls(columns=columns, has_header=True)

    # ------------------------------------------------------------------ 构造
    @classmethod
    def positional(
        cls,
        names: Sequence[str] | None = None,
        *,
        delimiter: str = ",",
        quote: str = '"',
    ) -> "Schema":
        if names is None:
            names = (MINER, AREA, TIMESTAMP, EVENT, LAMP, NOTE)
        columns = {role: i for i, role in enumerate(names) if role}
        return cls(columns=columns, has_header=False, delimiter=delimiter, quote=quote)

    def resolve(self, fields: Sequence[str]) -> Mapping[str, str]:
        """按角色取字段值（越界为空串）。"""
        out: Dict[str, str] = {}
        for role, idx in self.columns.items():
            out[role] = fields[idx] if idx < len(fields) else ""
        if self.extra_to_note and NOTE in self.columns:
            note_idx = self.columns[NOTE]
            if len(fields) > note_idx + 1:
                # 多余列并入备注（极少见，通常是格式漂移）。
                extra = self.delimiter.join(fields[note_idx + 1:])
                out[NOTE] = (out[NOTE] + self.delimiter + extra) if out[NOTE] else extra
        return out


def build_record(
    fields: Sequence[str],
    schema: Schema,
    index: int,
    end_offset: int,
) -> LogRecord:
    """把一条原始字段列表解析为 ``LogRecord``。"""
    resolved = schema.resolve(fields)
    miner = (resolved.get(MINER) or "").strip().lstrip("﻿")
    area = (resolved.get(AREA) or "").strip().lstrip("﻿")
    if not miner:
        raise FieldParseError("缺少矿工标识")
    raw_event = resolved.get(EVENT, "")
    event = parse_event(raw_event)
    if event is None:
        raise FieldParseError(f"无法识别的进出事件: {raw_event!r}")
    ts = parse_timestamp(resolved.get(TIMESTAMP, ""))
    lamp = (resolved.get(LAMP) or "").strip()
    note = resolved.get(NOTE) or ""
    if not area:
        raise FieldParseError("缺少采区")
    return LogRecord(
        index=index,
        end_offset=end_offset,
        miner_id=miner,
        area=area,
        timestamp=ts,
        event=event,
        lamp_rack=lamp or None,
        note=note,
        raw=tuple(fields),
    )

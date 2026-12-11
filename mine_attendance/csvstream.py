"""流式复杂逗号日志状态机（RFC 4180 放宽模式）。

支持
====
* 引号字段；字段内逗号与换行（``\\n`` / ``\\r\\n`` / ``\\r``）均视为内容；
* 引号字段内成对双引号 ``""`` 还原为字面 ``"``；
* 任意字节切点：成对转义引号中间、``\\r\\n`` 中间、UTF-8 汉字中间；
* 空包、单字节喂入、短流、末行残缺截断；
* 以“记录结束（含终止符）”为粒度的绝对字节检查点 ``checkpoint``，
  供断流续读；``start_offset`` / ``start_record_index`` 支持从检查点接续。

记录语义与 Python ``csv.reader``（``newline=''``）一致：完全空行交付空记录
``[]``；仅含分隔符/引号的行交付对应空字段。解析器在字节层面工作——多字节
UTF-8 字符只是字段内容字节，切在任意位置都不影响结果，只在整条记录交付时
才解码。
"""

from __future__ import annotations

import re
from typing import Callable, List, Optional, Union

RECORD = List[str]
RecordCallback = Callable[[RECORD], None]

_U = 0  # 未引用
_Q = 1  # 引用内
_A = 2  # 收尾引号之后

Chunk = Union[bytes, bytearray, memoryview, str]


class StreamingCSVParser:
    """增量 CSV 状态机。

    参数
    ----
    on_record:
        每收齐一条记录立即调用（参数为字段字符串列表）。
    delimiter / quote:
        单字节分隔符与引号，默认 ``,`` 与 ``"``。
    start_offset:
        绝对字节偏移起点（断流续读时等于上次落盘检查点）。
    start_record_index:
        本解析器交付的第一条记录的全局序号（续读时等于检查点处的记录数）。
    encoding / errors:
        记录交付时字段的解码方式。
    """

    __slots__ = (
        "_cb",
        "_delim",
        "_quote",
        "_quote_b",
        "_special",
        "_enc",
        "_errors",
        "_pos",
        "_checkpoint",
        "_start_offset",
        "_start_record_index",
        "_first_preview_byte",
        "_first_preview",
        "_records",
        "state",
        "field",
        "fields",
        "quoted_field",
        "quote_pending",
        "pending_cr",
    )

    def __init__(
        self,
        on_record: Optional[RecordCallback] = None,
        *,
        delimiter: Union[bytes, str] = b",",
        quote: Union[bytes, str] = b'"',
        start_offset: int = 0,
        start_record_index: int = 0,
        encoding: str = "utf-8",
        errors: str = "strict",
    ) -> None:
        if isinstance(delimiter, str):
            delimiter = delimiter.encode("utf-8")
        if isinstance(quote, str):
            quote = quote.encode("utf-8")
        if len(delimiter) != 1 or len(quote) != 1:
            raise ValueError("delimiter 与 quote 必须是单字节")
        self._cb = on_record
        self._delim = delimiter[0]
        self._quote = quote[0]
        self._quote_b = quote
        cls = b"".join(
            re.escape(bytes([b])) for b in (self._delim, self._quote, 0x0D, 0x0A)
        )
        self._special = re.compile(b"[" + cls + b"]")
        self._enc = encoding
        self._errors = errors
        self._start_offset = start_offset
        self._pos = start_offset
        self._checkpoint = start_offset
        self._start_record_index = start_record_index
        self._first_preview_byte: Optional[int] = None
        self._first_preview: Optional[RECORD] = None
        self._records = 0
        # 增量状态
        self.state = _U
        self.field = bytearray()
        self.fields: List[str] = []
        self.quoted_field = False
        self.quote_pending = False
        self.pending_cr = False

    # ------------------------------------------------------------------ 属性
    @property
    def checkpoint(self) -> int:
        """最后一条已交付记录结束处的绝对字节偏移（安全续读起点）。"""
        return self._checkpoint

    @property
    def position(self) -> int:
        """已消费到的绝对字节偏移（起始偏移 + 已喂入字节数）。"""
        return self._pos

    @property
    def start_offset(self) -> int:
        return self._start_offset

    @property
    def start_record_index(self) -> int:
        return self._start_record_index

    @property
    def records_emitted(self) -> int:
        """本解析器实例已交付的记录条数。"""
        return self._records

    @property
    def next_record_index(self) -> int:
        """下一条将交付记录的全局序号。"""
        return self._start_record_index + self._records

    @property
    def first_preview_byte(self) -> Optional[int]:
        """首条记录预览发生时的绝对字节偏移（记录终止符之后）。"""
        return self._first_preview_byte

    @property
    def first_preview(self) -> Optional[RECORD]:
        return self._first_preview

    @property
    def total_fed_bytes(self) -> int:
        return self._pos - self._start_offset

    # ------------------------------------------------------------------ 喂入
    def feed(self, chunk: Chunk) -> int:
        """喂入一段连续字节；返回本次交付（收齐）的记录条数。"""
        if isinstance(chunk, str):
            chunk = chunk.encode(self._enc)
        elif isinstance(chunk, (bytearray, memoryview)):
            chunk = bytes(chunk)
        n = len(chunk)
        if n == 0:
            return 0

        produced = 0

        # 挂起的 CR：判断其是否为 CRLF 的前半。
        if self.pending_cr:
            self.pending_cr = False
            if chunk[0] == 0x0A:
                self._pos += 1
                produced += self._finalize(self._pos)
                chunk = chunk[1:]
                n -= 1
                if n == 0:
                    return produced
            else:
                produced += self._finalize(self._pos)
                # 不消费首字节，它属于下一条记录。

        # 挂起的引号：上一段以引号结尾，用当前首字节判定转义还是收尾。
        if self.quote_pending:
            if chunk[0] == self._quote:
                self.field.append(self._quote)  # "" -> "
                self._pos += 1
                chunk = chunk[1:]
                n -= 1
                self.quote_pending = False
                if n == 0:
                    return produced
            else:
                self.quote_pending = False
                self.state = _A
                # 当前字节按收尾引号之后的状态处理。

        if n == 1:
            return produced + self._feed_one(chunk[0])
        return produced + self._feed_many(chunk)

    feed_bytes = feed
    receive = feed

    def _feed_one(self, b: int) -> int:
        """处理单个字节（增量状态机）。"""
        state = self.state
        if state == _Q:
            if b == self._quote:
                self.quote_pending = True
            else:
                self.field.append(b)
            self._pos += 1
            return 0

        if state == _A:
            if b == self._delim:
                self._end_field()
                self.state = _U
                self._pos += 1
                return 0
            if b == 0x0A:
                self._pos += 1
                return self._finalize(self._pos)
            if b == 0x0D:
                self._pos += 1
                self.pending_cr = True
                return 0
            self.field.append(b)
            self.state = _U
            self._pos += 1
            return 0

        if b == self._delim:
            self._end_field()
            self._pos += 1
            return 0
        if b == 0x0A:
            self._pos += 1
            return self._finalize(self._pos)
        if b == 0x0D:
            self._pos += 1
            self.pending_cr = True
            return 0
        if b == self._quote and not self.field and not self.quoted_field:
            self.state = _Q
            self.quoted_field = True
            self._pos += 1
            return 0
        self.field.append(b)
        self._pos += 1
        return 0

    def _feed_many(self, data: bytes) -> int:
        produced = 0
        n = len(data)
        i = 0
        search = self._special.search
        quote = self._quote
        quote_b = self._quote_b
        delim = self._delim

        while i < n:
            if self.pending_cr:
                self.pending_cr = False
                if data[i] == 0x0A:
                    i += 1
                    self._pos += 1
                    produced += self._finalize(self._pos)
                    continue
                produced += self._finalize(self._pos)
                continue

            if self.quote_pending:
                if data[i] == quote:
                    self.field.append(quote)
                    self.quote_pending = False
                    i += 1
                    self._pos += 1
                    continue
                self.quote_pending = False
                self.state = _A
                continue

            state = self.state

            if state == _Q:
                q = data.find(quote_b, i)
                if q < 0:
                    self.field.extend(data[i:])
                    self._pos += n - i
                    break
                if q > i:
                    self.field.extend(data[i:q])
                    self._pos += q - i
                i = q
                if i + 1 < n:
                    if data[i + 1] == quote:
                        self.field.append(quote)  # "" -> "
                        i += 2
                        self._pos += 2
                    else:
                        self.state = _A
                        i += 1
                        self._pos += 1
                else:
                    self.quote_pending = True
                    i += 1
                    self._pos += 1
                continue

            if state == _A:
                b = data[i]
                if b == delim:
                    self._end_field()
                    self.state = _U
                elif b == 0x0A:
                    i += 1
                    self._pos += 1
                    produced += self._finalize(self._pos)
                    continue
                elif b == 0x0D:
                    self.pending_cr = True
                else:
                    self.field.append(b)
                    self.state = _U
                i += 1
                self._pos += 1
                continue

            # 未引用状态：跳到下一个特殊字节。
            m = search(data, i)
            if m is None:
                self.field.extend(data[i:])
                self._pos += n - i
                break
            idx = m.start()
            if idx > i:
                self.field.extend(data[i:idx])
                self._pos += idx - i
            i = idx
            b = data[i]
            if b == delim:
                self._end_field()
                i += 1
                self._pos += 1
            elif b == 0x0A:
                i += 1
                self._pos += 1
                produced += self._finalize(self._pos)
            elif b == 0x0D:
                i += 1
                self._pos += 1
                self.pending_cr = True
            elif b == self._quote and not self.field and not self.quoted_field:
                self.state = _Q
                self.quoted_field = True
                i += 1
                self._pos += 1
            else:
                self.field.append(b)
                i += 1
                self._pos += 1

        return produced

    # ------------------------------------------------------------------ 内部
    def _end_field(self) -> None:
        self.fields.append(self._decode(self.field))
        self.field = bytearray()
        self.quoted_field = False

    def _decode(self, buf: bytearray) -> str:
        if not buf:
            return ""
        if self._errors == "strict":
            try:
                return bytes(buf).decode(self._enc)
            except UnicodeDecodeError:
                return bytes(buf).decode(self._enc, "replace")
        return bytes(buf).decode(self._enc, self._errors)

    def _finalize(self, end_pos: int) -> int:
        if not (self.fields or self.field or self.quoted_field):
            record: RECORD = []
        else:
            record = self.fields
            record.append(self._decode(self.field))

        self.fields = []
        self.field = bytearray()
        self.quoted_field = False
        self.state = _U
        self.quote_pending = False
        self.pending_cr = False
        self._checkpoint = end_pos
        self._records += 1
        if self._first_preview_byte is None:
            self._first_preview_byte = end_pos
            self._first_preview = list(record)
        if self._cb is not None:
            self._cb(record)
        return 1

    # ------------------------------------------------------------------ 收尾
    def finish(self) -> int:
        """输入结束：按“末行残缺截断”语义交付残余记录。"""
        produced = 0
        if self.quote_pending:
            # 流在引号处结束：视为收尾引号。
            self.quote_pending = False
            self.state = _A
        if self.pending_cr:
            # 流以单独 CR 结束：它就是记录终止符。
            self.pending_cr = False
            produced += self._finalize(self._pos)
        if (
            self.state == _Q
            or self.state == _A
            or self.fields
            or self.field
            or self.quoted_field
        ):
            self.state = _U
            produced += self._finalize(self._pos)
        return produced

    close = finish

    def __enter__(self) -> "StreamingCSVParser":
        return self

    def __exit__(self, *exc) -> None:
        self.finish()

    def pending_preview(self) -> bytes:
        """当前残行已缓存的字段字节（不改变状态）。"""
        return bytes(self.field)


def parse_all(data: Chunk, **kwargs) -> List[RECORD]:
    """一次性把整段字节解析为记录列表（测试用基准/停顿点为零）。"""
    out: List[RECORD] = []
    p = StreamingCSVParser(out.append, **kwargs)
    p.feed(data)
    p.finish()
    return out

"""流式复杂逗号日志状态机测试：全切分、跨块转义引号、行内换行、残行。"""

import csv
import io
import random

import pytest

from mine_attendance.csvstream import StreamingCSVParser, parse_all


def oracle(text: str):
    return list(csv.reader(io.StringIO(text, newline="")))


def run_stream(raw: bytes, cuts) -> list:
    got = []
    parser = StreamingCSVParser(got.append)
    prev = 0
    for c in cuts:
        parser.feed(raw[prev:c])
        prev = c
    parser.feed(raw[prev:])
    parser.finish()
    return got


SAMPLES = [
    "",
    "\n",
    "a\n",
    "a\n\n",
    "a\n\nb\n",
    ",\n",
    '""\n',
    "1,2\n\n3,4\n",
    'id,note\n1,"a\nb"\n2,"x""y"\n',
    'a,"b""c"\n',
    '"a"b,c\n',
    'a"b,c\n',
    "a\r\nb\r\n",
    "a\rb\r",
    "a\r\n\r\nb\n",
    'a,"b\r\nc"\r\nd,"e\nf"\n',
    '1,"张三\n李四",3\n4,"王""五",6\n',
    'mine,灯架,备注\r\nA,1,"换行\n备注"\r\nB,2,"引号""测试"\r\n',
    '""""\n',
]


@pytest.mark.parametrize("text", SAMPLES)
def test_whole_matches_oracle(text):
    assert parse_all(text.encode("utf-8")) == oracle(text)


@pytest.mark.parametrize("text", SAMPLES)
def test_every_single_split(text):
    raw = text.encode("utf-8")
    expected = oracle(text)
    for cut in range(len(raw) + 1):
        assert run_stream(raw, [cut]) == expected, f"split at {cut}"


@pytest.mark.parametrize("text", SAMPLES)
def test_byte_by_byte(text):
    raw = text.encode("utf-8")
    assert run_stream(raw, list(range(1, len(raw) + 1))) == oracle(text)


@pytest.mark.parametrize("text", SAMPLES)
def test_random_splits(text):
    raw = text.encode("utf-8")
    expected = oracle(text)
    rng = random.Random(0xC0FFEE)
    n = len(raw)
    for _ in range(200):
        k = rng.randint(0, min(n, 8))
        cuts = sorted(rng.sample(range(n + 1), k))
        assert run_stream(raw, cuts) == expected, f"cuts={cuts}"


def test_escaped_quote_split_in_the_middle():
    """正好劈在成对转义引号中间的切点。"""
    # 引号字节位于第 7、8 位（'1,"a""b"\n' 里的 "" 中间）。
    text = '1,"a""b"\n'
    raw = text.encode("utf-8")
    quote_positions = [i for i, b in enumerate(raw) if b == ord('"')]
    # 在每个相邻引号之间切开：即把 "" 拆到两块。
    for pos in quote_positions:
        assert run_stream(raw, [pos]) == oracle(text)
        assert run_stream(raw, [pos, pos + 1]) == oracle(text)


def test_newline_split_in_the_middle_of_crlf():
    text = "1,a\r\n2,b\r\n"
    raw = text.encode("utf-8")
    for i in range(len(raw)):
        assert run_stream(raw, [i]) == oracle(text)
        assert run_stream(raw, [i, i + 1]) == oracle(text)


def test_chinese_char_split_in_the_middle():
    text = '1,"换行\n备注",2\n'
    raw = text.encode("utf-8")
    expected = oracle(text)
    # UTF-8 汉字每字 3 字节，在每个字节边界切。
    for i in range(len(raw) + 1):
        assert run_stream(raw, [i]) == expected


def test_inline_newline_only_terminates_outside_quotes():
    text = 'id,note\n1,"换行\n仍属同一行"\n2,"正常"\n'
    rows = parse_all(text.encode("utf-8"))
    assert len(rows) == 3
    assert rows[1] == ["1", "换行\n仍属同一行"]
    assert rows[2] == ["2", "正常"]


def test_pending_row_is_held_until_bytes_arrive():
    got = []
    parser = StreamingCSVParser(got.append)
    parser.feed(b'1,"a\nb')   # 引号未闭合，行内换行也在缓存中
    assert got == []
    assert parser.checkpoint == 0
    parser.feed(b'"\n')       # 闭合引号并结束记录
    assert got == [["1", "a\nb"]]
    assert parser.checkpoint == len(b'1,"a\nb"\n')


def test_trailing_partial_row_at_eof():
    got = []
    parser = StreamingCSVParser(got.append)
    parser.feed(b"1,abc")
    assert got == []
    parser.finish()
    assert got == [["1", "abc"]]


def test_trailing_partial_quoted_row_at_eof():
    got = []
    parser = StreamingCSVParser(got.append)
    parser.feed(b'1,"ab')
    parser.finish()
    assert got == [["1", "ab"]]


def test_exact_trailing_newline_no_phantom_row():
    got = []
    parser = StreamingCSVParser(got.append)
    parser.feed(b"1,a\n2,b\n")
    parser.finish()
    assert got == [["1", "a"], ["2", "b"]]


def test_empty_chunks_are_noops():
    got = []
    parser = StreamingCSVParser(got.append)
    for _ in range(5):
        parser.feed(b"")
    parser.feed(b"1,a\n")
    parser.feed(b"")
    parser.finish()
    assert got == [["1", "a"]]


def test_checkpoints_identical_across_any_split():
    """不同切法下，每条记录结束的字节检查点必须完全一致。"""
    text = 'A,B\n1,"x\ny"\n2,"p""q"\n3,ok\n'
    raw = text.encode("utf-8")

    def ends(cuts):
        out = []
        p = StreamingCSVParser(lambda _r: out.append(p.checkpoint))
        prev = 0
        for c in cuts:
            p.feed(raw[prev:c])
            prev = c
        p.feed(raw[prev:])
        p.finish()
        return out, p.checkpoint, p.first_preview_byte

    baseline = ends([])
    assert baseline[0] == [4, 12, 21, 26]
    n = len(raw)
    for cut in range(n + 1):
        assert ends([cut]) == baseline
    assert ends(list(range(1, n))) == baseline


def test_resume_from_checkpoint_reparse_remainder():
    text = 'A,B\n1,"x\ny"\n2,ok\n'
    raw = text.encode("utf-8")
    whole = parse_all(raw)
    first = StreamingCSVParser()
    first.feed(raw)
    cp_after_first = None
    # 取第一条记录结束后的检查点。
    parser1 = StreamingCSVParser()
    first_end = []

    def cb(_r):
        first_end.append(parser1.checkpoint)

    parser1._cb = cb
    parser1.feed(raw)
    cp = first_end[0]
    rest = StreamingCSVParser(start_offset=cp, start_record_index=1)
    rest_rows = []
    rest._cb = rest_rows.append
    rest.feed(raw[cp:])
    rest.finish()
    assert rest_rows == whole[1:]
    assert rest.checkpoint == len(raw)
    assert rest.next_record_index == len(whole)

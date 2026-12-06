"""输出流写不出的字符怎样写（ADR 0041 决策三「写不出的字符」条）：`as_written` 给出一段文字在某种编码的输出流上写出来的样子，与按
`ESCAPE_ERRORS` 写进那种输出流的字节相同。"""
import io

import pytest

from gherkai_runtime.unwritable import ESCAPE_ERRORS, as_written

_TEXT = "a é 中 😀 \udc80"


@pytest.mark.parametrize("encoding, written", [
    ("utf-8", "a é 中 😀 \\udc80"),                          # UTF-8 只写不出不成对的代理项
    ("latin-1", "a é \\u4e2d \\ud83d\\ude00 \\udc80"),        # latin-1 写得出 é；基本平面之外的字符写成一对代理项的转义
    ("ascii", "a \\u00e9 \\u4e2d \\ud83d\\ude00 \\udc80"),
], ids=["utf-8", "latin-1", "ascii"])
def test_as_written_is_what_the_stream_writes(encoding, written):
    """`as_written` 的结果逐字是期望的写法；同一段文字按 `ESCAPE_ERRORS` 写进那种编码的输出流，写出的字节按那种编码解码之后是同一段。"""
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors=ESCAPE_ERRORS, newline="")
    stream.write(_TEXT)
    stream.flush()
    assert (as_written(_TEXT, encoding), stream.buffer.getvalue().decode(encoding)) == (written, written)


def test_as_written_gives_back_text_the_stream_can_write():
    """全部写得出的文字原样返回。"""
    assert as_written("中文 é", "utf-8") == "中文 é"

"""输出流写不出的字符怎样写（ADR 0041 决策三「写不出的字符」条）：写成 JSON 的转义，每个码点写成 `\\uXXXX`，基本平面之外的写成一对
代理项的转义。规则只在这里：命令行工具的两个输出流按它写（`gherkai_cli.console`），人读输出里要排版的文字在排版之前按它转义
（`textui`），两处写出的是同一种写法。

不用解释器自带的 backslashreplace：它把 U+0080 至 U+00FF 写成 `\\xNN`、把基本平面之外的写成 `\\UNNNNNNNN`，都不是 JSON 的转义，非 UTF-8
终端上 `--json` 的输出因此不是标准 JSON。写不出的字符在 `--json` 里只会出现在字符串里（键与取值都是），写成 `\\uXXXX` 时整份文档仍是
标准 JSON，读回的值与原值相同。
"""
from __future__ import annotations

import codecs

__all__ = ["ESCAPE_ERRORS", "as_written"]

# 编码错误处理函数的登记名：输出流以 `errors=ESCAPE_ERRORS` 写，写不出的字符经 `_json_escape` 写成转义
ESCAPE_ERRORS = "gherkai.json-escape"


def _json_escape(error: UnicodeError) -> tuple[str, int]:
    """编码错误的处理函数：写不出的那一段换成 `\\uXXXX` 转义，从那一段之后接着编码。只处理编码，解码错误照常抛出。"""
    if not isinstance(error, UnicodeEncodeError):
        raise error
    parts = []
    for ch in error.object[error.start:error.end]:
        code = ord(ch)
        if code > 0xFFFF:
            code -= 0x10000
            parts.append(f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}")
        else:
            parts.append(f"\\u{code:04x}")
    return "".join(parts), error.end


codecs.register_error(ESCAPE_ERRORS, _json_escape)


def as_written(text: str, encoding: str) -> str:
    """`text` 在编码为 `encoding` 的输出流上写出来的样子：这个编码写不出的字符是转义，其余照原样。全部写得出时返回 `text` 本身。

    写不出的判据只看编码本身：输出流原本能把不成对的代理项还原成原来字节的环境（Linux 上 C 区域或解释器的 UTF-8 模式下），代理项
    同样算写不出（ADR 0041 决策三「写不出的字符」条的边界）。"""
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return text.encode(encoding, errors=ESCAPE_ERRORS).decode(encoding)
    return text

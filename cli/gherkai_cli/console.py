"""命令行的进度与诊断输出（ADR 0047）：一个函数，供 `__main__` 与各编排模块共用；以及两个输出流遇到写不出的字符时的写法（ADR 0041
决策三「写不出的字符」条），由命令行工具的入口进门设好一次，带 `--json` 的命令在解析完参数之后另设一次标准输出。"""
from __future__ import annotations

import codecs
import sys


def progress(*args, **kwargs) -> None:
    """进度/诊断输出 → stderr（业界惯例：stdout 留给该命令的核心产出/数据，stderr 给所有诊断）。

    这样 `gherkai run … --json > r.json` 拿到纯净 JSON、`gherkai run … > summary.txt` 拿到纯净文本汇总，
    进度（plan/event/run_id/RunReport 落点）照样在终端可见、不污染被重定向的主输出。

    **stderr 上的进度与诊断行不上色（即终端默认前景色）是有意约定**：默认色专属 cli main/core 的进度输出
    （含 `[core …:event]`），与 worker 透传行的调色板物理不相交——worker 前缀调色板有意排除白/默认色，也排除红绿
    （红绿留给判定语义；见 subprocess_engine._ANSI_COLORS），故并发批量运行期间「core 说的」恒默认色、「worker 透传的」
    恒有色，一眼可分。stdout 上的汇总树与表格按 ADR 0047 使用语义颜色，但只在批量运行结束后输出、不与透传行交错；
    给 stderr 进度行加色前先考虑这条约定。
    """
    kwargs.setdefault("file", sys.stderr)
    print(*args, **kwargs)


# 写不出的字符写成 JSON 的转义：每个码点写成 `\uXXXX`，基本平面之外的写成一对代理项的转义。不用解释器自带的 backslashreplace：它把
# U+0080 至 U+00FF 写成 `\xNN`、把基本平面之外的写成 `\UNNNNNNNN`，都不是 JSON 的转义，非 UTF-8 终端上 `--json` 的输出因此不是标准 JSON。
# 写不出的字符在 `--json` 里只会出现在字符串里（键与取值都是），写成 `\uXXXX` 时整份文档仍是标准 JSON，读回的值与原值相同。
_JSON_ESCAPE = "gherkai.json-escape"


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


codecs.register_error(_JSON_ESCAPE, _json_escape)


def escape_unencodable_output() -> None:
    """标准输出与标准错误遇到当前编码写不出的字符（不成对的代理项；非 UTF-8 终端上的非 ASCII 字符）时写成转义，不以编码错误结束
    （ADR 0041 决策三「写不出的字符」条）。

    命令行工具的入口（`__main__.main`）进门调用，一处设好两个流，各命令不逐个处理自己的输出：部署命令经同一个入口执行；submit 启动的
    两种后台进程同样经它启动，回报之后改接日志时只换流对象底下的描述符（`handoff.redirect_output`），写进日志的文字是同一种写法。
    流对象没有 `reconfigure`（被换成了别的对象）时不动它。

    Nova Act 的 worker 一侧的同一种做法是 `engines/novaact/gherkai_worker_novaact/lib/output_encoding.py` 的 `write_utf8_output`（worker
    包不依赖命令行工具，各写一份）。差别在编码：这里的人读输出与标准错误给终端读，沿用终端的编码（带 `--json` 的命令在不是 UTF-8 的
    终端上，标准输出只写 ASCII，见 `write_json_output_as_ascii_unless_utf8`）；worker 的输出给命令行工具与后端读，编码一并定成 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors=_JSON_ESCAPE)


def write_json_output_as_ascii_unless_utf8() -> None:
    """带 `--json` 的命令在标准输出的编码不是 UTF-8 时，把标准输出改成只写 ASCII：非 ASCII 字符一律写成转义（`_json_escape`，基本平面
    之外的写成一对代理项的转义），这个编码写得出的那部分同样如此（ADR 0041 决策三「写不出的字符」条）。

    依据：只转义写不出的字符时，latin-1 一类编码写得出的 `é` 按那个编码的字节写出，整份文档按 UTF-8 读不回；全是 ASCII 的文档按 UTF-8
    读与按终端的编码读是同一份标准 JSON。`--json` 里非 ASCII 字符只出现在字符串里，写成转义之后读回的值不变。输出编码本来就是 UTF-8
    时不动它，写出的字节不变。标准错误不动：上面的诊断给人读，与人读输出一样沿用终端的编码、只转义写不出的字符。

    命令行工具的入口（`__main__.main`）解析完参数、看到这条命令带 `--json` 时调用一次，在这条命令的任何输出之前；各命令不逐个改序列化
    的写法。在 `escape_unencodable_output` 之后调用，流对象没有 `reconfigure` 时同样不动它。"""
    stream = sys.stdout
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None or codecs.lookup(stream.encoding).name == "utf-8":
        return
    reconfigure(encoding="ascii", errors=_JSON_ESCAPE)

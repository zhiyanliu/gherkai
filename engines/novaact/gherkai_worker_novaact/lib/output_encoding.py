"""worker 写出的文本的编码（ADR 0037 决策 7「标准 JSON」条的写的一方）：写到标准输出、标准错误与事件流的文本一律按 UTF-8 写，不随本机的
区域设置与解释器的输出编码设置（`PYTHONIOENCODING`）；UTF-8 写不出的只有代理项（U+D800 至 U+DFFF 的码点），逐个写成 JSON 的转义
`\\udXXX`，其余字符照原样。

依据：命令行工具按 UTF-8 读 worker 的能力自述与匹配查询的回答（ADR 0036「4.」「回答的读法」条），core 按 UTF-8 读事件行（ADR 0024
「事件的读法」条）。随本机的编码写时，同一份内容在不是 UTF-8 的环境里写不出，worker 以编码错误结束，引擎因为与它的能力无关的原因被判为
不可用。本机的输出编码本来就是 UTF-8、内容里没有代理项时，写出的字节不变。

代理项在能力自述、匹配查询的回答与事件行里只出现在 JSON 字符串内（使用方 step 的模式可以带它，ADR 0036「4.」），写成 `\\udXXX` 之后仍是
标准 JSON，与 Midscene 的 worker 在这三处的写法（`JSON.stringify`）相同。读回的值：不成对的代理项与原值相同；一个高代理项紧跟一个低代理项
时（Python 的字符串里这是两个码点），读的一方把这两个转义读成它们合成的那一个基本平面之外的字符，与原值不同，因为 JSON 的转义分不出这两种
写法。事件行里的字符串带代理项时，core 按协议拒收这一条（ADR 0024「事件的读法」条第 13 项）：这里的转义让 worker 写得出它、不以编码错误
结束，不改变它不合协议这一点。

命令行工具一侧的同一种做法：写法的规则在 `runtime/gherkai_runtime/unwritable.py`（编码错误处理函数的登记名 `ESCAPE_ERRORS`），由
`cli/gherkai_cli/console.py` 的 `escape_unencodable_output` 设到两个输出流上（worker 包不依赖命令行工具、runtime 与 core，各写一份）。
两处的差别：命令行工具的人读输出与标准错误给终端读，沿用终端的编码、只换写不出时的写法，终端的编码不是 UTF-8 时写不出的不只代理项，所以
它另有自己的处理函数；带 `--json` 的命令在不是 UTF-8 的终端上，标准输出只写 ASCII（`console.py` 的
`write_json_output_as_ascii_unless_utf8`）。worker 的输出给命令行工具与后端读，编码一并定成 UTF-8，解释器自带的处理办法就够。
"""
from __future__ import annotations

import sys

# 写不出的字符怎样写：标准输出、标准错误（`write_utf8_output`）与事件行（`utf8_writable`）都用它。解释器自带的 `backslashreplace` 在按
# UTF-8 编码时只会遇到代理项，写出的 `\udXXX`（四位小写十六进制，逐个码点）正是 JSON 的转义
JSON_ESCAPE = "backslashreplace"


def utf8_writable(text: str) -> str:
    """`text` 里 UTF-8 写不出的字符（只有代理项）逐个写成 JSON 的转义，其余照原样：结果按 UTF-8 编码不会出错，写出的字节与把 `text`
    写到按 UTF-8、`JSON_ESCAPE` 写的流上相同。

    事件行在两种事件通道上都先经它（`event_sink.EventSink.emit`）：写到事件描述符的那一行与写进云端事件表的 body 是同一段文本，代理项
    在两处都写成转义；不经它时，写进事件表的请求在序列化时按 UTF-8 编码失败，worker 以编码错误结束、这一条没有写下（ADR 0037 决策 7
    「标准 JSON」条的写的一方）。"""
    return text.encode("utf-8", JSON_ESCAPE).decode("utf-8")


def write_utf8_output() -> None:
    """标准输出与标准错误改成按 UTF-8 写、写不出的字符写成转义（见模块头）。`run_scope.main` 开头调用一次，先于任何输出。

    改的是这两个流对象本身，不换成新的对象：在这之前就持有它们的一方（如导入期建好的日志处理器）之后写出的同样按这种写法。启动时描述符
    关着的流，解释器设成 None，这里不动它：用不到这个流的入口照常执行，与不设编码时相同（如事件写到 `EVENTS_FD` 的 job 不用标准输出）。"""
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors=JSON_ESCAPE)
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8", errors=JSON_ESCAPE)

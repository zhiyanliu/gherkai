"""人读输出的呈现件（ADR 0047）：表格、树、语义颜色，cli 与 deploy provider 两个前端包共用。

- 表格给「多行同结构」的清单，树给 job → scenario → step 这类层级；两者都不解析标记语法，用户文本原样呈现。
- 折行只发生在**终端里**且只折**说明类列**：标识列（scope_id、示例、模式、tag、地址）永不折断，说明列在终端宽度不够时
  在格内折行；标准输出不是终端（管道、日志、CI）时整张表不折行，每行保持一行。树在任何情况下都不折行。
- 颜色只作语义标记，映射沿用 ADR 0031 的视觉映射并翻译到终端基础 16 色：通过绿、失败红、出错紫红、中止亮红、跳过淡显、
  运行中青、待执行蓝；符号与文字仍是信息的主载体。标准输出不是终端、或 `NO_COLOR` 为非空值、或 `TERM=dumb` 时不发任何
  ANSI 序列；`FORCE_COLOR` 为非空值时反之。机读形态（`--json`）不经过这里的表格、树与颜色。
- 表格与说明里的时刻一律换算到本机时区、同一种写法（`local_time_text`）；`--json` 里的说明（如 doctor 各项的 `detail`）与文本
  形态是同一句，其中的时刻同样经它，`--json` 的时刻字段保留原值。
- 表格的格与树的节点里有标准输出写不出的字符时（不成对的代理项；非 UTF-8 终端上的非 ASCII 字符），排版之前先写成与流上相同的转义
  （`gherkai_runtime.unwritable`），列宽按写出来的字符算，带转义的那一行与边框对得齐（ADR 0041 决策三「写不出的字符」条）。标准输出写
  不出一张表的框线或一棵树的引导线时，那张表或那棵树改用 ASCII 字符的框线与引导线，表格与树各按自己用到的字符判断（`_laid_out`）。标准
  输出写得出的内容照原样排版。
- 已知限制：框线与引导线是东亚宽度歧义字符，把歧义字符设为双宽的终端会错位；老式 Windows 控制台未开 VT 时会显示原始转义码。
"""
from __future__ import annotations

import codecs
import io
import os
import shutil
import sys
from datetime import datetime
from itertools import accumulate

from gherkai_core.termcolor import color_env_override
from typing import Iterable, Sequence

from rich import box
from rich.cells import cell_len
from rich.console import Console
from rich.table import Table
from rich.text import Span, Text
from rich.tree import Tree

from gherkai_runtime.unwritable import as_written

__all__ = ["Text", "TreeNode", "render_table", "render_tree", "status_text", "styled", "plain", "use_color", "output_width",
           "local_time_text"]

# 判定 / 状态词 → 颜色（ADR 0031 决定二「视觉映射」在终端基础色上的翻译）。未列出的按默认色。
STATUS_STYLE = {
    "passed": "green", "failed": "red", "error": "magenta", "aborted": "bright_red", "skipped": "dim",
    "running": "cyan", "pending": "blue",
}
DIM = "dim"
NO_WRAP_WIDTH = 100_000  # 不折行时给控制台的名义宽度（树恒用它；表格在非终端时用它）


def use_color() -> bool:
    """标准输出上的人读输出要不要带颜色：`NO_COLOR` 为非空值或 `TERM=dumb` → 不上色；`FORCE_COLOR` 为非空值 → 上色
    （如 `| less -R`）；否则看标准输出是否为终端。策略与 worker 日志前缀共用一份（`gherkai_core.termcolor`）。"""
    override = color_env_override()
    if override is not None:
        return override
    return _stdout_is_tty()


def _stdout_is_tty() -> bool:
    out = sys.stdout
    try:
        return out is not None and out.isatty()
    except (AttributeError, ValueError):
        return False


def output_width() -> int:
    """表格用的宽度：标准输出是终端时取其实际列数（取不到时 80），否则不折行。标识列在这个宽度里放不下时，表按放得下它们的宽度输出
    （`render_table`）。"""
    if _stdout_is_tty():
        return max(20, shutil.get_terminal_size((80, 24)).columns)
    return NO_WRAP_WIDTH


def plain(text: object) -> Text:
    """用户文本原样呈现（不解析标记语法）；None 显示为 `-`。"""
    return Text("-" if text is None else str(text))


def styled(text: object, style: str) -> Text:
    return Text(str(text), style=style)


def status_text(status: object) -> Text:
    """判定 / 状态词按语义上色；颜色关掉时就是原文。"""
    s = "-" if status is None else str(status)
    return Text(s, style=STATUS_STYLE.get(s, ""))


def local_time_text(instant: datetime) -> str | None:
    """人读输出里的一个时刻（表格的一格、说明里的一段，ADR 0047「渲染面单点」条）：按这个时刻在本机时区里的偏移换算（有夏令时的
    时区里，冬、夏两个时刻的偏移不同），写成 `YYYY-MM-DD HH:MM:SS`，不足一秒的部分舍去。不带时区（无从知道是哪一刻），或换算之后
    越出可表示的范围（年份在边界上）时为 None，调用方按读不成处理，原样给出记录里的值。照记录回显的键值行与 `--json` 的时刻字段
    不经这里；`--json` 里的说明（如 doctor 各项的 `detail`）与文本形态是同一句，其中的时刻经这里。"""
    if instant.tzinfo is None or instant.utcoffset() is None:
        return None
    try:
        local = instant.astimezone()
    except (OverflowError, ValueError, OSError):
        return None
    # isoformat 的年份恒为四位；strftime 的 %Y 在有的平台上不给一千年以前的年份补零
    return local.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")


def _as_text(label: object) -> Text:
    return label if isinstance(label, Text) else plain(label)


def _output_encoding() -> str | None:
    """标准输出的编码（规范名），排版的文字按它转义；标准输出没有声明编码（被换成了别的对象）时为 None，不转义。与 `use_color`、
    `output_width` 一样在排版的那一刻看标准输出，写在标准错误上的那一张（deploy 的数据版本表）同样按标准输出的编码排版。POSIX 上两条
    流的编码取自同一个区域设置或 `PYTHONIOENCODING`，只有带 `--json` 的命令另改标准输出的编码（`gherkai_cli.console`），deploy 不带
    `--json`，所以那一张表按的编码与它写进的流相同。"""
    encoding = getattr(sys.stdout, "encoding", None)
    if not isinstance(encoding, str):
        return None
    try:
        return codecs.lookup(encoding).name
    except LookupError:
        return None


def _written(label: object, encoding: str | None) -> Text:
    """一格或一个节点的文字照它在标准输出上写出来的样子：写不出的字符换成转义（`unwritable.as_written`，与流上同一条规则），样式随
    字符移到转义之后的位置。全部写得出时原样返回。"""
    text = _as_text(label)
    if encoding is None or as_written(text.plain, encoding) == text.plain:
        return text
    pieces = [as_written(ch, encoding) for ch in text.plain]
    starts = list(accumulate((len(p) for p in pieces), initial=0))
    end = len(pieces)
    spans = [Span(starts[min(s.start, end)], starts[min(s.end, end)], s.style) for s in text.spans]
    return Text("".join(pieces), style=text.style, justify=text.justify, overflow=text.overflow, no_wrap=text.no_wrap,
                end=text.end, tab_size=text.tab_size, spans=spans)


class _Canvas(io.StringIO):
    """排版的落点。rich 按落点的 `encoding` 选框线与引导线：报 UTF-8 时是圆角框线与线条字符的引导线，报 ASCII 时是 ASCII 字符的框线
    与引导线。"""

    def __init__(self, frames: str) -> None:
        super().__init__()
        self._frames = frames

    @property
    def encoding(self) -> str:
        return self._frames


def _console(buf: io.StringIO, width: int) -> Console:
    color = use_color()
    return Console(file=buf, width=width, force_terminal=color, color_system="standard" if color else None,
                   no_color=not color, highlight=False, markup=False, emoji=False)


def _printed(renderable: Table | Tree, width: int, frames: str) -> str:
    buf = _Canvas(frames)
    _console(buf, width).print(renderable)
    return buf.getvalue().rstrip("\n")


def _laid_out(renderable: Table | Tree, width: int, encoding: str | None) -> str:
    """排好的一张表或一棵树（末尾不带换行）。先用圆角框线与线条字符的引导线排；标准输出写不出排出来的结果时，改用 ASCII 字符的框线与
    引导线重排。格与节点里写不出的字符在排版之前已经转义（`_written`），这时写不出的只有框线或引导线，所以表格与树各按自己用到的字符
    判断：写不出圆角、写得出线条字符的编码（如 Shift_JIS）上，表格用 ASCII 框线，树照旧用线条字符；写得出全部框线的非 UTF 编码（如
    GBK）照原样。标准输出没有声明编码时不判断，照原样。"""
    laid = _printed(renderable, width, "utf-8")
    if encoding is None or as_written(laid, encoding) == laid:
        return laid
    return _printed(renderable, width, "ascii")


def render_table(headers: Sequence[object], rows: Iterable[Sequence[object]], *,
                 wrap: Sequence[int] = (), width: int | None = None) -> str:
    """表头与各行 → 一段多行文本（末尾不带换行）。

    `wrap` 列出允许在格内折行的列下标（说明类长文本）；其余列是标识列，永不折断、也不截断。单元格可给字符串或已上色的
    Text；None 显示为 `-`。`width` 不给时按 `output_width()`（终端取列数，非终端不折行）。表头与各格里标准输出写不出的字符先写成
    转义再排版（`_written`）。

    标识列连同折行列的最小宽度在 `width` 里放不下时，表按放得下的宽度输出，超出终端的部分由终端折到下一行：标识（revision、digest、
    scope 标识）要整条可读、可复制，按终端宽度硬收窄会把它们裁短成别的值（ADR 0047「表格」一条）。
    """
    encoding = _output_encoding()
    head = [_written(h, encoding) for h in headers]
    body = [[_written(cell, encoding) for cell in row] for row in rows]
    table = Table(box=box.ROUNDED, show_header=True, header_style="", pad_edge=True)
    for i, h in enumerate(head):
        if i in wrap:
            table.add_column(h, overflow="fold")
        else:
            table.add_column(h, no_wrap=True, overflow="ignore")
    for row in body:
        table.add_row(*row)
    return _laid_out(table, max(width or output_width(), _width_keeping_identifiers(head, body, wrap)), encoding)


# 折行列至少留这么多格（一格是一个半角字符的宽度）：再窄每行只剩两三个汉字，读不成句
_WRAP_COLUMN_FLOOR = 16


def _cell_width(text: Text) -> int:
    """一格内容不折行时占的显示宽度（多行内容取最宽的一行；东亚宽字符按两格计）。"""
    return max((cell_len(line) for line in text.plain.split("\n")), default=0)


def _width_keeping_identifiers(head: Sequence[Text], body: Sequence[Sequence[Text]], wrap: Sequence[int]) -> int:
    """整张表至少要多宽，标识列才不被裁短：标识列各取自己最宽的一格，折行列取最宽的一格与 `_WRAP_COLUMN_FLOOR` 两者里小的，再加上
    每列两侧各一格的留白与列之间、两端的框线。"""
    total = len(head) + 1
    for i, h in enumerate(head):
        natural = max([_cell_width(h)] + [_cell_width(row[i]) for row in body if i < len(row)])
        total += (min(natural, _WRAP_COLUMN_FLOOR) if i in wrap else natural) + 2
    return total


class TreeNode:
    """树的一个节点：`label` 是字符串或 Text，`add()` 返回子节点以便继续挂。"""

    def __init__(self, label: object) -> None:
        self.label = label
        self.children: list[TreeNode] = []

    def add(self, label: object) -> "TreeNode":
        node = TreeNode(label)
        self.children.append(node)
        return node

    def find(self, needle: str) -> "TreeNode | None":
        """深度优先找第一个 label 含 needle 的节点（测试与诊断用）。"""
        if needle in str(self.label):
            return self
        for c in self.children:
            hit = c.find(needle)
            if hit is not None:
                return hit
        return None


def render_tree(root: TreeNode) -> str:
    """层级结构 → 带引导线的多行文本（末尾不带换行）。不折行：长的地址、原因、推理文本保持一行、由终端自行软换行，
    与此前纯文本一致，产物地址复制不会被截断（Tree 的 label 按控制台宽度硬折，故给一个远超任何终端的名义宽度）。
    多行 label 的续行对齐到 label 起点、带引导线。各节点里标准输出写不出的字符先写成转义再排版（`_written`）。"""
    encoding = _output_encoding()
    tree = Tree(_written(root.label, encoding), guide_style=DIM)

    def walk(node: TreeNode, branch: Tree) -> None:
        for child in node.children:
            walk(child, branch.add(_written(child.label, encoding)))

    walk(root, tree)
    return _laid_out(tree, NO_WRAP_WIDTH, encoding)

"""人读呈现件（ADR 0047）的单测：对齐、不折断标识、无 ANSI、颜色开关、标记不解析、写不出的字符在排版之前转义。排版细节只在这里锁，
其它测试只断言内容。"""
import io
import sys
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest

from gherkai_runtime import textui
from gherkai_runtime.textui import TreeNode, render_table, render_tree


def _shown(line: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line)


def test_cjk_headers_and_ascii_cells_align_by_display_width():
    text = render_table(["variant", "推送时间", "revision"],
                        [["base", "2026-09-29 14:26:03", "vfy-novaact-worker:27"], ["demo", "2026-09-29 15:09:14", "vfy-novaact-worker:28"]],
                        width=120)
    # 每行显示宽度相同：中文表头按两格计
    assert text == ("╭─────────┬─────────────────────┬───────────────────────╮\n"
                    "│ variant │ 推送时间            │ revision              │\n"
                    "├─────────┼─────────────────────┼───────────────────────┤\n"
                    "│ base    │ 2026-09-29 14:26:03 │ vfy-novaact-worker:27 │\n"
                    "│ demo    │ 2026-09-29 15:09:14 │ vfy-novaact-worker:28 │\n"
                    "╰─────────┴─────────────────────┴───────────────────────╯")


def test_identifier_columns_never_fold_but_wrap_columns_do():
    sid = "features/checkout_flow_long_name.feature:120:45"
    text = render_table(["scope_id", "说明"], [[sid, "很长的说明" * 12]], wrap=[1], width=70)
    # 标识列整条在同一行，说明列在格内折成多行；折的是说明列，整表仍守住宽度
    assert text == ("╭─────────────────────────────────────────────────┬──────────────────╮\n"
                    "│ scope_id                                        │ 说明             │\n"
                    "├─────────────────────────────────────────────────┼──────────────────┤\n"
                    "│ features/checkout_flow_long_name.feature:120:45 │ 很长的说明很长的 │\n"
                    "│                                                 │ 说明很长的说明很 │\n"
                    "│                                                 │ 长的说明很长的说 │\n"
                    "│                                                 │ 明很长的说明很长 │\n"
                    "│                                                 │ 的说明很长的说明 │\n"
                    "│                                                 │ 很长的说明很长的 │\n"
                    "│                                                 │ 说明很长的说明很 │\n"
                    "│                                                 │ 长的说明         │\n"
                    "╰─────────────────────────────────────────────────┴──────────────────╯")


def test_identifier_columns_stay_whole_when_they_do_not_fit_the_width():
    """标识列加起来比给的宽度还宽时不截断：表按放得下它们的宽度输出（ADR 0047「表格」一条）。照 list-workers 的七列摆：80 列的终端里
    revision、digest、带标记的 variant、带括注的协议版本与表头都整条出现，折行的那一列在格内折成多行、每行至少留得下几个字，
    各行的显示宽度仍然相同（框线不乱）。"""
    headers = ["variant", "digest", "推送时间", "worker 协议版本", "支持的测试目标", "会话预热", "revision"]
    targets = "桌面网页、Android 网页（会话上限 148 分钟）、Android 应用（会话上限 148 分钟）"
    rows = [["base *", "sha256:777777777777", "2026-09-08 20:00:00", "2", targets, "支持", "gherkai-novaact-worker:13"],
            ["login", "sha256:666666666666", "2026-09-08 20:00:00", "2（与后端不同）", "桌面网页", "不支持", "gherkai-novaact-worker:7"]]
    text = render_table(headers, rows, wrap=[4], width=80)
    lines = text.splitlines()
    for whole in ("base *", "sha256:777777777777", "2026-09-08 20:00:00", "2（与后端不同）", "不支持", "gherkai-novaact-worker:13",
                  "gherkai-novaact-worker:7", "推送时间", "worker 协议版本", "支持的测试目标", "会话预热", "revision"):
        assert any(whole in l for l in lines), whole          # 每个标识与表头都整条在某一行里
    row_of_13 = next(l for l in lines if "gherkai-novaact-worker:13" in l)
    assert "base *" in row_of_13 and "sha256:777777777777" in row_of_13   # 同一行的几个标识仍在同一行
    assert sum(1 for l in lines if "Android" in l or "分钟" in l) > 1      # 目标一列在格内折成多行
    assert "".join(l.split("│")[5].strip() for l in lines if l.startswith("│")).replace(" ", "").startswith(
        ("支持的测试目标" + targets).replace(" ", ""))                       # 折行不丢字：那一列各行接起来是表头加原文
    assert len({_shown(l) for l in lines}) == 1 and _shown(lines[0]) > 80   # 比给的宽度宽，各行等宽


def test_a_table_that_fits_keeps_the_given_width():
    """放得下时照给的宽度排：标识列整条在，折行列用掉余下的宽度，整表不超过给的宽度。"""
    text = render_table(["scope_id", "说明"], [["a.feature:3", "说明" * 40]], wrap=[1], width=60)
    assert text == ("╭─────────────┬────────────────────────────────────────────╮\n"
                    "│ scope_id    │ 说明                                       │\n"
                    "├─────────────┼────────────────────────────────────────────┤\n"
                    "│ a.feature:3 │ 说明说明说明说明说明说明说明说明说明说明说 │\n"
                    "│             │ 明说明说明说明说明说明说明说明说明说明说明 │\n"
                    "│             │ 说明说明说明说明说明说明说明说明说明说明说 │\n"
                    "│             │ 明说明说明说明说明说明说明说明说明         │\n"
                    "╰─────────────┴────────────────────────────────────────────╯")


@pytest.mark.parametrize("width", [60, 61])
@pytest.mark.parametrize("note", ["description " * 20, "说明" * 40], ids=["ascii", "wide"])
def test_a_table_that_fits_but_has_more_text_than_the_width_uses_all_of_it(note, width):
    """放得下、而说明比给的宽度长时，表用满给的宽度（终端里表格宽度取终端的实际列数，说明列在宽度不够时才折行，ADR 0047「渲染面
    单点」）：每一行的显示宽度恰是给的宽度，不按标识列加折行列下限的最小宽度输出。宽字符按两格计，给的宽度是奇数时也恰好用满。"""
    lines = render_table(["scope_id", "说明"], [["a.feature:3", note]], wrap=[1], width=width).splitlines()
    assert [_shown(l) for l in lines] == [width] * len(lines), lines


def _cells_by_line(lines: list[str]) -> list[list[str]]:
    """表里带竖线的各行 → 每行各格去掉留白之后的文字。"""
    return [[c.strip() for c in l.strip("│").split("│")] for l in lines if l.startswith("│")]


# list-engines 的形态（拉起命令与说明两列折行）与 list-runs 的形态（状态与提示两列折行，折行列在头一个标识之后；有表头比各格宽的
# 标识列）。末项是放得下标识列的宽度：标识列取表头与各格里最宽的，折行列取 16，每列加两侧留白 2，再加列数加一条竖线
_ENGINES = (["引擎", "状态", "拉起命令", "来源", "说明"],
            [["midscene", "不可用", "x" * 50, "PATH", "安装指引" * 20],
             ["novaact", "可用", "python -m gherkai_worker_novaact", "venv", "-"]],
            [2, 4], (8 + 2) + (6 + 2) + (16 + 2) + (4 + 2) + (16 + 2) + 6)
_RUNS = (["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本", "提示"],
         [["20260908T120000Z-0123456789ab", "running", "2026-09-08 20:00", "-", "1 分钟", "2026-09-08 22:00",
           "3（running 2 · passed 1）", "1.5.0", "已超过允许运行至的时刻" * 4],
          ["20260908T110000Z-ba9876543210", "无法读取（记录格式版本 9）", "-", "-", "-", "-", "-", "未知", ""]],
         [1, 8], (29 + 2) + (16 + 2) + (16 + 2) + (12 + 2) + (6 + 2) + (18 + 2) + (25 + 2) + (5 + 2) + (16 + 2) + 10)


@pytest.mark.parametrize("width", [20, 40, 60])
@pytest.mark.parametrize("shape", [_ENGINES, _RUNS], ids=["list_engines", "list_runs"])
def test_identifier_columns_stay_whole_beside_two_wrap_columns(shape, width):
    """两个折行列的表在给的宽度里放不下时（ADR 0047「表格里的标识列不折断、也不截断」）：每个标识格整条出现在它那一行里，同一行的标识
    仍在同一行；两个折行列在格内折行、不丢字；各行等宽，宽度是放得下标识列的那个宽度。"""
    headers, rows, wrap, fitting = shape
    lines = render_table(headers, rows, wrap=wrap, width=width).splitlines()
    cells = _cells_by_line(lines)
    for row in rows:
        identifiers = [cell for i, cell in enumerate(row) if i not in wrap]
        [line] = [c for c in cells if c[0] == row[0]]               # 头一个标识整条、恰好出现一次
        assert [line[i] for i in range(len(row)) if i not in wrap] == identifiers, line
    for i in wrap:   # 折行列各行接起来是表头加各格原文（折行处的空格不计）
        assert "".join(c[i] for c in cells).replace(" ", "") == "".join([headers[i]] + [r[i] for r in rows]).replace(" ", "")
    assert [_shown(l) for l in lines] == [fitting] * len(lines), lines


@pytest.mark.parametrize("width", [40, 80, 106])
def test_a_table_without_wrap_columns_that_does_not_fit_keeps_its_natural_width(width):
    """没有折行列（`status` 的 job 表的形态）、在给的宽度里放不下：两格整条出现在同一行，表按自然宽度输出，每行的显示宽度恰为
    2×(50+2)+3 = 107（每列两侧各一格留白，三条竖线）。给的宽度只差一格时同样如此。"""
    lines = render_table(["x", "y"], [["a" * 50, "b" * 50]], width=width).splitlines()
    assert ["a" * 50, "b" * 50] in _cells_by_line(lines), lines
    assert [_shown(l) for l in lines] == [107] * len(lines), lines


@pytest.mark.parametrize("width", [10, 20, 28])
def test_wide_headers_of_a_table_without_wrap_columns_stay_whole(width):
    """没有折行列、表头比各格宽、带汉字：表头与各格都整条出现，表宽按显示宽度算（汉字两格）、算进表头：(8+2)+(14+2)+3 = 29。"""
    lines = render_table(["会话预热", "数据版本"], [["是", "运行记录的格式"]], width=width).splitlines()
    assert _cells_by_line(lines) == [["会话预热", "数据版本"], ["是", "运行记录的格式"]], lines
    assert [_shown(l) for l in lines] == [29] * len(lines), lines


def test_no_ansi_when_stdout_is_not_a_tty_and_none_shows_dash():
    assert render_table(["a", "b"], [["x", None]], width=80) == ("╭───┬───╮\n"
                                                                "│ a │ b │\n"
                                                                "├───┼───┤\n"
                                                                "│ x │ - │\n"
                                                                "╰───┴───╯")


def test_markup_and_emoji_codes_in_user_text_render_literally():
    text = render_table(["step"], [['[red]Then[/] :smile: [link=http://x]y[/link]']], width=200)
    root = TreeNode("[bold]根[/bold]"); root.add("[0] Given \"http://a\"")
    assert (text, render_tree(root)) == (
        ("╭──────────────────────────────────────────────╮\n"
         "│ step                                         │\n"
         "├──────────────────────────────────────────────┤\n"
         "│ [red]Then[/] :smile: [link=http://x]y[/link] │\n"
         "╰──────────────────────────────────────────────╯"),
        ("[bold]根[/bold]\n"
         '└── [0] Given "http://a"'))


def test_color_is_emitted_when_enabled_and_absent_when_disabled(monkeypatch):
    monkeypatch.setattr(textui, "use_color", lambda: True)
    colored = render_table(["状态"], [[textui.status_text("passed")]], width=40)
    monkeypatch.setattr(textui, "use_color", lambda: False)
    plain = render_table(["状态"], [[textui.status_text("passed")]], width=40)
    assert (colored, plain) == (
        ("╭────────╮\n"
         "│ 状态   │\n"
         "├────────┤\n"
         "│ \x1b[32mpassed\x1b[0m │\n"
         "╰────────╯"),
        ("╭────────╮\n"
         "│ 状态   │\n"
         "├────────┤\n"
         "│ passed │\n"
         "╰────────╯"))


def test_use_color_policy(monkeypatch):
    import sys
    monkeypatch.undo()   # 撤销 autouse 固定的关色，测真实策略
    tty = type("S", (), {"isatty": lambda self: True})()
    monkeypatch.setattr(sys, "stdout", tty)
    monkeypatch.delenv("NO_COLOR", raising=False); monkeypatch.delenv("TERM", raising=False)
    assert textui.use_color() is True
    monkeypatch.setenv("NO_COLOR", "")           # 空值不算设了（no-color.org 与 rich 的口径）
    assert textui.use_color() is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert textui.use_color() is False
    monkeypatch.delenv("NO_COLOR"); monkeypatch.setenv("TERM", "dumb")
    assert textui.use_color() is False
    monkeypatch.delenv("TERM"); monkeypatch.setattr(sys, "stdout", type("S", (), {"isatty": lambda self: False})())
    assert textui.use_color() is False
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert textui.use_color() is True                       # 非终端但 FORCE_COLOR：上色（如 | less -R）
    monkeypatch.delenv("FORCE_COLOR")
    assert textui.output_width() == 100_000   # 非终端：表格不折行


class _Stdout:
    """换上的标准输出：声明 UTF-8 编码，按给出的参数报告自己是不是终端。"""

    encoding = "utf-8"

    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize("tty, width", [(False, 100_000), (True, 80)], ids=["not-a-tty", "tty-80-columns"])
def test_tree_has_guide_lines_and_keeps_long_lines_unwrapped(monkeypatch, tty, width):
    """树在任何时候都不折行：标准输出不是终端时，与是 80 列的终端时（表格在那里按 80 列排），长行都保持一行。"""
    monkeypatch.undo()   # 撤销共用环境固定的关色与表格宽度，按真实的取法
    monkeypatch.setattr(sys, "stdout", _Stdout(tty))
    monkeypatch.setenv("COLUMNS", "80"); monkeypatch.setenv("LINES", "24")
    monkeypatch.setenv("NO_COLOR", "1")   # 只看排版：终端上同样不上色
    root = TreeNode("运行结果")
    job = root.add("job 'a': passed")
    job.add("原因: " + "很长的原因" * 60)
    assert (textui.output_width(), render_tree(root)) == (width, ("运行结果\n"
                                                                  "└── job 'a': passed\n"
                                                                  "    └── 原因: " + "很长的原因" * 60))   # 不折行：长行保持一行


@pytest.fixture
def local_zone(request):
    """本机时区固定为参数给出的时区（`TZ` 加 `time.tzset`，间接参数化），结束时复原。"""
    import time

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


_EAST8 = timezone(timedelta(hours=8))
# 有夏令时的本机时区，写成 POSIX 的规则串、不依赖系统里的时区数据库：美国太平洋时间，标准时 UTC-8，三月第二个周日到十一月第一个
# 周日为夏令时 UTC-7
_PACIFIC = "PST8PDT,M3.2.0,M11.1.0"


@pytest.mark.parametrize("local_zone, instant, shown", [
    pytest.param("Asia/Shanghai", datetime(2026, 9, 29, 7, 9, 14, 961520, tzinfo=timezone.utc), "2026-09-29 15:09:14",
                 id="east8"),
    pytest.param("UTC", datetime(2026, 9, 29, 7, 9, 14, 961520, tzinfo=timezone.utc), "2026-09-29 07:09:14", id="utc"),
    # 换算的是本机时区，不是时刻自带的偏移；不足一秒的部分舍去、不进位
    pytest.param("UTC", datetime(2026, 9, 29, 15, 9, 59, 999999, tzinfo=_EAST8), "2026-09-29 07:09:59", id="offset_to_utc"),
    pytest.param("Asia/Shanghai", datetime(2026, 9, 29, 15, 9, 59, tzinfo=_EAST8), "2026-09-29 15:09:59", id="offset_to_east8"),
    # 偏移取那个时刻在本机时区里的，不取现在的：冬、夏各一个时刻，整个时区只用一个偏移换算时总有一个对不上
    pytest.param(_PACIFIC, datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc), "2026-01-15 04:00:00", id="pacific_winter"),
    pytest.param(_PACIFIC, datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc), "2026-07-15 05:00:00", id="pacific_summer"),
    pytest.param("UTC", datetime(1, 1, 1, 1, 0, tzinfo=timezone(timedelta(hours=1))), "0001-01-01 00:00:00",
                 id="four_digit_year"),
    # 换算之后越出可表示的范围：读不成，由调用方原样给出；同一时刻在 UTC 下换算得出
    pytest.param("Asia/Shanghai", datetime(9999, 12, 31, 23, 0, tzinfo=timezone.utc), None, id="out_of_range_in_east8"),
    pytest.param("UTC", datetime(9999, 12, 31, 23, 0, tzinfo=timezone.utc), "9999-12-31 23:00:00", id="in_range_in_utc"),
    pytest.param("UTC", datetime(2026, 9, 29, 7, 9, 14), None, id="naive"),   # 不带时区：不知道是哪一刻
], indirect=["local_zone"])
def test_local_time_text_is_the_instant_in_the_local_zone_to_the_second(local_zone, instant, shown):
    """人读输出里的时刻（ADR 0047「渲染面单点」条）：按那个时刻在本机时区里的偏移换算、写成 `YYYY-MM-DD HH:MM:SS`；不带时区或换算
    之后越出可表示的范围为 None。"""
    assert textui.local_time_text(instant) == shown


# ── 标准输出写不出的字符在排版之前写成转义（ADR 0041 决策三「写不出的字符」条）──────────────────────────────────

def _stdout_encoded_as(monkeypatch, encoding: str) -> None:
    """标准输出换成按 `encoding` 编码的文本流：textui 按它判断哪些字符写不出。"""
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding=encoding))


@pytest.mark.parametrize("encoding, text, table", [
    ("utf-8", "a\udc80", ("╭─────────╮\n"
                          "│ x       │\n"
                          "├─────────┤\n"
                          "│ a\\udc80 │\n"
                          "╰─────────╯")),
    # 两个码点的代理项：UTF-8 同样写不出，各写成一个转义
    ("utf-8", "\ud83d\ude00", ("╭──────────────╮\n"
                               "│ x            │\n"
                               "├──────────────┤\n"
                               "│ \\ud83d\\ude00 │\n"
                               "╰──────────────╯")),
    # latin-1 写得出 é，照原样
    ("latin-1", "é中", ("+---------+\n"
                        "| x       |\n"
                        "|---------|\n"
                        "| é\\u4e2d |\n"
                        "+---------+")),
    # 基本平面之外的字符写成一对代理项的转义
    ("latin-1", "😀", ("+--------------+\n"
                       "| x            |\n"
                       "|--------------|\n"
                       "| \\ud83d\\ude00 |\n"
                       "+--------------+")),
    ("ascii", "é", ("+--------+\n"
                    "| x      |\n"
                    "|--------|\n"
                    "| \\u00e9 |\n"
                    "+--------+")),
    ("ascii", "abc", ("+-----+\n"
                      "| x   |\n"
                      "|-----|\n"
                      "| abc |\n"
                      "+-----+")),
], ids=["utf8_lone", "utf8_two_code_points", "latin1_cjk", "latin1_astral", "ascii_latin", "ascii_plain"])
def test_the_column_is_as_wide_as_the_written_characters(monkeypatch, encoding, text, table):
    """一格里有标准输出写不出的字符：整张表逐字如此，格里是写出来的样子，列宽等于写出来的字符数（这些字符都占一格），每行一样宽、
    竖线对齐。UTF-8 上框线是圆角框线，latin-1 与 ASCII 写不出框线，用 ASCII 字符。"""
    _stdout_encoded_as(monkeypatch, encoding)
    assert render_table(["x"], [[text]]) == table


_TABLE_ROWS = [["a\udc80b", "é😀"], ["c", None]]
_TABLES = {
    "utf-8": ("╭──────────┬─────╮\n"
              "│ 名       │ x   │\n"
              "├──────────┼─────┤\n"
              "│ a\\udc80b │ é😀 │\n"
              "│ c        │ -   │\n"
              "╰──────────┴─────╯"),
    "latin-1": ("+--------------------------+\n"
                "| \\u540d   | x             |\n"
                "|----------+---------------|\n"
                "| a\\udc80b | é\\ud83d\\ude00 |\n"
                "| c        | -             |\n"
                "+--------------------------+"),
    "ascii": ("+-------------------------------+\n"
              "| \\u540d   | x                  |\n"
              "|----------+--------------------|\n"
              "| a\\udc80b | \\u00e9\\ud83d\\ude00 |\n"
              "| c        | -                  |\n"
              "+-------------------------------+"),
    # 写得出全部框线的非 UTF 编码：GB18030 写得出代理项之外的全部字符，与 UTF-8 逐字相同；GBK 写不出 😀
    "gb18030": ("╭──────────┬─────╮\n"
                "│ 名       │ x   │\n"
                "├──────────┼─────┤\n"
                "│ a\\udc80b │ é😀 │\n"
                "│ c        │ -   │\n"
                "╰──────────┴─────╯"),
    "gbk": ("╭──────────┬───────────────╮\n"
            "│ 名       │ x             │\n"
            "├──────────┼───────────────┤\n"
            "│ a\\udc80b │ é\\ud83d\\ude00 │\n"
            "│ c        │ -             │\n"
            "╰──────────┴───────────────╯"),
    # Shift_JIS 写不出圆角（写得出别的线条字符），框线是 ASCII 字符；写得出「名」，写不出 é
    "shift_jis": ("+-------------------------------+\n"
                  "| 名       | x                  |\n"
                  "|----------+--------------------|\n"
                  "| a\\udc80b | \\u00e9\\ud83d\\ude00 |\n"
                  "| c        | -                  |\n"
                  "+-------------------------------+"),
}


@pytest.mark.parametrize("encoding", list(_TABLES))
def test_a_table_escapes_what_stdout_cannot_write_before_the_layout(monkeypatch, encoding):
    """表头与各格里标准输出写不出的字符在排版之前写成转义：整张表逐字如此，带转义的格与框线对齐。UTF-8 上写得出的中文、é 与 😀 照原样；
    latin-1 上 é 照原样，框线是 ASCII 字符（上下框只在两端有「+」）；ASCII 上非 ASCII 字符都是转义。框线按标准输出写不写得出它判断，
    不按编码是不是 UTF 系：写得出圆角框线的 GB18030 与 GBK 照原样用圆角框线，写不出圆角的 Shift_JIS 用 ASCII 字符。"""
    _stdout_encoded_as(monkeypatch, encoding)
    assert render_table(["名", "x"], _TABLE_ROWS) == _TABLES[encoding]


_TREES = {
    "utf-8": ("根\\udc80\n"
              "├── 子 é\n"
              "│   └── 孙 😀\n"
              "│       续行\\ud800\n"
              "└── 末"),
    "latin-1": ("\\u6839\\udc80\n"
                "+-- \\u5b50 é\n"
                "|   `-- \\u5b59 \\ud83d\\ude00\n"
                "|       \\u7eed\\u884c\\ud800\n"
                "`-- \\u672b"),
    "ascii": ("\\u6839\\udc80\n"
              "+-- \\u5b50 \\u00e9\n"
              "|   `-- \\u5b59 \\ud83d\\ude00\n"
              "|       \\u7eed\\u884c\\ud800\n"
              "`-- \\u672b"),
    "gb18030": ("根\\udc80\n"
                "├── 子 é\n"
                "│   └── 孙 😀\n"
                "│       续行\\ud800\n"
                "└── 末"),
    "gbk": ("根\\udc80\n"
            "├── 子 é\n"
            "│   └── 孙 \\ud83d\\ude00\n"
            "│       续行\\ud800\n"
            "└── 末"),
    # Shift_JIS 写得出引导线（表格在这个编码上用 ASCII 框线，见上）；写不出 é 与「孙」「续」
    "shift_jis": ("根\\udc80\n"
                  "├── 子 \\u00e9\n"
                  "│   └── \\u5b59 \\ud83d\\ude00\n"
                  "│       \\u7eed行\\ud800\n"
                  "└── 末"),
}


@pytest.mark.parametrize("encoding", list(_TREES))
def test_a_tree_escapes_what_stdout_cannot_write_before_the_layout(monkeypatch, encoding):
    """树的各节点里标准输出写不出的字符在排版之前写成转义：整棵树逐字如此，多行节点的续行仍对齐到节点文字的起点。latin-1 与 ASCII 写不出
    引导线，用 ASCII 字符；GB18030、GBK 与 Shift_JIS 写得出引导线，照原样用线条字符（树只看自己用到的引导线，不看表格的圆角）。"""
    _stdout_encoded_as(monkeypatch, encoding)
    root = TreeNode("根\udc80")
    root.add("子 é").add("孙 😀\n续行\ud800")
    root.add("末")
    assert render_tree(root) == _TREES[encoding]


def test_an_escape_keeps_the_style_of_the_character_it_stands_for(monkeypatch):
    """上色的一格里有写不出的字符：转义带着那个字符的颜色，前后的字符各带各的，一格仍与框线对齐。"""
    _stdout_encoded_as(monkeypatch, "utf-8")
    monkeypatch.setattr(textui, "use_color", lambda: True)
    cell = textui.Text.assemble(("a", "red"), ("\udc80", "green"), ("b", "blue"))
    assert render_table(["x"], [[cell]]) == ("╭──────────╮\n"
                                             "│ x        │\n"
                                             "├──────────┤\n"
                                             "│ \x1b[31ma\x1b[0m\x1b[32m\\udc80\x1b[0m\x1b[34mb\x1b[0m │\n"
                                             "╰──────────╯")



@pytest.mark.parametrize("encoding, cell, table, tree", [
    # ASCII 写不出 ✓
    ("ascii", ("✓", "green"),
     ("+--------+\n"
      "| x      |\n"
      "|--------|\n"
      "| \x1b[32m\\u2713\x1b[0m |\n"
      "+--------+"),
     ("\x1b[32m\\u2713\x1b[0m\n"
      "\x1b[2m`-- \x1b[0m\x1b[31mb\\udc81\x1b[0m")),
    ("utf-8", ("a\udc80", "dim"),
     ("╭─────────╮\n"
      "│ x       │\n"
      "├─────────┤\n"
      "│ \x1b[2ma\\udc80\x1b[0m │\n"
      "╰─────────╯"),
     ("\x1b[2ma\\udc80\x1b[0m\n"
      "\x1b[2m└── \x1b[0m\x1b[31mb\\udc81\x1b[0m")),
], ids=["ascii_mark", "utf8_lone"])
def test_an_escape_keeps_the_style_of_the_whole_cell(monkeypatch, encoding, cell, table, tree):
    """整格上色的一格与整个节点上色的树里有写不出的字符（doctor 结果列的标记、explain 树里淡显的节点）：转义之后整格、整个节点仍带
    那个颜色，表格与树都逐字如此。"""
    _stdout_encoded_as(monkeypatch, encoding)
    monkeypatch.setattr(textui, "use_color", lambda: True)
    root = TreeNode(textui.styled(*cell))
    root.add(textui.styled("b\udc81", "red"))
    assert (render_table(["x"], [[textui.styled(*cell)]]), render_tree(root)) == (table, tree)


# 折行列里只有 ASCII 词：在空格处折行，不经转义
_FOLDED_NOTE = "fold this description into several lines"


@pytest.mark.parametrize("encoding, identifier, table", [
    # 标识与表头里的汉字在 latin-1 上写成转义：转义之后标识有 36 个字符，按原文只占 12 格
    ("latin-1", "中文标识符号",
     ("+---------------------------------------------------------+\n"
      "| \\u6807\\u8bc6                         | \\u8bf4\\u660e     |\n"
      "|--------------------------------------+------------------|\n"
      "| \\u4e2d\\u6587\\u6807\\u8bc6\\u7b26\\u53f7 | fold this        |\n"
      "|                                      | description into |\n"
      "|                                      | several lines    |\n"
      "+---------------------------------------------------------+")),
    # 标识里三个不成对的代理项在 UTF-8 上写成转义：转义之后标识有 19 个字符
    ("utf-8", "s\udc80\udc81\udc82",
     ("╭─────────────────────┬──────────────────╮\n"
      "│ 标识                │ 说明             │\n"
      "├─────────────────────┼──────────────────┤\n"
      "│ s\\udc80\\udc81\\udc82 │ fold this        │\n"
      "│                     │ description into │\n"
      "│                     │ several lines    │\n"
      "╰─────────────────────┴──────────────────╯")),
], ids=["latin1_cjk", "utf8_lone"])
def test_an_identifier_with_escapes_stays_whole_in_a_table_narrower_than_it(monkeypatch, encoding, identifier, table):
    """标识列里有写不出的字符、给的宽度（30）比转义之后的标识窄：表按放得下转义之后的标识的宽度输出，标识整条不裁短，折行列取下限
    16 格、在格内折行（ADR 0047「表格里的标识列不折断、也不截断」）。整张表逐字如此。"""
    _stdout_encoded_as(monkeypatch, encoding)
    assert render_table(["标识", "说明"], [[identifier, _FOLDED_NOTE]], wrap=[1], width=30) == table

def test_a_stdout_without_an_encoding_gets_the_text_as_given(monkeypatch):
    """标准输出被换成没有声明编码的对象：不知道它写不写得出，文字照原样排版，框线是圆角框线。"""
    monkeypatch.setattr(sys, "stdout", type("S", (), {"isatty": lambda self: False})())
    assert render_table(["x"], [["a\udc80"]]) == ("╭────╮\n"
                                                  "│ x  │\n"
                                                  "├────┤\n"
                                                  "│ a\udc80 │\n"
                                                  "╰────╯")

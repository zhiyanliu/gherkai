"""用例从使用者所用的入口进入、取回整份出口的共用辅助：各包的测试都用这一份。

点名情形的用例要从使用者所用的入口进入，把出口整份与测试里写出的期望相比（docs/ai-eng/peer-review.md 第一节「代码关口」条）。这里给出
各种入口的取法，使一条用例写成一次整份相等：

- 命令行（部署命令同此）：`cli_exit(argv) == Exit(退出码, 标准输出, 标准错误)`，要给标准输入时 `cli_exit(argv, stdin=字节)`；--json 的
  标准输出经 `json_doc` 读成值再比（见下「比较」条）。本机的发行版本由 `installed_as` 定在包元数据这一层。
- Lambda：`lambda_exit(handler, event, None) == LambdaExit(返回值或 Raised, 标准输出各行, 标准错误各行, 日志记录)`。
- 公开函数：`outcome(fn, *args) == 返回值`，或 `== Raised(异常类型, 整句)`。
- Nova Act 的 worker 子进程：`novaact_worker_exit(*args, stdin=..., env=...) == WorkerExit(退出码, 标准输出, 标准错误)`；Midscene 的
  worker 在它自己的测试里取，见 engines/midscene/testing/worker-exit.mts。
- 调用的边界：`aws_requests(monkeypatch)` 记下经 botocore 发出的每一个请求，`opened_files(目录)` 记下那个目录之下每一次文件的打开，
  用例把整份序列与写出的期望相比。
- 人读输出里的表格与树：`parse_output(out) == [行, Table(表头, 各行), Tree(节点), …]`；只比单元格与节点的文字，不比空格数、框线与
  引导线字符（ADR 0047 的测试约定）。
- 比较：取回的值与期望按确切类型相等，比较函数只有这一份。Python 的值用 `typed(实际) == typed(期望)`：`False` 与 `0`、`2` 与 `2.0`、
  枚举成员与它的字符串值、元组与列表、子类与基类都分得开，-0.0 与 0.0 也分得开，字典不比键的先后。读 JSON 用 `json_doc`（--json 的
  整个标准输出，读回被测代码写下的 JSON 记录文件时给 `end=""`）与 `json_lines`（逐行写出的 JSON）：文本须恰是标准 JSON 值，首尾与行首
  行尾多出的空白、重复的键、NaN 一类字面量都抛出；读出的对象直接与写出的期望相比（`json_doc(got.out) == {...}`），同样按确切类型，
  值内部的空白、键的先后与转义的写法不比；期望里出现 JSON 没有的类型时比较抛出 TypeError 并指出位置。

命令行与 Lambda 的入口在测试进程里执行（`cli_exit` 调命令行的 `main`，`lambda_exit` 调 handler），两者取出口的办法相同：

- 两条流在文件描述符一层取。执行期间描述符 1、2 接到辅助自己的临时文件，0 接空设备（`cli_exit` 给了 `stdin` 时接上给出的字节），结束
  后复原；`sys.stdin`、`sys.stdout`、`sys.stderr` 换成建在这三个描述符上的文本流，照解释器在标准流是管道、编码 UTF-8 时的做法：标准
  输出写不出的字符即抛出编码错误，标准错误把它写成反斜杠转义、按行冲出。所以经 `print`、`sys.stdout` 与 `sys.stderr`、日志写出的，
  直接写描述符 1、2 的，命令起的子进程继承这两个描述符写出的，都取得到；命令行入口对两条流做的设置（`console.escape_unencodable_output`
  等）作用在这两个流上。执行之后两条流按 UTF-8 严格解码，解码不了即抛出。
- 改接的是整个进程的描述符与标准流：执行期间别的线程（用例自己的线程、命令起的线程）经这些途径写出的，同样算进这一次。各次执行按进入时
  保存的那一份复原，两次在时间上交叠时复原的先后对不上，进程的描述符、标准流与钩子会停在错的状态，所以同一时刻只容一次执行：已有一次
  没有结束（在另一个线程里，或在同一个线程里嵌套进入）时进入即抛出 RuntimeError，不动任何状态。单独使用的
  `logging_without_test_handlers` 同样改整个进程的日志处理器：另一个线程里有一次执行或一段这样的块没有结束时，进入它同样抛出；同一个
  线程里它可以嵌在执行之中、执行也可以嵌在它之中（后进先出，复原的先后对得上）。
- 日志：执行期间摘掉测试框架挂在各 logger 上的处理器，结束后挂回，于是真实进程的缺省规则照常生效：沿 logger 链找不到处理器的 WARNING
  及以上的记录由 `logging.lastResort` 写到标准错误（只写消息），调用过 `logging.basicConfig` 之后按它的格式写。根 logger 的处理器与
  级别在结束时复原（`basicConfig` 加上的处理器绑着这次执行的标准错误）。`lambda_exit` 另在根 logger 上挂一个不设级别的记录器，记下到达
  根的每一条：Lambda 的运行时在根上挂的处理器不设级别。所以在 `lambda_exit` 里落到 `lastResort` 的只有不向上传播、自己又没有处理器的
  logger 的记录，`basicConfig` 见根上已有处理器、什么也不加。
- 三条途径另核：警告（执行期间装上真实进程的缺省过滤器，被它过滤掉的不算）、线程里没有处理的异常、无处可抛的异常。真实进程把这三种写
  到标准错误上，测试进程里它们被测试框架收走，辅助不把它们写进 `err`；执行期间出现任何一条，入口返回之后辅助以 `pytest.fail` 让用例
  失败，说明逐条列出种类、内容与出处。生产代码不经这三条途径输出（ADR 0041 决策三「往终端写字的办法是一张名单」，护栏是
  `test_output_channels.py`）。
- Ctrl-C（KeyboardInterrupt）从入口抛出时同样 `pytest.fail`，不中止整个测试会话；别的异常照常抛出（`lambda_exit` 把 Exception 记为
  `Raised`，别的 BaseException 照常抛出）。没有返回出口时（三条途径上有输出、Ctrl-C、照常抛出的异常），至此取到的两条流写回测试进程
  的标准输出与标准错误：用例失败时测试框架显示它们，入口抛出异常时要核对两条流的用例从 capsys 读。
- 执行到某一步时已经写出了什么：布置的替身里调用 `written_so_far()`，读而不取走。
- 标准流之上的替身：执行之前或执行期间有替身装在某个标准流之上（`StreamLayer`，如 `_inline_children` 按线程分流的流）时，辅助不换掉
  它，只换它最底下那一层的去向，结束时那一层的去向改回执行之前的流、替身留着。

取不到的：入口返回之后才写出的（仍在执行的线程与子进程、atexit 登记的函数、解释器退出时的收尾），入口返回之后的垃圾回收里无处可抛的
异常，以及名单之外的两种：模块导入时取走留用的标准流写出的，经 `sys.__stdout__`、`sys.__stderr__` 写出而到入口返回之后才冲出的。
不仿真的：入口之外的那一段进程，即入口脚本、未捕获异常的回溯与退出码（这里以异常抛给用例），以及真实进程把退出码截成低 8 位（这里原样
给出 SystemExit 带的整数）。

别的包的测试经 `sys.path` 导入这个文件（与 `_doc_rules.py` 的复用方式相同），例如 deploy_aws/tests 下：

    REPO = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(REPO / "cli" / "tests"))
    from _exits import cli_exit, Exit  # noqa: E402

模块顶层只依赖标准库：各个包的依赖在用到它的函数里导入，core 与 runtime 的测试导入这个文件时不会连带导入 CLI。
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import warnings
from typing import Any, Callable, Mapping, NamedTuple, Sequence
from urllib.parse import unquote, urlsplit

__all__ = [
    "Exit", "cli_exit", "installed_as", "Raised", "outcome", "Logged", "LambdaExit", "lambda_exit", "StreamLayer", "written_so_far",
    "logging_without_test_handlers", "WorkerExit", "worker_env", "process_exit", "novaact_worker_exit", "typed", "json_lines", "json_doc",
    "AwsRequest", "aws_requests", "FileOpen", "opened_files", "Table", "Tree", "FoldedCell", "parse_table", "parse_tree",
    "parse_output",
]


# ── 命令行与 Lambda 的执行环境 ────────────────────────────────────────────────

class StreamLayer:
    """装在某个标准流之上的一层替身：自己处理一部分写入，其余转交给底下的流 `base`（`_inline_children` 按线程分流的流即是）。
    `cli_exit` 与 `lambda_exit` 执行期间不换掉这一层，只把这条链最底下那一层的 `base` 换成辅助自己的流，结束时改回执行之前的流。"""

    base: Any


class _Slot:
    """一个标准流（`sys.stdin`、`sys.stdout`、`sys.stderr` 之一）在执行期间改接到 `ours`，`restore` 复原。"""

    def __init__(self, name: str, ours: io.TextIOWrapper) -> None:
        self.name, self.ours = name, ours
        current = getattr(sys, name)
        bottom = None
        while isinstance(current, StreamLayer):
            bottom, current = current, current.base
        self.before = current
        if bottom is None:
            setattr(sys, name, ours)
        else:
            bottom.base = ours

    def restore(self) -> None:
        current = getattr(sys, self.name)
        while isinstance(current, StreamLayer) and current.base is not self.ours:
            current = current.base
        if isinstance(current, StreamLayer):   # 执行之前或执行期间装上的替身：它的去向改回执行之前的流，替身留着
            current.base = self.before
        else:
            setattr(sys, self.name, self.before)


def _process_streams() -> tuple[io.TextIOWrapper, io.TextIOWrapper, io.TextIOWrapper]:
    """照解释器在标准流是管道、编码 UTF-8 时的做法在描述符 0、1、2 上建三个文本流：标准输出写不出的字符抛出编码错误、写满缓冲才冲出；
    标准错误写成反斜杠转义、按行冲出；换行符原样写出。描述符归辅助管，关闭流时不关描述符。"""
    streams = []
    for fd, name, errors in ((0, "<stdin>", "strict"), (1, "<stdout>", "strict"), (2, "<stderr>", "backslashreplace")):
        raw = io.FileIO(fd, "r" if fd == 0 else "w", closefd=False)
        raw.name = name
        buffered = io.BufferedReader(raw) if fd == 0 else io.BufferedWriter(raw)
        streams.append(io.TextIOWrapper(buffered, encoding="utf-8", errors=errors, newline="\n", line_buffering=fd == 2))
    return streams[0], streams[1], streams[2]


# 捕获用的临时文件放在模块导入时的系统临时目录里：用例把 `tempfile.tempdir` 换成自己的目录时，这些文件不落进它观察的目录
_CAPTURE_DIR = tempfile.gettempdir()


class _Holder(NamedTuple):
    """正在改测试进程状态的一段：所在的线程（标识与名字）、哪个辅助；是一次执行时带着它的 `_Stdio`，单独使用的
    `logging_without_test_handlers` 为 None。"""
    thread: int
    thread_name: str
    helper: str
    stdio: "_Stdio | None"


_HOLDERS: list[_Holder] = []   # 正在改测试进程状态的各段，按进入的先后；其中的执行至多一次（`written_so_far` 读它）
_HOLDERS_LOCK = threading.Lock()


def _hold(helper: str, stdio: "_Stdio | None") -> _Holder:
    """登记一段改测试进程状态的块（规则见模块头）：另一个线程里有一段没有结束，或要登记的是一次执行而同一个线程里已有一次执行没有结束，
    即抛出 RuntimeError，不登记、不动任何状态。"""
    me = threading.current_thread()
    with _HOLDERS_LOCK:
        for other in _HOLDERS:
            if other.thread != me.ident:
                raise RuntimeError(
                    f"{helper} 改的是整个测试进程的状态：线程 {other.thread_name} 里的 {other.helper} 还没有结束，线程 {me.name} "
                    "不能同时进入。改测试进程状态的各段在时间上不能交叠。")
            if stdio is not None and other.stdio is not None:
                raise RuntimeError(
                    f"{helper} 改的是整个测试进程的状态：这个线程（{me.name}）里的一次 {other.helper} 还没有结束，它之中不能再开始一次"
                    "执行。")
        holder = _Holder(me.ident, me.name, helper, stdio)
        _HOLDERS.append(holder)
    return holder


def _unhold(holder: _Holder) -> None:
    with _HOLDERS_LOCK:
        _HOLDERS.remove(holder)


class _Stdio:
    """执行期间的三个描述符与三个标准流（见模块头）。退出之后 `out`、`err` 是两条流的全文（按 UTF-8 严格解码）。

    改接的是整个进程的状态，按「进入时保存的那一份」复原：进入时先经 `_hold` 登记，与别的段交叠时即抛出 RuntimeError，不动任何状态；
    复原之后才撤下登记。"""

    def __init__(self, helper: str, stdin: bytes | None) -> None:
        self._helper, self._stdin = helper, stdin
        self.out = self.err = ""

    def __enter__(self) -> "_Stdio":
        self._holder = _hold(self._helper, self)
        try:
            self._enter()
        except BaseException:
            _unhold(self._holder)
            raise
        return self

    def _enter(self) -> None:
        _IN_HOOK.active = True   # 辅助自己的打开不算被观察的打开（`opened_files`）
        try:
            self._files = [open(os.devnull, "rb") if self._stdin is None else tempfile.TemporaryFile(dir=_CAPTURE_DIR),
                           tempfile.TemporaryFile(dir=_CAPTURE_DIR), tempfile.TemporaryFile(dir=_CAPTURE_DIR)]
        finally:
            _IN_HOOK.active = False
        if self._stdin is not None:
            self._files[0].write(self._stdin)
            self._files[0].seek(0)
        for stream in (sys.stdout, sys.stderr):   # 执行之前缓冲着的输出写到原来的去向
            with contextlib.suppress(Exception):
                stream.flush()
        self._saved = [os.dup(fd) for fd in (0, 1, 2)]
        try:
            for fd, f in zip((0, 1, 2), self._files):
                os.dup2(f.fileno(), fd)
            self.stdin, self.stdout, self.stderr = streams = _process_streams()
        except BaseException:
            self._restore_descriptors()
            raise
        self._slots = [_Slot(name, stream) for name, stream in zip(("stdin", "stdout", "stderr"), streams)]

    def _restore_descriptors(self) -> None:
        for fd, saved in zip((0, 1, 2), self._saved):
            os.dup2(saved, fd)
            os.close(saved)
        for f in self._files:
            f.close()

    def written(self) -> tuple[str, str]:
        """至此写出的两条流的全文（按 UTF-8 严格解码）：先冲出两个标准流，读而不取走。"""
        for stream in (self.stdout, self.stderr):
            stream.flush()
        return tuple(os.pread(f.fileno(), os.fstat(f.fileno()).st_size, 0).decode("utf-8") for f in self._files[1:])

    def __exit__(self, *exc_info: Any) -> None:
        try:
            for stream in (self.stdout, self.stderr):
                with contextlib.suppress(Exception):
                    stream.flush()
            for slot in reversed(self._slots):
                slot.restore()
            for stream in (self.stdin, self.stdout, self.stderr):   # 还拿着它们的线程此后写入即报错，不写进复原之后的描述符
                with contextlib.suppress(Exception):
                    stream.close()
            captured = []
            for f in self._files[1:]:
                f.seek(0)
                captured.append(f.read())
        finally:
            try:
                self._restore_descriptors()
            finally:
                _unhold(self._holder)   # 复原之后才让下一段进入
        self.out, self.err = (data.decode("utf-8") for data in captured)


def written_so_far() -> tuple[str, str]:
    """`cli_exit` 或 `lambda_exit` 执行期间调用：两条流至此写出的全文 (标准输出, 标准错误)，读而不取走，执行结束时的出口里照样有它们；
    与出口一样按 UTF-8 严格解码，解码不了即抛出。用例要核对命令执行到某一步时已经写出了什么，在布置的替身里调用它。不在执行期间调用
    （只在单独使用的 `logging_without_test_handlers` 块里也算不在）即抛出 RuntimeError。

    例：替身里 `calls.append(("schedule", *written_so_far()))`，之后 `assert calls == [("schedule", "", "plan: 1 job(s) …\n")]`
    """
    with _HOLDERS_LOCK:
        stdio = next((holder.stdio for holder in _HOLDERS if holder.stdio is not None), None)
    if stdio is None:
        raise RuntimeError("written_so_far 只在 cli_exit 或 lambda_exit 执行期间可用")
    return stdio.written()


def _is_test_log_handler(handler: logging.Handler) -> bool:
    return type(handler).__module__ == "_pytest.logging"


@contextlib.contextmanager
def logging_without_test_handlers():
    """在 with 块里摘掉测试框架挂在各 logger 上的处理器，结束后挂回；根 logger 的处理器与级别在结束时复原。块里的日志照真实进程的缺省
    规则写出（见模块头）。`cli_exit` 与 `lambda_exit` 在执行期间用它；入口返回之后仍在执行的后台进程替身（`_inline_children`）要照真实
    进程写日志时，用例在等它的那一段用它。改的是整个进程的日志处理器：另一个线程里有一次执行或一段这样的块没有结束时进入即抛出
    RuntimeError，不动任何状态（见模块头）。

    例：`with logging_without_test_handlers(): inline_children.settle()`
    """
    holder = _hold("logging_without_test_handlers", None)
    try:
        root = logging.getLogger()
        root_handlers, root_level = list(root.handlers), root.level
        removed: list[tuple[logging.Logger, logging.Handler]] = []
        for logger in [root, *(lg for lg in list(logging.Logger.manager.loggerDict.values()) if isinstance(lg, logging.Logger))]:
            for handler in list(logger.handlers):
                if _is_test_log_handler(handler):
                    logger.removeHandler(handler)
                    removed.append((logger, handler))
        try:
            yield
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
            for handler in root_handlers:
                root.addHandler(handler)
            root.setLevel(root_level)
            for logger, handler in removed:
                if logger is not root:
                    logger.addHandler(handler)
    finally:
        _unhold(holder)


# 真实进程（不带 -W、PYTHONWARNINGS 与 -X dev）的缺省警告过滤器；test_exits.py 与真实子进程的 `warnings.filters` 核对
_PROCESS_WARNING_FILTERS = [
    ("default", None, DeprecationWarning, "__main__", 0),
    ("ignore", None, DeprecationWarning, None, 0),
    ("ignore", None, PendingDeprecationWarning, None, 0),
    ("ignore", None, ImportWarning, None, 0),
    ("ignore", None, ResourceWarning, None, 0),
]


def _where(tb: Any) -> str:
    """回溯最里面那一帧的文件与行号；没有回溯时说没有。"""
    if tb is None:
        return "没有回溯"
    while tb.tb_next is not None:
        tb = tb.tb_next
    return f"{tb.tb_frame.f_code.co_filename}:{tb.tb_lineno}"


def _described(exc_type: Any, exc: BaseException | None) -> str:
    return f"{getattr(exc_type, '__name__', exc_type)}: {exc}" if exc is not None else str(getattr(exc_type, "__name__", exc_type))


class _Routes:
    """执行期间另核的三条途径（见模块头）：`found` 按出现的先后记下真实进程会显示的每一条，记的是写成的说明，不留异常对象。"""

    def __init__(self) -> None:
        self.found: list[str] = []

    def __enter__(self) -> "_Routes":
        self._warnings = warnings.catch_warnings()
        self._warnings.__enter__()
        warnings.resetwarnings()
        warnings.filters.extend(_PROCESS_WARNING_FILTERS)
        warnings.showwarning = self._warning
        self._hooks = (threading.excepthook, sys.unraisablehook)
        threading.excepthook, sys.unraisablehook = self._thread_exception, self._unraisable
        return self

    def __exit__(self, *exc_info: Any) -> None:
        threading.excepthook, sys.unraisablehook = self._hooks
        self._warnings.__exit__(None, None, None)

    def _warning(self, message, category, filename, lineno, file=None, line=None) -> None:
        self.found.append(f"警告 {category.__name__}: {message}（出处 {filename}:{lineno}）")

    def _thread_exception(self, args: Any) -> None:
        if args.exc_type is SystemExit:   # 解释器缺省的钩子对它不显示
            return
        name = args.thread.name if args.thread is not None else "（已不在）"
        self.found.append(f"线程 {name} 里没有处理的异常 {_described(args.exc_type, args.exc_value)}"
                          f"（出处 {_where(args.exc_traceback)}）")

    def _unraisable(self, unraisable: Any) -> None:
        head = unraisable.err_msg or "Exception ignored in"
        if unraisable.object is not None:
            head = f"{head}: {unraisable.object!r}"
        self.found.append(f"无处可抛的异常 {_described(unraisable.exc_type, unraisable.exc_value)}（{head}；出处 "
                          f"{_where(unraisable.exc_traceback)}）")

    def fail_if_any(self, helper: str, raised: BaseException | None) -> None:
        if not self.found:
            return
        import pytest

        after = "" if raised is None else f"\n入口随后抛出 {_described(type(raised), raised)}。"
        pytest.fail(f"{helper} 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 {len(self.found)} 条输出；真实进程把"
                    "它们写到标准错误上，这里不计入标准错误，用例因此失败：\n"
                    + "\n".join(f"- {item}" for item in self.found) + after)


def _end_without_an_exit(helper: str, raised: BaseException | None, routes: _Routes, stdio: _Stdio) -> None:
    """入口没有正常结束、或三条途径上有输出时，不返回出口：至此取到的两条流写回测试进程的标准输出与标准错误（用例失败时测试框架显示
    它们；入口抛出异常时要核对两条流的用例从 capsys 读），再按三条途径、Ctrl-C、别的异常的先后让用例失败或抛出。"""
    if raised is None and not routes.found:
        return
    sys.stdout.write(stdio.out)
    sys.stderr.write(stdio.err)
    routes.fail_if_any(helper, raised)
    if isinstance(raised, KeyboardInterrupt):
        import pytest

        pytest.fail(f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。"
                    f"至此的标准输出是 {stdio.out!r}，标准错误是 {stdio.err!r}")
    if raised is not None:
        raise raised


# ── 命令行 ────────────────────────────────────────────────────────────────────

class Exit(NamedTuple):
    """命令行的整份出口：退出码、整个标准输出、整个标准错误。"""
    code: int
    out: str
    err: str


def _exit_status(value: object) -> tuple[int, str]:
    """`sys.exit(value)` 在真实进程里的结果：(退出码, 另写到标准错误的文字)。None 是 0，整数原样，其余写出它的文字、以 1 退出。"""
    if value is None:
        return 0, ""
    if isinstance(value, int):
        return int(value), ""
    return 1, f"{value}\n"


def cli_exit(argv: Sequence[str], *, stdin: bytes | None = None) -> Exit:
    """从命令行的 main 进入执行一次 `gherkai <argv>`，取回整份出口（怎样取、取不到什么、三条途径怎样核，见模块头）。

    `stdin` 是交给命令的标准输入的字节，不给即空设备。main 的返回值与它抛出的 SystemExit（argparse 报错与 --help 以它结束）按真实进程
    `sys.exit(main())` 的规则折成退出码，文字形态的退出值写到标准错误；Ctrl-C 与三条途径上的输出让用例失败；别的异常照常抛出。没有返回
    出口时，至此取到的两条流写回测试进程的标准输出与标准错误（用例失败时测试框架显示它们，入口抛出异常时要核对两条流的用例从 capsys
    读）。部署命令同样从这里进入：`cli_exit(["deploy", "--prefix", "vfy-", ...])` 经 main 加载已安装的部署 provider。

    例：`assert cli_exit(["status", "r1", "--report-dir", str(reports)]) == Exit(2, "", "run r1 的……\\n")`
    """
    import gherkai_cli.__main__ as cli_main

    raised: BaseException | None = None
    with _Stdio("cli_exit", stdin) as stdio:
        with logging_without_test_handlers(), _Routes() as routes:
            try:
                returned: object = cli_main.main(list(argv))
            except SystemExit as exc:
                returned = exc.code
            except BaseException as exc:  # noqa: BLE001 —— 复原之后再交给下面分流
                raised, returned = exc, None
        if raised is None:
            code, extra = _exit_status(returned)
            stdio.stderr.write(extra)
    _end_without_an_exit("cli_exit", raised, routes, stdio)
    return Exit(code, stdio.out, stdio.err)


def installed_as(monkeypatch, release: str | None) -> None:
    """把本机 gherkai 的发行版本定为 release，定在包元数据这一层：`importlib.metadata.version("gherkai")` 返回 release；release 为 None
    时它抛出 PackageNotFoundError，即 gherkai 没有装成包。CLI 读自身版本的那一层（`_installed_version`）照常执行，取不到时显示什么、写下
    什么由它决定，用例因此观察得到；别的包的版本照旧取真实的值。

    例：`installed_as(monkeypatch, None)` 之后 `cli_exit(["list-runs", "--json"])` 的顶层 cli_version 是 null。
    """
    import importlib.metadata as metadata

    real = metadata.version

    def version(name: str) -> str:
        if name != "gherkai":
            return real(name)
        if release is None:
            raise metadata.PackageNotFoundError(name)
        return release

    monkeypatch.setattr(metadata, "version", version)


# ── 公开函数与 Lambda ────────────────────────────────────────────────────────

class Raised(NamedTuple):
    """一次调用抛出的异常：确切的类型与 str(异常) 的整句。与期望相等要求类型相同（不是子类）、整句相等。"""
    type: type
    message: str


def outcome(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用一次，返回它的返回值；抛出 Exception 时返回 `Raised(类型, 整句)`。pytest.fail 一类的 BaseException 照常抛出。

    例：`assert outcome(parse_version, "2.0") == Raised(ValueError, "协议版本 2.0 不是整数")`
    """
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        return Raised(type(exc), str(exc))


class Logged(NamedTuple):
    """一条日志记录：级别名、消息（已代入参数），带异常时是那个异常的 `Raised`，否则 None。"""
    level: str
    message: str
    exc: Raised | None


class _LambdaLog(logging.Handler):
    """收下这次调用里到达根 logger 的每一条记录，不设级别：Lambda 的 Python 运行时在根 logger 上挂自己的处理器、不设级别，各 logger
    传上来的记录都进日志（哪些记录产生出来，照常由各 logger 的级别决定）。日志行里的时刻、请求标识与回溯的文件位置每次不同，这里按要素
    记下。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = None
        if record.exc_info and record.exc_info[1] is not None:
            exc = Raised(type(record.exc_info[1]), str(record.exc_info[1]))
        self.records.append(Logged(record.levelname, record.getMessage(), exc))


class LambdaExit(NamedTuple):
    """一次 handler 调用的整份出口：返回值（抛出时是 `Raised`）、标准输出的各行、标准错误的各行、日志记录。"""
    value: Any
    out: list[str]
    err: list[str]
    logged: list[Logged]


def _lines(text: str) -> list[str]:
    """按换行符切成行：只认 \\n（不认 \\r、U+2028 这类 splitlines 也当行尾的字符）；末尾的换行只结束最后一行，不另算一行空行。"""
    if not text:
        return []
    return (text[:-1] if text.endswith("\n") else text).split("\n")


def lambda_exit(handler: Callable[..., Any], *args: Any, **kwargs: Any) -> LambdaExit:
    """调用一次 Lambda handler（或用例包好的零参数入口），取回这一次调用的整份出口（怎样取、三条途径怎样核，见模块头）。

    handler 抛出 Exception 时返回值记为 `Raised`（Lambda 把它当这次调用失败）；Ctrl-C 与三条途径上的输出让用例失败，别的 BaseException
    照常抛出。标准输出与标准错误按 \\n 切成行，不筛行、不去空行。

    例：`assert lambda_exit(reconciler.handler, {"Records": [rec]}, None) == LambdaExit({"ok": True, "runs": ["run-1"]},
    ["skip: run run-1 的……"], [], [])`
    """
    log = _LambdaLog()
    raised: BaseException | None = None
    value: Any = None
    with _Stdio("lambda_exit", None) as stdio:
        with logging_without_test_handlers(), _Routes() as routes:
            logging.getLogger().addHandler(log)
            try:
                value = handler(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
                value = Raised(type(exc), str(exc))
            except BaseException as exc:  # noqa: BLE001 —— 复原之后再交给下面分流
                raised = exc
    _end_without_an_exit("lambda_exit", raised, routes, stdio)
    return LambdaExit(value, _lines(stdio.out), _lines(stdio.err), list(log.records))


# ── worker 子进程 ────────────────────────────────────────────────────────────

class WorkerExit(NamedTuple):
    """真实子进程的整份出口：退出码（被信号结束时是负的信号号）、标准输出全文、标准错误全文（都按 UTF-8 严格解码）。"""
    code: int
    out: str
    err: str


# 起 worker 子进程时从测试进程继承的环境变量：解释器与模块的位置、语言与临时目录。其余（AWS 凭证、区域、RUN_ID……）由用例显式给出，
# 结果不随执行测试的机器上设了什么而变
_INHERITED_ENV = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")


def worker_env(**extra: str | None) -> dict[str, str]:
    """起 worker 子进程用的环境：只继承 `_INHERITED_ENV`，关掉 EC2 实例元数据的凭证查询（不连网络），再加上 extra；extra 里值为
    None 的键去掉。

    例：`worker_env(RUN_ID="run-1", AWS_REGION="us-east-1", HOME=str(tmp_path))`
    """
    env = {k: v for k, v in os.environ.items() if k in _INHERITED_ENV}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def process_exit(cmd: Sequence[str], *, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                 cwd: str | os.PathLike | None = None, timeout: float = 120) -> WorkerExit:
    """起一个真实子进程执行 cmd，取回整份出口。stdin 为 None 时接 /dev/null（读到的是空输入），字符串按 UTF-8 编码；env 为 None 时用
    `worker_env()`。超过 timeout 秒没有结束即抛出 subprocess.TimeoutExpired（子进程被结束）。"""
    data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    proc = subprocess.run(list(cmd), input=data, stdin=subprocess.DEVNULL if data is None else None, capture_output=True,
                          env=dict(worker_env() if env is None else env), cwd=cwd, timeout=timeout)
    return WorkerExit(proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8"))


def novaact_worker_exit(*args: str, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                        cwd: str | os.PathLike | None = None, timeout: float = 120) -> WorkerExit:
    """以真实子进程执行 Nova Act 的 worker（`python -m gherkai_worker_novaact <args>`，与 CLI 起它的入口相同），取回整份出口。stdin、env、
    cwd 与超时同 `process_exit`。不设 EVENTS_FD 时事件写到标准输出，可以交给 `json_lines` 逐行读。

    例：`assert novaact_worker_exit(stdin=b"") == WorkerExit(0, '{"type": "scope_done", ...}\\n', "worker: precheck failed — …\\n")`
    """
    return process_exit([sys.executable, "-m", "gherkai_worker_novaact", *args], stdin=stdin, env=env, cwd=cwd, timeout=timeout)


# ── 比较：按确切类型的相等，--json 的标准输出与逐行 JSON 的读法 ──────────────

def _same(a: Any, b: Any) -> bool:
    """`typed` 的那一层相等：两边的确切类型相同（子类不认）且各部分按同一规则相等。数据类比全部字段（声明为不参与相等的也比）；字典比
    键的集合与各值，键也按确切类型比，不比键的先后；列表、元组与具名元组按序比；集合的元素按确切类型配对；浮点数比 repr（同一个值只有
    一种 repr，-0.0 与 0.0 的不同）；其余的值类型相同之后按 `==` 比。嵌在里面的比较对象按它自己的规则比。"""
    if isinstance(a, _Typed):
        return a == b
    if isinstance(b, _Typed):
        return b == a
    if type(a) is not type(b):
        return False
    if dataclasses.is_dataclass(a) and not isinstance(a, type):
        return all(_same(getattr(a, f.name), getattr(b, f.name)) for f in dataclasses.fields(a))
    if isinstance(a, dict):
        keys_of_b = {key: key for key in b}  # 先按 `==` 找到 b 里对应的键，再按确切类型核它
        return len(a) == len(b) and all(
            key in keys_of_b and _same(key, keys_of_b[key]) and _same(item, b[keys_of_b[key]]) for key, item in a.items())
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, (set, frozenset)):
        members_of_b = {member: member for member in b}
        return len(a) == len(b) and all(member in members_of_b and _same(member, members_of_b[member]) for member in a)
    if isinstance(a, float):
        return repr(a) == repr(b)
    return bool(a == b)


def _unwrapped(value: Any) -> Any:
    return value.value if isinstance(value, _Typed) else value


class _Typed:
    """`typed` 给出的比较对象：与另一个值相等，当且仅当两者按 `_same` 相等（另一边也是比较对象时按它的规则比）。显示的是包着的值。"""
    __slots__ = ("value",)
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, value: Any) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return _same(self.value, other)

    def __repr__(self) -> str:
        return repr(self.value)


def typed(value: Any) -> _Typed:
    """包成按确切类型比的对象：`None`、`bool`、`int`、`float`、`str`、`Decimal`、枚举成员各不相等（`False` 与 `0`、`2` 与 `2.0`、
    `Status.PASSED` 与 `"passed"` 都分得开），浮点数按值比并分出 -0.0；字典、列表、元组、具名元组、集合与数据类逐层比，每一层取确切的
    类型，子类不认；字典不比键的先后。Python 的普通相等把前面这些都算相等，读回的记录被改写了类型时照不出。

    例：`assert typed(store.load_run_state(run_id)) == typed(RunState(...))`。另一边不包时同样按这一层比：`typed(实际) == 期望`。
    """
    return _Typed(value)


_JSON_SCALARS = (str, int, float, bool, type(None))


def _check_json(value: Any, path: str) -> None:
    """期望里只许出现 JSON 读得出的类型（各取确切的类型），出现别的即抛出 TypeError，说明里给出它在期望里的位置。"""
    kind = type(value)
    if kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError(f"{path}里的键 {key!r} 是 {type(key).__qualname__}；JSON 对象的键只有 str")
            _check_json(item, f"{path}[{key!r}]")
    elif kind is list:
        for i, item in enumerate(value):
            _check_json(item, f"{path}[{i}]")
    elif kind is float and not math.isfinite(value):
        raise TypeError(f"{path} 是 {value!r}；标准 JSON 里没有非有限的数")
    elif kind not in _JSON_SCALARS:
        raise TypeError(f"{path} 是 {kind.__qualname__}：{value!r}；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")


class _JsonValue(_Typed):
    """`json_doc` 与 `json_lines` 读出的值：与期望按 `typed` 那一层相等。读出的一侧只可能是 JSON 的七种类型，期望里出现别的类型就是期望
    写错了：按内容算相等会让它冒充 JSON 值，按类型算不等会显示两份看起来一样的值，所以比较时抛出 TypeError、指出它在期望里的位置。"""
    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        expected = _unwrapped(other)
        _check_json(expected, "期望")
        return _same(self.value, expected)


_JSON_WHITESPACE = " \t\n\r"


def _reject_constant(name: str) -> None:
    raise ValueError(f"标准 JSON 里没有 {name}")


def _without_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """读 JSON 对象时拒绝重复的键：`json.loads` 对重复的键取后一个值，别的读法可能取前一个，同一份文本读出的值就不唯一。"""
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"同一个对象里的键重复出现：{repeated}")
    return dict(pairs)


def _one_value(text: str) -> _JsonValue:
    """text 恰是一个标准 JSON 值：开头与末尾不是 JSON 的空白（空格、制表符、换行、回车），值之后没有别的文字，没有 NaN 一类字面量，同一个
    对象里没有重复的键；不是时抛出 ValueError。值内部的空白、键的先后、字符串的转义写法与同一个数的不同写法读出的是同一个值。"""
    if text[:1] and text[0] in _JSON_WHITESPACE:
        raise ValueError("开头有空白")
    if text[-1:] and text[-1] in _JSON_WHITESPACE:
        raise ValueError("值之后有空白")
    return _JsonValue(json.loads(text, object_pairs_hook=_without_repeated_keys, parse_constant=_reject_constant))


def _shown(text: str) -> str:
    return repr(text) if len(text) <= 400 else f"{text[:200]!r} …… {text[-200:]!r}"


def json_lines(text: str) -> list[_JsonValue]:
    """把一段逐行写 JSON 的输出（事件、自述、记录）读成值的列表：每一行恰是一个完整的标准 JSON 值，行首与行尾不许有空白（回车也算）；
    空行、不是 JSON 的行、NaN 一类字面量、对象里重复的键与没有以换行结尾的末行都抛出 ValueError（不跳过）。列表的每一项与写出的期望
    按确切类型比，同 `json_doc`。Midscene 一侧的 `jsonLines`（engines/midscene/testing/worker-exit.mts）是同一种读法。

    例：`assert json_lines(exit.out) == [{"type": "scope_done", "scopeId": "unknown", ...}]`
    """
    if text and not text.endswith("\n"):
        raise ValueError(f"输出的末行没有以换行结尾：{text[-200:]!r}")
    values = []
    for i, line in enumerate(_lines(text), 1):
        try:
            values.append(_one_value(line))
        except ValueError as exc:
            raise ValueError(f"第 {i} 行不是一个完整的 JSON 值（{exc}）：{line!r}") from None
    return values


def json_doc(text: str, *, end: str = "\n") -> _JsonValue:
    """把命令 --json 的整个标准输出读成一个值。输出须恰是一个标准 JSON 值加一个换行：开头没有空白，值之后只有这一个换行；多出的空行、
    第二份文档、末尾的 `\\r\\n`、末尾缺换行、NaN 一类字面量与同一个对象里重复的键都抛出 ValueError。值内部的空白（缩进、换行）、键的
    先后、字符串的转义写法（不成对的代理项写成的 `\\ud800`，不是 UTF-8 的输出流上只写 ASCII 时的转义）与同一个数的不同写法都不在比较
    之内：读 --json 的一方拿到的是值。读回被测代码写下的 JSON 记录文件（`run_meta.json`、`run_state.json`、`jobs/*.json`、
    `evidence.json`）用同一读法，这些文件末尾没有换行，给 `end=""`。

    返回的对象与写出的期望直接相比，按 `typed` 那一层的确切类型：`false` 与 `0`、`2` 与 `2.0` 都分得开。期望里出现 JSON 没有的类型
    （元组、具名元组、数据类、枚举成员、`Decimal`、字典或列表的子类、集合、非有限的数、不是字符串的键）时比较抛出 TypeError，说明里
    给出它在期望里的位置。

    例：`assert (got.code, json_doc(got.out), got.err) == (0, {"run_id": "r1", ...}, "")`；
    `assert json_doc((run_dir / "run_meta.json").read_text(encoding="utf-8"), end="") == {...}`
    """
    if not text.endswith(end):
        raise ValueError(f"末尾不是 {end!r}：{_shown(text)}")
    try:
        return _one_value(text[:len(text) - len(end)])
    except ValueError as exc:
        raise ValueError(f"不是恰好一个标准 JSON 值{f'加 {end!r}' if end else ''}（{exc}）：{_shown(text)}") from None


# ── 调用的边界：发出的请求与文件的打开 ────────────────────────────────────────

class AwsRequest(NamedTuple):
    """经 botocore 发出的一个请求：服务名、操作名、请求参数。"""
    service: str
    operation: str
    params: dict


def aws_requests(monkeypatch) -> list[AwsRequest]:
    """从这一刻起记下测试进程经 botocore 发出的每一个请求，按发出的先后；moto 与替身端点上的请求同样经过这一层，各种客户端（资源层的
    Table、直接用 client、分页器）都在这里汇合。返回的列表随请求增长，用例取整份序列比对、不筛请求；比对之前另读记录的那几次请求同样
    会记进来，所以先取下要比的那一段（`list(requests)`）再读记录。

    例：`requests = aws_requests(monkeypatch)` …… `assert requests == [AwsRequest("dynamodb", "GetItem", {"TableName": …, …})]`
    """
    import botocore.client

    requests: list[AwsRequest] = []
    real = botocore.client.BaseClient._make_api_call

    def _make_api_call(client, operation_name, api_params):
        requests.append(AwsRequest(client.meta.service_model.service_name, operation_name, dict(api_params)))
        return real(client, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    return requests


class FileOpen(NamedTuple):
    """一次文件的打开：相对于观察的目录的路径（POSIX 写法），与打开的方式：内建 open 与 io.open 是审计事件给出的 r、w、a、x、r+、w+、
    a+（不分二进制与文本）；os.open 按读写标志折成 r、w、r+；SQLite 的连接写 sqlite，经 URI 连接时接上 URI 的查询串（如
    sqlite?mode=ro）。"""
    path: str
    access: str


_OPEN_RECORDERS: list[tuple[str, list[FileOpen]]] = []
_AUDIT_HOOK_ADDED = False
_IN_HOOK = threading.local()  # 钩子自己引起的打开（解析路径时）不再进钩子


def _access_of(mode: object, flags: object) -> str:
    if isinstance(mode, str):
        return mode
    acc = (flags if isinstance(flags, int) else 0) & os.O_ACCMODE
    return {os.O_RDONLY: "r", os.O_WRONLY: "w"}.get(acc, "r+")


def _audit(event: str, args: tuple) -> None:
    """进程级的审计钩子（加上之后去不掉）：只在有 `opened_files` 正在观察时记录，否则什么也不做。"""
    if not _OPEN_RECORDERS or event not in ("open", "sqlite3.connect") or getattr(_IN_HOOK, "active", False):
        return
    _IN_HOOK.active = True
    try:
        if event == "open":
            target, access = args[0], _access_of(args[1], args[2])
        else:
            target, access = args[0], "sqlite"
            if isinstance(target, str) and target.startswith("file:"):
                parts = urlsplit(target)
                target, access = unquote(parts.path), "sqlite" + (f"?{parts.query}" if parts.query else "")
        if isinstance(target, int):
            return  # 按描述符打开（os.fdopen）不是一次新的打开
        full = os.path.realpath(os.fsdecode(target))
        for root, opens in _OPEN_RECORDERS:
            if full == root or full.startswith(root + os.sep):
                opens.append(FileOpen(os.path.relpath(full, root).replace(os.sep, "/"), access))
    except Exception:  # noqa: BLE001 —— 审计钩子里的异常会冒到被观察的那次打开上，记不下的这一次不记
        return
    finally:
        _IN_HOOK.active = False


@contextlib.contextmanager
def opened_files(root: str | os.PathLike):
    """在 with 块里记下 root 之下每一次文件的打开（内建 open、io.open、os.open，与 SQLite 的连接），按打开的先后；经审计事件观察，
    C 扩展里的打开同样记到（SQLite 连接之后在它自己内部打开的日志与共享内存文件不记）。所有线程里的打开都算。

    例：`with opened_files(reports) as opens: got = cli_exit([...])` …… `assert opens == [FileOpen("r1/run_meta.json", "r")]`
    """
    global _AUDIT_HOOK_ADDED
    if not _AUDIT_HOOK_ADDED:
        sys.addaudithook(_audit)
        _AUDIT_HOOK_ADDED = True
    entry: tuple[str, list[FileOpen]] = (os.path.realpath(root), [])
    _OPEN_RECORDERS.append(entry)
    try:
        yield entry[1]
    finally:
        _OPEN_RECORDERS.remove(entry)


# ── 表格与树 ──────────────────────────────────────────────────────────────────

class Table(NamedTuple):
    """一张表的内容：表头各格与每一行的各格，都是格里的文字。"""
    header: list[str]
    rows: list[list[str]]


class Tree(NamedTuple):
    """一棵树的内容：先序排列的节点，每个是 (层级, 标签文字)，根是第 0 层。"""
    nodes: list[tuple[int, str]]


_ANSI = re.compile(r"\x1b\[")
_GUIDES = ("│   ", "    ")      # 节点下方的竖线与空白，各占 4 格
_BRANCHES = ("├── ", "└── ")    # 引出一个节点


def _check_plain(text: str) -> None:
    if _ANSI.search(text):
        raise ValueError("输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）")


def _cell_size(ch: str) -> int:
    from rich.cells import get_character_cell_size

    return get_character_cell_size(ch)


def _columns_of(border: str, left: str, mid: str, right: str) -> list[int]:
    """一条横线（上框、表头下的分隔线、下框）里竖线所在的位置（按格计）。框线字符都占一格。"""
    if not (border.startswith(left) and border.endswith(right)) or set(border[1:-1]) - {"─", mid}:
        raise ValueError(f"不是表格的框线：{border!r}")
    return [i for i, ch in enumerate(border) if ch in (left, mid, right)]


def _split_row_line(line: str, columns: list[int]) -> list[str]:
    """表格的一行文字按竖线的位置（按格计）切成各格，去掉每格两侧各一格的留白与行尾的补白。竖线不在框线对应的位置即抛出
    ValueError（格里的文字本身含竖线时也照得出来）。"""
    cells: list[str] = []
    pos, current = 0, ""
    expect = iter(columns)
    border = next(expect)
    for ch in line:
        if pos == border:
            if ch != "│":
                raise ValueError(f"第 {pos} 格应是竖线：{line!r}")
            if pos != columns[0]:
                if not (current.startswith(" ") and current.endswith(" ")):
                    raise ValueError(f"格的两侧缺留白：{line!r}")
                cells.append(current[1:].rstrip(" "))
            current = ""
            border = next(expect, -1)
        elif pos > border >= 0:
            raise ValueError(f"一个宽字符跨过了竖线：{line!r}")
        else:
            current += ch
        pos += _cell_size(ch)
    if border != -1 or current:
        raise ValueError(f"行的宽度与框线不同：{line!r}")
    return cells


def _fold_separator(before: str, after: str, width: int) -> str:
    """一格里折行处原本是什么：按 rich 的折行规则（先在空白处换行，一个词比列宽还长才在词中折断）推回。`before` 是折行处之前那一行
    （已去掉行尾空白），`after` 是之后那一行，`width` 是这一列能放文字的宽度。"""
    from rich.cells import cell_len

    if not after:
        return "\n"
    if not re.search(r"\s", before) and cell_len(before) + _cell_size(after[0]) > width:
        return ""                                           # 一个长词在列宽处折断
    first_word = re.match(r"\S*", after).group(0)
    if cell_len(before) + 1 + cell_len(first_word) > width:
        return " "                                          # 在空白处换行：下一个词接在空格之后放不下
    return "\n"                                             # 放得下而另起一行：格里原有的换行


def _refold(text: str, width: int) -> list[str]:
    """一段文字放进能放 width 格文字的列里、按 textui 折行列的设置（rich 的 fold）折成的各行，去掉行尾空白。"""
    import io

    from rich.console import Console
    from rich.text import Text

    console = Console(file=io.StringIO(), width=max(width, 1), color_system=None, highlight=False, markup=False, emoji=False)
    return [line.plain.rstrip(" ") for line in Text(text).wrap(console, width, overflow="fold")]


class FoldedCell(str):
    """折过行的列里的一格。字符串的值是按 `_fold_separator` 推回的一种读法；与一个字符串比较时，那个字符串放进同样宽的列里折出同样的
    各行即算相等：渲染之后看不出差别的几种写法（词恰好占满一行而后接空格，与没有空格的长词折断；原有的换行恰在折行也会断开的位置，与
    那里的空格）都与它相等，看得出差别的不等。"""

    fragments: tuple[str, ...]
    width: int

    def __new__(cls, fragments: list[str], width: int) -> "FoldedCell":
        text = fragments[0]
        for before, after in zip(fragments, fragments[1:]):
            text += _fold_separator(before, after, width) + after
        if _refold(text, width) != fragments:
            raise ValueError(f"折行的格推不回原文：{fragments!r}")
        cell = super().__new__(cls, text)
        cell.fragments, cell.width = tuple(fragments), width
        return cell

    def __eq__(self, other: object) -> bool:
        if isinstance(other, FoldedCell):
            return (self.fragments, self.width) == (other.fragments, other.width)
        if isinstance(other, str):
            return tuple(_refold(other, self.width)) == self.fragments
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = str.__hash__


def _merge_cell(fragments: list[str], width: int, folded: bool) -> str:
    while len(fragments) > 1 and fragments[-1] == "":
        fragments = fragments[:-1]                          # 同一行别的格更高时，这一格下方的补白
    if not fragments:
        return ""
    if not folded:
        return "\n".join(fragments)
    return FoldedCell(fragments, width)


def _table_from_lines(lines: list[str], folded: Sequence[int]) -> Table:
    if len(lines) < 3:
        raise ValueError(f"不是表格：{lines!r}")
    columns = _columns_of(lines[0], "╭", "┬", "╮")
    widths = [right - left - 3 for left, right in zip(columns, columns[1:])]  # 去掉竖线自己与两侧各一格的留白
    try:
        sep = next(i for i, ln in enumerate(lines) if ln.startswith("├"))
    except StopIteration:
        raise ValueError("表格没有表头下的分隔线") from None
    if _columns_of(lines[sep], "├", "┼", "┤") != columns or _columns_of(lines[-1], "╰", "┴", "╯") != columns:
        raise ValueError("表格的几条框线不对齐")

    def merge(group: list[list[str]]) -> list[str]:
        return [_merge_cell([cells[i] for cells in group], widths[i], i in folded) for i in range(len(widths))]

    header = merge([_split_row_line(ln, columns) for ln in lines[1:sep]])
    rows: list[list[list[str]]] = []
    for ln in lines[sep + 1:-1]:
        cells = _split_row_line(ln, columns)
        if cells[0]:
            rows.append([cells])
        elif rows:
            rows[-1].append(cells)                          # 第一格空着：上一行的格在这里折到了下一行
        else:
            raise ValueError(f"表格的第一行第一格是空的：{ln!r}")
    return Table(header, [merge(group) for group in rows])


def parse_table(text: str, *, folded: Sequence[int] = ()) -> Table:
    """把 `textui.render_table` 渲染出的一张表解析成 `Table(表头各格, 各行各格)`：只取格里的文字，不看空格数与框线。

    一格占几行时合回一格：不在 `folded` 里的列，各行之间以换行连接（格里的文字本身带换行；标准输出不是终端时表不折行，测试里渲染的
    表都是这样）。`folded` 列出按终端宽度在格内折过行的列（render_table 的 wrap 里、且这张表确实比它不折行时窄），这些列的格是
    `FoldedCell`：长词在列宽处折断的接回，在空白处换的行补回一个空格，放得下而另起的行是原有的换行；与期望的字符串比较时，期望放进
    同样宽的列里折出同样的各行即算相等（折行之后渲染相同的几种写法从输出里分不出来，见 FoldedCell）。

    前提：每一行的第一格只占一行且不空（各渲染点的第一列都是不折行的标识列），第一格空着的一行是上一行的格折下来的。表格之外不能有
    别的行；末尾可以带一个换行。不是这个形态的文字抛出 ValueError。

    例：`assert parse_table(render_table(["a", "b"], [["x", None]])) == Table(["a", "b"], [["x", "-"]])`
    """
    _check_plain(text)
    return _table_from_lines(_lines(text), folded)


def _tree_from_lines(lines: list[str]) -> Tree:
    if not lines or lines[0].startswith(_GUIDES + _BRANCHES):
        raise ValueError(f"不是一棵树：{lines[:3]!r}")
    nodes: list[list] = [[0, lines[0]]]
    for line in lines[1:]:
        pos = 0
        while line.startswith(_GUIDES, pos):
            pos += 4
        depth = nodes[-1][0]
        if line.startswith(_BRANCHES, pos):
            if pos // 4 + 1 > depth + 1:
                raise ValueError(f"节点比上一个节点深了不止一层：{line!r}")
            nodes.append([pos // 4 + 1, line[pos + 4:]])
        elif all(line[4 * k:4 * k + 4] in _GUIDES for k in range(depth)):
            nodes[-1][1] += "\n" + line[4 * depth:]       # 多行标签的续行：对齐到标签起点
        else:
            raise ValueError(f"不是树的一行：{line!r}")
    return Tree([(depth, label) for depth, label in nodes])


def parse_tree(text: str) -> Tree:
    """把 `textui.render_tree` 渲染出的一棵树解析成 `Tree([(层级, 标签), …])`（先序、根为第 0 层）：只取层级与标签的文字，不看引导线。
    多行标签的续行合回一个节点、以换行连接。末尾可以带一个换行；不是这个形态的文字抛出 ValueError。

    例：`assert parse_tree(out) == Tree([(0, "run r1"), (1, "job a"), (2, "scenario 1")])`
    """
    _check_plain(text)
    return _tree_from_lines(_lines(text))


def parse_output(text: str) -> list[str | Table | Tree]:
    """把一段人读输出（命令的整个标准输出）逐段解析：表格成 `Table`，树成 `Tree`，其余每一行原样成一个字符串（空行是 ""）。整段输出的
    每一行都落在结果里，用例与写出的期望整份相等。

    认法：以「╭」开头的一行到下一个以「╰」开头的行是一张表（按 parse_table，不折行）；下一行以「├── 」或「└── 」开头的一行是树根，
    之后以引导线或这两种分支开头的行都属于这棵树（按 parse_tree）。所以没有子节点的树就是一行文字，根的标签只能有一行。输出要以换行
    结尾（空输出除外），否则抛出 ValueError。

    例：`assert parse_output(cap.out) == ["本机各引擎能否使用……：", Table(["引擎", "状态", …], [[…], […]])]`
    """
    _check_plain(text)
    if text and not text.endswith("\n"):
        raise ValueError(f"输出的末行没有以换行结尾：{text[-200:]!r}")
    lines = _lines(text)
    blocks: list[str | Table | Tree] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("╭"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("╰")), None)
            if end is None:
                raise ValueError(f"表格没有下框：{line!r}")
            blocks.append(_table_from_lines(lines[i:end + 1], ()))
            i = end + 1
        elif i + 1 < len(lines) and lines[i + 1].startswith(_BRANCHES):
            end = i + 1
            while end < len(lines) and lines[end].startswith(_GUIDES + _BRANCHES):
                end += 1
            blocks.append(_tree_from_lines(lines[i:end]))
            i = end
        else:
            blocks.append(line)
            i += 1
    return blocks

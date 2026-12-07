"""测试用的 `subprocess.Popen` 替身：submit 启动的两种后台进程改在同一进程的线程里执行（ADR 0035 决策 3）。

替身只把「起一个新进程」换成「起一个线程」：线程里执行的是生产的入口函数本身。submit 照常经 `_start_background` 建两条管道、调用
`subprocess.Popen`；替身认出 `_reconcile`（本机后台推进进程）与 `_tunnel_watch`（云端隧道守护进程）的启动命令，在线程里先做命令行
入口 `__main__.main` 进门的那一步（`console.escape_unencodable_output`：两条流遇到写不出的字符写成转义），再把命令行交给生产的
`_build_parser` 解析，调用 `__main__._cmd_reconcile` 或 `__main__._cmd_tunnel_watch`：进门恢复信号处置、回报描述符设为不可继承、
从标准输入读一行、读到文件结束以 2 结束、解码、交给主体（`_advance_submitted` 或 `tunnel_host.hold_tunnel_for_cloud_run`）、返回
退出码，这些都是生产代码。线程的退出码按真实进程 `sys.exit(main())` 的规则取入口的返回值（与 `_exits.cli_exit` 同一条规则）；
入口抛出 SystemExit 之外的异常时，回溯写到这个线程这时的标准错误（见下「输出」），退出码是 1，异常记进 `InlineChild.error`，用例要么用
`expect_error` 认领它，要么收尾时判失败。管道的文件结束、EPIPE 与非阻塞读都是真实的。

后台进程线程自己起的线程（经 `threading.Thread.start`，逐层算下去）在这个后台进程的入口返回之前属于它，与真实进程里它们属于后台进程
相同：它们写的字按下面「改接输出」的规则分流，经 `subprocess.Popen` 起别的进程同样被拒绝。属不属于后台进程只看由谁起，不看什么时候
起：后台进程存活期间，用例自己的线程与 submit 一侧起的线程照其余线程处理。入口返回之后还在执行的照其余线程处理，替身不等它们结束：
守护线程在真实进程里随进程退出而结束；非守护线程真实进程会等它结束，它这时写的字仍写进日志，替身里它写的字写到其余线程的去向、起
进程也不再被拒绝，这一处与真实进程不同（边界）。下面描述符的号、信号处置与改接输出三处只代替后台进程线程自己的调用：它起的线程读
0 号描述符读的是测试进程的 0 号，调用 `signal.signal` 照解释器的规则抛出 ValueError（只有主线程能设），调用改接输出以 AssertionError
结束。

一个线程与一个新进程的差别在进程一级的状态上，替身只在这几处代替，各自说明：
- **描述符的号**：新进程经 `pass_fds` 拿到同号的回报写端、标准输入是管道的读端（0 号）。线程与 submit 共用描述符表，submit 随后关掉
  自己那两端，所以替身先 `os.dup` 这两端：命令行里的 `--report-fd` 换成复制出的号再解析；这个线程里交给 `handoff.read_line`、
  `handoff.peer_closed`、`handoff.wait_readable` 的 0 号换成复制出的标准输入读端（入口与主体读标准输入都经这三处）。线程结束时关闭复制
  出的描述符，就像进程退出时那样。
- **信号处置**：信号处置属整个进程。线程里调用 `signal.signal`（入口进门恢复缺省处置的那一步）记进 `InlineChild.signal_calls`、不改
  测试进程的处置；别的线程照常调用。
- **改接输出**：主体的 `redirect_output` 缺省值（`handoff.redirect_output`，它 `dup2` 0、1、2 号）换成不改描述符的一层：收下日志描述符，
  此后这个后台进程（它的线程与它起的线程）经 `sys.stdout` / `sys.stderr` 写出的文字写进那个日志描述符，0 号改为空设备。写进日志的
  文字照真实进程的两条流编码：编码 UTF-8，写不出的字符按这个后台进程的流的设置处理。设置起初与解释器在标准流是管道时相同（标准输出
  抛出编码错误，标准错误写成反斜杠转义，与 `_exits` 取出口时建的流相同）；替身先做的 `console.escape_unencodable_output` 经分流的流的
  `reconfigure` 把两条流都改成写成转义（后台进程的线程对分流的流调用 `reconfigure` 只认 `errors` 这一项）。还没有改接输出的后台进程，
  不论经哪条流写的字都写到 submit 的标准错误（真实进程里它的两条流都接在那里），其余线程照常写到原来的流，其余线程的 `reconfigure`
  作用在原来的流上。所以 submit 的标准错误里只有回报之前后台进程写的字，回报之后的写进真实的
  `reconcile.log` 或守护进程日志。分流的流是装在标准流之上的替身（`_exits.StreamLayer`）：submit 经 `cli_exit` 执行时，`cli_exit`
  只换它底下的去向，submit 返回之后它留着，后台进程线程此后写的字照样按线程分流。日志另按 `_exits.logging_without_test_handlers` 的
  说明：submit 返回之后后台进程线程要照真实进程写日志时，用例在等它的那一段用它。
- **回报之前不启动子进程**：替身起后台进程之前先发出 `subprocess.Popen` 本来会发出的审计事件，`_exits.spawns` 的记录里因此有这一次。
  夹具在整条用例期间装着 `spawns(refuse=…)`：有后台进程还没有改接输出时，起任何进程（`subprocess.Popen`、`os.fork`、`os.posix_spawn`
  一族）都被拒绝，用例失败（ADR 0035 决策 3「输出」：回报之前起的子进程会继承接在 submit 标准错误上的描述符）。

另守一条输出约定：后台进程在改接输出之前不往标准错误写字，崩溃的回溯除外（ADR 0035 决策 3「输出」）。改接之前这个后台进程（它的
线程与它起的线程）经 `sys.stdout` / `sys.stderr` 写出的文字写到 submit 的标准错误，同时记进 `InlineChild.output_before_redirect`；收尾时这段文字不为空即判
失败，除非用例经 `expect_crash_before_report()` 声明这条用例里后台进程在回报之前崩溃、而它确实在改接之前以异常结束。经 `os.write`
直接写 fd 2 的字节绕过这两个流，这条约定的检查看不见它们（生产代码不这样写，见 `test_output_channels.py`）。

推进本身由用例把 `detached.advance_local_run` 换成记录调用的函数，不起 worker；守护进程的轮询参数（存储、墙钟、轮询间隔）由
`watch_kwargs` 在 `hold_tunnel_for_cloud_run` 的定义处换掉缺省值（入口本身不传它们），其中的键不是那个函数带缺省值的仅限关键字参数
时用例失败、不起后台进程。替身不起别的进程：后台进程线程（连同它起的线程）里经 `subprocess.Popen` 起 worker 或别的进程时，这次调用
以 AssertionError 结束、进程不起；异常从入口冲出时用例在收尾时失败（后台进程意外崩溃），被调用方的异常处理吞掉、或在它起的线程里没有
传回入口时用例看不到。别的线程（主线程、用例自己的线程、submit 里的工作线程）里不是后台进程的照常起，照常进 `_exits.spawns` 的记录。
"""
from __future__ import annotations

import contextlib
import functools
import os
import signal
import subprocess
import sys
import threading
import traceback
import weakref
from dataclasses import dataclass, field
from typing import Sequence

import pytest

import gherkai_cli.__main__ as m
from gherkai_cli import console
from gherkai_core.model import RunStateRead, Status
from gherkai_runtime import handoff, tunnel_host

from _exits import Spawn, StreamLayer, _exit_status, spawns

ENTRIES = ("_reconcile", "_tunnel_watch")


def background_entry(args: Sequence[str] | None) -> str | None:
    """一次起进程的参数是 submit 起的两种后台进程之一（`<解释器> -P -m gherkai_cli <入口> --report-fd <号>`）时给出入口名，否则 None。"""
    args = list(args or ())
    if "-m" not in args:
        return None
    i = args.index("-m")
    if args[i + 1:i + 2] == ["gherkai_cli"] and len(args) > i + 2 and args[i + 2] in ENTRIES:
        return args[i + 2]
    return None


def daemon_logs() -> dict[str, str]:
    """系统临时目录（`inline_children` 夹具把它定在用例的临时目录）里隧道守护进程的各份日志：文件名 → 全文（取字节、按 UTF-8 严格
    解码）。守护进程收到 run 的标识之后才打开日志（`tunnel_host.hold_tunnel_for_cloud_run`），没有收到时这里为空。"""
    import tempfile
    from pathlib import Path

    return {p.name: p.read_bytes().decode("utf-8") for p in sorted(Path(tempfile.gettempdir()).glob("gherkai-tunnel-watch-*.log"))}


class TerminalStore:
    """守护进程轮询用的假 RunStore：任何 run 都已是 passed，守护进程第一次读到即关闭会话、退出。"""

    def __init__(self) -> None:
        self.reads: list[str] = []

    def load_run_state_unless_finished(self, run_id):
        self.reads.append(run_id)
        return RunStateRead(status=Status.PASSED)


@dataclass(eq=False)
class InlineChild:
    """一个在线程里执行的后台进程。`report_fd` 是复制出的回报写端（命令行里的 `--report-fd` 换成了它），`input_fd` 是这个线程里 0 号
    指向的描述符（复制出的标准输入读端，改接输出之后是空设备）。"""

    argv: list
    kwargs: dict
    entry: str
    report_fd: int
    input_fd: int
    done: threading.Event = field(default_factory=threading.Event)
    redirected: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    returncode: int | None = None
    error: BaseException | None = None
    error_claimed: bool = False
    log_fd: int | None = None
    exited: bool = False                                        # 入口已返回：此后它起的线程照其余线程处理
    signal_calls: list = field(default_factory=list)            # 线程里的 signal.signal 调用：(信号, 处置)
    output_before_redirect: list = field(default_factory=list)  # 改接输出之前它（连同它起的线程）经 sys.stdout / sys.stderr 写出的文字
    # 这个后台进程的两条流写进日志时的编码与写不出的字符的处理（流名 → (编码, errors)）：起初与解释器在标准流是管道、编码 UTF-8 时相同
    # （`_exits._process_streams` 建的流同此），替身先做的 `console.escape_unencodable_output` 经分流的流的 `reconfigure` 改它
    encodings: dict = field(default_factory=lambda: {"stdout": ("utf-8", "strict"), "stderr": ("utf-8", "backslashreplace")})

    def expect_error(self, kind: type[BaseException]) -> BaseException:
        assert isinstance(self.error, kind), f"后台进程应以 {kind.__name__} 结束，实际是 {self.error!r}"
        self.error_claimed = True
        return self.error

    def traceback_text(self) -> str:
        """入口抛出的异常写到标准错误的那段回溯（与线程里写出的逐字相同）；没有异常时用例失败。"""
        assert self.error is not None, f"后台进程 {self.entry} 没有以异常结束"
        return "".join(traceback.format_exception(self.error))

    def wait(self, timeout: float = 10.0) -> None:
        assert self.done.wait(timeout), f"后台进程 {self.entry} 在 {timeout} 秒内没有结束"


class _RoutedStream(StreamLayer):
    """按线程分流的输出流（`name` 是 "stdout" 或 "stderr"）：改接过输出的后台进程的线程写进它的日志描述符，按这个后台进程这条流的编码
    设置编码；还没有改接输出的后台进程的线程写的字写到标准错误那一层的去向，另记进它的 `output_before_redirect`；其余线程写到 `base`。
    哪个线程属于哪个后台进程见 `InlineChildren._owner`。"""

    def __init__(self, base, name: str, children: "InlineChildren") -> None:
        self.base = base
        self.name = name
        self._children = children

    def write(self, s: str) -> int:
        children = self._children
        with children._lock:   # 后台进程在入口返回时关闭日志描述符：判断去向与写日志不与它交错
            child = children._owner()
            if child is not None and child.log_fd is not None:
                encoding, errors = child.encodings[self.name]
                os.write(child.log_fd, s.encode(encoding, errors))
                return len(s)
            if child is not None and s:
                child.output_before_redirect.append(s)
        return (self._stderr_layer() if child is not None else self).base.write(s)

    def flush(self) -> None:
        child = self._children._owner()
        if child is not None and child.log_fd is not None:
            return
        (self._stderr_layer() if child is not None else self).base.flush()

    @property
    def reconfigure(self):
        """后台进程的线程里改的是这个后台进程这条流的设置（`InlineChildren._reconfigure`），其余线程里是 `base` 的 `reconfigure`；
        `base` 没有它时取这个属性照常得到 AttributeError（`getattr(流, "reconfigure", None)` 为 None）。"""
        child = self._children._owner()
        if child is None:
            return self.base.reconfigure
        return functools.partial(self._children._reconfigure, child, self.name)

    def _stderr_layer(self) -> "_RoutedStream":
        layers = self._children._layers
        return layers[1] if layers is not None else self

    def __getattr__(self, name):
        return getattr(self.base, name)


class InlineChildren:
    """替换 `subprocess.Popen`；`children` 依次记下被启动的后台进程。"""

    def __init__(self, monkeypatch) -> None:
        self.children: list[InlineChild] = []
        self.popen_error: OSError | None = None   # 给了即模拟「起不来后台进程」：审计事件照常发出，随后 Popen 抛它
        self.before_child = None                  # 后台进程线程开始时（入口之前）调用 before_child(child)
        self.on_spawn = None                      # Popen 被调用、线程启动之前在调用方线程里调用 on_spawn(argv, kwargs)
        self.watch_kwargs: dict = {"open_store": TerminalStore, "poll_interval_s": 0.05}
        self.crash_before_report = False          # 用例声明后台进程在回报之前崩溃：见 expect_crash_before_report
        self._monkeypatch = monkeypatch
        self._by_thread: dict[int, InlineChild] = {}   # 后台进程线程本身 → 它是哪个后台进程
        # 后台进程线程（逐层算下去）起的线程 → 它属于哪个后台进程
        self._started_by: weakref.WeakKeyDictionary[threading.Thread, InlineChild] = weakref.WeakKeyDictionary()
        self._lock = threading.RLock()
        self._layers: tuple[_RoutedStream, _RoutedStream] | None = None   # 装在 sys.stdout、sys.stderr 之上的两层
        self._real_popen = subprocess.Popen
        self._real_signal = signal.signal
        real_start = threading.Thread.start

        def start(thread: threading.Thread) -> None:
            owner = self._owner()
            if owner is not None:
                self._started_by[thread] = owner
            real_start(thread)

        monkeypatch.setattr(subprocess, "Popen", self.popen)
        monkeypatch.setattr(signal, "signal", self._signal)
        monkeypatch.setattr(threading.Thread, "start", start)
        for name in ("read_line", "peer_closed", "wait_readable"):
            monkeypatch.setattr(handoff, name, self._on_this_threads_stdin(getattr(handoff, name)))
        for body in (m._advance_submitted, tunnel_host.hold_tunnel_for_cloud_run):
            monkeypatch.setitem(body.__kwdefaults__, "redirect_output", self._redirect)

    # ---- 进程一级的状态 ----

    def _child(self) -> InlineChild | None:
        """这个线程是哪个后台进程的线程本身。"""
        return self._by_thread.get(threading.get_ident())

    def _owner(self) -> InlineChild | None:
        """这个线程属于哪个入口还没有返回的后台进程：后台进程线程本身，或它（逐层算下去）起的线程。"""
        child = self._by_thread.get(threading.get_ident()) or self._started_by.get(threading.current_thread())
        return child if child is not None and not child.exited else None

    def _reconfigure(self, child: InlineChild, stream: str, *, errors: str) -> None:
        """后台进程的线程对分流的流调用 `reconfigure`：改这个后台进程这条流写不出的字符的处理（`errors`），此后写进日志的文字照它编码。"""
        with self._lock:
            child.encodings[stream] = (child.encodings[stream][0], errors)

    def _signal(self, signum, handler):
        child = self._child()
        if child is None:
            return self._real_signal(signum, handler)
        child.signal_calls.append((signum, handler))
        return signal.getsignal(signum)

    def _on_this_threads_stdin(self, real):
        def call(fd, *args, **kwargs):
            child = self._child()
            return real(child.input_fd if child is not None and fd == 0 else fd, *args, **kwargs)
        return call

    def _redirect(self, log_fd: int) -> None:
        """替代 `handoff.redirect_output`：先冲出两条流，收下日志描述符，此后这个后台进程（它的线程与它起的线程）的输出写进它，这个线程的
        0 号改为空设备。"""
        child = self._child()
        assert child is not None, "改接输出只在后台进程线程里调用（替身之外调用会改掉测试进程的描述符）"
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.flush()
        with self._lock:
            child.log_fd = log_fd
        handoff.close_quietly(child.input_fd)
        child.input_fd = os.open(os.devnull, os.O_RDONLY)
        child.redirected.set()

    # ---- 回报之前不启动子进程 ----

    def refuse_before_report(self, spawn: Spawn) -> str | None:
        """`spawns(refuse=…)` 的判断：有后台进程还没有改接输出（也没有结束）时拒绝起进程。"""
        early = [c for c in self.children if not c.done.is_set() and not c.redirected.is_set()]
        if not early:
            return None
        return f"后台进程 {early[0].entry} 改接输出之前起了进程"

    # ---- Popen ----

    def popen(self, argv, **kwargs):
        entry = background_entry(argv)
        if entry is None:
            if self._owner() is not None:
                raise AssertionError(f"替身不起 worker：请把推进换成记录调用的函数（收到 {argv!r}）")
            return self._real_popen(argv, **kwargs)
        argv = list(argv)
        if entry == "_tunnel_watch":
            self._check_watch_kwargs()
        # 真实的 Popen 在起进程之前发出这个审计事件：`spawns` 的记录与拒绝都在这一层
        sys.audit("subprocess.Popen", kwargs.get("executable") or argv[0], argv, kwargs.get("cwd"), kwargs.get("env"))
        if self.on_spawn is not None:
            self.on_spawn(argv, kwargs)
        if self.popen_error is not None:
            raise self.popen_error
        if entry == "_tunnel_watch":
            for name, value in self.watch_kwargs.items():
                self._monkeypatch.setitem(tunnel_host.hold_tunnel_for_cloud_run.__kwdefaults__, name, value)
        stdin = kwargs["stdin"]
        assert isinstance(stdin, int), f"后台进程的标准输入应是管道的读端描述符，收到 {stdin!r}"
        at = argv.index("--report-fd") + 1
        report_fd, input_fd = os.dup(int(argv[at])), os.dup(stdin)
        child = InlineChild(argv=argv, kwargs=dict(kwargs), entry=entry, report_fd=report_fd, input_fd=input_fd)
        self._install_streams()
        child.thread = threading.Thread(target=self._run, args=(child, [*argv[:at], str(report_fd), *argv[at + 1:]]),
                                        name=f"inline{entry}", daemon=True)
        self.children.append(child)
        child.thread.start()
        return _Proc()

    def _check_watch_kwargs(self) -> None:
        """`watch_kwargs` 的每个键都要是 `hold_tunnel_for_cloud_run` 带缺省值的仅限关键字参数（改接输出那一项归替身）：缺省值表里多出的键
        解释器不报错、也不使用，写错的键会让守护进程照生产的缺省值执行，所以这里让用例失败，不起后台进程。"""
        takes = sorted(set(tunnel_host.hold_tunnel_for_cloud_run.__kwdefaults__) - {"redirect_output"})
        for name in self.watch_kwargs:
            if name not in takes:
                pytest.fail(f"watch_kwargs 里的 {name!r} 不是 hold_tunnel_for_cloud_run 带缺省值的仅限关键字参数，守护进程不会收到它"
                            f"（可以给的：{'、'.join(takes)}）")

    def _run(self, child: InlineChild, argv: list[str]) -> None:
        ident = threading.get_ident()
        self._by_thread[ident] = child
        try:
            # 命令行入口 main 进门的那一步：替身从入口函数进入、不经 main，照它先设好两条流写不出的字符怎样写
            console.escape_unencodable_output()
            if self.before_child is not None:
                self.before_child(child)
            args = m._build_parser().parse_args(argv[argv.index("-m") + 2:])
            entry = {"_reconcile": m._cmd_reconcile, "_tunnel_watch": m._cmd_tunnel_watch}[args.command]
            try:
                returned: object = entry(args)
            except SystemExit as exc:
                returned = exc.code
            child.returncode, extra = _exit_status(returned)
            sys.stderr.write(extra)
        except BaseException as e:  # noqa: BLE001 —— 真实进程在这里打出回溯、以 1 退出；替身照样写出回溯，异常由用例认领
            child.error = e
            traceback.print_exception(e, file=sys.stderr)
            child.returncode = 1
        finally:
            with self._lock:   # 先停掉分流再关描述符：它起的线程此后的写不落到关掉（或被重用）的描述符上
                child.exited = True
                self._by_thread.pop(ident, None)
            for fd in (child.report_fd, child.input_fd, child.log_fd):
                if fd is not None:
                    handoff.close_quietly(fd)
            child.done.set()

    def _install_streams(self) -> None:
        if self._layers is None:
            self._layers = (_RoutedStream(sys.stdout, "stdout", self), _RoutedStream(sys.stderr, "stderr", self))
            sys.stdout, sys.stderr = self._layers

    # ---- 收尾 ----

    def only(self) -> InlineChild:
        assert len(self.children) == 1, f"应启动恰好一个后台进程，实际 {len(self.children)} 个"
        return self.children[0]

    def settle(self, timeout: float = 10.0) -> None:
        """等全部后台进程结束。崩溃由用例在这之后用 `expect_error` 认领，没有认领的在收尾时判失败；回报之前起进程由夹具里的
        `spawns(refuse=…)` 拒绝，用例在收尾时失败。"""
        for c in self.children:
            c.wait(timeout)

    def check_unclaimed_errors(self) -> None:
        for c in self.children:
            if c.error is not None and not c.error_claimed:
                pytest.fail(f"后台进程 {c.entry} 意外崩溃：{c.error!r}")

    def expect_crash_before_report(self) -> None:
        """声明这条用例里后台进程在回报之前崩溃：进程里它的回溯写在 submit 的标准错误上，是改接输出之前唯一允许的输出。"""
        self.crash_before_report = True

    def check_output_before_redirect(self) -> None:
        """后台进程在改接输出之前不往标准错误写字（崩溃的回溯除外，ADR 0035 决策 3「输出」）：写了即判失败，除非用例声明了回报之前的
        崩溃、而这个后台进程确实在改接之前以异常结束。"""
        for c in self.children:
            text = "".join(c.output_before_redirect)
            if not text:
                continue
            crashed_early = c.error is not None and not c.redirected.is_set()
            if not (self.crash_before_report and crashed_early):
                pytest.fail(f"后台进程 {c.entry} 在改接输出之前写了字：{text!r}")

    def close(self) -> None:
        for c in self.children:
            c.done.wait(10.0)
        if self._layers is not None:
            out, err = self._layers
            if sys.stdout is out:
                sys.stdout = out.base
            if sys.stderr is err:
                sys.stderr = err.base
            self._layers = None


class _Proc:
    """返回给 submit 的进程对象：submit 不用它（交接只经两条管道）。"""

    pid = 0
    returncode = None


@pytest.fixture
def inline_children(monkeypatch, tmp_path):
    """submit 启动的后台进程改在线程里执行（见模块头）。守护进程的日志落在用例的临时目录：`handoff.watch_log_path` 取系统临时目录。"""
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    children = InlineChildren(monkeypatch)
    try:
        with spawns(refuse=children.refuse_before_report):
            yield children
            children.settle()
        children.check_unclaimed_errors()
        children.check_output_before_redirect()
    finally:
        children.close()

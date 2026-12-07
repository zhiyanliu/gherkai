"""`_exits.py` 里进程内入口的补充与比较、读法的补充，各自的用例：入口原样抛出异常与中断照常传出时用的 `raised_exit`，带日志记录的函数
入口 `logged_exit`，命令一类入口开着的标准输入（用例拿着写端的管道），回溯帧的读法 `frames_elided`，`typed` 比带时区的时刻，数据类按
字段读成值的 `fields_of`，人读输出的解析认末尾的 `end`。每种行为一格，从辅助的公开函数进入，出口整份比对（返回值、抛出物的确切类型与
整句、让用例失败时的整句），期望是写出的字面量。各入口共有的规则（两条流取全、三条途径、Ctrl-C、解码的先后、执行之后的复原、不容交叠、
被拒绝时的整句）在两个新入口上各一格，它们在别的入口上的用例在 `test_exits.py`；执行之后进程的状态取它的 `_process_state`。

辅助不返回出口、让用例失败时，至此取到的两条流写回测试进程：这里只比让用例失败的那一句（Ctrl-C 那一句里带着两条流），写回什么由
`test_exits.py` 里同一段执行层的用例核对。"""
from __future__ import annotations

import dataclasses
import logging
import os
import subprocess
import sys
import threading
import traceback
import warnings
from datetime import datetime, timedelta, timezone, tzinfo
from typing import NamedTuple

import pytest

import gherkai_cli.__main__ as cli_main

from _exits import (CallExit, Exit, LoggedBy, LoggedExit, Raised, Table, Tree, call_exit, cli_exit, fields_of, frames_elided,
                    logged_exit, main_exit, outcome, parse_output, parse_table, parse_tree, raised_exit, typed, written_so_far)
from test_exits import _a_process_state_of_its_own, _process_state

_HERE = os.path.abspath(__file__)
_BEFORE = ("至此的输出\n", "至此的说明\n")   # `_writes_then` 先写的两行


def _writes_then(fn, *args):
    """布置输入：入口里先往标准输出、标准错误各写一行（`_BEFORE`），再调用 fn(*args)、返回它的返回值。"""
    def body():
        sys.stdout.write(_BEFORE[0])
        sys.stderr.write(_BEFORE[1])
        return fn(*args)
    return body


def _main_of(body):
    """布置输入：`main(argv)` 形态的入口，执行 body（无参数）并返回它的返回值。"""
    def main(argv: list[str]) -> object:
        return body()
    return main


def _command(monkeypatch, body) -> None:
    """布置输入：把 `gherkai skill install` 的处理函数换成 body（无参数，返回值即这条命令的返回值）：真实的 main 照常设好两条流、解析
    参数，再分派给它。"""
    monkeypatch.setattr(cli_main, "_cmd_skill_install", lambda args: body())


def _raise(exc: BaseException):
    raise exc


def _failure(call, *args, **kwargs) -> str:
    """调用一次，它须以 `pytest.fail` 结束；返回那一句说明。"""
    with pytest.raises(pytest.fail.Exception) as failed:
        call(*args, **kwargs)
    return failed.value.msg


def _warn() -> None:
    warnings.warn("相反的提示", RuntimeWarning)


_WARNED_AT = f"{_HERE}:{_warn.__code__.co_firstlineno + 1}"


def _routes_failure(helper: str, then: str) -> str:
    """执行期间有一条 `_warn` 的警告、入口随后以 then 结束时辅助让用例失败的那一句。"""
    return (f"{helper} 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 1 条输出；真实进程把它们写到标准错误上，这里不计入"
            f"标准错误，用例因此失败：\n- 警告 RuntimeWarning: 相反的提示（出处 {_WARNED_AT}）\n入口随后抛出 {then}。")


def _thread(target, name: str) -> None:
    worker = threading.Thread(target=target, name=name)
    worker.start()
    worker.join()


# 新入口各种用法：raised_exit 不给与给 interrupt，logged_exit
_NEW_ENTRIES = ("raised_exit", "raised_exit-interrupt", "logged_exit")


def _entered(helper: str, body, *, stdin=None):
    """布置输入：在 helper 这个新入口里执行 body（无参数）一次，返回入口的出口：raised_exit 经 `_main_of`，logged_exit 直接调用它。"""
    if helper == "logged_exit":
        return logged_exit(body)
    return raised_exit(_main_of(body), [], stdin=stdin, interrupt=helper == "raised_exit-interrupt")


def _helper_name(helper: str) -> str:
    return helper.split("-")[0]


# ── 入口原样抛出异常：raised_exit ────────────────────────────────────────────

def test_raised_exit_gives_the_exception_a_main_raises_with_both_whole_streams():
    """main 写过两条流之后抛出 Exception：结局是它的 `Raised`，带着那个异常本身；两条流是至此写出的整份文字，出口照常交回。"""
    error = KeyError("x")
    got = raised_exit(_main_of(_writes_then(_raise, error)), [])
    assert (got, got.value.error is error) == (CallExit(Raised(KeyError, "'x'"), *_BEFORE), True)


def _argv_then_raise() -> None:
    """布置输入：不带参数、自己读 `sys.argv` 的入口（Nova Act worker 的 `run_scope.main` 是这种形态）：写出 `sys.argv`，再抛出。"""
    print(sys.argv)
    raise ValueError("读完参数之后")


def test_raised_exit_gives_a_main_without_parameters_the_sys_argv_of_a_real_process():
    """不带参数的入口由 `main()` 进入，执行期间 `sys.argv` 是它所在的脚本文件与给出的 argv（同 `main_exit`），`call_exit(main, argv)`
    做不到这一点。"""
    assert raised_exit(_argv_then_raise, ["--end", "x"]) == CallExit(
        Raised(ValueError, "读完参数之后"), f"{[_HERE, '--end', 'x']}\n", "")


def test_raised_exit_enters_the_command_line_main_with_its_script_in_sys_argv(monkeypatch):
    """命令行的 main 交给它：main 照常解析参数、分派给子命令，子命令抛出的异常原样冒出 main，结局是它的 `Raised`；执行期间 `sys.argv`
    是 `gherkai_cli/__main__.py` 的绝对路径与 argv（同 `cli_exit`）。"""
    def body():
        print(sys.argv)
        sys.stderr.write("抛出之前\n")
        raise RuntimeError("命令的错")

    _command(monkeypatch, body)
    assert raised_exit(cli_main.main, ["skill", "install"]) == CallExit(
        Raised(RuntimeError, "命令的错"), f"{[os.path.abspath(cli_main.__file__), 'skill', 'install']}\n", "抛出之前\n")


@pytest.mark.parametrize("ending, expected", [
    (lambda: sys.exit(2), CallExit(2, *_BEFORE)),
    (lambda: sys.exit(None), CallExit(0, *_BEFORE)),
    (lambda: sys.exit("没有完成"), CallExit(1, _BEFORE[0], _BEFORE[1] + "没有完成\n")),
    (lambda: 3, CallExit(3, *_BEFORE)),
    (lambda: None, CallExit(0, *_BEFORE)),
], ids=["system-exit-2", "system-exit-none", "system-exit-text", "returns-3", "returns-none"])
def test_raised_exit_turns_a_system_exit_or_a_return_into_the_exit_code_as_main_exit_does(ending, expected):
    """main 以 SystemExit 结束或返回：结局是按 `sys.exit(main(argv))` 的规则折成的退出码，文字形态的退出值写到标准错误、退出码 1；
    写出的期望是 `Raised` 时整份比对因此失败。"""
    assert raised_exit(_main_of(_writes_then(ending)), []) == expected


# ── 中断照常传出：raised_exit(..., interrupt=True) ───────────────────────────

def test_raised_exit_with_interrupt_gives_the_keyboard_interrupt_a_main_lets_through_with_both_streams():
    """给了 `interrupt=True`，main 写过两条流之后以 KeyboardInterrupt 结束：结局是 `Raised(KeyboardInterrupt, "")`，带着那个异常本身，
    两条流照常。"""
    interrupt = KeyboardInterrupt()
    got = raised_exit(_main_of(_writes_then(_raise, interrupt)), [], interrupt=True)
    assert (got, got.value.error is interrupt) == (CallExit(Raised(KeyboardInterrupt, ""), *_BEFORE), True)


@pytest.mark.parametrize("ending, expected", [
    (lambda: 0, CallExit(0, *_BEFORE)),
    (lambda: _raise(ValueError("别的错")), CallExit(Raised(ValueError, "别的错"), *_BEFORE)),
], ids=["returns-0", "raises-another-exception"])
def test_raised_exit_with_interrupt_gives_any_other_ending_by_the_same_rules(ending, expected):
    """给了 `interrupt=True` 而 main 没有以 KeyboardInterrupt 结束：照不给时的规则交回（退出码，或别的异常的 `Raised`），写出的期望是
    `Raised(KeyboardInterrupt, "")` 时整份比对因此失败。"""
    assert raised_exit(_main_of(_writes_then(ending)), [], interrupt=True) == expected


@pytest.mark.parametrize("helper", ["raised_exit", "logged_exit"])
def test_a_new_entry_without_interrupt_fails_the_case_when_ctrl_c_leaves_the_entry(helper):
    """不给 `interrupt`（logged_exit 没有这一项）时 Ctrl-C 从入口抛出：照别的入口的规则以 pytest.fail 让用例失败，说明带至此的两条流。"""
    assert _failure(_entered, helper, _writes_then(_raise, KeyboardInterrupt())) == (
        f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。"
        "至此的标准输出是 '至此的输出\\n'，标准错误是 '至此的说明\\n'")


def test_a_raised_holding_a_keyboard_interrupt_compares_and_shows_by_the_same_rules_and_outcome_still_lets_it_through():
    """`Raised` 装 KeyboardInterrupt 时相等、`repr` 与 `error` 的规则不变；`outcome` 仍只接 Exception，KeyboardInterrupt 照常抛出。"""
    interrupt = KeyboardInterrupt()
    held = Raised.of(interrupt)

    def through_outcome():
        try:
            outcome(_raise, interrupt)
        except KeyboardInterrupt as exc:
            return exc
        return None

    assert (held, repr(held), held.error is interrupt, held == Raised(KeyboardInterrupt, "x"), through_outcome() is interrupt) == (
        Raised(KeyboardInterrupt, ""), "Raised(type=<class 'KeyboardInterrupt'>, message='')", True, False, True)


# ── 带日志记录的函数入口：logged_exit ────────────────────────────────────────

def test_logged_exit_records_what_reaches_the_root_logger_and_leaves_stderr_as_call_exit_has_it(monkeypatch):
    """到达根 logger 的每一条按要素记下（级别、logger 名、整句、异常），不设级别门槛；不改变日志怎样写出：沿 logger 链找不到处理器的
    WARNING 照样由 lastResort 写到标准错误（带着回溯），链上有处理器的照样不写；发出它的 logger 不向上传播，或它自己照常传播而上一层、
    上两层的 logger 不向上传播（隧道 SDK 的各族 logger 是这种设置）时，记录到不了根、不记下，照样由 lastResort 写出；级别取根的 logger
    上的 INFO 不产生记录。返回值与标准输出照常。"""
    verbose = logging.getLogger("gherkai_core.test_inprocess.verbose")
    monkeypatch.setattr(verbose, "level", logging.INFO)
    with_handler = logging.getLogger("gherkai_core.test_inprocess.with_handler")
    monkeypatch.setattr(with_handler, "handlers", [logging.NullHandler()])
    alone = logging.getLogger("test_inprocess.not_propagating")
    monkeypatch.setattr(alone, "propagate", False)
    family = logging.getLogger("test_inprocess_family")
    monkeypatch.setattr(family, "propagate", False)
    child = logging.getLogger("test_inprocess_family.child")
    grandchild = logging.getLogger("test_inprocess_family.mid.leaf")
    logging.getLogger("test_inprocess_family.mid")   # 建出中间的一层：孙 logger 的上一层是它，上两层才是不向上传播的那一个

    def fn():
        log = logging.getLogger("gherkai_core.test_inprocess")
        log.info("不产生")
        verbose.info("自己设了 INFO")
        try:
            raise OSError("拒绝访问")
        except OSError:
            log.warning("报告没有生成：run=%s", "run-1", exc_info=True)
        with_handler.warning("链上有处理器")
        alone.warning("不向上传播")
        child.warning("上一层不向上传播")
        grandchild.warning("上两层不向上传播")
        print("结果")
        return 7

    got = logged_exit(fn)
    chains = [[(lg.name, lg.propagate) for lg in (start, start.parent, start.parent.parent)] for start in (child, grandchild)]
    assert (chains, got.value, got.out, frames_elided(got.err), got.logged) == ([
        [("test_inprocess_family.child", True), ("test_inprocess_family", False), ("root", True)],
        [("test_inprocess_family.mid.leaf", True), ("test_inprocess_family.mid", True), ("test_inprocess_family", False)]],
        7, "结果\n", "报告没有生成：run=run-1\nTraceback (most recent call last):\n  <各帧>\nOSError: 拒绝访问\n不向上传播\n上一层不向上传播\n"
                     "上两层不向上传播\n", [
            LoggedBy("INFO", "gherkai_core.test_inprocess.verbose", "自己设了 INFO", None),
            LoggedBy("WARNING", "gherkai_core.test_inprocess", "报告没有生成：run=run-1", Raised(OSError, "拒绝访问")),
            LoggedBy("WARNING", "gherkai_core.test_inprocess.with_handler", "链上有处理器", None)])


class _StrFails:
    """布置输入：str() 即抛出的日志参数。"""

    def __str__(self) -> str:
        raise RuntimeError("str 失败")


class _StrFailsError(Exception):
    """布置输入：str() 即抛出的异常。"""

    def __str__(self) -> str:
        raise RuntimeError("str 失败")


class _Unformatted(logging.Handler):
    """布置输入：不格式化记录的处理器，收到一条就往标准错误写一行「交给处理器：」加记录的原始 msg。"""

    def emit(self, record: logging.LogRecord) -> None:
        sys.stderr.write(f"交给处理器：{record.msg}\n")


def _logs_one_without_a_whole_sentence(how: str):
    """布置输入：经挂着 `_Unformatted` 的 logger 发出一条整句取不出的记录（参数比格式少、参数的 str() 抛出、带着的异常的 str() 抛出），
    再发出一条照常的、写一行标准输出，返回 "接着执行"。"""
    def fn():
        raw = logging.getLogger("gherkai_core.test_inprocess.raw")
        if how == "too-few-arguments":
            raw.warning("run=%s job=%s", "run-1")
        elif how == "an-argument-whose-str-fails":
            raw.warning("run=%s", _StrFails())
        else:
            try:
                raise _StrFailsError()
            except _StrFailsError:
                raw.warning("带着异常", exc_info=True)
        logging.getLogger("gherkai_core.test_inprocess").warning("之后的一条")
        print("接着执行")
        return "接着执行"
    return fn


@pytest.mark.parametrize("how, msg", [
    ("too-few-arguments", "run=%s job=%s"),
    ("an-argument-whose-str-fails", "run=%s"),
    ("an-exception-whose-str-fails", "带着异常"),
])
def test_logged_exit_hands_a_record_without_a_whole_sentence_to_the_handlers_and_does_not_record_it(monkeypatch, how, msg):
    """整句取不出的记录：异常不冒进函数，记录照样交给处理器（这里的处理器写出它的原始 msg），函数接着往下执行；它不记下，之后照常的
    那一条照样记下。返回值与两条流同 `call_exit`。"""
    monkeypatch.setattr(logging.getLogger("gherkai_core.test_inprocess.raw"), "handlers", [_Unformatted()])
    fn = _logs_one_without_a_whole_sentence(how)
    streams = ("接着执行\n", f"交给处理器：{msg}\n之后的一条\n")
    assert (call_exit(fn), logged_exit(fn)) == (CallExit("接着执行", *streams), LoggedExit("接着执行", *streams, [
        LoggedBy("WARNING", "gherkai_core.test_inprocess", "之后的一条", None)]))


def test_logged_exit_leaves_an_exception_whose_str_fails_to_the_last_resort_as_call_exit_does():
    """带着的异常的 str() 抛出、沿 logger 链找不到处理器：lastResort 照真实进程写出消息与回溯，异常的整句处写 `<exception str() failed>`；
    这条记录不记下。"""
    def fn():
        try:
            raise _StrFailsError()
        except _StrFailsError:
            logging.getLogger("gherkai_core.test_inprocess").warning("带着异常", exc_info=True)
        return "接着执行"

    called, logged = call_exit(fn), logged_exit(fn)
    expected_err = ("带着异常\nTraceback (most recent call last):\n  <各帧>\n"
                    "test_inprocess_entries._StrFailsError: <exception str() failed>\n")
    assert ((called.value, called.out, frames_elided(called.err)),
            (logged.value, logged.out, frames_elided(logged.err), logged.logged)) == (
        ("接着执行", "", expected_err), ("接着执行", "", expected_err, []))


def test_logged_exit_writes_records_in_the_basic_config_format_after_basic_config_and_still_records_them():
    """调用过 basicConfig 之后，记录照它的格式写到标准错误（记下记录不占根上的处理器，basicConfig 照常加上它的那一个），同一条照样记下。"""
    def fn():
        logging.basicConfig()
        logging.getLogger("gherkai_core.test_inprocess").warning("按它的格式")

    assert logged_exit(fn) == LoggedExit(None, "", "WARNING:gherkai_core.test_inprocess:按它的格式\n", [
        LoggedBy("WARNING", "gherkai_core.test_inprocess", "按它的格式", None)])


def test_logged_exit_records_what_another_thread_logs_during_the_execution():
    """执行期间别的线程发出的记录同样到达根、记下，与两条流一样算进这一次。"""
    def fn():
        _thread(lambda: logging.getLogger("gherkai_core.test_inprocess.thread").error("线程里的"), "记日志的线程")

    assert logged_exit(fn) == LoggedExit(None, "", "线程里的\n", [
        LoggedBy("ERROR", "gherkai_core.test_inprocess.thread", "线程里的", None)])


def test_logged_exit_records_an_exception_as_raised_and_keeps_what_was_logged_before_it():
    """函数抛出 Exception：返回值记为它的 `Raised`（带着它），之前写出的两条流与记下的记录照常交回。"""
    error = KeyError("x")

    def fn():
        logging.getLogger("gherkai_core.test_inprocess").warning("抛出之前")
        print("抛出之前的输出")
        raise error

    got = logged_exit(fn)
    assert (got, got.value.error is error) == (LoggedExit(Raised(KeyError, "'x'"), "抛出之前的输出\n", "抛出之前\n", [
        LoggedBy("WARNING", "gherkai_core.test_inprocess", "抛出之前", None)]), True)


def _escaped(call, *args, **kwargs):
    """调用一次：返回它的返回值；以任何异常（含不是 Exception 的 BaseException）结束时返回那个异常的 `Raised`。"""
    try:
        return call(*args, **kwargs)
    except BaseException as exc:  # noqa: BLE001 —— 抛出物的确切类型与整句就是要比的出口
        return Raised.of(exc)


def test_logged_exit_lets_system_exit_through_as_call_exit_does():
    """SystemExit 不折成退出码，与 `call_exit` 一样照常抛出。"""
    assert _escaped(logged_exit, _writes_then(sys.exit, 3)) == Raised(SystemExit, "3")


class _OtherBaseException(BaseException):
    """布置输入：不是 Exception、也不是 KeyboardInterrupt 与 SystemExit 的 BaseException。"""


@pytest.mark.parametrize("ending, expected", [
    (lambda: _raise(_OtherBaseException("别的")), Raised(_OtherBaseException, "别的")),
    (lambda: _raise(GeneratorExit("生成器")), Raised(GeneratorExit, "生成器")),
    (lambda: pytest.fail("替身让用例失败"), Raised(pytest.fail.Exception, "替身让用例失败")),
], ids=["a-base-exception-of-its-own", "generator-exit", "pytest-fail"])
@pytest.mark.parametrize("helper", _NEW_ENTRIES)
def test_a_new_entry_lets_any_other_base_exception_through(helper, ending, expected):
    """入口以 Exception、KeyboardInterrupt 与 SystemExit 之外的 BaseException 结束（替身里调用 `pytest.fail` 也是）：不记进出口，照常
    从入口抛出（raised_exit 给了 `interrupt=True` 时同样如此）。"""
    assert _escaped(_entered, helper, _writes_then(ending)) == expected


# ── 开着的标准输入 ────────────────────────────────────────────────────────────

def _reads_in_two_steps(first_read: threading.Event):
    """布置输入：命令先从标准输入读一行，通知用例，再读到文件结束，写出两次读到的。"""
    def body():
        first = sys.stdin.readline()
        first_read.set()
        rest = sys.stdin.read()
        print(f"先读到 {first!r}，再读到 {rest!r}")
        return 0
    return body


def _run_with_stdin(helper: str, monkeypatch, body, stdin):
    """布置输入：在 helper 这个命令一类入口里执行 body 一次，标准输入给 stdin，返回入口的出口。"""
    if helper == "cli_exit":
        _command(monkeypatch, body)
        return cli_exit(["skill", "install"], stdin=stdin)
    if helper == "main_exit":
        return main_exit(_main_of(body), [], stdin=stdin)
    return raised_exit(_main_of(body), [], stdin=stdin)


def _fd0() -> tuple[int, int]:
    st = os.fstat(0)
    return st.st_dev, st.st_ino


@pytest.mark.parametrize("helper, expected", [
    ("cli_exit", Exit(0, "先读到 '第一行\\n'，再读到 '第二行\\n'\n", "")),
    ("main_exit", Exit(0, "先读到 '第一行\\n'，再读到 '第二行\\n'\n", "")),
    ("raised_exit", CallExit(0, "先读到 '第一行\\n'，再读到 '第二行\\n'\n", "")),
])
def test_a_command_entry_reads_a_pipe_the_case_holds_open_and_leaves_the_descriptor_to_the_case(monkeypatch, helper, expected):
    """标准输入给管道的读端：执行期间 0 号描述符就是它，命令读到用例写的第一行之后，用例（从另一个线程）才写第二行、关掉写端，命令随后
    读到文件结束；执行结束后 0 号描述符复原，给出的读端没有被关掉（读得到文件结束）。"""
    read_end, write_end = os.pipe()
    first_read = threading.Event()

    def feed():
        os.write(write_end, "第一行\n".encode())
        assert first_read.wait(10)
        os.write(write_end, "第二行\n".encode())
        os.close(write_end)

    feeder = threading.Thread(target=feed, name="写管道的线程")
    before = _fd0()
    feeder.start()
    try:
        got = _run_with_stdin(helper, monkeypatch, _reads_in_two_steps(first_read), read_end)
    finally:
        feeder.join(10)
    try:
        assert (got, _fd0() == before, os.read(read_end, 10)) == (expected, True, b"")
    finally:
        os.close(read_end)


_CHILD_READS = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(b'child read ' + data)"


def test_a_child_process_of_the_command_reads_the_pipe_through_the_inherited_descriptor(monkeypatch):
    """命令起的子进程继承 0 号描述符，读到的是用例往管道里写的。"""
    read_end, write_end = os.pipe()
    os.write(write_end, b"from the case\n")
    os.close(write_end)
    _command(monkeypatch, lambda: subprocess.run([sys.executable, "-c", _CHILD_READS], check=True).returncode)
    try:
        assert cli_exit(["skill", "install"], stdin=read_end) == Exit(0, "child read from the case\n", "")
    finally:
        os.close(read_end)


def _not_open() -> int:
    """布置输入：一个刚关掉的描述符号（建一条管道、两端都关掉）。在要用它的那一刻之前取，免得中间打开的文件又用上这个号。"""
    read_end, write_end = os.pipe()
    os.close(read_end)
    os.close(write_end)
    return read_end


_NOT_OURS = "号描述符：执行期间 0、1、2 号描述符都被换掉，给一个用例自己打开的描述符（如 os.pipe() 的读端）"
_NOT_BYTES = "的 stdin 须是字节，或用例自己打开的可读的文件描述符（int），给出的是"


@pytest.mark.parametrize("helper", ["cli_exit", "main_exit", "raised_exit"])
@pytest.mark.parametrize("given", ["closed", "negative", "beyond-a-c-int", "write-end", "descriptor-0", "descriptor-2", "bool",
                                   "text"])
def test_a_command_entry_refuses_a_stdin_it_cannot_read_before_changing_anything(monkeypatch, tmp_path, helper, given):
    """标准输入给的描述符没有打开（负数与超出描述符范围的数同此）、只能写、是测试进程自己的 0 至 2 号，或给的不是字节、描述符与 None：
    执行之前抛出，整句点名入口与给的值；进程的状态没有被动过，之后照常执行。"""
    read_end, write_end = os.pipe()
    try:
        with _a_process_state_of_its_own(tmp_path):
            stdin, expected = {
                "closed": (closed := _not_open(), Raised(ValueError, f"{helper} 的 stdin 给的描述符 {closed} 没有打开")),
                "negative": (-1, Raised(ValueError, f"{helper} 的 stdin 给的描述符 -1 没有打开")),
                "beyond-a-c-int": (2 ** 31, Raised(ValueError, f"{helper} 的 stdin 给的描述符 2147483648 没有打开")),
                "write-end": (write_end, Raised(ValueError, f"{helper} 的 stdin 给的描述符 {write_end} 只能写、不能读（给的是不是管道的"
                                                            "写端？）")),
                "descriptor-0": (0, Raised(ValueError, f"{helper} 的 stdin 给的是测试进程自己的 0 {_NOT_OURS}")),
                "descriptor-2": (2, Raised(ValueError, f"{helper} 的 stdin 给的是测试进程自己的 2 {_NOT_OURS}")),
                "bool": (True, Raised(TypeError, f"{helper} {_NOT_BYTES} True")),
                "text": ("第一行\n", Raised(TypeError, f"{helper} {_NOT_BYTES} '第一行\\n'")),
            }[given]
            before = _process_state()
            refused = outcome(_run_with_stdin, helper, monkeypatch, lambda: print("执行了"), stdin)
            after = _process_state()
        assert (refused, after == before, call_exit(print, "之后照常")) == (expected, True, CallExit(None, "之后照常\n", ""))
    finally:
        os.close(read_end)
        os.close(write_end)


# ── 回溯帧的读法：frames_elided ──────────────────────────────────────────────

# 回溯之外形如帧的几行：logging 的 stack_info 写出的调用栈（「Stack (most recent call last):」之后的 `  File …` 与四个空格起头的
# 源码行），与以四个空格起头的说明行
_STACK = ("Stack (most recent call last):\n"
          '  File "/opt/app/main.py", line 8, in <module>\n'
          "    main()\n")
_LOGGED_TRACEBACK = ("记下调用栈：run=run-1\n"
                     + _STACK +
                     "处理失败：run=run-1\n"
                     "Traceback (most recent call last):\n"
                     '  File "/opt/app/handler.py", line 12, in handle\n'
                     "    result = advance(run)\n"
                     "             ^^^^^^^^^^^^\n"
                     '  File "/opt/app/advance.py", line 3, in advance\n'
                     '    raise ValueError("读不出")\n'
                     "ValueError: 读不出\n"
                     "整句的第二行\n"
                     "  以空格起头的说明行\n"
                     "    以四个空格起头的说明行\n"
                     + _STACK +
                     "末行\n")


def test_frames_elided_turns_the_frames_of_a_traceback_into_one_mark_and_keeps_every_other_line():
    """回溯里各帧的行（文件位置、源码行与标出位置的行）换成一行 `  <各帧>`；标题、异常行与回溯之外的行（异常行之后的续行、以空格起头的
    说明行，回溯之前与之后 stack_info 写出的调用栈里形如帧的行）原样，末尾的换行照旧。"""
    assert frames_elided(_LOGGED_TRACEBACK) == (
        "记下调用栈：run=run-1\n"
        "Stack (most recent call last):\n"
        '  File "/opt/app/main.py", line 8, in <module>\n'
        "    main()\n"
        "处理失败：run=run-1\n"
        "Traceback (most recent call last):\n"
        "  <各帧>\n"
        "ValueError: 读不出\n"
        "整句的第二行\n"
        "  以空格起头的说明行\n"
        "    以四个空格起头的说明行\n"
        "Stack (most recent call last):\n"
        '  File "/opt/app/main.py", line 8, in <module>\n'
        "    main()\n"
        "末行\n")


def _direct_cause() -> str:
    try:
        try:
            raise KeyError("a")
        except KeyError as exc:
            raise ValueError("b") from exc
    except ValueError:
        return traceback.format_exc()


def _during_handling() -> str:
    try:
        try:
            raise KeyError("a")
        except KeyError:
            raise ValueError("b")
    except ValueError:
        return traceback.format_exc()


@pytest.mark.parametrize("make, between", [
    (_direct_cause, "The above exception was the direct cause of the following exception:"),
    (_during_handling, "During handling of the above exception, another exception occurred:"),
], ids=["direct-cause", "during-handling"])
def test_frames_elided_reads_each_part_of_a_chained_traceback_the_interpreter_writes(make, between):
    """解释器写出的链式回溯（带源码行与标出位置的行）：两段各自的帧各换成一行，段间的说明与空行原样。"""
    assert frames_elided(make()) == (f"Traceback (most recent call last):\n  <各帧>\nKeyError: 'a'\n\n{between}\n\n"
                                     "Traceback (most recent call last):\n  <各帧>\nValueError: b\n")


def test_frames_elided_reads_the_lines_lambda_exit_gives_into_lines():
    """给的是各行的列表（`lambda_exit` 的两条流）时读出各行的列表。"""
    assert frames_elided(["skip", "Traceback (most recent call last):", '  File "x.py", line 1, in f', "    y()", "RuntimeError: z",
                          "之后"]) == ["skip", "Traceback (most recent call last):", "  <各帧>", "RuntimeError: z", "之后"]


@pytest.mark.parametrize("text, message", [
    ("Traceback (most recent call last):\nValueError: x\n", "回溯的标题之后不是帧：'ValueError: x'"),
    ("Traceback (most recent call last):\n    x = 1\nValueError: x\n", "回溯的标题之后不是帧：'    x = 1'"),
    ('Traceback (most recent call last):\n  File "a.py", line 1, in f\n\nValueError: x\n', "回溯的帧里有别的形态的行：''"),
    ('Traceback (most recent call last):\n  File "a.py", line 1, in f\n  [Previous line repeated 996 more times]\nRecursionError: x\n',
     "回溯的帧里有别的形态的行：'  [Previous line repeated 996 more times]'"),
    ('Traceback (most recent call last):\n  File "a.py", line 1, in f\nTraceback (most recent call last):\n',
     "回溯的帧里有别的形态的行：'Traceback (most recent call last):'"),
    ('前言\nTraceback (most recent call last):\n  File "a.py", line 1, in f\n    f()', "最后一段回溯没有异常行"),
], ids=["no-frame-after-the-header", "a-source-line-before-any-frame", "a-blank-line-in-the-frames", "a-line-of-another-form",
        "a-header-where-the-exception-line-goes", "no-exception-line-at-the-end"])
def test_frames_elided_refuses_frames_out_of_form(text, message):
    assert outcome(frames_elided, text) == Raised(ValueError, message)


def _exception_group() -> str:
    try:
        raise ExceptionGroup("几个错", [ValueError("一个")])
    except ExceptionGroup:
        return traceback.format_exc()


def test_frames_elided_leaves_the_traceback_of_an_exception_group_as_it_is():
    """异常组的回溯（各行以「  |」「  +」起头）不在读法之内，原样留下。"""
    text = _exception_group()
    assert (text.splitlines()[0], frames_elided(text) == text) == ("  + Exception Group Traceback (most recent call last):", True)


def test_frames_elided_refuses_what_is_neither_text_nor_a_list_of_lines():
    assert outcome(frames_elided, ("Traceback (most recent call last):",)) == Raised(
        TypeError, "frames_elided 读的是整份文字或各行文字的列表，给出的是 ('Traceback (most recent call last):',)")


# ── typed 比带时区的时刻 ──────────────────────────────────────────────────────

_EAST_8 = timezone(timedelta(hours=8))


class _EightHoursAhead(tzinfo):
    """布置输入：偏移恒为 +8 小时、却不是 `timezone` 的时区对象（与 `_EAST_8` 按 `==` 不等）。"""

    def utcoffset(self, dt):
        return timedelta(hours=8)

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        return "东八区"


@pytest.mark.parametrize("actual, expected, equal", [
    (datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc), datetime(2030, 1, 1, 8, 0, tzinfo=_EAST_8), False),
    (datetime(2030, 1, 1, 8, 0, tzinfo=_EAST_8), datetime(2030, 1, 1, 8, 0, tzinfo=_EightHoursAhead()), True),
    (datetime(2030, 1, 1, 0, 0), datetime(2030, 1, 1, 0, 0), True),
    (datetime(2030, 1, 1, 0, 0), datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc), False),
    (datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc), datetime(2030, 1, 1, 0, 1, tzinfo=timezone.utc), False),
], ids=["same-instant-other-offset", "same-offset-other-tzinfo", "naive-equal", "naive-and-aware", "other-instant"])
def test_typed_compares_a_datetime_by_its_instant_and_its_offset(actual, expected, equal):
    """同一时间点换了时区偏移的两个时刻不等，偏移相同（tzinfo 对象不同）的相等；不带时区的照旧按 `==`；嵌在容器里同样如此。"""
    assert (typed(actual) == expected, typed({"at": [actual]}) == {"at": [expected]}) == (equal, equal)


# ── 数据类按字段读成值：fields_of ────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class _Inner:
    a: int


@dataclasses.dataclass
class _Rewritten:
    """布置输入：构造时改写字段的数据类：status 改成大写，derived 由 status 算出（不经 `__init__`），note 不参与相等；另在实例上设一个
    不是字段的属性 `_seen`。"""
    status: str
    note: str = dataclasses.field(default="", compare=False)
    derived: int = dataclasses.field(init=False, default=0)
    inner: _Inner | None = None

    def __post_init__(self) -> None:
        self.status = self.status.upper()
        self.derived = len(self.status)
        self._seen = True


@dataclasses.dataclass(slots=True)
class _Slotted:
    """布置输入：`slots=True` 的数据类，实例没有 `__dict__`。"""
    a: int
    b: str = "默认"


@pytest.mark.parametrize("instance, expected", [
    (_Rewritten("passed", note="说明", inner=_Inner(1)), {"status": "PASSED", "note": "说明", "derived": 6, "inner": _Inner(a=1)}),
    (_Slotted(1), {"a": 1, "b": "默认"}),
], ids=["rewritten-at-construction", "slots"])
def test_fields_of_reads_every_field_one_level_deep_so_a_rewrite_at_construction_shows(instance, expected):
    """数据类实例读成全部字段的字典（不参与相等的、不经 `__init__` 的也在内），取值原样：构造期的改写在读出的值里，里面的数据类不展开；
    实例上不是字段的属性不在其中，`slots=True` 的数据类同样读得出。"""
    assert typed(fields_of(instance)) == expected


class _Pair(NamedTuple):
    a: int


@pytest.mark.parametrize("value, shown", [
    (_Rewritten, "<class 'test_inprocess_entries._Rewritten'>"),
    (_Pair(1), "_Pair(a=1)"),
    ({"status": "passed"}, "{'status': 'passed'}"),
], ids=["a-dataclass-itself", "a-named-tuple", "a-dict"])
def test_fields_of_refuses_what_is_not_an_instance_of_a_dataclass(value, shown):
    assert outcome(fields_of, value) == Raised(TypeError, f"fields_of 读的是数据类的实例，给出的是 {shown}")


# ── 人读输出的解析认末尾 ──────────────────────────────────────────────────────

_TABLE = "+---+\n| a |\n|---|\n| x |\n+---+"   # 一列一行的 ASCII 框线的表，末尾不带换行
_TREE = "根\n├── 子\n└── 另一个"


@pytest.mark.parametrize("parse, text, end, expected", [
    (parse_output, "前言\n末行", "", ["前言", "末行"]),
    (parse_table, _TABLE, "", Table(["a"], [["x"]])),
    (parse_tree, _TREE, "", Tree([(0, "根"), (1, "子"), (1, "另一个")])),
    (parse_output, "前言\n末行\n", "\n", ["前言", "末行"]),
    (parse_table, _TABLE + "\n", "\n", Table(["a"], [["x"]])),
    (parse_tree, _TREE + "\n", "\n", Tree([(0, "根"), (1, "子"), (1, "另一个")])),
    (parse_output, "前言\n\n", "\n", ["前言", ""]),
], ids=["output-without-a-newline", "table-without-a-newline", "tree-without-a-newline", "output-with-one", "table-with-one",
        "tree-with-one", "output-ending-in-a-blank-line"])
def test_the_parsers_read_the_end_of_the_text_as_told(parse, text, end, expected):
    """给 `end=""` 时读末尾不带换行的文字，缺省读恰以一个换行结尾的文字；人读输出在那个换行之前再有一个换行时，最后一行是空行。"""
    assert parse(text, end=end) == expected


@pytest.mark.parametrize("parse, text, end, message", [
    (parse_output, "末行\n", "", "输出的末尾有换行（给了 end=\"\"，末尾不应有换行）：'末行\\n'"),
    (parse_table, _TABLE + "\n", "", "表格的末尾有换行（给了 end=\"\"，末尾不应有换行）：'+---+\\n| a |\\n|---|\\n| x |\\n+---+\\n'"),
    (parse_tree, _TREE + "\n", "", "树的末尾有换行（给了 end=\"\"，末尾不应有换行）：'根\\n├── 子\\n└── 另一个\\n'"),
    (parse_output, "末行", "\n", "输出的末行没有以换行结尾：'末行'"),
    (parse_table, _TABLE, "\n", "表格的末行没有以换行结尾：'+---+\\n| a |\\n|---|\\n| x |\\n+---+'"),
    (parse_tree, _TREE, "\n", "树的末行没有以换行结尾：'根\\n├── 子\\n└── 另一个'"),
    (parse_table, _TABLE + "\n\n", "\n", "表格的末尾多了一个换行：'+---+\\n| a |\\n|---|\\n| x |\\n+---+\\n\\n'"),
    (parse_tree, _TREE + "\n\n", "\n", "树的末尾多了一个换行：'根\\n├── 子\\n└── 另一个\\n\\n'"),
    (parse_output, "末行\r\n", "\r\n", "end 只能是 '\\n' 或 ''，给出的是 '\\r\\n'"),
], ids=["output-with-a-newline-told-none", "table-with-a-newline-told-none", "tree-with-a-newline-told-none",
        "output-without-the-newline", "table-without-the-newline", "tree-without-the-newline", "table-with-one-more",
        "tree-with-one-more", "another-end"])
def test_the_parsers_refuse_one_newline_more_or_less_than_told(parse, text, end, message):
    assert outcome(parse, text, end=end) == Raised(ValueError, message)


# ── 各入口共有的规则在新入口上 ────────────────────────────────────────────────

_CHILD_WRITES = ("import sys; sys.stdout.buffer.write('子进程的输出\\n'.encode()); sys.stdout.flush(); "
                 "sys.stderr.buffer.write('子进程的说明\\n'.encode())")


def _writes_each_way() -> int:
    """布置输入：经 print、写的那一刻的 sys.stderr、直接写描述符 1 与 2、起子进程、起线程，两条流各写几行，以 0 结束。"""
    print("print 写的", flush=True)
    os.write(1, "直接写描述符 1\n".encode())
    sys.stderr.write("标准错误写的\n")
    os.write(2, "直接写描述符 2\n".encode())
    subprocess.run([sys.executable, "-c", _CHILD_WRITES], check=True)
    _thread(lambda: (print("线程写的", flush=True), sys.stderr.write("线程的说明\n")), "写字的线程")
    return 0


_EVERY_WAY = ("print 写的\n直接写描述符 1\n子进程的输出\n线程写的\n", "标准错误写的\n直接写描述符 2\n子进程的说明\n线程的说明\n")


@pytest.mark.parametrize("helper, expected", [
    ("raised_exit", CallExit(0, *_EVERY_WAY)),
    ("raised_exit-interrupt", CallExit(0, *_EVERY_WAY)),
    ("logged_exit", LoggedExit(0, *_EVERY_WAY, [])),
])
def test_a_new_entry_takes_both_whole_streams_of_this_call_only(helper, expected):
    """经各种途径写出的都取得到（文件描述符一层，连同子进程与线程写的）；调用之前写出的不计入。"""
    print("准备阶段的输出")
    sys.stderr.write("准备阶段的说明\n")
    assert _entered(helper, _writes_each_way) == expected


def _warn_then_raise():
    _warn()
    raise KeyError("x")


@pytest.mark.parametrize("helper", _NEW_ENTRIES)
def test_a_new_entry_fails_the_case_on_the_three_routes_and_names_the_exception_it_records(helper):
    """执行期间有一条警告、入口随后抛出它会记进出口的异常：按三条途径让用例失败，说明逐条列出，末尾写出随后抛出的那个异常。"""
    assert _failure(_entered, helper, _writes_then(_warn_then_raise)) == _routes_failure(_helper_name(helper), "KeyError: 'x'")


_NOT_UTF_8 = "import sys; sys.stdout.buffer.write(b'\\xe4\\xb8\\xad\\xff bad\\n')"   # 9 个字节，不是 UTF-8
_UNDECODABLE = Raised(UnicodeDecodeError, "'utf-8' codec can't decode byte 0xff in position 3: invalid start byte")


def _not_utf_8_then(fn):
    """布置输入：起子进程往标准输出写 9 个不是 UTF-8 的字节，再调用 fn()、返回它的返回值。"""
    def body():
        subprocess.run([sys.executable, "-c", _NOT_UTF_8], check=True)
        return fn()
    return body


@pytest.mark.parametrize("helper", _NEW_ENTRIES)
def test_a_new_entry_fails_the_case_on_the_three_routes_before_a_stream_that_is_not_utf_8(helper):
    """执行期间有一条警告、取回的标准输出又解不了码：先按三条途径让用例失败，不以解码错误盖住它。"""
    assert _failure(_entered, helper, _not_utf_8_then(_warn_then_raise)) == _routes_failure(_helper_name(helper), "KeyError: 'x'")


@pytest.mark.parametrize("helper", ["raised_exit", "logged_exit"])
def test_a_new_entry_fails_the_case_on_ctrl_c_before_a_stream_that_is_not_utf_8(helper):
    """Ctrl-C 从入口抛出、取回的标准输出又解不了码：先按 Ctrl-C 让用例失败，说明里写明标准输出不是 UTF-8、有多少字节。"""
    assert _failure(_entered, helper, _not_utf_8_then(lambda: _raise(KeyboardInterrupt()))) == (
        f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。"
        "至此的标准输出不是 UTF-8 的文字（共 9 个字节），标准错误是 ''")


@pytest.mark.parametrize("helper, error, cause", [
    ("raised_exit", KeyError("x"), Raised(KeyError, "'x'")),
    ("raised_exit-interrupt", KeyboardInterrupt(), Raised(KeyboardInterrupt, "")),
    ("logged_exit", KeyError("x"), Raised(KeyError, "'x'")),
])
def test_a_new_entry_raises_that_a_stream_is_not_utf_8_with_the_recorded_exception_as_its_cause(helper, error, cause):
    """入口抛出它会记进出口的异常（raised_exit 给了 `interrupt=True` 时连同 Ctrl-C）、取回的标准输出又解不了码：出口交不出来，抛出解码
    错误，它的起因是入口抛出的那个异常。"""
    got = outcome(_entered, helper, _not_utf_8_then(lambda: _raise(error)))
    assert (got, Raised.of(got.error.__cause__)) == (_UNDECODABLE, cause)


def _basic_config_then(ending):
    """布置输入：调用 basicConfig、写过两条流，再以 ending 结束。"""
    def body():
        logging.basicConfig(level=logging.INFO)
        print("写过标准输出")
        sys.stderr.write("写过标准错误\n")
        return ending()
    return body


_ENDINGS = {"returns": lambda: 0, "raises": lambda: _raise(KeyError("x")), "exits": lambda: sys.exit(3), "warns": _warn,
            "interrupted": lambda: _raise(KeyboardInterrupt())}


@pytest.mark.parametrize("ending", list(_ENDINGS))
@pytest.mark.parametrize("helper, stdin", [(helper, stdin) for helper in _NEW_ENTRIES
                                           for stdin in (("none",) if helper == "logged_exit" else ("none", "bytes", "descriptor"))])
def test_a_new_entry_restores_what_it_changed_however_the_entry_ends(tmp_path, helper, stdin, ending):
    """入口调用过 basicConfig、写过两条流之后，以返回、抛出异常、SystemExit、写出警告（用例失败）、Ctrl-C（用例失败，或给了 `interrupt`
    时记进出口）结束，标准输入不给、给字节或给管道的读端（logged_exit 没有标准输入这一项，只有不给）：执行之后三个描述符、三个标准流对象、
    `sys.argv`、根 logger 的处理器与级别、测试框架挂在各 logger 上的处理器、警告过滤器、两个钩子与 `logging.Logger.callHandlers` 都与
    执行之前相同。"""
    read_end, write_end = os.pipe()
    os.close(write_end)
    given = {"none": None, "bytes": b"input\n", "descriptor": read_end}[stdin]
    try:
        with _a_process_state_of_its_own(tmp_path):
            before = (_process_state(), logging.Logger.callHandlers)
            try:
                _entered(helper, _basic_config_then(_ENDINGS[ending]), stdin=given)
            except (SystemExit, pytest.fail.Exception):
                pass
            after = (_process_state(), logging.Logger.callHandlers)
    finally:
        os.close(read_end)
    assert after == before


# 后进入的一方各一次；先进入的一方停在中途时它们进入即被拒绝
_ENTERING = {"raised_exit": lambda: raised_exit(_main_of(lambda: print("后进入的")), []),
             "logged_exit": lambda: logged_exit(print, "后进入的"), "call_exit": lambda: call_exit(print, "后进入的")}
# 先进入的一方怎样执行停住的 body，与它结束之后的出口
_FIRST = {"raised_exit": (lambda body: raised_exit(_main_of(body), []), CallExit(0, "先进入的输出\n放行之后\n", "")),
          "logged_exit": (logged_exit, LoggedExit(0, "先进入的输出\n放行之后\n", "", [])),
          "call_exit": (call_exit, CallExit(0, "先进入的输出\n放行之后\n", ""))}


@pytest.mark.parametrize("first, entering", [(f, e) for f in _FIRST for e in _ENTERING if (f, e) != ("call_exit", "call_exit")])
def test_a_new_entry_refuses_to_start_while_another_thread_is_inside_one_and_is_refused_likewise(tmp_path, first, entering):
    """另一个线程里的一次执行停在中途时进入：抛出 RuntimeError、不动任何状态，先进入的那一方照常结束、取回自己的整份出口，两方都结束之后
    进程的状态与之前相同。新入口先进入、后进入各一格。"""
    run_first, first_result = _FIRST[first]
    entered, release, got = threading.Event(), threading.Event(), []

    def body():
        print("先进入的输出")
        entered.set()
        assert release.wait(10)
        print("放行之后")
        return 0

    with _a_process_state_of_its_own(tmp_path):
        before = (_process_state(), logging.Logger.callHandlers)
        holder = threading.Thread(target=lambda: got.append(run_first(body)), name="先进入的一方")
        holder.start()
        try:
            assert entered.wait(10)
            refused = outcome(_ENTERING[entering])
        finally:
            release.set()
            holder.join(10)
        after = (_process_state(), logging.Logger.callHandlers)
    assert (refused, got, after) == (
        Raised(RuntimeError, f"{entering} 改的是整个测试进程的状态：线程 先进入的一方 里的 {first} 还没有结束，线程 "
                             f"{threading.current_thread().name} 不能同时进入。改测试进程状态的各段在时间上不能交叠。"),
        [first_result], before)


@pytest.mark.parametrize("outer, inner", [("raised_exit", "logged_exit"), ("logged_exit", "raised_exit"), ("raised_exit", "raised_exit"),
                                          ("logged_exit", "logged_exit")])
def test_a_new_entry_refuses_to_start_another_execution_inside_one_in_the_same_thread(outer, inner):
    """一次执行之中在同一个线程里再开始一次：抛出 RuntimeError，外面那一次照常取回出口。"""
    seen = []
    got = _entered(outer, _writes_then(lambda: seen.append(outcome(_ENTERING[inner])) or 0))
    assert (got, seen) == (CallExit(0, *_BEFORE) if outer == "raised_exit" else LoggedExit(0, *_BEFORE, []), [
        Raised(RuntimeError, f"{inner} 改的是整个测试进程的状态：这个线程（{threading.current_thread().name}）里的一次 {outer} 还没有结束，"
                             "它之中不能再开始一次执行。")])


def test_written_so_far_reads_what_a_new_entry_has_written_so_far():
    """新入口执行期间同样可用 `written_so_far`。"""
    seen = []

    def body():
        print("第一行")
        logging.getLogger("gherkai_core.test_inprocess").warning("说明")
        seen.append(written_so_far())
        return 0

    assert (raised_exit(_main_of(body), []), logged_exit(body), seen) == (
        CallExit(0, "第一行\n", "说明\n"), LoggedExit(0, "第一行\n", "说明\n", [LoggedBy("WARNING", "gherkai_core.test_inprocess", "说明", None)]),
        [("第一行\n", "说明\n"), ("第一行\n", "说明\n")])


@pytest.mark.parametrize("call, expected", [
    (lambda: raised_exit("main", []), "raised_exit 的入口须是可调用的 main 函数，给出的是 'main'"),
    (lambda: raised_exit(len, []), "raised_exit 的入口须是定义在某个脚本文件里的 main 函数（执行期间 sys.argv[0] 是那个文件），"
                                   "<built-in function len> 取不到所在的文件"),
    (lambda: logged_exit("print"), "logged_exit 的第一个参数须是可调用的函数，给出的是 'print'"),
], ids=["raised-exit-not-callable", "raised-exit-not-in-a-file", "logged-exit-not-callable"])
def test_a_new_entry_refuses_what_it_cannot_call_as_its_entry(call, expected):
    assert outcome(call) == Raised(TypeError, expected)

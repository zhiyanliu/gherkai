"""`_exits.py` 里各个辅助自身的用例，与各包共用的测试环境（`_test_environment.py`）的用例：每个辅助取回的是整份出口，少取一个输出流、
丢掉或筛掉一行、合并两格、弄错层级，这里的用例都会失败。表格与树用 `textui` 实际渲染出的文字来解析（各种宽度、折行列、全角字符、空表、
多行标签，写得出与写不出圆角框线的两种输出流）。

`cli_exit`、`lambda_exit` 与 `call_exit` 的用例让一段受控的代码在入口里执行（命令行一侧经 `_command` 换掉一条子命令的处理函数，Lambda
与函数一侧就是给出的 handler 与函数），一种输出途径一条用例；对照用例挑不需要替身的命令，同一个输入分别起真实的命令行子进程与经
`cli_exit` 执行，整份出口逐项相同。"""
from __future__ import annotations

import ast
import collections.abc
import contextlib
import dataclasses
import enum
import importlib
import io
import json
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import warnings
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import pytest

import gherkai_cli.__main__ as cli_main
from gherkai_runtime import compose, textui
from gherkai_runtime.textui import TreeNode, render_table, render_tree

from _inline_children import inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行
from _exits import (AwsRequest, CallExit, DescriptorRelativeOperation, Dir, Exit, File, FileOp, LambdaExit, Link, Logged, Other, Raised,
                    Spawn, SpawnRefused, StreamLayer, Table, Tree, WorkerExit, aws_requests, call_exit, cli_exit, file_ops, installed_as,
                    json_doc, json_lines, lambda_exit, logging_without_test_handlers, main_exit, matching, matching_text,
                    novaact_worker_exit, outcome, parse_output, parse_table, parse_tree, process_exit, spawns, tree, typed, worker_env,
                    written_so_far)
from _exits import _is_test_log_handler, _loggers  # 各执行入口认测试框架处理器与列出 logger 的同一份判定
from _test_environment import AWS_FIXED, ENVIRONMENT_KEPT, PRODUCTION_SETTINGS, logging_state_restored, module_caches_cleared


# ── 导入 ──────────────────────────────────────────────────────────────────────

def test_importing_the_helpers_does_not_import_any_gherkai_package():
    """core 与 runtime 的测试也经 sys.path 导入这个文件：导入它本身不连带导入 CLI 或别的包，各包在用到它的函数里才导入。"""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import _exits; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('gherkai_cli', 'gherkai_core', 'gherkai_runtime', 'rich')))")
    tests_dir = os.path.dirname(os.path.abspath(__file__))
    assert process_exit([sys.executable, "-c", code, tests_dir]) == WorkerExit(0, "[]\n", "")


# ── 命令行 ────────────────────────────────────────────────────────────────────

_ENTRY = ["skill", "install"]
# 本机 submit 的后台推进进程在回报之前退出时 submit 的那一句（报告目录取解析之后的绝对路径）
_ADVANCER_EXITED = ("后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。它退出之前可能已经建立了这个 run："
                    "可以用 gherkai settle-runs --backend local --report-dir {reports} 把执行它的进程已不在的 run 记为已结束，同时清理建立 run "
                    "时中断留下的暂存目录。处理好原因之后请重新提交。\n")


def _command(monkeypatch, body) -> None:
    """布置输入：把 `gherkai skill install` 的处理函数换成 body（无参数，返回值即这条命令的返回值），让一段受控的代码在命令行的入口里
    执行。真实的 main 照常设好两条流、解析参数，再分派给它；这条命令行为只在测试里存在。"""
    monkeypatch.setattr(cli_main, "_cmd_skill_install", lambda args: body())


def _failure(call, *args, **kwargs) -> str:
    """调用一次，它须以 `pytest.fail` 结束；返回那一句说明。"""
    with pytest.raises(pytest.fail.Exception) as failed:
        call(*args, **kwargs)
    return failed.value.msg


def _routes_failure(helper: str, *items: str) -> str:
    """三条途径上有输出时辅助给的说明（逐条列出）。"""
    return (f"{helper} 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 {len(items)} 条输出；真实进程把它们写到标准错误上，"
            "这里不计入标准错误，用例因此失败：\n" + "\n".join(f"- {item}" for item in items))


def _interrupt_failure(helper: str, out: str, err: str) -> str:
    return (f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。"
            f"至此的标准输出是 {out!r}，标准错误是 {err!r}")


def _line_of(fn, offset: int = 1) -> int:
    """函数体第 offset 行的行号（第 1 行紧接着 def 那一行）。"""
    return fn.__code__.co_firstlineno + offset


def _warn_runtime():
    warnings.warn("相反的提示", RuntimeWarning)


def _warn_deprecated():
    warnings.warn("旧的接口", DeprecationWarning)
    warnings.warn("快要旧的接口", PendingDeprecationWarning)
    warnings.warn("没有关的文件", ResourceWarning)


def _raise_in_thread():
    raise ValueError("线程里的错")


def _thread(target, name: str) -> None:
    worker = threading.Thread(target=target, name=name)
    worker.start()
    worker.join()


class _RaisesOnDelete:
    def __del__(self):
        raise RuntimeError("析构时的错")


def _drop_one() -> None:
    obj = _RaisesOnDelete()
    del obj


_BEFORE = ("至此的输出\n", "至此的说明\n")   # `_writes_then` 先写的两行；辅助不返回出口时写回测试进程的就是它们


def _writes_then(fn, *args):
    """布置输入：入口里先往标准输出、标准错误各写一行（`_BEFORE`），再调用 fn(*args)、返回它的返回值。"""
    def body():
        sys.stdout.write(_BEFORE[0])
        sys.stderr.write(_BEFORE[1])
        return fn(*args)
    return body


_CHILD_WRITES = ("import sys; sys.stdout.buffer.write('子进程的输出\\n'.encode()); sys.stdout.flush(); "
                 "sys.stderr.buffer.write('子进程的说明\\n'.encode())")
_CHILD_READS = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(b'child read ' + data)"


def test_cli_exit_takes_the_code_and_both_streams_of_this_call_only(monkeypatch):
    """退出码、整个标准输出与整个标准错误各自取回；调用之前写出的输出不计入。"""
    def body():
        print("第一行")
        print("")
        sys.stderr.write("说明一\n说明二\n")
        print(" ".join(_ENTRY))
        return 3

    _command(monkeypatch, body)
    print("准备阶段的输出")
    sys.stderr.write("准备阶段的说明\n")
    assert cli_exit(_ENTRY) == Exit(3, "第一行\n\nskill install\n", "说明一\n说明二\n")


@pytest.mark.parametrize("raised, expected", [
    (SystemExit(2), Exit(2, "", "usage: gherkai\n")),
    (SystemExit(0), Exit(0, "", "usage: gherkai\n")),
    (SystemExit(None), Exit(0, "", "usage: gherkai\n")),
    (SystemExit("没有这个命令"), Exit(1, "", "usage: gherkai\n没有这个命令\n")),
], ids=["code-2", "code-0", "code-none", "code-text"])
def test_cli_exit_turns_system_exit_into_the_exit_code_of_a_real_process(monkeypatch, raised, expected):
    """argparse 以 SystemExit 结束：按真实进程的规则折成退出码，文字形态的退出值写到标准错误、退出码 1。"""
    def body():
        sys.stderr.write("usage: gherkai\n")
        raise raised

    _command(monkeypatch, body)
    assert cli_exit(_ENTRY) == expected


def test_cli_exit_treats_a_none_return_like_sys_exit(monkeypatch):
    _command(monkeypatch, lambda: None)
    assert cli_exit(_ENTRY) == Exit(0, "", "")


def test_cli_exit_lets_other_exceptions_through_and_writes_the_streams_back(monkeypatch, capsys):
    """别的异常照常抛出；至此取到的两条流写回测试进程的标准输出与标准错误（这一格守的就是写回，所以从 capsys 读；被守的行为是入口原样
    抛出异常的用例用 `raised_exit`）。"""
    def body():
        print("抛出之前")
        sys.stderr.write("说明\n")
        raise KeyError("x")

    _command(monkeypatch, body)
    assert (outcome(cli_exit, _ENTRY), capsys.readouterr()) == (Raised(KeyError, "'x'"), ("抛出之前\n", "说明\n"))


def test_cli_exit_takes_bytes_written_straight_to_descriptors_1_and_2(monkeypatch):
    def body():
        os.write(1, "直接写描述符 1\n".encode())
        os.write(2, "直接写描述符 2\n".encode())
        return 0

    _command(monkeypatch, body)
    assert cli_exit(_ENTRY) == Exit(0, "直接写描述符 1\n", "直接写描述符 2\n")


def test_cli_exit_takes_what_a_child_process_writes_to_the_inherited_descriptors(monkeypatch):
    """子进程继承描述符 1、2 写出的取得到；先后照真实进程：标准输出写满缓冲才冲出，命令先写的那一行排在子进程的输出之后；标准错误按行
    冲出，排在子进程的说明之前。"""
    def body():
        print("命令的输出")
        sys.stderr.write("命令的说明\n")
        return subprocess.run([sys.executable, "-c", _CHILD_WRITES], check=True).returncode

    _command(monkeypatch, body)
    assert cli_exit(_ENTRY) == Exit(0, "子进程的输出\n命令的输出\n", "命令的说明\n子进程的说明\n")


def test_cli_exit_takes_what_a_thread_writes_while_the_command_runs(monkeypatch):
    """命令起的线程在入口返回之前经两条流写出的，都计入这一次的出口。"""
    def writes():
        print("线程写的")
        sys.stderr.write("线程的说明\n")

    _command(monkeypatch, lambda: _thread(writes, "写字的线程"))
    assert cli_exit(_ENTRY) == Exit(0, "线程写的\n", "线程的说明\n")


def test_cli_exit_leaves_out_what_a_thread_writes_after_the_entry_returns(monkeypatch, capsys):
    """命令起的线程等入口返回之后才写：那一行不计入出口，落在测试进程的标准输出上。"""
    go, started = threading.Event(), []

    def later():
        assert go.wait(10)
        print("入口返回之后")

    def body():
        started.append(threading.Thread(target=later, name="入口返回之后才写的线程"))
        started[-1].start()
        print("返回之前")
        return 0

    _command(monkeypatch, body)
    got = cli_exit(_ENTRY)
    go.set()
    started[0].join(10)
    assert (got, capsys.readouterr()) == (Exit(0, "返回之前\n", ""), ("入口返回之后\n", ""))


# 子进程往标准输出或标准错误写一段不是 UTF-8 的字节：「中」的三个字节、一个 0xff 与「 bad」和换行，共 9 个字节（解码时把读不成的字节
# 替换掉，得到的是 7 个字符：说明里的字节数与字符数分得开）
_NOT_UTF_8 = {stream: f"import sys; sys.{stream}.buffer.write(b'\\xe4\\xb8\\xad\\xff bad\\n')" for stream in ("stdout", "stderr")}
_UNDECODABLE = Raised(UnicodeDecodeError, "'utf-8' codec can't decode byte 0xff in position 3: invalid start byte")


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
def test_cli_exit_raises_when_a_stream_is_not_utf_8(monkeypatch, stream):
    """两条流都按 UTF-8 严格解码：子进程写出的不是 UTF-8 的字节使辅助抛出解码错误，不替换成别的字符。"""
    _command(monkeypatch, lambda: subprocess.run([sys.executable, "-c", _NOT_UTF_8[stream]], check=True).returncode)
    assert outcome(cli_exit, _ENTRY) == _UNDECODABLE


def _main_of(body):
    """布置输入：`main(argv)` 形态的入口，执行 body（无参数）并返回它的返回值。"""
    def main(argv: list[str]) -> object:
        return body()
    return main


def _entered(helper: str, monkeypatch, body):
    """布置输入：在 helper 这个执行入口里执行 body（无参数）一次，返回入口的出口：cli_exit 经换掉的子命令，main_exit 经 `_main_of`，
    call_exit 与 lambda_exit 直接调用它。"""
    if helper == "cli_exit":
        _command(monkeypatch, body)
        return cli_exit(_ENTRY)
    if helper == "main_exit":
        return main_exit(_main_of(body), [])
    return call_exit(body) if helper == "call_exit" else lambda_exit(body)


_ENTRIES = ("cli_exit", "main_exit", "call_exit", "lambda_exit")
# 另一条流上命令写的一行：解不了码的那一条之外，另一条流照常写回
_OTHER_STREAM = {"stdout": ("stderr", "另一条流上的说明\n"), "stderr": ("stdout", "另一条流上的输出\n")}


def _not_utf_8_then(stream: str, fn):
    """布置输入：命令先往另一条流写一行（`_OTHER_STREAM`），再起子进程往 stream 写 9 个字节、不是 UTF-8 的文字（`_NOT_UTF_8`），最后调用
    fn()、返回它的返回值。"""
    def body():
        other, line = _OTHER_STREAM[stream]
        getattr(sys, other).write(line)
        subprocess.run([sys.executable, "-c", _NOT_UTF_8[stream]], check=True)
        return fn()
    return body


def _written_back_not_utf_8(helper: str, stream: str) -> tuple[str, str]:
    """`_not_utf_8_then` 的一次执行不返回出口时写回测试进程的两条流：解不了码的那一条是一行说明，另一条是命令写的那一行。"""
    if stream == "stdout":
        return f"（{helper} 取到的标准输出不是 UTF-8 的文字，共 9 个字节）\n", "另一条流上的说明\n"
    return "另一条流上的输出\n", f"（{helper} 取到的标准错误不是 UTF-8 的文字，共 9 个字节）\n"


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
@pytest.mark.parametrize("helper", _ENTRIES)
def test_an_entry_raises_that_a_stream_is_not_utf_8_after_writing_the_streams_back(monkeypatch, capsys, helper, stream):
    """入口照常结束、取回的一条流解不了码：四个执行入口都抛出解码错误，不返回出口，解码错误不带起因；至此取到的两条流写回测试进程，
    解不了码的那一条写回的是一行说明，写明它不是 UTF-8、有多少字节。"""
    got = outcome(_entered, helper, monkeypatch, _not_utf_8_then(stream, lambda: 0))
    assert (got, got.error.__cause__, capsys.readouterr()) == (_UNDECODABLE, None, _written_back_not_utf_8(helper, stream))


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
@pytest.mark.parametrize("helper", _ENTRIES)
def test_an_entry_fails_the_case_on_the_three_routes_before_a_stream_that_is_not_utf_8(monkeypatch, capsys, helper, stream):
    """执行期间有一条警告、取回的一条流又解不了码：先按三条途径让用例失败（说明与流都能解码时相同），不以解码错误盖住它。"""
    message = _failure(_entered, helper, monkeypatch, _not_utf_8_then(stream, _warn_runtime))
    assert (message, capsys.readouterr()) == (
        _routes_failure(helper, f"警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）"),
        _written_back_not_utf_8(helper, stream))


@pytest.mark.parametrize("stream, shown", [
    ("stdout", "至此的标准输出不是 UTF-8 的文字（共 9 个字节），标准错误是 '另一条流上的说明\\n'"),
    ("stderr", "至此的标准输出是 '另一条流上的输出\\n'，标准错误不是 UTF-8 的文字（共 9 个字节）"),
])
@pytest.mark.parametrize("helper", _ENTRIES)
def test_an_entry_fails_the_case_on_ctrl_c_before_a_stream_that_is_not_utf_8(monkeypatch, capsys, helper, stream, shown):
    """Ctrl-C 从入口抛出、取回的一条流又解不了码：先按 Ctrl-C 让用例失败，说明里解不了码的那一条写明它不是 UTF-8、有多少字节。"""
    message = _failure(_entered, helper, monkeypatch, _not_utf_8_then(stream, _end_with_interrupt))
    assert (message, capsys.readouterr()) == (
        f"{helper} 执行的入口没有在自己之内处理 Ctrl-C：KeyboardInterrupt 从入口抛出（真实进程这时打出回溯、以 SIGINT 结束）。{shown}",
        _written_back_not_utf_8(helper, stream))


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
@pytest.mark.parametrize("helper", ["cli_exit", "main_exit"])
def test_a_command_entry_lets_its_own_exception_through_before_a_stream_that_is_not_utf_8(monkeypatch, capsys, helper, stream):
    """命令行一类入口抛出别的异常、取回的一条流又解不了码：照常抛出入口的那个异常，不以解码错误盖住它。"""
    got = outcome(_entered, helper, monkeypatch, _not_utf_8_then(stream, _end_with_key_error))
    assert (got, capsys.readouterr()) == (Raised(KeyError, "'x'"), _written_back_not_utf_8(helper, stream))


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
@pytest.mark.parametrize("helper", ["call_exit", "lambda_exit"])
def test_a_function_entry_raises_that_a_stream_is_not_utf_8_with_the_recorded_exception_as_its_cause(monkeypatch, capsys, helper,
                                                                                                     stream):
    """函数与 Lambda 的入口把被测函数抛出的 Exception 记进出口、取回的一条流又解不了码：出口交不出来，抛出解码错误，它的起因是被测函数
    抛出的那个异常；至此取到的两条流照样写回测试进程。"""
    got = outcome(_entered, helper, monkeypatch, _not_utf_8_then(stream, _end_with_key_error))
    assert (got, Raised.of(got.error.__cause__), capsys.readouterr()) == (
        _UNDECODABLE, Raised(KeyError, "'x'"), _written_back_not_utf_8(helper, stream))


def _warn_then_raise():
    _warn_runtime()
    raise KeyError("x")


@pytest.mark.parametrize("helper", ["call_exit", "lambda_exit"])
def test_a_function_entry_names_the_recorded_exception_when_the_three_routes_fail_the_case(monkeypatch, capsys, helper):
    """函数与 Lambda 的入口把被测函数抛出的 Exception 记进出口、执行期间又有一条警告：按三条途径让用例失败，说明的末尾写出被测函数随后
    抛出的那个异常，与命令行一类入口照常抛出的异常同一句式；至此取到的两条流写回测试进程。"""
    message = _failure(_entered, helper, monkeypatch, _writes_then(_warn_then_raise))
    assert (message, capsys.readouterr()) == (
        f"{helper} 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 1 条输出；真实进程把它们写到标准错误上，这里不计入"
        f"标准错误，用例因此失败：\n- 警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）\n"
        "入口随后抛出 KeyError: 'x'。", _BEFORE)


def _warn_then_interrupt():
    _warn_runtime()
    raise KeyboardInterrupt


def test_an_entry_names_a_later_ctrl_c_by_its_type_alone_when_the_three_routes_fail_the_case(monkeypatch, capsys):
    """执行期间有一条警告、入口随后以 Ctrl-C 结束：先按三条途径让用例失败，说明末尾写出随后抛出的 KeyboardInterrupt；它的整句为空，只写
    类型名，不带冒号。"""
    _command(monkeypatch, _writes_then(_warn_then_interrupt))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (
        "cli_exit 执行期间，入口经警告、线程里没有处理的异常或无处可抛的异常写出了 1 条输出；真实进程把它们写到标准错误上，这里不计入标准"
        f"错误，用例因此失败：\n- 警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）\n"
        "入口随后抛出 KeyboardInterrupt。", _BEFORE)


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
@pytest.mark.parametrize("helper", ["call_exit", "lambda_exit"])
def test_a_function_entry_lets_a_base_exception_through_before_a_stream_that_is_not_utf_8(monkeypatch, capsys, helper, stream):
    """函数与 Lambda 的入口照常抛出的 BaseException（这里是 SystemExit）、取回的一条流又解不了码：照常抛出那个异常。"""
    def run():
        try:
            _entered(helper, monkeypatch, _not_utf_8_then(stream, lambda: sys.exit(3)))
        except SystemExit as exc:
            return exc.code
        return None

    assert (run(), capsys.readouterr()) == (3, _written_back_not_utf_8(helper, stream))


@pytest.mark.parametrize("stdin, expected", [
    ("第一行\n第二行".encode(), Exit(0, "读到 '第一行\\n第二行'\n", "")),
    (None, Exit(0, "读到 ''\n", "")),
], ids=["given", "not-given"])
def test_cli_exit_gives_the_command_the_bytes_as_stdin_or_an_empty_input(monkeypatch, stdin, expected):
    """给了 `stdin` 时命令从标准输入读到这些字节，不给时读到空输入。"""
    _command(monkeypatch, lambda: print(f"读到 {sys.stdin.read()!r}"))
    assert cli_exit(_ENTRY, stdin=stdin) == expected


@pytest.mark.parametrize("stdin, expected", [
    (b"a\nb", Exit(0, "child read a\nb", "")),
    (None, Exit(0, "child read ", "")),
], ids=["given", "not-given"])
def test_cli_exit_gives_a_child_process_the_stdin_through_the_inherited_descriptor(monkeypatch, stdin, expected):
    _command(monkeypatch, lambda: subprocess.run([sys.executable, "-c", _CHILD_READS], check=True).returncode)
    assert cli_exit(_ENTRY, stdin=stdin) == expected


def _without_the_entry_escaping(monkeypatch) -> None:
    """布置输入：入口不设写不出的字符的写法（`escape_unencodable_output` 换成什么都不做），命令看到的是辅助建的两条流本身。"""
    monkeypatch.setattr(cli_main, "escape_unencodable_output", lambda: None)


def test_cli_exit_stdout_raises_on_a_character_it_cannot_write_as_a_real_process_does(monkeypatch):
    """标准输出遇到不成对的代理项抛出编码错误，命令以这个异常结束（真实进程里是回溯、退出码 1），不写成问号。"""
    _without_the_entry_escaping(monkeypatch)
    _command(monkeypatch, lambda: print("名字 \udcff"))
    assert outcome(cli_exit, _ENTRY) == Raised(
        UnicodeEncodeError, "'utf-8' codec can't encode character '\\udcff' in position 3: surrogates not allowed")


def test_cli_exit_stderr_writes_a_character_it_cannot_write_as_a_backslash_escape(monkeypatch):
    _without_the_entry_escaping(monkeypatch)
    _command(monkeypatch, lambda: print("名字 \udcff", file=sys.stderr))
    assert cli_exit(_ENTRY) == Exit(0, "", "名字 \\udcff\n")


def test_cli_exit_streams_take_the_settings_the_entry_makes(monkeypatch):
    """入口对两条流做的设置作用在辅助建的两个流上：不成对的代理项在两条流上都写成 JSON 的转义。"""
    def body():
        print("名字 \udcff")
        print("名字 \udcff", file=sys.stderr)

    _command(monkeypatch, body)
    assert cli_exit(_ENTRY) == Exit(0, "名字 \\udcff\n", "名字 \\udcff\n")


# 导入这个模块时就不向上传播的 logger：测试框架在每一段（准备、执行、收尾）开始时给不向上传播的 logger 也挂上自己的处理器
_NOT_PROPAGATING_SINCE_IMPORT = logging.getLogger("test_exits.not_propagating_since_import")
_NOT_PROPAGATING_SINCE_IMPORT.propagate = False


def test_cli_exit_lets_records_without_a_handler_reach_stderr_as_a_real_process_does(monkeypatch):
    """真实的 CLI 进程不配置日志：沿 logger 链找不到处理器的 WARNING 及以上的记录由 lastResort 写到标准错误（只写消息），INFO 不写；
    链上有处理器的 logger（botocore 自己挂空处理器）不写；不向上传播、自己又没有处理器的 logger 同样由 lastResort 写出，测试框架在用例
    开始之前给它挂上的处理器执行期间摘下。"""
    with_handler = logging.getLogger("test_exits.with_handler")
    monkeypatch.setattr(with_handler, "handlers", [logging.NullHandler()])
    not_propagating = logging.getLogger("test_exits.not_propagating")
    monkeypatch.setattr(not_propagating, "propagate", False)

    def body():
        logging.getLogger("gherkai_core.test_exits").warning("重试第 %d 次", 1)
        logging.getLogger("gherkai_core.test_exits").info("不写")
        with_handler.warning("也不写")
        not_propagating.warning("不向上传播的也写")
        _NOT_PROPAGATING_SINCE_IMPORT.warning("导入时就不向上传播的也写")
        print("结果")
        return 0

    _command(monkeypatch, body)
    assert _NOT_PROPAGATING_SINCE_IMPORT.handlers   # 布置的前提：测试框架已给它挂上处理器
    assert cli_exit(_ENTRY) == Exit(0, "结果\n", "重试第 1 次\n不向上传播的也写\n导入时就不向上传播的也写\n")


def test_cli_exit_writes_records_in_the_basic_config_format_after_basic_config(monkeypatch):
    def body():
        logging.basicConfig()
        logging.getLogger("gherkai_core.test_exits").warning("按它的格式")
        return 0

    _command(monkeypatch, body)
    assert cli_exit(_ENTRY) == Exit(0, "", "WARNING:gherkai_core.test_exits:按它的格式\n")


def test_cli_exit_fails_the_test_on_a_warning_a_real_process_would_show(monkeypatch, capsys):
    """三条途径上有输出时辅助不返回出口：说明逐条列出，至此取到的两条流写回测试进程（三条途径与 Ctrl-C 的各条用例都这样比）。"""
    _command(monkeypatch, _writes_then(_warn_runtime))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (_routes_failure(
        "cli_exit", f"警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）"), _BEFORE)


def test_cli_exit_does_not_count_warnings_the_default_filters_leave_out(monkeypatch):
    """真实进程的缺省过滤器不显示的（主模块之外的 DeprecationWarning，PendingDeprecationWarning，ResourceWarning）不算。"""
    _command(monkeypatch, _warn_deprecated)
    assert cli_exit(_ENTRY) == Exit(0, "", "")


def test_cli_exit_filters_warnings_with_the_default_filters_of_a_real_process(monkeypatch):
    """执行期间的警告过滤器与真实进程（不带 -W、PYTHONWARNINGS）的缺省过滤器逐项相同。"""
    show = "import warnings; print(warnings.filters)"
    _command(monkeypatch, lambda: print(warnings.filters))
    real = process_exit([sys.executable, "-c", show], env=worker_env())
    assert (real.code, real.err) == (0, "")
    assert cli_exit(_ENTRY) == Exit(0, real.out, "")


def test_cli_exit_fails_the_test_on_an_exception_left_unhandled_in_a_thread(monkeypatch, capsys):
    _command(monkeypatch, _writes_then(_thread, _raise_in_thread, "试验线程"))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (_routes_failure(
        "cli_exit", f"线程 试验线程 里没有处理的异常 ValueError: 线程里的错（出处 {__file__}:{_line_of(_raise_in_thread)}）"), _BEFORE)


def test_cli_exit_does_not_count_a_thread_that_ends_with_system_exit(monkeypatch):
    """线程以 SystemExit 结束时解释器缺省的钩子不显示，不算。"""
    _command(monkeypatch, lambda: _thread(lambda: sys.exit(3), "以退出结束的线程"))
    assert cli_exit(_ENTRY) == Exit(0, "", "")


def test_cli_exit_fails_the_test_on_an_unraisable_exception(monkeypatch, capsys):
    _command(monkeypatch, _writes_then(_drop_one))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (_routes_failure(
        "cli_exit", f"无处可抛的异常 RuntimeError: 析构时的错（Exception ignored in: {_RaisesOnDelete.__del__!r}；出处 "
                    f"{__file__}:{_line_of(_RaisesOnDelete.__del__)}）"), _BEFORE)


def test_cli_exit_lists_every_output_on_the_three_routes_in_order(monkeypatch, capsys):
    def body():
        _drop_one()
        _warn_runtime()
        _thread(_raise_in_thread, "试验线程")
        raise KeyError("最后抛出")

    _command(monkeypatch, _writes_then(body))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (_routes_failure(
        "cli_exit",
        f"无处可抛的异常 RuntimeError: 析构时的错（Exception ignored in: {_RaisesOnDelete.__del__!r}；出处 "
        f"{__file__}:{_line_of(_RaisesOnDelete.__del__)}）",
        f"警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）",
        f"线程 试验线程 里没有处理的异常 ValueError: 线程里的错（出处 {__file__}:{_line_of(_raise_in_thread)}）",
    ) + "\n入口随后抛出 KeyError: '最后抛出'。", _BEFORE)


def _end_with_interrupt():
    raise KeyboardInterrupt


def test_cli_exit_fails_the_test_when_ctrl_c_leaves_the_entry(monkeypatch, capsys):
    """KeyboardInterrupt 从入口抛出：辅助以 pytest.fail 让这一条用例失败，不中止整个测试会话；说明带至此的两条流，两条流也写回测试进程。"""
    _command(monkeypatch, _writes_then(_end_with_interrupt))
    assert (_failure(cli_exit, _ENTRY), capsys.readouterr()) == (_interrupt_failure("cli_exit", *_BEFORE), _BEFORE)


def _process_state() -> tuple:
    """这个测试进程里辅助会动到的东西：三个描述符指向的文件，三个标准流对象，`sys.argv`（命令行一类入口在执行期间设成真实进程的那一份），
    各 logger 上的处理器（辅助摘下又挂回测试框架的处理器，复原根 logger 的处理器）与根 logger 的级别，警告过滤器与显示警告的函数，线程里
    没有处理的异常与无处可抛的异常的两个钩子。"""
    def fd(n: int) -> tuple:
        st = os.fstat(n)
        return st.st_dev, st.st_ino

    return ((fd(0), fd(1), fd(2)), (sys.stdin, sys.stdout, sys.stderr), list(sys.argv),
            {lg.name: list(lg.handlers) for lg in _loggers() if lg.handlers}, logging.getLogger().level,
            list(warnings.filters), warnings.showwarning, threading.excepthook, sys.unraisablehook)


def _basic_config_then(ending):
    def body():
        logging.basicConfig(level=logging.INFO)
        print("写过标准输出")
        sys.stderr.write("写过标准错误\n")
        return ending()
    return body


def _end_with_key_error():
    raise KeyError("x")


_ENDINGS = {"returns": lambda: 0, "raises": _end_with_key_error, "exits": lambda: sys.exit(3), "warns": _warn_runtime,
            "interrupted": _end_with_interrupt}


@contextlib.contextmanager
def _a_process_state_of_its_own(tmp_path):
    """布置输入：执行之前把测试进程的描述符 0 接到一个单独的文件上，`sys.argv` 换成这条用例独有的一份。测试框架原先接在描述符 0 上的是
    空设备，辅助不给 stdin 时接上的也是空设备；命令行一类入口执行期间设下的 `sys.argv`，也可能恰与之前的用例执行同一条命令时留下的相同。
    这两项在 `_process_state` 里因此看不出复原了没有；换成独有的之后看得出来。块结束时都换回原来的。"""
    path = tmp_path / "descriptor-0"
    path.write_bytes(b"")
    saved, fd = os.dup(0), os.open(path, os.O_RDONLY)
    saved_argv = sys.argv
    try:
        os.dup2(fd, 0)
        sys.argv = ["执行之前的 argv", str(tmp_path)]
        yield
    finally:
        sys.argv = saved_argv
        os.dup2(saved, 0)
        os.close(saved)
        os.close(fd)


@pytest.mark.parametrize("stdin", [None, b"input\n"], ids=["no-stdin", "stdin"])
@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_cli_exit_restores_what_it_changed_however_the_command_ends(monkeypatch, tmp_path, ending, stdin):
    """命令调用过 basicConfig、写过两条流之后，以返回、抛出异常、SystemExit、写出警告（用例失败）、Ctrl-C（用例失败）结束，给与不给
    标准输入：执行之后三个描述符、三个标准流对象、`sys.argv`、根 logger 的处理器与级别（命令只动了根 logger）、测试框架挂在各 logger 上的
    处理器、警告过滤器与两个钩子都与执行之前相同。别的 logger 上命令留下的状态辅助不复原（见 `_exits.py` 模块头）。"""
    _command(monkeypatch, _basic_config_then(_ENDINGS[ending]))
    with _a_process_state_of_its_own(tmp_path):
        before = _process_state()
        try:
            cli_exit(_ENTRY, stdin=stdin)
        except (KeyError, pytest.fail.Exception):
            pass
        after = _process_state()
    assert after == before


@pytest.mark.parametrize("stdin", [None, b"input\n"], ids=["no-stdin", "stdin"])
@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_main_exit_restores_what_it_changed_however_the_main_ends(tmp_path, ending, stdin):
    """同上一条，入口是 `main(argv)` 形态的 main：执行之后进程的这些状态（含执行期间设成脚本路径与 argv 的 `sys.argv`）都与执行之前相同。"""
    with _a_process_state_of_its_own(tmp_path):
        before = _process_state()
        try:
            main_exit(_main_of(_basic_config_then(_ENDINGS[ending])), ["参数"], stdin=stdin)
        except (KeyError, pytest.fail.Exception):
            pass
        after = _process_state()
    assert after == before


def _overlapping(helper: str, first: str) -> str:
    """线程「先进入的一方」里的 first 还没有结束时，在当前线程里进入 helper，它抛出的那一句。"""
    return (f"{helper} 改的是整个测试进程的状态：线程 先进入的一方 里的 {first} 还没有结束，线程 {threading.current_thread().name} "
            "不能同时进入。改测试进程状态的各段在时间上不能交叠。")


def _nested(helper: str) -> str:
    """同一个线程里一次 cli_exit 还没有结束时，在它之中开始 helper 的一次执行，它抛出的那一句。"""
    return (f"{helper} 改的是整个测试进程的状态：这个线程（{threading.current_thread().name}）里的一次 cli_exit 还没有结束，它之中不能"
            "再开始一次执行。")


def _in_logging_block(body):
    with logging_without_test_handlers():
        return body()


def _enter_logging_block() -> None:
    with logging_without_test_handlers():
        pass


# 后进入的一方：各改测试进程状态的辅助各一次
_ENTERING = {"cli_exit": lambda: cli_exit(["--help"]), "main_exit": lambda: main_exit(_main_of(lambda: print("后进入的")), []),
             "lambda_exit": lambda: lambda_exit(print, "后进入的"), "call_exit": lambda: call_exit(print, "后进入的"),
             "logging_without_test_handlers": _enter_logging_block}


def _first_one(helper: str, monkeypatch):
    """先进入的一方怎样执行停住的 body，与它结束之后的结果：各执行入口是取回的出口，日志的块是 body 的返回值。"""
    if helper == "cli_exit":
        def run(body):
            _command(monkeypatch, body)
            return cli_exit(_ENTRY)
        return run, Exit(0, "先进入的输出\n放行之后\n", "")
    if helper == "main_exit":
        return (lambda body: main_exit(_main_of(body), [])), Exit(0, "先进入的输出\n放行之后\n", "")
    if helper == "lambda_exit":
        return lambda_exit, LambdaExit(0, ["先进入的输出", "放行之后"], [], [])
    if helper == "call_exit":
        return call_exit, CallExit(0, "先进入的输出\n放行之后\n", "")
    return _in_logging_block, 0


def _held_in_another_thread(run_first, then):
    """布置输入：线程「先进入的一方」里执行 `run_first(body)`，body 先写一行、停住；停着的这段时间在当前线程里调用 `then()`，之后放行
    body 再写一行。返回 (`then()` 的结果, `run_first(body)` 的结果)。"""
    entered, release, got = threading.Event(), threading.Event(), []

    def body():
        print("先进入的输出")
        entered.set()
        assert release.wait(10)
        print("放行之后")
        return 0

    first = threading.Thread(target=lambda: got.append(run_first(body)), name="先进入的一方")
    first.start()
    try:
        assert entered.wait(10)
        second = then()
    finally:
        release.set()
        first.join(10)
    return second, got[0]


@pytest.mark.parametrize("entering", list(_ENTERING))
@pytest.mark.parametrize("first", list(_ENTERING))
def test_a_helper_that_changes_the_process_refuses_to_start_while_another_thread_is_inside_one(monkeypatch, tmp_path, first,
                                                                                               entering):
    """另一个线程里的一次执行（或单独使用的日志的块）停在中途时进入：抛出 RuntimeError、不动任何状态，先进入的那一方照常结束、取回自己的
    整份出口，两方都结束之后进程的状态与之前相同。"""
    run_first, first_result = _first_one(first, monkeypatch)
    with _a_process_state_of_its_own(tmp_path):
        before = _process_state()
        got = _held_in_another_thread(run_first, lambda: outcome(_ENTERING[entering]))
        after = _process_state()
    assert (got, after) == ((Raised(RuntimeError, _overlapping(entering, first)), first_result), before)


@pytest.mark.parametrize("inner", ["cli_exit", "main_exit", "lambda_exit", "call_exit"])
def test_cli_exit_refuses_to_start_another_execution_inside_one_in_the_same_thread(monkeypatch, inner):
    """命令执行之中在同一个线程里再开始一次执行：同样抛出 RuntimeError，外面那一次照常取回出口。"""
    got = []
    _command(monkeypatch, _writes_then(lambda: got.append(outcome(_ENTERING[inner]))))
    assert (cli_exit(_ENTRY), got) == (Exit(0, *_BEFORE), [Raised(RuntimeError, _nested(inner))])


def test_logging_without_test_handlers_nests_with_an_execution_in_the_same_thread(monkeypatch):
    """同一个线程里日志的块与执行可以互相嵌套：块之中执行一次，执行之中再进入一个块，各自照常结束（执行之中 `written_so_far` 读的是这次
    执行），之后进程的状态与之前相同。"""
    seen = []

    def body():
        with logging_without_test_handlers():
            logging.getLogger("gherkai_core.test_exits").warning("执行之中的块里")
            seen.append(written_so_far())
        return 0

    _command(monkeypatch, body)
    before = _process_state()
    with logging_without_test_handlers():
        got = cli_exit(_ENTRY)
    assert (got, seen, _process_state()) == (Exit(0, "", "执行之中的块里\n"), [("", "执行之中的块里\n")], before)


def test_installed_as_sets_the_release_in_the_package_metadata_and_leaves_other_packages_alone(monkeypatch):
    """定下的发行版本在包元数据这一层生效：查 gherkai 得到它，为 None 时查 gherkai 抛出 PackageNotFoundError；查别的包仍是真实的版本。"""
    import importlib.metadata as metadata

    real_pytest = metadata.version("pytest")
    installed_as(monkeypatch, "1.5.0")
    assert (metadata.version("gherkai"), metadata.version("pytest")) == ("1.5.0", real_pytest)
    installed_as(monkeypatch, None)
    assert (outcome(metadata.version, "gherkai"), metadata.version("pytest")) == (
        Raised(metadata.PackageNotFoundError, "No package metadata was found for gherkai"), real_pytest)


def test_cli_exit_enters_the_real_main():
    """从真实的 main 进入：run 在命令行上给出云端后端时以退出码 2 结束、只在标准错误说一句。"""
    assert cli_exit(["run", "x.feature", "--backend", "cloud"]) == Exit(
        2, "", "gherkai run 只在本机执行，不支持云端后端（--backend 给出的是 cloud）：要在云端后端执行，请用 gherkai submit --backend cloud "
               "提交（按要提交到的后端给出 --prefix、--region 与 --profile），再用提交成功时给出的 status 命令查看进度。\n")


class _Layer(StreamLayer):
    """装在标准流之上的替身：名叫 routed 的线程写进 `routed`，其余写到底下的流。"""

    def __init__(self, base) -> None:
        self.base, self.routed = base, []

    def write(self, s: str) -> int:
        if threading.current_thread().name == "routed":
            self.routed.append(s)
            return len(s)
        return self.base.write(s)

    def __getattr__(self, name):
        return getattr(self.base, name)


def _writes_in_front_and_routed() -> int:
    print("前台写的")
    _thread(lambda: print("分流的"), "routed")
    return 0


def test_cli_exit_keeps_a_layer_put_on_a_stream_during_the_execution_and_points_it_back_afterwards(monkeypatch):
    """执行期间装在标准输出之上的替身：执行期间它照常分流，辅助结束时不撤下它，只把它底下的去向改回执行之前的流。"""
    layers = []

    def body():
        layers.append(_Layer(sys.stdout))
        sys.stdout = layers[-1]
        return _writes_in_front_and_routed()

    _command(monkeypatch, body)
    before = sys.stdout
    try:
        got = cli_exit(_ENTRY)
        [layer] = layers
        assert (got, sys.stdout, layer.base, layer.routed) == (Exit(0, "前台写的\n", ""), layer, before, ["分流的", "\n"])
    finally:
        sys.stdout = before


def test_cli_exit_keeps_a_layer_put_on_a_stream_before_the_execution_and_points_it_back_afterwards(monkeypatch):
    """执行之前已有的替身：执行期间它照常分流、它的底下是辅助的流（前台写的进了出口），辅助结束时它留着，底下改回执行之前的流。"""
    _command(monkeypatch, _writes_in_front_and_routed)
    before = sys.stdout
    layer = _Layer(before)
    sys.stdout = layer
    try:
        got = cli_exit(_ENTRY)
        assert (got, sys.stdout, layer.base, layer.routed) == (Exit(0, "前台写的\n", ""), layer, before, ["分流的", "\n"])
    finally:
        sys.stdout = before


def test_written_so_far_gives_what_the_command_has_written_without_taking_it(monkeypatch):
    """执行期间在布置的替身里调用：至此写出的两条流（标准输出的缓冲先冲出），执行结束时的出口里照样有它们。"""
    seen = []

    def body():
        print("第一行")
        sys.stderr.write("说明\n")
        os.write(2, b"fd2\n")
        seen.append(written_so_far())
        print("第二行")
        return 0

    _command(monkeypatch, body)
    assert (cli_exit(_ENTRY), seen) == (Exit(0, "第一行\n第二行\n", "说明\nfd2\n"), [("第一行\n", "说明\nfd2\n")])


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
def test_written_so_far_raises_when_a_stream_is_not_utf_8(monkeypatch, stream):
    """执行到某一步时读到的两条流同样按 UTF-8 严格解码。"""
    seen = []

    def body():
        subprocess.run([sys.executable, "-c", _NOT_UTF_8[stream]], check=True)
        seen.append(outcome(written_so_far))
        return 0

    _command(monkeypatch, body)
    assert (outcome(cli_exit, _ENTRY), seen) == (_UNDECODABLE, [_UNDECODABLE])


@pytest.mark.parametrize("where", ["outside-everything", "in-a-logging-block"])
def test_written_so_far_outside_an_execution_says_where_it_works(where):
    """不在执行期间（什么都没有进入，或只在单独使用的日志的块里）调用即抛出。"""
    call = written_so_far if where == "outside-everything" else lambda: _in_logging_block(written_so_far)
    assert outcome(call) == Raised(
        RuntimeError, "written_so_far 只在 cli_exit、main_exit、raised_exit、call_exit、logged_exit 或 lambda_exit 执行期间可用")


def test_logging_without_test_handlers_lets_records_reach_stderr_and_restores_the_handlers(capsys):
    """块里摘掉测试框架的日志处理器：没有处理器的 WARNING 由 lastResort 写到当时的标准错误；块之后各 logger 的处理器复原。"""
    before = _process_state()
    with logging_without_test_handlers():
        logging.getLogger("gherkai_core.test_exits").warning("块里的记录")
        logging.basicConfig()
    assert (capsys.readouterr(), _process_state()) == (("", "块里的记录\n"), before)


def test_cli_exit_puts_what_a_background_stand_in_writes_before_reporting_into_the_stderr_of_submit(tmp_path, monkeypatch,
                                                                                                    inline_children):
    """本机 submit 经 cli_exit 执行，后台推进进程是线程替身（`_inline_children`）：它在回报之前经标准输出与标准错误写的字都进 submit 的
    标准错误（真实进程里它的两条流都接在那里），submit 的标准输出只有它自己写的。替身随后在回报之前崩溃：回溯同样写进 submit 的标准
    错误，退出码 1，submit 读到回报管道的文件结束。"""
    from test_backend_cloud import _write_feature
    from test_main import _fake_locator

    def before_child(child):
        print("回报之前写到标准输出的")
        sys.stderr.write("回报之前写到标准错误的\n")
        raise RuntimeError("回报之前崩溃")

    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    inline_children.before_child = before_child
    inline_children.expect_crash_before_report()
    reports = tmp_path / "reports"
    got = cli_exit(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
    inline_children.settle()
    child = inline_children.only()
    error = child.expect_error(RuntimeError)
    assert (got, Raised(type(error), str(error)), child.returncode) == (
        Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n回报之前写到标准输出的\n回报之前写到标准错误的\n"
             + child.traceback_text() + _ADVANCER_EXITED.format(reports=reports.resolve())), Raised(RuntimeError, "回报之前崩溃"), 1)


def test_the_background_stand_in_refuses_a_process_started_before_its_report(tmp_path, monkeypatch):
    """后台进程线程在改接输出之前起进程（os.system）：共用的起进程记录拒绝它（`InlineChildren.refuse_before_report`），这个线程以
    SpawnRefused 结束、回溯写进 submit 的标准错误，进程没有起；被拒绝的那一次记在记录里，块结束时用例失败。submit 读到回报管道的
    文件结束，以 2 结束。"""
    import tempfile

    from _inline_children import InlineChildren
    from test_backend_cloud import _write_feature
    from test_main import _fake_locator

    marker = tmp_path / "started"
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    children = InlineChildren(monkeypatch)
    children.before_child = lambda child: os.system(f"touch {shlex.quote(str(marker))}")
    reports = tmp_path / "reports"
    box: dict = {}

    def body():
        with spawns(refuse=children.refuse_before_report) as spawned:
            box["got"] = cli_exit(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
            children.settle()
            box["spawned"] = list(spawned)

    try:
        message = _failure(body)
    finally:
        children.close()
    child = children.only()
    error = child.expect_error(SpawnRefused)
    command = f"touch {shlex.quote(str(marker))}"
    # 后台推进进程那一次起进程的回报描述符号与继承来的环境每次不同，按要素比：只取途径、可执行文件、去掉描述符号的参数与工作目录
    spawned = [(sp.via, sp.executable, sp.args[:6], sp.cwd) for sp in box["spawned"]]
    assert (box["got"], Raised(type(error), str(error)), child.returncode, spawned, message, marker.exists()) == (
        Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + child.traceback_text()
             + _ADVANCER_EXITED.format(reports=reports.resolve())),
        Raised(SpawnRefused, "后台进程 _reconcile 改接输出之前起了进程"), 1,
        [("popen", sys.executable, [sys.executable, "-P", "-m", "gherkai_cli", "_reconcile", "--report-fd"], None),
         ("system", None, [command], None)],
        f"spawns 拒绝了起进程：\n- 后台进程 _reconcile 改接输出之前起了进程（system：{[command]}）", False)


@pytest.mark.parametrize("returned", [0, 3])
def test_the_background_stand_in_gives_the_exit_code_the_production_entry_returns(tmp_path, monkeypatch, inline_children, returned):
    """线程替身执行生产的入口 `_cmd_reconcile`：入口进门恢复三个终止信号的缺省处置（记在替身上，不改测试进程的处置）、读到交来的输入、
    交给主体；主体换成直接返回 returned 而不回报的函数，入口返回它，替身交回的退出码与它相同。submit 读到回报管道的文件结束，以 2 结束。"""
    import signal

    from test_backend_cloud import _write_feature
    from test_main import _fake_locator

    handed: list = []

    def body(inp, *, report_fd, input_fd):
        handed.append((type(inp).__name__, input_fd))
        return returned

    _fake_locator(monkeypatch, available=("novaact", "midscene"))
    monkeypatch.setattr(cli_main, "_advance_submitted", body)
    reports = tmp_path / "reports"
    got = cli_exit(["submit", str(_write_feature(tmp_path)), "--report-dir", str(reports)])
    inline_children.settle()
    child = inline_children.only()
    assert (got, child.returncode, child.signal_calls, handed) == (
        Exit(2, "", "plan: 1 job(s)  (default_engine=novaact)\n" + _ADVANCER_EXITED.format(reports=reports.resolve())), returned,
        [(signal.SIGTERM, signal.SIG_DFL), (signal.SIGHUP, signal.SIG_DFL), (signal.SIGINT, signal.SIG_DFL)],
        [("AdvancerInput", 0)])


def test_the_background_stand_in_fails_the_case_on_a_watch_setting_the_daemon_does_not_take(tmp_path, monkeypatch, capsys,
                                                                                            inline_children):
    """云端 submit 带 --expose-local 经 cli_exit 执行，用例给守护进程的设置里有一个写错的键（clokc）：替身在起后台进程之前让用例失败，
    说明点名那个键与可以给的几个；没有起后台进程，也没有起隧道。"""
    from test_backend_cloud import ORIGIN, _cloud_submit_argv, _install_fake_tunnel, _patch_cloud_handles

    _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    inline_children.watch_kwargs = {"poll_interval_s": 0.05, "clokc": None}
    message = _failure(cli_exit, _cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    capsys.readouterr()
    assert (message, inline_children.children, service.starts) == (
        "watch_kwargs 里的 'clokc' 不是 hold_tunnel_for_cloud_run 带缺省值的仅限关键字参数，守护进程不会收到它（可以给的：clock、"
        "open_store、poll_interval_s、sleep）", [], [])


# ── 命令行：与真实的命令行子进程对照 ─────────────────────────────────────────

_REAL_USE_COLOR, _REAL_OUTPUT_WIDTH = textui.use_color, textui.output_width
_REAL_QUERY_CAPABILITIES = compose.query_capabilities  # 收集期取到的真实现：conftest 的 autouse 替身在用例执行时才装上


@pytest.fixture
def as_a_process(monkeypatch, tmp_path):
    """对照用例的环境：本模块与 conftest 在测试进程里装的替身撤回成真实的实现（颜色与宽度的判断、问 worker 的能力自述），工作目录与
    本机时区固定。返回 `(argv) -> (真实子进程的出口, cli_exit 的出口)`：子进程是同一个解释器的 `-m gherkai_cli`，环境变量是那一刻测试
    进程里的整份，两者都从空设备读标准输入。"""
    import time

    monkeypatch.setattr(textui, "use_color", _REAL_USE_COLOR)
    monkeypatch.setattr(textui, "output_width", _REAL_OUTPUT_WIDTH)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    monkeypatch.chdir(tmp_path)
    zone = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Shanghai"
    time.tzset()

    def both(argv: list[str]) -> tuple[Exit, Exit]:
        real = process_exit([sys.executable, "-m", "gherkai_cli", *argv], env=dict(os.environ), cwd=tmp_path)
        return Exit(*real), cli_exit(argv)

    try:
        yield both
    finally:
        if zone is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = zone
        time.tzset()


_COMPARE_WORKER = r'''
import json, sys
engine, flag = sys.argv[1], sys.argv[-1]
if flag == "--capabilities":
    print(json.dumps({"schema_version": %(protocol)d, "engine": engine, "min_grace_s": 31,
                      "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
                      "deterministic_steps": [{"pattern": "^打开首页$", "description": "打开首页", "example": "When 打开首页"}],
                      "model_id": "model-" + engine, "session_warmup": True}))
elif flag == "--match-steps":
    items = json.load(sys.stdin)
    print(json.dumps([{"pattern": "^打开首页$", "description": "打开首页"} if item.get("text") == "打开首页" else None
                      for item in items]))
else:
    sys.exit(1)
'''


@pytest.fixture
def fake_workers(tmp_path, monkeypatch):
    """两个引擎都经 `GHERKAI_WORKER_<引擎>_CMD` 指向同一个假 worker（能力自述合约定，匹配查询对「打开首页」答命中）。"""
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    script = tmp_path / "fake_worker.py"
    script.write_text(_COMPARE_WORKER % {"protocol": WORKER_PROTOCOL_VERSION}, encoding="utf-8")
    for engine in ("novaact", "midscene"):
        monkeypatch.setenv(f"GHERKAI_WORKER_{engine.upper()}_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {engine}")
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine.upper()}_CWD", raising=False)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)


def _seeded_runs(tmp_path) -> tuple:
    """本机报告目录里的两个 run：一个由假 schedule 真实执行一次 run 落下、读得出（passed）；一个是它的副本，运行状态记录读不出。
    建 run 时的墙钟、随机串与发行版本在建完之后撤回。返回 (报告目录, 读得出的 run, 读不出的 run)。"""
    import shutil

    from test_definition_schema import _fixed_clock_and_tokens, _seed_local_run

    from _fake_worker import fake_query_capabilities

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(compose, "query_capabilities", fake_query_capabilities)   # 建 run 时不问真实的 worker
        _fixed_clock_and_tokens(mp)
        reports, readable = _seed_local_run(tmp_path, mp)
    unreadable = "20300101T000001Z-bbbbbb"
    shutil.copytree(reports / readable, reports / unreadable)
    (reports / unreadable / "run_state.json").write_text("{broken", encoding="utf-8")
    return reports, readable, unreadable


def _same(pair: tuple) -> Exit:
    """两种取法逐项相同（退出码、整个标准输出、整个标准错误）；返回真实子进程的那一份。"""
    real, inside = pair
    assert inside == real
    return real


def test_cli_exit_matches_a_real_cli_process_on_help(as_a_process):
    real = _same(as_a_process(["--help"]))
    assert real.code == 0 and real.out.startswith("usage: gherkai")


@pytest.mark.real_filesystem
@pytest.mark.parametrize("which", ["readable", "unreadable"])
@pytest.mark.parametrize("view", [["status"], ["status", "--json"], ["explain"], ["explain", "--json"]])
def test_cli_exit_matches_a_real_cli_process_on_status_and_explain(as_a_process, tmp_path, view, which):
    """本机报告目录上的 status 与 explain：一个读得出的 run，一个运行状态记录读不出的 run。"""
    reports, readable, unreadable = _seeded_runs(tmp_path)
    run_id = readable if which == "readable" else unreadable
    _same(as_a_process([view[0], run_id, *view[1:], "--report-dir", str(reports)]))


@pytest.mark.real_filesystem
@pytest.mark.parametrize("argv", [["list-runs"], ["list-runs", "--json"], ["settle-runs"], ["settle-runs", "--json"]])
def test_cli_exit_matches_a_real_cli_process_on_list_runs_and_settle_runs(as_a_process, tmp_path, argv):
    reports, _readable, _unreadable = _seeded_runs(tmp_path)
    _same(as_a_process([*argv, "--report-dir", str(reports)]))


@pytest.mark.real_filesystem
@pytest.mark.parametrize("argv", [["doctor", "--backend", "local", "--json"], ["list-engines", "--json"]])
def test_cli_exit_matches_a_real_cli_process_on_doctor_and_list_engines(as_a_process, fake_workers, tmp_path, argv):
    _same(as_a_process([*argv, *(["--report-dir", str(tmp_path / "reports")] if argv[0] == "doctor" else [])]))


@pytest.mark.real_filesystem
def test_cli_exit_matches_a_real_cli_process_on_plan(as_a_process, fake_workers, tmp_path):
    feature = tmp_path / "demo.feature"
    feature.write_text("Feature: 演示\n  Scenario: 首页\n    When 打开首页\n    Then 看到标题\n", encoding="utf-8")
    _same(as_a_process(["plan", str(feature)]))


@pytest.mark.parametrize("argv, error", [
    (["list-runs", "--no-such-option"], r"gherkai: error: unrecognized arguments: --no-such-option"),
    (["no-such-command"], r"gherkai: error: argument \{[^}]*\}: invalid choice: 'no-such-command' \(choose from [^)]*\)"),
], ids=["unknown-option", "unknown-command"])
def test_cli_exit_matches_a_real_cli_process_on_what_argparse_rejects(as_a_process, argv, error):
    """argparse 拒绝的命令行（不存在的选项、不存在的子命令）：两种取法都以 2 结束，标准错误是用法与那一句报错。用法与可选的子命令随子命令的
    增减而变，按要素比。"""
    real = _same(as_a_process(argv))
    assert typed(real) == Exit(2, "", matching_text(r"usage: gherkai (?s:.*)\n" + error + r"\n"))


@pytest.mark.real_filesystem
def test_cli_exit_matches_a_real_cli_process_on_a_run_that_is_not_in_the_report_dir(as_a_process, tmp_path):
    """本机报告目录上查看一个不存在的 run。"""
    reports = tmp_path / "reports"
    reports.mkdir()
    real = _same(as_a_process(["status", "20300101T000000Z-ffffff", "--report-dir", str(reports)]))
    assert real == Exit(2, "", "未找到 run：20300101T000000Z-ffffff（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）\n")


# ── 公开函数与 Lambda ────────────────────────────────────────────────────────

class _Narrower(ValueError):
    pass


def _raise(exc):
    raise exc


def test_outcome_gives_the_value_or_the_exact_exception_and_its_sentence():
    assert outcome(lambda a, b=1: a + b, 2, b=3) == 5
    assert outcome(_raise, ValueError("协议版本 2.0 不是整数")) == Raised(ValueError, "协议版本 2.0 不是整数")
    assert outcome(_raise, _Narrower("同一句")) != Raised(ValueError, "同一句")  # 子类不算同一种异常
    with pytest.raises(KeyboardInterrupt):
        outcome(_raise, KeyboardInterrupt())


def test_lambda_exit_keeps_every_line_of_both_streams_and_the_return_value():
    """标准输出与标准错误的每一行都留下（含空行），只按 \\n 切行（\\r 与 U+2028 不切）；调用之前的输出不计入。"""
    def handler(event, context):
        print(f"skip: run {event['run_id']} 读不出")
        print("")
        print("第三行\r仍是第三行\u2028也是")
        print("告警", file=sys.stderr)
        return {"ok": True, "runs": [event["run_id"]]}

    print("准备阶段")
    assert lambda_exit(handler, {"run_id": "run-1"}, None) == LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["skip: run run-1 读不出", "", "第三行\r仍是第三行\u2028也是"], ["告警"], [])


def test_lambda_exit_records_a_raised_exception_and_the_lines_before_it():
    def handler(event, context):
        print("开始")
        raise RuntimeError("这条记录处理失败")

    assert lambda_exit(handler, {}, None) == LambdaExit(Raised(RuntimeError, "这条记录处理失败"), ["开始"], [], [])


def test_lambda_exit_lets_other_base_exceptions_through_and_writes_the_streams_back(capsys):
    """Ctrl-C 以外的 BaseException（这里是 SystemExit）照常抛出，不记为 `Raised`；至此取到的两条流写回测试进程。"""
    with pytest.raises(SystemExit) as raised:
        lambda_exit(_writes_then(sys.exit, 3))
    assert (raised.value.code, capsys.readouterr()) == (3, _BEFORE)


def test_lambda_exit_records_every_log_record_that_reaches_the_root_logger(monkeypatch):
    """到达根 logger 的每一条记录按要素记下（级别、消息、异常），不设级别门槛：自己设了 INFO 的 logger 的 INFO 记录同样记下；级别取
    根 logger 的 logger 上的 INFO 不产生记录。"""
    verbose = logging.getLogger("gherkai_core.test_exits.verbose")
    monkeypatch.setattr(verbose, "level", logging.INFO)

    def handler(event, context):
        log = logging.getLogger("gherkai_core.test_exits")
        log.info("不产生")
        verbose.info("自己设了 INFO")
        try:
            raise OSError("拒绝访问")
        except OSError:
            log.warning("报告没有生成：run=%s", "run-1", exc_info=True)
        log.error("第二条")
        return None

    assert lambda_exit(handler, {}, None) == LambdaExit(None, [], [], [
        Logged("INFO", "自己设了 INFO", None), Logged("WARNING", "报告没有生成：run=run-1", Raised(OSError, "拒绝访问")),
        Logged("ERROR", "第二条", None)])


def test_lambda_exit_lets_records_without_a_handler_reach_stderr_as_the_lambda_runtime_does(monkeypatch):
    """Lambda 的运行时在根 logger 上挂着处理器，向上传播的记录都到达它、不写到标准错误；不向上传播、自己又没有处理器的 logger 的
    WARNING 由 lastResort 写到标准错误（只写消息），不进日志，测试框架在用例开始之前给它挂上的处理器执行期间摘下；链上有处理器的 logger
    不写。"""
    with_handler = logging.getLogger("test_exits.with_handler")
    monkeypatch.setattr(with_handler, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(with_handler, "propagate", False)
    not_propagating = logging.getLogger("test_exits.not_propagating")
    monkeypatch.setattr(not_propagating, "propagate", False)

    def handler():
        logging.getLogger("gherkai_core.test_exits").warning("到达根的")
        with_handler.warning("也不写")
        not_propagating.warning("不向上传播的写到标准错误")
        _NOT_PROPAGATING_SINCE_IMPORT.warning("导入时就不向上传播的也写")

    assert _NOT_PROPAGATING_SINCE_IMPORT.handlers   # 布置的前提：测试框架已给它挂上处理器
    assert lambda_exit(handler) == LambdaExit(None, [], ["不向上传播的写到标准错误", "导入时就不向上传播的也写"],
                                              [Logged("WARNING", "到达根的", None)])


def test_lambda_exit_writes_no_record_to_stderr_without_a_logging_configuration():
    """根上挂着运行时的处理器：没有处理器时由 lastResort 写到标准错误的那一条规则对向上传播的记录不起作用，记录只进日志。"""
    def handler():
        logging.getLogger("gherkai_core.test_exits").warning("没有配置时")

    assert lambda_exit(handler) == LambdaExit(None, [], [], [Logged("WARNING", "没有配置时", None)])


def test_lambda_exit_writes_no_record_to_stderr_after_basic_config():
    """basicConfig 见根上已有处理器、什么也不加，之后的记录照样只进日志。"""
    def handler():
        logging.basicConfig()
        logging.getLogger("gherkai_core.test_exits").warning("basicConfig 之后")

    assert lambda_exit(handler) == LambdaExit(None, [], [], [Logged("WARNING", "basicConfig 之后", None)])


def test_lambda_exit_takes_bytes_written_straight_to_descriptors_1_and_2():
    def handler():
        os.write(1, "直接写描述符 1\n".encode())
        os.write(2, "直接写描述符 2\n".encode())

    assert lambda_exit(handler) == LambdaExit(None, ["直接写描述符 1"], ["直接写描述符 2"], [])


def test_lambda_exit_takes_what_a_child_process_writes_to_the_inherited_descriptors():
    def handler():
        return subprocess.run([sys.executable, "-c", _CHILD_WRITES], check=True).returncode

    assert lambda_exit(handler) == LambdaExit(0, ["子进程的输出"], ["子进程的说明"], [])


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
def test_lambda_exit_raises_when_a_stream_is_not_utf_8(stream):
    """两条流都按 UTF-8 严格解码：子进程写出的不是 UTF-8 的字节使辅助抛出解码错误，不替换成别的字符。"""
    assert outcome(lambda_exit, lambda: subprocess.run([sys.executable, "-c", _NOT_UTF_8[stream]], check=True)) == _UNDECODABLE


def test_lambda_exit_stdout_raises_on_a_character_it_cannot_write():
    """标准输出遇到不成对的代理项抛出编码错误，handler 以这个异常结束，不写成问号。"""
    assert lambda_exit(print, "名字 \udcff") == LambdaExit(
        Raised(UnicodeEncodeError, "'utf-8' codec can't encode character '\\udcff' in position 3: surrogates not allowed"), [], [], [])


def test_lambda_exit_stderr_writes_a_character_it_cannot_write_as_a_backslash_escape():
    def to_stderr(text):
        print(text, file=sys.stderr)

    assert lambda_exit(to_stderr, "名字 \udcff") == LambdaExit(None, [], ["名字 \\udcff"], [])


def test_lambda_exit_fails_the_test_on_a_warning_a_real_process_would_show(capsys):
    assert (_failure(lambda_exit, _writes_then(_warn_runtime)), capsys.readouterr()) == (_routes_failure(
        "lambda_exit", f"警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）"), _BEFORE)


def test_lambda_exit_fails_the_test_on_an_exception_left_unhandled_in_a_thread(capsys):
    assert (_failure(lambda_exit, _writes_then(_thread, _raise_in_thread, "试验线程")), capsys.readouterr()) == (_routes_failure(
        "lambda_exit", f"线程 试验线程 里没有处理的异常 ValueError: 线程里的错（出处 {__file__}:{_line_of(_raise_in_thread)}）"), _BEFORE)


def test_lambda_exit_fails_the_test_on_an_unraisable_exception(capsys):
    assert (_failure(lambda_exit, _writes_then(_drop_one)), capsys.readouterr()) == (_routes_failure(
        "lambda_exit", f"无处可抛的异常 RuntimeError: 析构时的错（Exception ignored in: {_RaisesOnDelete.__del__!r}；出处 "
                       f"{__file__}:{_line_of(_RaisesOnDelete.__del__)}）"), _BEFORE)


def test_lambda_exit_does_not_count_warnings_the_default_filters_leave_out():
    assert lambda_exit(_warn_deprecated) == LambdaExit(None, [], [], [])


def test_lambda_exit_fails_the_test_when_ctrl_c_leaves_the_handler(capsys):
    assert (_failure(lambda_exit, _writes_then(_end_with_interrupt)), capsys.readouterr()) == (
        _interrupt_failure("lambda_exit", *_BEFORE), _BEFORE)


@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_lambda_exit_restores_what_it_changed_however_the_handler_ends(tmp_path, ending):
    with _a_process_state_of_its_own(tmp_path):
        before = _process_state()
        try:
            lambda_exit(_basic_config_then(_ENDINGS[ending]))
        except (SystemExit, pytest.fail.Exception):
            pass
        after = _process_state()
    assert after == before


# ── 函数入口 ──────────────────────────────────────────────────────────────────

def test_call_exit_takes_the_value_and_both_whole_streams_of_this_call_only():
    """返回值、整个标准输出与整个标准错误各自取回，两条流是整份文字、不切行；调用之前写出的不计入；沿 logger 链找不到处理器的 WARNING
    照真实进程的缺省规则写到标准错误，不另记。"""
    def fn(a, *, b):
        print("第一行")
        print("")
        sys.stderr.write("说明一\n说明二")
        logging.getLogger("gherkai_core.test_exits").warning("重试第 %d 次", 1)
        print("末行没有换行", end="")
        return a + b

    print("准备阶段的输出")
    sys.stderr.write("准备阶段的说明\n")
    assert call_exit(fn, 1, b=2) == CallExit(3, "第一行\n\n末行没有换行", "说明一\n说明二重试第 1 次\n")


def test_call_exit_records_an_exception_as_raised_with_its_error_and_keeps_what_was_written_before_it():
    error = KeyError("x")

    def fn():
        print("抛出之前")
        sys.stderr.write("说明\n")
        raise error

    got = call_exit(fn)
    assert (got, got.value.error is error) == (CallExit(Raised(KeyError, "'x'"), "抛出之前\n", "说明\n"), True)


def test_call_exit_lets_system_exit_through_without_turning_it_into_an_exit_code(capsys):
    """SystemExit 不折成退出码（那是命令行入口的规则），与别的不是 Exception 的 BaseException 一样照常抛出；至此的两条流写回测试进程。"""
    def run():
        try:
            call_exit(_writes_then(sys.exit, 3))
        except SystemExit as exc:
            return exc.code
        return None

    assert (run(), capsys.readouterr()) == (3, _BEFORE)


def test_call_exit_fails_the_test_on_every_output_on_the_three_routes_in_order(capsys):
    def fn():
        _drop_one()
        _warn_runtime()
        _thread(_raise_in_thread, "试验线程")
        return 0

    assert (_failure(call_exit, _writes_then(fn)), capsys.readouterr()) == (_routes_failure(
        "call_exit",
        f"无处可抛的异常 RuntimeError: 析构时的错（Exception ignored in: {_RaisesOnDelete.__del__!r}；出处 "
        f"{__file__}:{_line_of(_RaisesOnDelete.__del__)}）",
        f"警告 RuntimeWarning: 相反的提示（出处 {__file__}:{_line_of(_warn_runtime)}）",
        f"线程 试验线程 里没有处理的异常 ValueError: 线程里的错（出处 {__file__}:{_line_of(_raise_in_thread)}）",
    ), _BEFORE)


def test_call_exit_fails_the_test_when_ctrl_c_leaves_the_function(capsys):
    assert (_failure(call_exit, _writes_then(_end_with_interrupt)), capsys.readouterr()) == (
        _interrupt_failure("call_exit", *_BEFORE), _BEFORE)


@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_call_exit_restores_what_it_changed_however_the_function_ends(tmp_path, ending):
    with _a_process_state_of_its_own(tmp_path):
        before = _process_state()
        try:
            call_exit(_basic_config_then(_ENDINGS[ending]))
        except (SystemExit, pytest.fail.Exception):
            pass
        after = _process_state()
    assert after == before


def _to_stderr(text: str) -> None:
    """布置输入：往写的那一刻的标准错误写一行。"""
    print(text, file=sys.stderr)


_UNENCODABLE = Raised(UnicodeEncodeError, "'utf-8' codec can't encode character '\\udcff' in position 3: surrogates not allowed")


def _lines_then_a_name(write):
    """布置输入：先往两条流各写一行，再用 write 写一个带不成对代理项的名字。"""
    def body():
        print("之前")
        _to_stderr("说明")
        write("名字 \udcff")
    return body


@pytest.mark.parametrize("call, expected", [
    (lambda: call_exit(_lines_then_a_name(print)), (CallExit(_UNENCODABLE, "之前\n", "说明\n"), ("", ""))),
    (lambda: call_exit(_lines_then_a_name(_to_stderr)), (CallExit(None, "之前\n", "说明\n名字 \\udcff\n"), ("", ""))),
    (lambda: outcome(main_exit, _main_of(_lines_then_a_name(print)), []), (_UNENCODABLE, ("之前\n", "说明\n"))),
    (lambda: main_exit(_main_of(_lines_then_a_name(_to_stderr)), []), (Exit(0, "之前\n", "说明\n名字 \\udcff\n"), ("", ""))),
], ids=["call-exit-stdout", "call-exit-stderr", "main-exit-stdout", "main-exit-stderr"])
def test_call_exit_and_main_exit_raise_on_stdout_and_escape_on_stderr_a_character_they_cannot_write(capsys, call, expected):
    """函数入口与 main 入口的两条流同命令行入口：标准输出遇到不成对的代理项抛出编码错误（call_exit 把它记为 `Raised`，main_exit 照常
    抛出、至此取到的两条流写回测试进程），标准错误写成反斜杠转义。"""
    assert (call(), capsys.readouterr()) == expected


@pytest.mark.parametrize("call, expected", [
    (lambda: call_exit("print"), "call_exit 的第一个参数须是可调用的函数，给出的是 'print'"),
    (lambda: main_exit("main", []), "main_exit 的入口须是可调用的 main 函数，给出的是 'main'"),
    (lambda: main_exit(len, []), "main_exit 的入口须是定义在某个脚本文件里的 main 函数（执行期间 sys.argv[0] 是那个文件），"
                                 "<built-in function len> 取不到所在的文件"),
], ids=["call-exit-not-callable", "main-exit-not-callable", "main-exit-not-in-a-file"])
def test_a_function_entry_refuses_what_it_cannot_call_as_its_entry(call, expected):
    assert outcome(call) == Raised(TypeError, expected)


def _tool_main(argv: list[str]) -> object:
    """布置输入：一个仓库 `tools/` 下脚本形态的 main：argparse 读参数，读标准输入、两条流各写一行，按 --end 以返回整数、返回文字或
    SystemExit 结束。"""
    import argparse

    parser = argparse.ArgumentParser(prog="tool.py")
    parser.add_argument("--end", choices=["0", "3", "text", "exit-4"], required=True)
    ns = parser.parse_args(argv)
    print(f"读到 {sys.stdin.read()!r}")
    sys.stderr.write("说明\n")
    if ns.end == "text":
        return "没有完成"
    if ns.end == "exit-4":
        raise SystemExit(4)
    return int(ns.end)


@pytest.mark.parametrize("argv, stdin, expected", [
    (["--end", "0"], None, Exit(0, "读到 ''\n", "说明\n")),
    (["--end", "3"], "输入\n第二行".encode(), Exit(3, "读到 '输入\\n第二行'\n", "说明\n")),
    (["--end", "text"], None, Exit(1, "读到 ''\n", "说明\n没有完成\n")),
    (["--end", "exit-4"], None, Exit(4, "读到 ''\n", "说明\n")),
    (["--bad"], None, Exit(2, "", "usage: tool.py [-h] --end {0,3,text,exit-4}\ntool.py: error: the following arguments are required: "
                                  "--end\n")),
], ids=["returns-0", "returns-3-with-stdin", "returns-text", "system-exit", "argparse-error"])
def test_main_exit_turns_what_the_main_ends_with_into_the_exit_of_a_real_process(argv, stdin, expected):
    """返回值与 SystemExit 按 `sys.exit(main(argv))` 的规则折成退出码：整数原样，文字写到标准错误、退出码 1，argparse 报错以 2 结束；
    给了 stdin 时 main 从标准输入读到这些字节。"""
    assert main_exit(_tool_main, argv, stdin=stdin) == expected


def _script_main_without_a_prog(argv: list[str]) -> int:
    """布置输入：一个不给 prog 的脚本形态的 main（argparse 取 `sys.argv[0]` 的文件名作程序名），要一个位置参数，读到之后写出 `sys.argv`
    除去第一项的部分。"""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("results")
    parser.parse_args(argv)
    print(sys.argv[1:])
    return 0


@pytest.mark.parametrize("argv, expected", [
    ([], Exit(2, "", "usage: test_exits.py [-h] results\ntest_exits.py: error: the following arguments are required: results\n")),
    (["results.jsonl"], Exit(0, "['results.jsonl']\n", "")),
], ids=["argparse-error-names-the-script", "sys-argv-holds-the-arguments"])
def test_main_exit_gives_the_main_the_sys_argv_of_a_real_process(argv, expected):
    """执行期间 `sys.argv` 是 main 所在的脚本文件与 argv：不给 prog 的 argparse 在用法与报错里写的程序名是脚本的文件名，与真实进程
    `python test_exits.py …` 相同。"""
    assert main_exit(_script_main_without_a_prog, argv) == expected


def _tool_main_without_parameters() -> object:
    """布置输入：不带参数、自己读 `sys.argv` 的入口（Nova Act worker 的 `run_scope.main` 是这种形态）：先写出 `sys.argv[1:]`，再照
    `_tool_main` 读参数与标准输入、按 --end 结束。"""
    print(sys.argv[1:])
    return _tool_main(sys.argv[1:])


@pytest.mark.parametrize("argv, stdin, expected", [
    (["--end", "0"], None, Exit(0, "['--end', '0']\n读到 ''\n", "说明\n")),
    (["--end", "3"], "输入\n第二行".encode(), Exit(3, "['--end', '3']\n读到 '输入\\n第二行'\n", "说明\n")),
    (["--end", "text"], None, Exit(1, "['--end', 'text']\n读到 ''\n", "说明\n没有完成\n")),
    (["--end", "exit-4"], None, Exit(4, "['--end', 'exit-4']\n读到 ''\n", "说明\n")),
    (["--bad"], None, Exit(2, "['--bad']\n", "usage: tool.py [-h] --end {0,3,text,exit-4}\ntool.py: error: the following arguments "
                                             "are required: --end\n")),
], ids=["returns-0", "returns-3-with-stdin", "returns-text", "system-exit", "argparse-error"])
def test_main_exit_calls_an_entry_without_parameters_with_the_argv_in_sys_argv(argv, stdin, expected):
    """不带参数的入口由 `main()` 进入：它读到的 `sys.argv[1:]` 就是给出的 argv，标准输入、返回值与 SystemExit 的折算与 `main(argv)`
    形态的入口相同（同一组输入见 `test_main_exit_turns_what_the_main_ends_with_into_the_exit_of_a_real_process`）。"""
    assert main_exit(_tool_main_without_parameters, argv, stdin=stdin) == expected


def _argv_given(*args: object, **kwargs: object) -> int:
    """布置输入：写出收到的位置参数与关键字参数，以 0 结束。"""
    print(args, kwargs)
    return 0


def _keyword_only_main(*, verbose: bool = False) -> int:
    """布置输入：只有仅限关键字的参数的入口：写出 `sys.argv[1:]` 与 verbose。"""
    print(sys.argv[1:], verbose)
    return 0


def _keywords_main(**options: object) -> int:
    """布置输入：只收 `**kwargs` 的入口：写出 `sys.argv[1:]` 与收到的关键字参数。"""
    print(sys.argv[1:], options)
    return 0


def _defaulted_argv_main(argv: list[str] | None = None) -> int:
    """布置输入：`tools/` 下常见的 `main(argv=None)`：写出收到的 argv。"""
    print(argv)
    return 0


def _unreadable_signature_main(*args: object) -> int:
    """布置输入：签名取不到的入口（`__signature__` 是一个不是签名的对象，`inspect.signature` 抛出 TypeError）：写出收到的位置参数。"""
    print(args)
    return 0


_unreadable_signature_main.__signature__ = object()


@pytest.mark.parametrize("main, expected", [
    (_argv_given, Exit(0, "(['a', 'b'],) {}\n", "")),
    (_defaulted_argv_main, Exit(0, "['a', 'b']\n", "")),
    (_keyword_only_main, Exit(0, "['a', 'b'] False\n", "")),
    (_keywords_main, Exit(0, "['a', 'b'] {}\n", "")),
    (_unreadable_signature_main, Exit(0, "(['a', 'b'],)\n", "")),
], ids=["star-args-is-given-argv", "defaulted-argv-is-given-argv", "keyword-only-is-called-without-arguments",
        "star-star-kwargs-is-called-without-arguments", "unreadable-signature-is-given-argv"])
def test_main_exit_calls_the_entry_with_or_without_argv_by_its_signature(main, expected):
    """收位置参数的入口（`*args`、带缺省值的 argv）收到 argv 的列表；不收的（只有仅限关键字的参数、只有 `**kwargs`）不带参数调用，从
    `sys.argv` 读；取不到签名的按收处理。"""
    assert main_exit(main, ["a", "b"]) == expected


# ── 抛出的异常与它的本体 ──────────────────────────────────────────────────────

class _WithField(Exception):
    def __init__(self, what: str) -> None:
        super().__init__(f"读不出 {what}")
        self.what = what


def _raise_from(exc, cause):
    raise exc from cause


def test_raised_equals_by_its_exact_type_and_sentence_whatever_error_it_holds():
    """取回的 `Raised` 带着两个不同的异常对象，与写出的期望（不带本体）、与彼此都相等；类型或整句不同即不等。"""
    got, again = outcome(_raise, ValueError("同一句")), outcome(_raise, ValueError("同一句"))
    assert [got == Raised(ValueError, "同一句"), got == again, got.error is again.error, got.error is None,
            got == Raised(ValueError, "另一句"), got == Raised(_Narrower, "同一句")] == [True, True, False, False, False, False]


def test_raised_shows_only_its_type_and_sentence():
    assert repr(outcome(_raise, ValueError("同一句"))) == "Raised(type=<class 'ValueError'>, message='同一句')"


def test_raised_gives_the_fields_of_the_exception_it_holds():
    got = outcome(_raise, _WithField("run_meta.json"))
    assert (got, got.error.what) == (Raised(_WithField, "读不出 run_meta.json"), "run_meta.json")


def test_raised_gives_the_cause_of_the_exception_it_holds():
    got = outcome(_raise_from, RuntimeError("外层"), OSError("里层"))
    assert (got, Raised.of(got.error.__cause__)) == (Raised(RuntimeError, "外层"), Raised(OSError, "里层"))


def _writes_half_then_fails(path) -> None:
    """布置输入：不用 with 打开一个文件、写一行之后失败；文件在这一帧的局部变量释放时才冲出、关闭。"""
    log = open(path, "w", encoding="utf-8")
    log.write("写了一半\n")
    raise OSError("写到一半失败")


def _fails_with_a_cause(path) -> None:
    try:
        _writes_half_then_fails(path)
    except OSError as exc:
        cause = exc
    raise RuntimeError("报告没有写完") from cause


def _fails_while_handling_another(path) -> None:
    try:
        _writes_half_then_fails(path)
    except OSError:
        raise RuntimeError("报告没有写完")


def _fails_in_a_group(path) -> None:
    try:
        _writes_half_then_fails(path)
    except OSError as exc:
        inner = exc
    raise ExceptionGroup("几处失败", [inner])


@pytest.mark.parametrize("fn, expected", [
    (_writes_half_then_fails, Raised(OSError, "写到一半失败")),
    (_fails_with_a_cause, Raised(RuntimeError, "报告没有写完")),
    (_fails_while_handling_another, Raised(RuntimeError, "报告没有写完")),
    (_fails_in_a_group, Raised(ExceptionGroup, "几处失败 (1 sub-exception)")),
], ids=["in-the-failed-function", "in-the-traceback-of-the-cause", "in-the-traceback-of-the-context", "inside-an-exception-group"])
def test_outcome_lets_go_of_what_the_failed_frames_held(tmp_path, fn, expected):
    """取回的 `Raised` 留着异常对象，失败的那几帧（含起因、上下文与异常组里各个异常的回溯里的）持有的文件照样在取回时冲出、关闭，与真实
    进程丢下异常时相同。"""
    got = outcome(fn, tmp_path / "partial.log")
    assert (got, tree(tmp_path)) == (expected, {".": Dir(), "partial.log": File("写了一半\n".encode())})


def _fails_holding_one_that_raises_on_delete() -> None:
    held = _RaisesOnDelete()  # noqa: F841 —— 布置：这一帧的局部变量释放时执行它的终结器
    raise ValueError("处理失败")


def _handler_failing_holding_one_that_raises_on_delete(event, context) -> None:
    _fails_holding_one_that_raises_on_delete()


_FINALIZER_FAILURE = (f"无处可抛的异常 RuntimeError: 析构时的错（Exception ignored in: {_RaisesOnDelete.__del__!r}；出处 "
                      f"{__file__}:{_line_of(_RaisesOnDelete.__del__)}）")


@pytest.mark.parametrize("helper, call", [
    ("call_exit", lambda: call_exit(_fails_holding_one_that_raises_on_delete)),
    ("lambda_exit", lambda: lambda_exit(_handler_failing_holding_one_that_raises_on_delete, {}, None)),
], ids=["call_exit", "lambda_exit"])
def test_an_entry_that_records_the_exception_sees_the_finalizers_of_the_failed_frames(helper, call):
    """函数抛出、辅助把异常记为 `Raised` 时，失败的那一帧的局部变量在执行期间释放：它的终结器抛出的无处可抛的异常照样让用例失败，说明的
    末尾写出记下的那个异常。"""
    assert _failure(call) == _routes_failure(helper, _FINALIZER_FAILURE) + "\n入口随后抛出 ValueError: 处理失败。"


def test_lambda_exit_lets_go_of_what_the_frames_of_a_logged_exception_held(tmp_path):
    """handler 记下一条带异常的日志、离开 except 块之后再读那个文件：异常回溯里失败的那一帧持有的文件已经冲出，读到写了的那一行，与真实
    进程相同；日志记录照样带着那个异常。"""
    def handler(event, context):
        try:
            _writes_half_then_fails(event["path"])
        except OSError:
            logging.getLogger("gherkai_core.test_exits").warning("报告没有写完", exc_info=True)
        return Path(event["path"]).read_bytes().decode("utf-8")

    assert lambda_exit(handler, {"path": str(tmp_path / "partial.log")}, None) == LambdaExit(
        "写了一半\n", [], [], [Logged("WARNING", "报告没有写完", Raised(OSError, "写到一半失败"))])


def test_lambda_exit_and_its_log_records_hold_the_exceptions_too():
    logged, raised = OSError("拒绝访问"), RuntimeError("这条记录处理失败")

    def handler(event, context):
        try:
            raise logged
        except OSError:
            logging.getLogger("gherkai_core.test_exits").warning("报告没有生成", exc_info=True)
        raise raised

    got = lambda_exit(handler, {}, None)
    assert (got, got.value.error is raised, got.logged[0].exc.error is logged) == (
        LambdaExit(Raised(RuntimeError, "这条记录处理失败"), [], [], [Logged("WARNING", "报告没有生成", Raised(OSError, "拒绝访问"))]),
        True, True)


def test_typed_compares_a_raised_by_its_exact_type_and_sentence_only():
    got = outcome(_raise, ValueError("同一句"))
    assert [typed(got) == typed(Raised(ValueError, "同一句")), typed(got) == typed(outcome(_raise, ValueError("同一句"))),
            typed([got]) == [Raised(ValueError, "同一句")], typed(got) == typed(Raised(_Narrower, "同一句")),
            typed(got) == typed(Raised(ValueError, "另一句"))] == [True, True, True, False, False]


def test_raised_of_refuses_what_is_not_an_exception():
    assert outcome(Raised.of, "错") == Raised(TypeError, "Raised.of 收的是异常对象，给出的是 '错'")


# ── worker 子进程 ────────────────────────────────────────────────────────────

_ECHO = ("import os, sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data); "
         "sys.stderr.write(repr(os.environ.get('RUN_ID')) + '|' + repr(os.environ.get('AWS_REGION')) + '\\n'); sys.exit(3)")


def test_process_exit_feeds_stdin_and_env_and_takes_both_streams():
    env = worker_env(RUN_ID="run-1")
    assert process_exit([sys.executable, "-c", _ECHO], stdin="第一行\n第二行", env=env) == WorkerExit(
        3, "第一行\n第二行", "'run-1'|None\n")
    assert process_exit([sys.executable, "-c", _ECHO], stdin=b"\xe4\xb8\x80\n", env=env) == WorkerExit(3, "一\n", "'run-1'|None\n")


def test_process_exit_gives_an_empty_stdin_and_only_the_listed_variables_when_none_are_given(monkeypatch):
    """不给 stdin 时子进程读到的是空输入；不给 env 时用 worker_env()，测试进程里设着的 RUN_ID 与 AWS_REGION 不传下去。"""
    monkeypatch.setenv("RUN_ID", "from-the-test-process")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert process_exit([sys.executable, "-c", _ECHO]) == WorkerExit(3, "", "None|None\n")


def test_process_exit_gives_the_negative_signal_number_when_a_signal_ends_the_process():
    """子进程被信号结束（这里是不能被忽略的 SIGKILL，结果不随测试进程传下去的信号处置而变）：退出码是负的信号号，至此写出的照样取回。"""
    code = ("import os, signal, sys; sys.stdout.write('结束之前\\n'); sys.stdout.flush(); sys.stderr.write('说明\\n'); "
            "sys.stderr.flush(); os.kill(os.getpid(), signal.SIGKILL)")
    assert process_exit([sys.executable, "-c", code]) == WorkerExit(-9, "结束之前\n", "说明\n")


@pytest.mark.parametrize("stream", list(_NOT_UTF_8))
def test_process_exit_raises_when_a_stream_is_not_utf_8(stream):
    """子进程的两条流同样按 UTF-8 严格解码，不替换成别的字符。"""
    assert outcome(process_exit, [sys.executable, "-c", _NOT_UTF_8[stream]]) == _UNDECODABLE


def test_process_exit_raises_when_the_process_runs_past_the_timeout():
    cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
    assert outcome(process_exit, cmd, timeout=0.5) == Raised(subprocess.TimeoutExpired,
                                                             f"Command '{cmd}' timed out after 0.5 seconds")


# 执行测试的机器上设着的环境变量：继承名单里的每一项与名单之外的几项
_HOST_FOR_WORKER_ENV = {"PATH": "/usr/bin", "PYTHONPATH": "/opt/py", "PYTHONHOME": "/opt/home", "HOME": "/home/u", "TMPDIR": "/tmp/t",
                        "SYSTEMROOT": "C:\\Windows", "VIRTUAL_ENV": "/opt/venv", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                        "AWS_REGION": "eu-west-1", "AWS_PROFILE": "host", "AWS_CONFIG_FILE": "/home/u/.aws/config",
                        "BOTO_CONFIG": "/home/u/.boto", "RUN_ID": "from-the-test-process"}


@pytest.mark.parametrize("extra, expected", [
    ({"RUN_ID": "run-1", "TMPDIR": None},
     {"PATH": "/usr/bin", "PYTHONPATH": "/opt/py", "PYTHONHOME": "/opt/home", "HOME": "/home/u",
      "SYSTEMROOT": "C:\\Windows", "VIRTUAL_ENV": "/opt/venv", "RUN_ID": "run-1", "AWS_EC2_METADATA_DISABLED": "true",
      "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull, "BOTO_CONFIG": os.devnull}),
    ({"HOME": "/case/home", "AWS_CONFIG_FILE": "/case/config", "AWS_SHARED_CREDENTIALS_FILE": None},
     {"PATH": "/usr/bin", "PYTHONPATH": "/opt/py", "PYTHONHOME": "/opt/home", "HOME": "/case/home", "TMPDIR": "/tmp/t",
      "SYSTEMROOT": "C:\\Windows", "VIRTUAL_ENV": "/opt/venv", "AWS_EC2_METADATA_DISABLED": "true",
      "AWS_CONFIG_FILE": "/case/config", "BOTO_CONFIG": os.devnull}),
], ids=["listed-variables-and-the-extras", "the-case-gives-the-aws-files"])
def test_worker_env_keeps_only_the_listed_variables_points_the_aws_files_to_the_null_device_and_takes_the_extras(monkeypatch, extra,
                                                                                                                  expected):
    """只继承名单里的变量（测试进程设着的 LANG、LC_ALL、AWS_REGION、AWS_PROFILE、AWS_CONFIG_FILE、BOTO_CONFIG、RUN_ID 都不传下去），
    关掉实例元数据，AWS 的配置文件、凭证文件与 boto 配置指向空设备，再加上用例给的：用例给的键以它为准，值为 None 的去掉。这条用例不起
    子进程，宿主一侧设的 PYTHONHOME 一类不影响别的用例。"""
    monkeypatch.delenv("AWS_SHARED_CREDENTIALS_FILE", raising=False)
    for key, value in _HOST_FOR_WORKER_ENV.items():
        monkeypatch.setenv(key, value)
    assert worker_env(**extra) == expected


_READS_AWS_SETTINGS = ("import boto3, botocore.exceptions\n"
                       "session = boto3.session.Session()\n"
                       "try:\n"
                       "    region = session.client('ssm').meta.region_name\n"
                       "except botocore.exceptions.NoRegionError as exc:\n"
                       "    region = str(exc)\n"
                       "credentials = session.get_credentials()\n"
                       "print(region, None if credentials is None else (credentials.access_key, credentials.method))\n")


@pytest.mark.parametrize("extra, expected", [
    ({}, WorkerExit(0, "You must specify a region. None\n", "")),
    ({"AWS_CONFIG_FILE": None, "AWS_SHARED_CREDENTIALS_FILE": None},
     WorkerExit(0, "eu-west-3 ('AKIAHOMEFILE', 'shared-credentials-file')\n", "")),
    ({"BOTO_CONFIG": None}, WorkerExit(0, "You must specify a region. ('AKIABOTOHOME', 'boto-config')\n", "")),
], ids=["worker-env", "aws-files-not-pointed-away", "boto-config-not-pointed-away"])
def test_a_worker_started_with_worker_env_does_not_read_the_aws_files_under_home(tmp_path, extra, expected):
    """HOME 下有 `.aws/config`（区域）、`.aws/credentials` 与 `.boto`（各一个访问密钥）：经 worker_env 起的子进程里，SDK 建出的 client
    取不到其中的区域，会话取不到其中的凭证（只建 client、读配置，不发请求）。对照：用例去掉两个 `.aws` 文件的设置、或去掉 boto 配置的
    设置时，同一个子进程读得到那几个文件。"""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "config").write_text("[default]\nregion = eu-west-3\n", encoding="utf-8")
    (home / ".aws" / "credentials").write_text("[default]\naws_access_key_id = AKIAHOMEFILE\naws_secret_access_key = s\n",
                                               encoding="utf-8")
    (home / ".boto").write_text("[Credentials]\naws_access_key_id = AKIABOTOHOME\naws_secret_access_key = s\n", encoding="utf-8")
    env = worker_env(HOME=str(home), **extra)
    assert process_exit([sys.executable, "-c", _READS_AWS_SETTINGS], env=env) == expected


_NOT_AN_OBJECT = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"


def test_novaact_worker_exit_runs_the_real_worker():
    """真实的 Nova Act worker：空的 stdin 得到一条拒绝事件（标准输出）与一行诊断（标准错误）；匹配查询的输入不合形态时以 2 退出、
    标准输出为空。"""
    assert novaact_worker_exit() == WorkerExit(
        0, '{"type": "scope_done", "scopeId": "unknown", "status": "error", "errorType": "precheck_failed", '
           f'"message": "{_NOT_AN_OBJECT}"}}\n', f"worker: precheck failed — {_NOT_AN_OBJECT}\n")
    assert novaact_worker_exit("--match-steps", stdin="{}") == WorkerExit(
        2, "", "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n")


# ── 比较：按确切类型的相等与 JSON 的读法 ──────────────────────────────────────

class _Kind(str, enum.Enum):
    PASSED = "passed"


class _Pair(NamedTuple):
    first: object


class _Items(list):
    pass


@dataclasses.dataclass
class _Box:
    content: object


@dataclasses.dataclass
class _Crate:
    content: object


@dataclasses.dataclass
class _Noted:
    content: object
    note: object = dataclasses.field(compare=False)


@pytest.mark.parametrize("a, b", [
    (False, 0), (True, 1), (None, False), (2, 2.0), (_Kind.PASSED, "passed"), (Decimal(1), 1), (Decimal(1), True), (-0.0, 0.0),
    (OrderedDict(a=1), {"a": 1}), ([1], (1,)), (_Pair(1), (1,)), (_Items([1]), [1]), (_Box(1), _Crate(1)), (_Box(True), _Box(1)),
    (_Noted(1, "x"), _Noted(1, "y")), ({Decimal(1)}, {1}), ({1}, frozenset({1})), ({1: "x"}, {True: "x"}),
    ({"a": [{"b": 0}]}, {"a": [{"b": False}]}),
], ids=["false-and-0", "true-and-1", "none-and-false", "int-and-float", "enum-member-and-its-string", "decimal-and-int",
        "decimal-and-bool", "negative-zero", "dict-subclass", "list-and-tuple", "named-tuple-and-tuple", "list-subclass",
        "dataclasses-with-the-same-fields", "dataclass-field", "dataclass-field-left-out-of-equality", "set-members",
        "set-and-frozenset", "dict-key-type", "nested"])
def test_typed_tells_apart_values_that_python_equality_takes_as_equal(a, b):
    """按确切类型比：Python 的普通相等算相等的两个值（或类型不同、内容相同的两个容器；数据类里声明为不参与相等的字段也比），包成
    `typed` 之后两个方向都不相等。"""
    assert [typed(a) == typed(b), typed(b) == typed(a), typed(a) != typed(b)] == [False, False, True]


@pytest.mark.parametrize("a, b", [
    ({"a": 1}, {"a": 1, "b": 2}), ([1, 2], [1]), ({1}, {1, 2}), ([1, 2], [2, 1]), ((1, "x"), ("x", 1)),
], ids=["extra-key", "extra-item", "extra-set-member", "list-order", "tuple-order"])
def test_typed_tells_apart_containers_whose_contents_differ(a, b):
    """容器多一个键、一项或一个元素，列表与元组里的项次序不同：两个方向都不相等。"""
    assert [typed(a) == typed(b), typed(b) == typed(a), typed(a) != typed(b)] == [False, False, True]


def test_typed_does_not_compare_the_order_of_dict_keys():
    assert typed({"a": 1, "b": [2.5, None]}) == typed({"b": [2.5, None], "a": 1})


def test_typed_takes_equal_values_of_the_same_types_as_equal():
    value = {"n": [1, 2.5, -0.0, Decimal("1.5"), None, True], "kind": _Kind.PASSED, "pair": _Pair((1, "x")), "box": _Box({1, 2}),
             "frozen": frozenset({"a"}), "ordered": OrderedDict(b=1, a=2)}
    copy = {"ordered": OrderedDict(a=2, b=1), "frozen": frozenset({"a"}), "box": _Box({2, 1}), "pair": _Pair((1, "x")),
            "kind": _Kind.PASSED, "n": [1, 2.5, -0.0, Decimal("1.5"), None, True]}
    assert typed(value) == typed(copy)


def test_typed_takes_nan_as_equal_to_nan_by_its_repr():
    """浮点数按 repr 比：NaN 与 NaN 相等（普通的相等里不等），-0.0 与 0.0 不等。"""
    nan = float("nan")
    assert [typed(nan) == typed(float("nan")), typed([nan]) == [float("nan")], typed({"x": nan}) == {"x": nan}, nan == float("nan"),
            typed(-0.0) == typed(0.0)] == [True, True, True, False, False]


def test_typed_compares_by_the_same_layer_when_the_other_side_is_not_wrapped():
    assert [typed({"a": False}) == {"a": False}, typed({"a": False}) == {"a": 0}, {"a": 0} == typed({"a": False})] == [True, False, False]


def test_typed_lets_a_comparison_object_inside_compare_by_its_own_rule():
    """嵌在里面的比较对象（如 `json_doc` 读出的值）按它自己的规则比：同值同类型相等，类型不同不相等，期望里出现 JSON 没有的类型照样抛出。"""
    inner = json_doc('{"a": 1}\n')
    assert [typed([inner]) == [{"a": 1}], typed([inner]) == [{"a": True}], outcome(lambda: typed([inner]) == [{"a": (1,)}])] == [
        True, False, Raised(TypeError, "期望['a'] 是 tuple：(1,)；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")]


_DOC = {"run_id": "r1", "说明": "一句\n第二行", "n": [1, 2.5, None, True, {}], "空": []}
_DOC_TEXT = ('{\n  "run_id": "r1",\n  "说明": "一句\\n第二行",\n  "n": [\n    1,\n    2.5,\n    null,\n    true,\n    {}\n  ],\n'
             '  "空": []\n}\n')


@pytest.mark.parametrize("text, message", [
    (_DOC_TEXT + "\n", f"不是恰好一个标准 JSON 值加 '\\n'（值之后有空白）：{_DOC_TEXT + chr(10)!r}"),
    ("\n" + _DOC_TEXT, f"不是恰好一个标准 JSON 值加 '\\n'（开头有空白）：{chr(10) + _DOC_TEXT!r}"),
    (" " + _DOC_TEXT, f"不是恰好一个标准 JSON 值加 '\\n'（开头有空白）：{' ' + _DOC_TEXT!r}"),
    (_DOC_TEXT[:-1], f"末尾不是 '\\n'：{_DOC_TEXT[:-1]!r}"),
    ("", "末尾不是 '\\n'：''"),
    ('{"a": 1}\n{"a": 2}\n', "不是恰好一个标准 JSON 值加 '\\n'（Extra data: line 2 column 1 (char 9)）：'{\"a\": 1}\\n{\"a\": 2}\\n'"),
    ('{"a": 1}\r\n', "不是恰好一个标准 JSON 值加 '\\n'（值之后有空白）：'{\"a\": 1}\\r\\n'"),
    ('{"a": 1, "b": {"c": 2, "c": 3}}\n',
     "不是恰好一个标准 JSON 值加 '\\n'（同一个对象里的键重复出现：['c']）：'{\"a\": 1, \"b\": {\"c\": 2, \"c\": 3}}\\n'"),
    ('[NaN]\n', "不是恰好一个标准 JSON 值加 '\\n'（标准 JSON 里没有 NaN）：'[NaN]\\n'"),
    ('[Infinity]\n', "不是恰好一个标准 JSON 值加 '\\n'（标准 JSON 里没有 Infinity）：'[Infinity]\\n'"),
    ('[-Infinity]\n', "不是恰好一个标准 JSON 值加 '\\n'（标准 JSON 里没有 -Infinity）：'[-Infinity]\\n'"),
    ("hello\n", "不是恰好一个标准 JSON 值加 '\\n'（Expecting value: line 1 column 1 (char 0)）：'hello\\n'"),
], ids=["blank-line-after", "blank-line-before", "space-before", "no-final-newline", "empty", "two-documents", "crlf-at-the-end",
        "repeated-key", "nan", "infinity", "negative-infinity", "not-json"])
def test_json_doc_rejects_text_that_is_not_exactly_one_json_value_and_a_newline(text, message):
    """--json 的标准输出须恰是一个标准 JSON 值加一个换行：前后多一个空行或空格、少了末尾的换行、两份相接、末尾写成 CRLF、同一个对象里
    重复的键、NaN 一类字面量、不是 JSON，都抛出 ValueError，说明里带着那段文字。"""
    assert outcome(json_doc, text) == Raised(ValueError, message)


@pytest.mark.parametrize("text", [
    _DOC_TEXT, _DOC_TEXT.replace("  ", "    "), json.dumps(_DOC, ensure_ascii=False) + "\n",
    _DOC_TEXT.replace("\n  ", "\r\n  "), _DOC_TEXT.replace("说明", "\\u8bf4\\u660e").replace("空", "\\u7a7a"),
    _DOC_TEXT.replace("2.5", "25e-1"), _DOC_TEXT.replace('"r1"', '"\\u0072\\u0031"'),
    '{\n  "空": [],\n  "n": [1, 2.50, null, true, {}],\n  "说明": "一句\\n第二行",\n  "run_id": "r1"\n}\n',
], ids=["as-the-cli-writes-it", "four-space-indent", "compact", "crlf-inside", "escaped-non-ascii", "number-writings",
        "string-escapes", "keys-in-another-order"])
def test_json_doc_reads_any_writing_of_the_same_value_back_to_it(text):
    """值内部的空白（缩进、换行）、键的先后、字符串的转义写法与同一个数的不同写法都不在比较之内：读回的值与原值相等。"""
    assert json_doc(text) == _DOC


def test_json_doc_reads_a_lone_surrogate_written_as_an_escape():
    """不成对的代理项按 CLI 的写法写成 `\\ud800` 这样的转义（不是 UTF-8 的输出流上整份只有 ASCII），读回的字符串里就是那个代理项。"""
    assert json_doc('{\n  "a": "x\\ud800",\n  "b": "\\u4e2d"\n}\n') == {"a": "x\ud800", "b": "中"}


def test_json_doc_reads_a_record_file_without_a_final_newline_when_told_so():
    """被测代码写下的 JSON 记录文件末尾没有换行：给 `end=""` 时同一读法读得回；末尾多一个换行即抛出。"""
    text = json.dumps(_DOC, ensure_ascii=False, indent=2)
    assert [json_doc(text, end="") == _DOC, outcome(json_doc, text + "\n", end="")] == [
        True, Raised(ValueError, f"不是恰好一个标准 JSON 值（值之后有空白）：{text + chr(10)!r}")]


@pytest.mark.parametrize("text, expected", [
    ('{"a": false}\n', {"a": 0}), ('[2]\n', [2.0]), ('[2.0]\n', [2]), ('[-0.0]\n', [0.0]), ('["1"]\n', [1]), ('[1, 2]\n', [2, 1]),
], ids=["false-and-0", "int-and-float", "float-and-int", "negative-zero", "string-and-number", "array-order"])
def test_json_doc_compares_with_the_expectation_by_exact_type_and_array_order(text, expected):
    """读出的值与期望按 `typed` 那一层比：类型不同、数组的项次序不同，两个方向都不相等。"""
    assert [json_doc(text) == expected, expected == json_doc(text), json_doc(text) != expected] == [False, False, True]


def test_json_doc_gives_the_plain_value_it_read_in_value():
    """读出的普通值在 `.value`：确切类型是 dict，里面是 list、int 与 float，可以从中取出一项另作比较。"""
    value = json_doc('{"a": [1, 2.0]}\n').value
    assert (type(value), typed(value)) == (dict, typed({"a": [1, 2.0]}))


def test_json_doc_compares_with_another_comparison_object_by_the_value_it_holds():
    """另一边也是读出的值或 `typed` 包着的值时，取它包着的值来比：两份写法不同的同一个文档相等，类型不同的不相等。"""
    doc = json_doc('{"a": 1}\n')
    assert [doc == json_doc('{\n    "a": 1\n}\n'), doc == typed({"a": 1}), doc == json_doc('{"a": true}\n'), doc == typed({"a": 1.0})] == [
        True, True, False, False]


@pytest.mark.parametrize("expected, message", [
    ({"a": (1, 2)}, "期望['a'] 是 tuple：(1, 2)"), ({"a": [_Pair(1)]}, "期望['a'][0] 是 _Pair：_Pair(first=1)"),
    ({"a": _Box(1)}, "期望['a'] 是 _Box：_Box(content=1)"), ({"a": _Kind.PASSED}, "期望['a'] 是 _Kind：<_Kind.PASSED: 'passed'>"),
    ({"a": Decimal(1)}, "期望['a'] 是 Decimal：Decimal('1')"), ({"a": OrderedDict(b=1)}, "期望['a'] 是 OrderedDict：OrderedDict({'b': 1})"),
    ({"a": _Items([1])}, "期望['a'] 是 _Items：[1]"), ({"a": {1}}, "期望['a'] 是 set：{1}"),
    ({"a": frozenset({1})}, "期望['a'] 是 frozenset：frozenset({1})"), ((1,), "期望 是 tuple：(1,)"),
], ids=["tuple", "named-tuple", "dataclass", "enum-member", "decimal", "dict-subclass", "list-subclass", "set", "frozenset",
        "at-the-top"])
def test_json_doc_rejects_an_expectation_with_a_type_json_does_not_have(expected, message):
    """读出的一侧只可能是 JSON 的七种类型：期望里出现别的类型，比较即抛出 TypeError，说明里给出它在期望里的位置。"""
    assert outcome(lambda: json_doc('{"a": [1]}\n') == expected) == Raised(
        TypeError, message + "；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")


@pytest.mark.parametrize("expected, message", [
    ({"a": [float("nan")]}, "期望['a'][0] 是 nan；标准 JSON 里没有非有限的数"),
    ({"a": [float("inf")]}, "期望['a'][0] 是 inf；标准 JSON 里没有非有限的数"),
    ({"a": {1: "x"}}, "期望['a']里的键 1 是 int；JSON 对象的键只有 str"),
    ({"a": {_Kind.PASSED: "x"}}, "期望['a']里的键 <_Kind.PASSED: 'passed'> 是 _Kind；JSON 对象的键只有 str"),
], ids=["nan", "infinity", "key-not-a-string", "key-a-string-subclass"])
def test_json_doc_rejects_an_expectation_json_cannot_write(expected, message):
    assert outcome(lambda: json_doc('{"a": [1]}\n') == expected) == Raised(TypeError, message)


def test_json_lines_reads_every_line_into_values_compared_by_exact_type():
    assert [json_lines(""), json_lines('{"a": 1}\n[2]\n') == [{"a": 1}, [2]], json_lines('{"a": 1}\n') == [{"a": True}]] == [
        [], True, False]


@pytest.mark.parametrize("text, message", [
    (' {"a": 1}\n', "第 1 行不是一个完整的 JSON 值（开头有空白）：' {\"a\": 1}'"),
    ('{"a": 1}\r\n', "第 1 行不是一个完整的 JSON 值（值之后有空白）：'{\"a\": 1}\\r'"),
    ('{"a": 1}\t\n', "第 1 行不是一个完整的 JSON 值（值之后有空白）：'{\"a\": 1}\\t'"),
    ('{"a": 1}\n\n[2]\n', "第 2 行不是一个完整的 JSON 值（Expecting value: line 1 column 1 (char 0)）：''"),
    ('{"a": 1}\n{"b": {"c": 2, "c": 3}}\n', "第 2 行不是一个完整的 JSON 值（同一个对象里的键重复出现：['c']）：'{\"b\": {\"c\": 2, \"c\": 3}}'"),
    ('{"a": 1}\n[2]', "输出的末行没有以换行结尾：'{\"a\": 1}\\n[2]'"),
    ('{"a": 1}\nhello\n', "第 2 行不是一个完整的 JSON 值（Expecting value: line 1 column 1 (char 0)）：'hello'"),
    ('{"a": NaN}\n', "第 1 行不是一个完整的 JSON 值（标准 JSON 里没有 NaN）：'{\"a\": NaN}'"),
], ids=["leading-space", "trailing-carriage-return", "trailing-tab", "blank-line", "repeated-key", "no-final-newline", "not-json",
        "nan"])
def test_json_lines_rejects_what_is_not_one_json_value_per_line(text, message):
    assert outcome(json_lines, text) == Raised(ValueError, message)


@pytest.mark.parametrize("text, expected, message", [
    ('{"a": 1}\n', [{"a": (1,)}], "期望[0]['a'] 是 tuple：(1,)"),
    ('{"a": 1}\n{"a": 2}\n', [{"a": 1}, {"a": (2,)}], "期望[1]['a'] 是 tuple：(2,)"),
    ('{"a": 1}\n{"a": 2}\n', [{"a": 9}, {"a": (2,)}], "期望[1]['a'] 是 tuple：(2,)"),
    ('{"a": 1}\n', [{"a": 1}, {"a": (1,)}], "期望[1]['a'] 是 tuple：(1,)"),
    ('{"a": 1}\n', ({"a": 1},), "期望 是 tuple：({'a': 1},)"),
], ids=["in-the-first-line", "in-a-later-line", "after-a-line-that-differs", "in-a-line-more-than-read", "a-tuple-of-lines"])
def test_json_lines_checks_the_whole_expectation_before_comparing(text, expected, message):
    """与 `json_doc` 同一口径：比之前先查整份期望，期望里出现 JSON 没有的类型时抛出 TypeError，位置里带项的下标；前面的项已经不等、或
    期望比读出的多一项时照样抛出。期望写成元组（不是各行的值的列表）同样抛出。"""
    assert outcome(lambda: json_lines(text) == expected) == Raised(
        TypeError, message + "；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")


def test_json_lines_reads_into_an_object_that_still_works_as_a_list():
    """读出的对象仍是列表的样子（`collections.abc.Sequence`）：`len`、下标（含负数）、遍历、`in` 与 `index` 照常，取到的每一项是那一行
    读出的值、同样按确切类型比（期望只在确切类型上与读出的不同时不等）；切片仍是这种对象，同样可取 `len`、下标与遍历，与期望相比时先查
    整份期望；读出的普通值的列表在 `.value`。"""
    got = json_lines('{"a": 1}\n[2]\n{"b": false}\n')
    tail = got[1:]
    assert (isinstance(got, collections.abc.Sequence), len(got),
            [got[0] == {"a": 1}, got[0] == {"a": True}, got[-1] == {"b": False}, got[-1] == {"b": 0}],
            [item == expected for item, expected in zip(got, [{"a": True}, [2], {"b": 0}])],
            [{"a": True} in got, {"a": 1} in got, got.index({"b": False})],
            [len(tail), tail[0] == [2.0], [item == expected for item, expected in zip(tail, [[2], {"b": 0}])],
             tail == [[2], {"b": False}], tail == [[2], {"b": 0}], outcome(lambda: tail == [(2,), {"b": False}])],
            type(got.value), typed(got.value)) == (
        True, 3, [True, False, True, False], [False, True, False], [False, True, 2],
        [2, False, [True, False], True, False,
         Raised(TypeError, "期望[0] 是 tuple：(2,)；JSON 读出的值只有 dict、list、str、int、float、bool 与 None 七种类型")],
        list, typed([{"a": 1}, [2], {"b": False}]))


_JSON_LINES_CASES = Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "json-lines-cases.json"


def test_json_lines_reads_each_case_of_the_cross_language_fixture_as_written_there():
    """Midscene 一侧的 `jsonLines` 是同一种读法：两侧读同一份跨语言夹具（engines/fixtures/json-lines-cases.json），每一条接受与否与夹具
    相同（拒绝时是 ValueError），接受时读出的各行的值与 `values` 按确切类型整份相等。拒绝的说明两侧各用自己的解析器的原因，夹具不比它。"""
    cases = json_doc(_JSON_LINES_CASES.read_bytes().decode("utf-8")).value["cases"]

    def read(case: dict) -> dict:
        got = outcome(json_lines, case["text"])
        if isinstance(got, Raised):
            return {"name": case["name"], "accepted": False, "raised": got.type}
        return {"name": case["name"], "accepted": True, "values": typed(got.value)}

    assert [read(case) for case in cases] == [
        {"name": case["name"], "accepted": True, "values": typed(case["values"])} if case["accepted"]
        else {"name": case["name"], "accepted": False, "raised": ValueError} for case in cases]


# ── 按要素比的期望 ────────────────────────────────────────────────────────────

_EVEN = matching("<偶数>", lambda n: n % 2 == 0)
_RUN_ID = matching_text(r"\d{8}T\d{6}Z-[0-9a-f]{6}")
_DIGITS = matching("<数字串>", lambda text: re.fullmatch(r"\d+", text))   # 判定返回 Match 或 None，不是 bool


@pytest.mark.parametrize("value, expected", [
    (4, _EVEN), ("20300101T000000Z-0a1b2c", _RUN_ID), ("12", _DIGITS),
], ids=["predicate", "pattern", "predicate-returns-a-truthy-object"])
def test_matching_equals_a_value_its_predicate_holds_for(value, expected):
    assert [typed(value) == expected, expected == typed(value), json_doc(json.dumps(value) + "\n") == expected] == [True, True, True]


class _Text(str):
    pass


@pytest.mark.parametrize("value, expected", [
    (3, _EVEN), (True, _EVEN), ("x", _DIGITS), ("20300101T000000Z-0a1b2", _RUN_ID), ("x20300101T000000Z-0a1b2c", _RUN_ID),
    ("20300101T000000Z-0a1b2c-x", _RUN_ID), (20300101, _RUN_ID), (_Text("20300101T000000Z-0a1b2c"), _RUN_ID),
], ids=["predicate-false", "predicate-on-a-bool", "predicate-returns-none", "pattern-too-short", "pattern-not-at-the-start",
        "pattern-with-trailing-text", "pattern-on-a-number", "pattern-on-a-str-subclass"])
def test_matching_does_not_equal_a_value_its_predicate_does_not_hold_for(value, expected):
    """判定函数返回假值（False、None）即不等；`matching_text` 要整串匹配（开头与末尾都不多出文字）、且取回的那一处恰是 str。"""
    assert [typed(value) == expected, typed(value) != expected] == [False, True]


def test_matching_inside_a_dict_judges_its_item_and_the_rest_compares_by_exact_type():
    expected = {"run_id": _RUN_ID, "count": 2}
    assert [json_doc('{"run_id": "20300101T000000Z-0a1b2c", "count": 2}\n') == expected,
            json_doc('{"run_id": "r1", "count": 2}\n') == expected,
            json_doc('{"run_id": "20300101T000000Z-0a1b2c", "count": 2.0}\n') == expected,
            typed({"run_id": "20300101T000000Z-0a1b2c", "count": True}) == expected] == [True, False, False, False]


def test_matching_inside_a_list_judges_its_item_and_the_rest_compares_by_exact_type():
    expected = [{"type": "scope_started", "at": _EVEN}, {"type": "scope_done", "at": 6}]
    assert [json_lines('{"type": "scope_started", "at": 4}\n{"type": "scope_done", "at": 6}\n') == expected,
            json_lines('{"type": "scope_started", "at": 5}\n{"type": "scope_done", "at": 6}\n') == expected,
            typed((4, 6)) == typed((_EVEN, 6)), typed([4, 6.0]) == [_EVEN, 6]] == [True, False, True, False]


def test_matching_does_not_equal_a_value_its_predicate_raises_on():
    """判定函数抛出异常算不相等，不把异常抛给用例（取回的值类型不对时判定函数多半抛出）。"""
    instant = matching("<带时区的时刻>", lambda text: datetime.fromisoformat(text).tzinfo is not None)
    assert [typed("2030-01-01T00:00:00+00:00") == instant, typed("不是时刻") == instant, typed(None) == instant] == [True, False, False]


def test_matching_shows_the_description_it_was_given():
    assert (repr(_EVEN), repr({"run_id": _RUN_ID}), repr(typed([_EVEN]))) == (
        "<偶数>", "{'run_id': <整串匹配 '\\\\d{8}T\\\\d{6}Z-[0-9a-f]{6}' 的字符串>}", "[<偶数>]")


def test_matching_is_refused_on_the_side_of_the_value_taken_back():
    """匹配对象只写在期望一侧：出现在 `typed` 包着的取回的值里时比较抛出 TypeError。"""
    assert outcome(lambda: typed({"n": _EVEN}) == {"n": 4}) == Raised(
        TypeError, "按要素比的匹配对象 <偶数> 只写在期望一侧，这里出现在取回的值里")


def test_matching_in_an_expectation_is_judged_when_compared_through_typed():
    """同一种期望（一个出口里写着匹配对象）经 `typed` 比较时照常判定：合判定的相等，不合的不等，不抛出。"""
    expected = Exit(0, matching_text(r"\d{8}T\d{6}Z-[0-9a-f]{6}\n"), "")
    assert [typed(Exit(0, "20300101T000000Z-0a1b2c\n", "")) == expected, typed(Exit(0, "r1\n", "")) == expected,
            typed(Exit(1, "20300101T000000Z-0a1b2c\n", "")) == expected] == [True, False, False]


def test_matching_is_refused_in_a_plain_comparison():
    """不经 `typed`、`json_doc` 与 `json_lines`、直接与一个值相比时抛出 TypeError：普通的相等分不出确切的类型。"""
    assert outcome(lambda: Exit(0, "20300101T000000Z-0a1b2c\n", "") == Exit(0, _RUN_ID, "")) == Raised(
        TypeError, "按要素比的期望 <整串匹配 '\\\\d{8}T\\\\d{6}Z-[0-9a-f]{6}' 的字符串> 只在 typed、json_doc 与 json_lines 的比较里判定，"
                   "不与 '20300101T000000Z-0a1b2c\\n' 直接相比：把取回的值包成 typed(…) 再比")


@pytest.mark.parametrize("make, expected", [
    (lambda: matching(1, lambda v: True), Raised(TypeError, "matching 的说明须是一句文字（str），给出的是 1")),
    (lambda: matching("<偶数>", "n % 2"), Raised(TypeError, "matching 的判定须是可调用的函数，给出的是 'n % 2'")),
    (lambda: matching_text("["), Raised(re.error, "unterminated character set at position 0")),
], ids=["matching-without-a-description", "matching-without-a-predicate", "matching-text-with-a-bad-pattern"])
def test_matching_refuses_a_rule_it_cannot_judge_by(make, expected):
    assert outcome(make) == expected


# ── 调用的边界 ────────────────────────────────────────────────────────────────

def test_aws_requests_records_every_request_in_order_with_its_parameters(monkeypatch):
    import boto3
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="bkt-1")
        requests = aws_requests(monkeypatch)
        s3.put_object(Bucket="bkt-1", Key="k", Body=b"x")
        s3.get_object(Bucket="bkt-1", Key="k")
        boto3.resource("dynamodb", region_name="us-east-1").Table("t").meta.client.list_tables()
        seen = list(requests)
    assert seen == [AwsRequest("s3", "PutObject", {"Bucket": "bkt-1", "Key": "k", "Body": b"x"}),
                    AwsRequest("s3", "GetObject", {"Bucket": "bkt-1", "Key": "k"}), AwsRequest("dynamodb", "ListTables", {})]


@pytest.fixture
def observed(tmp_path):
    """file_ops 的用例布置的目录：root 下有文件 f（内容 x）、空目录 d、指向 f 的符号链接 l；outside 是它旁边的另一个目录。"""
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "d").mkdir(parents=True)
    outside.mkdir()
    (root / "f").write_bytes(b"x")
    os.symlink("f", root / "l")
    return root, outside


# 每一种文件操作一格：(id, 在 root 与 outside 上做的事, 记下的整份序列)
_FILE_OPERATIONS = [
    ("open-read", lambda r, o: (r / "f").read_bytes(), [FileOp("open", "f", "O_RDONLY")]),
    ("open-write", lambda r, o: (r / "g").write_bytes(b"y"), [FileOp("open", "g", "O_WRONLY|O_CREAT|O_TRUNC")]),
    ("open-append", lambda r, o: open(r / "f", "a").close(), [FileOp("open", "f", "O_WRONLY|O_CREAT|O_APPEND")]),
    ("open-exclusive", lambda r, o: os.close(os.open(r / "n", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)),
     [FileOp("open", "n", "O_RDWR|O_CREAT|O_EXCL")]),
    ("open-through-a-link", lambda r, o: (r / "l").read_bytes(), [FileOp("open", "l", "O_RDONLY")]),
    ("opendir", lambda r, o: os.close(os.open(r / "d", os.O_RDONLY | os.O_DIRECTORY)), [FileOp("opendir", "d", "O_RDONLY")]),
    ("scandir", lambda r, o: list((r / "d").iterdir()), [FileOp("scandir", "d")]),
    ("listdir", lambda r, o: os.listdir(r), [FileOp("listdir", ".")]),
    ("sqlite", lambda r, o: sqlite3.connect(r / "e.db").close(), [FileOp("sqlite", "e.db")]),
    ("sqlite-uri", lambda r, o: sqlite3.connect(f"{(r / 'e.db').as_uri()}?mode=rwc", uri=True).close(),
     [FileOp("sqlite", "e.db", "mode=rwc")]),
    ("rename", lambda r, o: os.rename(r / "f", r / "g"), [FileOp("rename", "f", "g")]),
    ("replace-out-of-the-root", lambda r, o: os.replace(r / "f", o / "g"), lambda r, o: [FileOp("rename", "f", str(o / "g"))]),
    ("remove", lambda r, o: (r / "f").unlink(), [FileOp("remove", "f")]),
    ("mkdir", lambda r, o: (r / "m").mkdir(mode=0o700), [FileOp("mkdir", "m", "0o700")]),
    ("rmdir", lambda r, o: (r / "d").rmdir(), [FileOp("rmdir", "d")]),
    ("symlink", lambda r, o: os.symlink("f", r / "s"), [FileOp("symlink", "s", "f")]),
    ("link", lambda r, o: os.link(r / "f", r / "h"), [FileOp("link", "h", "f")]),
    ("truncate", lambda r, o: os.truncate(r / "f", 0), [FileOp("truncate", "f", "0")]),
    ("chmod", lambda r, o: os.chmod(r / "f", 0o600), [FileOp("chmod", "f", "0o600")]),
    ("utime", lambda r, o: os.utime(r / "f"), [FileOp("utime", "f")]),
    ("utime-given", lambda r, o: os.utime(r / "f", ns=(1, 2)), [FileOp("utime", "f", "ns=(1, 2)")]),
    ("outside-the-root", lambda r, o: (o / "x").write_bytes(b""), []),
]


@pytest.mark.parametrize("act, expected", [(a, e) for _, a, e in _FILE_OPERATIONS], ids=[i for i, _, _ in _FILE_OPERATIONS])
def test_file_ops_records_each_kind_of_operation_under_the_root(observed, act, expected):
    root, outside = observed
    with file_ops(root) as ops:
        act(root, outside)
    assert ops == (expected(root, outside) if callable(expected) else expected)


def test_file_ops_takes_a_relative_name_against_the_current_directory_and_every_thread(observed, monkeypatch):
    """相对的名字按当时的当前目录取；别的线程里的操作同样记下；with 块之后的不记。"""
    root, _ = observed
    monkeypatch.chdir(root / "d")
    with file_ops(root) as ops:
        open("new", "w").close()
        worker = threading.Thread(target=lambda: (root / "f").read_bytes())
        worker.start()
        worker.join()
    (root / "f").read_bytes()
    assert ops == [FileOp("open", "d/new", "O_WRONLY|O_CREAT|O_TRUNC"), FileOp("open", "f", "O_RDONLY")]


@pytest.fixture
def descriptors(observed, tmp_path):
    """file_ops 观察之前打开的描述符：root、root 下的 d、root 的上一级、outside 这几个目录，与 root 下的文件 f；用例结束时关闭。"""
    root, outside = observed
    fds = {"root": os.open(root, os.O_RDONLY | os.O_DIRECTORY), "d": os.open(root / "d", os.O_RDONLY | os.O_DIRECTORY),
           "parent": os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY), "outside": os.open(outside, os.O_RDONLY | os.O_DIRECTORY),
           "f": os.open(root / "f", os.O_RDWR)}
    yield fds
    for fd in fds.values():
        os.close(fd)


def _closed_descriptor(outside) -> int:
    """一个刚关闭的描述符的号（打开的是 outside，不进 root 的记录）：随即用它，中间不再打开别的文件。"""
    fd = os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
    os.close(fd)
    return fd


# 按描述符给出、目标落在 root 之下或查不出落在哪里的每一种操作一格：(id, 在 root、outside 与描述符上做的事, 说明里的操作, 说明里的目标)
_REFUSED_DESCRIPTOR_OPERATIONS = [
    ("open-under-a-descriptor-of-the-root", lambda r, o, fd: os.open("new", os.O_WRONLY | os.O_CREAT, dir_fd=fd["d"]),
     "打开 'new'", lambda r: f"目标是 {r / 'd' / 'new'}"),
    ("open-into-the-root-through-the-parent", lambda r, o, fd: os.open("root/f", os.O_RDONLY, dir_fd=fd["parent"]),
     "打开 'root/f'", lambda r: f"目标是 {r / 'f'}"),
    ("open-into-the-root-through-a-link-elsewhere",
     lambda r, o, fd: (os.symlink(r, o / "alias"), os.open("alias/f", os.O_RDONLY, dir_fd=fd["outside"])),
     "打开 'alias/f'", lambda r: f"目标是 {r / 'f'}"),
    ("open-with-a-closed-descriptor", lambda r, o, fd: os.open("new", os.O_WRONLY | os.O_CREAT, dir_fd=_closed_descriptor(o)),
     "打开 'new'", lambda r: "目录描述符查不出指向哪里"),
    ("rename-from-a-descriptor", lambda r, o, fd: os.rename("f", "g", src_dir_fd=fd["root"], dst_dir_fd=fd["root"]),
     "os.rename 的原名 'f'", lambda r: f"目标是 {r / 'f'}"),
    ("rename-into-the-root-through-the-parent", lambda r, o, fd: os.rename(o / "x", "root/moved", dst_dir_fd=fd["parent"]),
     "os.rename 的新名 'root/moved'", lambda r: f"目标是 {r / 'moved'}"),
    ("link", lambda r, o, fd: os.link("f", "h", src_dir_fd=fd["root"], dst_dir_fd=fd["root"]),
     "os.link 的原名 'f'", lambda r: f"目标是 {r / 'f'}"),
    ("symlink", lambda r, o, fd: os.symlink("f", "s", dir_fd=fd["root"]), "os.symlink 新建的链接 's'", lambda r: f"目标是 {r / 's'}"),
    ("remove", lambda r, o, fd: os.remove("f", dir_fd=fd["root"]), "os.remove 'f'", lambda r: f"目标是 {r / 'f'}"),
    ("rmdir", lambda r, o, fd: os.rmdir("d", dir_fd=fd["root"]), "os.rmdir 'd'", lambda r: f"目标是 {r / 'd'}"),
    ("mkdir", lambda r, o, fd: os.mkdir("m", dir_fd=fd["root"]), "os.mkdir 'm'", lambda r: f"目标是 {r / 'm'}"),
    ("chmod-by-name", lambda r, o, fd: os.chmod("f", 0o600, dir_fd=fd["root"]), "os.chmod 'f'", lambda r: f"目标是 {r / 'f'}"),
    ("utime-by-name", lambda r, o, fd: os.utime("f", dir_fd=fd["root"]), "os.utime 'f'", lambda r: f"目标是 {r / 'f'}"),
    ("scandir-a-descriptor", lambda r, o, fd: os.scandir(fd["d"]), "os.scandir 列举的目录", lambda r: f"描述符指向 {r / 'd'}"),
    ("listdir-a-descriptor", lambda r, o, fd: os.listdir(fd["root"]), "os.listdir 列举的目录", lambda r: f"描述符指向 {r}"),
    ("listdir-a-closed-descriptor", lambda r, o, fd: os.listdir(_closed_descriptor(o)), "os.listdir 列举的目录",
     lambda r: "描述符查不出指向哪里"),
    ("truncate-a-descriptor", lambda r, o, fd: os.truncate(fd["f"], 0), "os.truncate 的对象", lambda r: f"描述符指向 {r / 'f'}"),
    ("chmod-a-descriptor", lambda r, o, fd: os.chmod(fd["d"], 0o700), "os.chmod 的对象", lambda r: f"描述符指向 {r / 'd'}"),
    ("utime-a-descriptor", lambda r, o, fd: os.utime(fd["f"]), "os.utime 的对象", lambda r: f"描述符指向 {r / 'f'}"),
]


@pytest.mark.parametrize("act, what, where", [(a, w, t) for _, a, w, t in _REFUSED_DESCRIPTOR_OPERATIONS],
                         ids=[i for i, *_ in _REFUSED_DESCRIPTOR_OPERATIONS])
def test_file_ops_fails_the_case_on_a_descriptor_operation_whose_target_is_under_the_root(observed, descriptors, act, what,
                                                                                         where):
    """按描述符给出的操作，目标（目录描述符所指的目录接上相对的名字，或路径参数这个描述符所指的那一项）落在 root 之下、或描述符查不出
    指向哪里：这次操作抛出 DescriptorRelativeOperation、不执行，记录里没有它；被观察的代码把它吞掉时，用例在 with 块结束时失败。"""
    root, outside = observed
    raised = []

    def body():
        with file_ops(root) as ops:
            raised.append(outcome(act, root, outside, descriptors))
            raised.append(list(ops))

    sentence = (f"{what}：按描述符给出，{where(root)}。记录取不到这次操作的名字。被观察的代码里有按描述符的文件操作时，这一段不能用 "
                "file_ops 观察")
    assert (_failure(body), raised, tree(root)) == (
        f"file_ops 观察期间出现按描述符给出的文件操作：\n- {sentence}", [Raised(DescriptorRelativeOperation, sentence), []],
        {".": Dir(), "d": Dir(), "f": File(b"x"), "l": Link("f")})


# 按描述符给出、照常执行的操作一格一种：(id, 做的事, 记下的整份序列, 执行之后 outside 的快照)
_DESCRIPTOR_OPERATIONS_THAT_RUN = [
    ("open-an-absolute-name-with-a-descriptor-elsewhere",
     lambda r, o, fd: os.close(os.open(str(r / "f"), os.O_RDONLY, dir_fd=fd["outside"])),
     lambda r, o: [FileOp("open", "f", "O_RDONLY")], {".": Dir()}),
    ("remove-an-absolute-name-with-a-descriptor-elsewhere", lambda r, o, fd: os.remove(str(r / "f"), dir_fd=fd["outside"]),
     lambda r, o: [FileOp("remove", "f")], {".": Dir()}),
    ("rename-out-of-the-root-to-a-name-under-a-descriptor-elsewhere",
     lambda r, o, fd: os.rename(r / "f", "g", dst_dir_fd=fd["outside"]),
     lambda r, o: [FileOp("rename", "f", str(o / "g"))], {".": Dir(), "g": File(b"x")}),
    ("open-elsewhere-through-the-parent",
     lambda r, o, fd: os.close(os.open("outside/y", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=fd["parent"])),
     lambda r, o: [], {".": Dir(), "y": File(b"")}),
]


@pytest.mark.parametrize("act, expected, after", [(a, e, t) for _, a, e, t in _DESCRIPTOR_OPERATIONS_THAT_RUN],
                         ids=[i for i, *_ in _DESCRIPTOR_OPERATIONS_THAT_RUN])
def test_file_ops_runs_a_descriptor_operation_whose_target_is_elsewhere_or_whose_name_is_absolute(observed, descriptors, act,
                                                                                                  expected, after):
    """按描述符给出的操作照常执行：名字是绝对路径时目录描述符不起作用，照普通的操作记；目标在 root 之外的不记；改名的原名在 root 之下、
    新名按 root 之外的描述符给出时照常记下，新名写成目标的绝对路径。"""
    root, outside = observed
    with file_ops(root) as ops:
        act(root, outside, descriptors)
    assert (ops, tree(outside)) == (expected(root, outside), after)


def test_file_ops_lets_descriptor_relative_operations_elsewhere_run_unrecorded(observed):
    """按描述符的操作指向 root 之外（shutil.rmtree 删别处的目录）：照常执行，不记。"""
    import shutil

    root, outside = observed
    (outside / "sub").mkdir()
    (outside / "sub" / "x").write_bytes(b"")
    with file_ops(root) as ops:
        shutil.rmtree(outside / "sub")
    assert (ops, os.path.exists(outside / "sub")) == ([], False)


def _command_args() -> list[str]:
    return [sys.executable, "-c", "pass"]


def test_spawns_records_a_popen_with_its_cwd_and_the_inherited_environment(tmp_path):
    with spawns() as spawned:
        subprocess.run(_command_args(), cwd=tmp_path, check=True)
        environment = dict(os.environ)
    assert spawned == [Spawn("popen", sys.executable, _command_args(), str(tmp_path), environment)]


def test_spawns_records_a_popen_with_the_environment_it_was_given():
    with spawns() as spawned:
        subprocess.run(_command_args(), env={"A": "1"}, check=True)
    assert spawned == [Spawn("popen", sys.executable, _command_args(), None, {"A": "1"})]


def test_spawns_records_a_popen_once_when_subprocess_starts_it_with_posix_spawn():
    """close_fds=False 时 subprocess 在这个平台上可能改用 os.posix_spawn：仍只记那一条 popen。"""
    with spawns() as spawned:
        subprocess.run(_command_args(), env={}, close_fds=False, check=True)
    assert spawned == [Spawn("popen", sys.executable, _command_args(), None, {})]


def test_spawns_records_a_posix_spawn():
    with spawns() as spawned:
        os.waitpid(os.posix_spawn(sys.executable, _command_args(), {"A": "1"}), 0)
    assert spawned == [Spawn("posix_spawn", sys.executable, _command_args(), None, {"A": "1"})]


def test_spawns_records_an_exec_with_the_inherited_environment():
    """os.execv 找不到可执行文件时以 FileNotFoundError 失败、进程不被替换；审计事件在那之前已经发出。"""
    with spawns() as spawned:
        failed = outcome(os.execv, "/nonexistent/gherkai-exec", ["gherkai-exec"])
        environment = dict(os.environ)
    assert (failed, spawned) == (Raised(FileNotFoundError, "[Errno 2] No such file or directory"),
                                 [Spawn("exec", "/nonexistent/gherkai-exec", ["gherkai-exec"], None, environment)])


def test_spawns_records_a_system_command():
    with spawns() as spawned:
        os.system("exit 0")
    assert spawned == [Spawn("system", None, ["exit 0"])]


def _refused(call) -> tuple:
    """在拒绝一切起进程的 spawns 里调用一次 call：返回 (call 的结果, 记下的各次, with 块结束时让用例失败的那一句)。"""
    box: dict = {}

    def body():
        with spawns(refuse="这一段不许起进程") as spawned:
            box["spawned"] = spawned
            box["got"] = outcome(call)

    message = _failure(body)
    return box["got"], box["spawned"], message


@pytest.mark.parametrize("via", ["fork", "forkpty"])
def test_spawns_records_a_fork_and_refuses_it(via):
    """fork 与 forkpty 只记途径；拒绝时进程不起，抛出 SpawnRefused，被吞掉时用例在 with 块结束时失败。"""
    assert _refused(getattr(os, via)) == (Raised(SpawnRefused, "这一段不许起进程"), [Spawn(via)],
                                          f"spawns 拒绝了起进程：\n- 这一段不许起进程（{via}：没有参数）")


def test_spawns_refusing_a_popen_starts_nothing(tmp_path):
    marker = tmp_path / "started"
    args = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    got, spawned, message = _refused(lambda: subprocess.run(args, env={}))
    assert (got, spawned, message, marker.exists()) == (
        Raised(SpawnRefused, "这一段不许起进程"), [Spawn("popen", sys.executable, args, None, {})],
        f"spawns 拒绝了起进程：\n- 这一段不许起进程（popen：{args}）", False)


def test_spawns_refuses_only_what_the_function_names():
    """refuse 是函数时逐次判断：返回 None 的照常起，返回说明的拒绝。"""
    def refuse(spawn: Spawn) -> str | None:
        return "不许 -c 之外的" if spawn.args[1:2] != ["-c"] else None

    allowed, denied = _command_args(), [sys.executable, "-V"]

    def body():
        with spawns(refuse=refuse) as spawned:
            subprocess.run(allowed, env={}, check=True)
            body.got = (outcome(subprocess.run, denied, env={}), spawned)

    message = _failure(body)
    assert (body.got, message) == (
        (Raised(SpawnRefused, "不许 -c 之外的"), [Spawn("popen", sys.executable, allowed, None, {}),
                                                 Spawn("popen", sys.executable, denied, None, {})]),
        f"spawns 拒绝了起进程：\n- 不许 -c 之外的（popen：{denied}）")


def test_tree_gives_every_file_with_all_its_bytes_and_every_directory(tmp_path):
    (tmp_path / "d" / "e").mkdir(parents=True)
    (tmp_path / "a").write_bytes(b"x\r\n")
    (tmp_path / "d" / "e" / "f").write_bytes(b"")
    assert tree(tmp_path) == {".": Dir(), "a": File(b"x\r\n"), "d": Dir(), "d/e": Dir(), "d/e/f": File(b"")}


def test_tree_keeps_a_link_with_its_target_without_following_it(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_bytes(b"1")
    os.symlink("d", tmp_path / "l")
    os.symlink("missing", tmp_path / "m")
    assert tree(tmp_path) == {".": Dir(), "d": Dir(), "d/f": File(b"1"), "l": Link("d"), "m": Link("missing")}


def test_tree_records_only_the_kind_of_other_entries(tmp_path):
    os.mkfifo(tmp_path / "p")
    assert tree(tmp_path) == {".": Dir(), "p": Other("fifo")}


def test_tree_lists_names_that_begin_with_a_dot_and_filters_nothing(tmp_path):
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / ".lock").write_bytes(b"")
    assert tree(tmp_path) == {".": Dir(), ".lock": File(b""), "__pycache__": Dir()}


def test_tree_with_stat_gives_the_permission_bits_and_the_modification_time(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "f").write_bytes(b"x")
    for path, mode, ns in ((tmp_path / "f", 0o640, 1_000_000_001), (tmp_path / "d", 0o750, 2_000_000_002),
                           (tmp_path, 0o755, 3_000_000_003)):
        os.chmod(path, mode)
        os.utime(path, ns=(ns, ns))
    assert tree(tmp_path, stat=True) == {".": Dir(0o755, 3_000_000_003), "d": Dir(0o750, 2_000_000_002),
                                         "f": File(b"x", 0o640, 1_000_000_001)}


def test_tree_raises_on_a_directory_it_cannot_list(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 不受目录权限限制")
    (tmp_path / "d").mkdir()
    os.chmod(tmp_path / "d", 0o000)
    try:
        got = outcome(tree, tmp_path)
    finally:
        os.chmod(tmp_path / "d", 0o755)
    assert got == Raised(PermissionError, f"[Errno 13] Permission denied: '{tmp_path / 'd'}'")


def test_tree_raises_when_the_root_is_not_there(tmp_path):
    assert outcome(tree, tmp_path / "missing") == Raised(FileNotFoundError,
                                                         f"[Errno 2] No such file or directory: '{tmp_path / 'missing'}'")


def test_tree_reads_without_entering_the_file_ops_record(tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    with file_ops(tmp_path) as ops:
        snapshot = tree(tmp_path)
    assert (snapshot, ops) == ({".": Dir(), "f": File(b"x")}, [])


# ── 各包共用的测试环境 ────────────────────────────────────────────────────────

def _logger_state(logger: logging.Logger) -> tuple:
    """一个 logger 上用例看得到的状态：处理器（测试框架自己挂的不算）、级别、`propagate` 与 `disabled`。"""
    return ([h for h in logger.handlers if not _is_test_log_handler(h)], logger.level, logger.propagate, logger.disabled)


def test_logging_state_restored_puts_every_logger_back_and_resets_the_new_ones():
    """块里给已有的 logger 与根加处理器、改级别、设 `propagate=False` 与 `disabled`，又新建一个 logger 做同样的事：块结束之后已有的两个
    恢复成进入时的样子（进入之前就有的处理器留着），新建的恢复成缺省，测试框架挂在根上的处理器留着。块之后在那个 logger 上写一条警告，
    写到的是当时的标准错误，不是块里加的、已经关掉的流。"""
    existing = logging.getLogger("test_exits.state.existing")
    kept = logging.NullHandler()
    existing.handlers = [kept]
    existing.setLevel(logging.INFO)
    root = logging.getLogger()
    root_before = _logger_state(root)
    framework_handlers = [h for h in root.handlers if _is_test_log_handler(h)]
    closed = io.StringIO()
    leaked = logging.StreamHandler(closed)
    with logging_state_restored():
        for logger in (existing, root, logging.getLogger("test_exits.state.new_in_the_block")):
            logger.addHandler(leaked)
            logger.setLevel(logging.CRITICAL)
            logger.propagate, logger.disabled = False, True
    closed.close()
    after = [_logger_state(logging.getLogger(name)) for name in ("test_exits.state.existing", "test_exits.state.new_in_the_block")]
    got = call_exit(logging.getLogger("test_exits.state.new_in_the_block").warning, "块之后的警告")
    assert (after, _logger_state(root), [h for h in root.handlers if _is_test_log_handler(h)], got) == (
        [([kept], logging.INFO, True, False), ([], logging.NOTSET, True, False)], root_before, framework_handlers,
        CallExit(None, "", "块之后的警告\n"))


_LIBRARY_WITH_A_NULL_HANDLER = """\
import logging

HANDLER = logging.NullHandler()
log = logging.getLogger(__name__)
log.addHandler(HANDLER)
"""


def test_logging_state_restored_keeps_the_logger_a_module_imported_in_the_block_set_up_for_itself(tmp_path, monkeypatch):
    """块里第一次导入一个库，它在导入时给自己的 logger 挂上 `NullHandler`（botocore、boto3、urllib3 是这样）；块里另新建一个不对应任何
    新导入模块的 logger、挂上处理器。块结束之后库的 logger 留着那个 `NullHandler`，另一个恢复成缺省；块之后在库的 logger 上写一条警告，
    与真实进程一样不写到标准错误。"""
    name = "test_exits_library_with_a_null_handler"
    (tmp_path / f"{name}.py").write_bytes(_LIBRARY_WITH_A_NULL_HANDLER.encode("utf-8"))
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        with logging_state_restored():
            library = importlib.import_module(name)
            logging.getLogger("test_exits.state.new_without_a_module").addHandler(logging.NullHandler())
        after = [_logger_state(logging.getLogger(n)) for n in (name, "test_exits.state.new_without_a_module")]
        got = call_exit(logging.getLogger(name).warning, "库的警告")
    finally:
        sys.modules.pop(name, None)
    assert (after, got) == ([([library.HANDLER], logging.NOTSET, True, False), ([], logging.NOTSET, True, False)],
                            CallExit(None, "", ""))


def _module_caches() -> tuple:
    """生产代码模块级的、随用例的输入而变的缓存与注册表此刻的内容：能力自述、NOVA_ACT_TIMEOUT_S 的取值、各 scope 的日志前缀色。"""
    from gherkai_core.adapters import subprocess_engine

    return dict(compose._CAPABILITIES_CACHE), compose._nova_act_timeout_cached, dict(subprocess_engine._scope_colors)


def _fill_module_caches(steps_dir: str, timeout_s: str, scope: str) -> None:
    """布置输入：经生产代码自己的取值点往三处各放一项（能力自述直接写进缓存：问真实的 worker 不在这条用例之内）。"""
    from gherkai_core.adapters import subprocess_engine

    compose._CAPABILITIES_CACHE[("novaact", steps_dir)] = {"schema_version": 2, "engine": "novaact"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("NOVA_ACT_TIMEOUT_S", timeout_s)
        compose.nova_act_timeout_s()
    subprocess_engine._scope_color(scope)


def test_module_caches_cleared_empties_every_module_cache_on_entering_and_leaving():
    """进入之前三处各有一项，进入时清空；块里再各放一项，块结束时清空。"""
    _fill_module_caches("/before", "7", "scope-before")
    seen = []
    with module_caches_cleared():
        seen.append(_module_caches())
        _fill_module_caches("/inside", "9", "scope-inside")
    assert (seen, _module_caches()) == ([({}, None, {})], ({}, None, {}))


# 生产代码读环境变量的位置的扫描面：命令行工具、core、runtime、部署 provider 与 Nova Act worker；Lambda 的环境由部署给出，不在其内
_PACKAGE_DIRS = {"gherkai_cli": "cli/gherkai_cli", "gherkai_core": "core/gherkai_core", "gherkai_runtime": "runtime/gherkai_runtime",
                 "gherkai_deploy_aws": "deploy_aws/gherkai_deploy_aws",
                 "gherkai_worker_novaact": "engines/novaact/gherkai_worker_novaact"}
_ENV_SCAN_ROOTS = tuple(_PACKAGE_DIRS.values())
_ENV_SCAN_SKIPPED = "deploy_aws/gherkai_deploy_aws/lambdas/"
_REPO = Path(__file__).resolve().parents[2]

# 读环境变量、名字从写法上定不下来的位置：{(文件, 函数): (这一处读到的名字, 理由)}。函数写成它在模块里的限定名（类里的方法是「类.方法」）。
# 把 os.environ 交给别的函数、由那个函数按名字读的，读到的名字只在这里写下：那个函数新读一个变量时护栏照不出，这里要跟着改
_ENV_READ_INDIRECTLY = {
    ("cli/gherkai_cli/config.py", "locate_config"): (("GHERKAI_CONFIG",), "经参数 env 读，env 不给时是 os.environ"),
    ("cli/gherkai_cli/submission.py", "device_selections"): (
        ("GHERKAI_ANDROID_DEVICE_ARN", "GHERKAI_IOS_DEVICE_ARN"), "把 os.environ 交给 device_selection，由它按平台取设备的变量"),
    ("cli/gherkai_cli/submission.py", "local_project_arn_value"): (
        ("GHERKAI_DEVICE_FARM_PROJECT_ARN",), "把 os.environ 交给 device_selection，由它取 Device Farm 项目的变量"),
    ("cli/gherkai_cli/submission.py", "local_app_bucket"): (("GHERKAI_APP_BUCKET",), "把 os.environ 交给 device_selection，由它取应用桶的变量"),
    ("cli/gherkai_cli/submission.py", "cloud_app_locations"): (("GHERKAI_APP_BUCKET",), "同上"),
    ("cli/gherkai_cli/submission.py", "cloud_device_requests"): (("GHERKAI_DEVICE_FARM_PROJECT_ARN",), "同上"),
    ("core/gherkai_core/adapters/subprocess_engine.py", "SubprocessEngine.run_scope"): ((), "整份交给 worker 子进程，这个进程不按名字读"),
    ("runtime/gherkai_runtime/compose.py", "scrubbed_environ"): ((), "整份复制、抹掉组合根拥有的键，交给 worker 子进程"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "Provider.bootstrap"): ((), "整份复制交给 cdk 子进程"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "Provider._invoke_cdk"): ((), "整份复制交给 cdk 子进程"),
}


class _EnvReads(NamedTuple):
    """一个模块里读环境变量的位置：按名字读到的 {名字: [行号…]}，与名字定不下来的读取、`os.environ` 别的用法 [(函数, 行号, 写法)…]。"""
    names: dict
    sites: list


class _Imported(NamedTuple):
    """一次导入绑定的名字指向的东西：`from 模块 import 名字` 时是 (模块, 名字)，`import 模块` 时是 (模块, None)。"""
    module: str
    name: str | None


def _bindings(statements, package: str, arguments: ast.arguments | None = None) -> dict:
    """一个作用域（模块层或一个函数体，不进嵌套的函数、类与 lambda 的内部）里绑定的每一个名字 → 它的值：只绑定一次、且是以这个名字为目标
    的赋值时是赋给它的表达式，只经一次导入绑定时是 `_Imported`，别的情形是 None（定不下来）。函数的参数（arguments）、解包、增量赋值、
    for、with 与推导式的目标、海象表达式、except 与 match 捕获的名字、global 与 nonlocal 声明、导入、嵌套的 def 与 class 的名字、del 都算
    一次绑定。package 是这个模块的包名，用来还原相对导入。"""
    seen: dict[str, list] = {}

    def once(name: str, value=None) -> None:
        seen.setdefault(name, []).append(value)

    if arguments is not None:
        for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg):
            if arg is not None:
                once(arg.arg)

    def visit(nodes) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                once(node.name)
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                once(node.targets[0].id, node.value)
                visit([node.value])
                continue
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                once(node.target.id, node.value)
                visit([node.value])
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                once(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                once(node.name)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                once(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                once(node.rest)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    once(name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        once(alias.asname, _Imported(alias.name, None))
                    else:   # `import a.b` 在本地绑定的是 a
                        once(alias.name.split(".")[0], _Imported(alias.name.split(".")[0], None))
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    base = ".".join(package.split(".")[:-node.level] + ([node.module] if node.module else []))
                for alias in node.names:
                    if alias.name != "*":
                        once(alias.asname or alias.name, _Imported(base, alias.name))
            visit(ast.iter_child_nodes(node))

    visit(statements)
    return {name: values[0] if len(values) == 1 else None for name, values in seen.items()}


def _module_bindings(tree: ast.Module, package: str) -> dict:
    """模块层的绑定（见 `_bindings`）；在哪个函数里声明为 global 的名字，那个函数可能给它另赋值，所以也定不下来。"""
    top = _bindings(tree.body, package)
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            for name in node.names:
                top[name] = None
    return top


def _package_of(path: str) -> str:
    """仓库相对路径对应的模块名：cli/gherkai_cli/config.py → gherkai_cli.config，
    engines/novaact/gherkai_worker_novaact/lib/constants.py → gherkai_worker_novaact.lib.constants。"""
    parts = Path(path).with_suffix("").parts
    for package, directory in _PACKAGE_DIRS.items():
        depth = len(Path(directory).parts)
        if parts[:depth] == Path(directory).parts:
            return ".".join((package, *parts[depth:]))
    return ".".join(parts[1:])


def environment_reads(source: str, path: str, module_source=None) -> _EnvReads:
    """按语法树找出一个模块读环境变量的位置：`os.environ[名字]`、`os.environ.get(名字, …)`、`os.getenv(名字, …)`、`名字 in os.environ`
    （`not in` 同此；`import os as x`、`from os import environ, getenv` 都认得出）。名字是字符串字面量、f-string（格式化的部分写成 `*`，
    得出名字的模式；开头就是格式化部分的定不下来），字面量相加，或经名字引用这样的值：作用域里只绑定一次的变量（函数的参数、循环与推导式
    的变量、别的赋值都算绑定，内层的绑定遮住外层的）、模块层只绑定一次的常量、另一个生产模块的模块层常量（`names.X`、
    `from .names import X`；`module_source(模块名)` 给出那个模块的源码，取不到时为 None）。名字定不下来的读取与 `os.environ` 别的用法
    （整份复制、当参数交出、改写）记为位置。"""
    tree = ast.parse(source, filename=path)
    package = _package_of(path)
    os_names: set[str] = set()
    environ_names: set[str] = set()
    getenv_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os" or (alias.asname is None and alias.name.startswith("os.")):
                    os_names.add(alias.asname or "os")   # `import os.path` 在本地绑定的也是 os
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "os":
            for alias in node.names:
                if alias.name == "environ":
                    environ_names.add(alias.asname or alias.name)
                elif alias.name == "getenv":
                    getenv_names.add(alias.asname or alias.name)

    def constant_in(module: str, name: str, depth: int) -> str | None:
        """另一个生产模块的模块层常量 name 的值：那个模块只绑定一次、按同样的规则定得下来时是它，否则为 None。"""
        text = module_source(module) if module_source is not None else None
        if text is None or depth > 3:
            return None
        other = ast.parse(text)
        others = _module_bindings(other, module)
        value = others.get(name)
        if value is None or isinstance(value, _Imported):
            return None
        return resolve(value, {}, others, module, depth + 1)

    def resolve(node, local: dict, top: dict, module: str, depth: int = 0) -> str | None:
        """表达式 node 得出的名字（或模式）：local 是 node 所在函数可见的绑定 {名字: (值, 那个值所在作用域的绑定)}，top 是那个模块的模块层
        绑定，module 是那个模块的名字。"""
        if depth > 6:
            return None
        if isinstance(node, ast.Constant) and type(node.value) is str:
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(part.value if isinstance(part, ast.Constant) else "*" for part in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = resolve(node.left, local, top, module, depth + 1)
            right = resolve(node.right, local, top, module, depth + 1)
            return None if left is None or right is None else left + right
        if isinstance(node, ast.Name):
            value, scope = local[node.id] if node.id in local else (top.get(node.id), {})
            if value is None:
                return None
            if isinstance(value, _Imported):
                return None if value.name is None else constant_in(value.module, value.name, depth + 1)
            return resolve(value, scope, top, module, depth + 1)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            value = local[node.value.id][0] if node.value.id in local else top.get(node.value.id)
            if isinstance(value, _Imported):
                target = value.module if value.name is None else f"{value.module}.{value.name}"   # 可能是子模块：按模块取常量
                return constant_in(target, node.attr, depth + 1)
        return None

    top = _module_bindings(tree, package)
    owners: dict[int, tuple[str, dict]] = {}

    def scope_of(local: dict, bindings: dict) -> dict:
        """外层可见的绑定 local 加上一个内层作用域自己的绑定（内层的遮住外层的）。"""
        merged = dict(local)
        for name, value in bindings.items():
            merged[name] = (value, merged)
        return merged

    def visit(node, name: str, local: dict) -> None:
        for child in ast.iter_child_nodes(node):
            owners[id(child)] = (name or "<模块>", local)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = _bindings(child.body, package, child.args)
                for inside in ast.walk(child):   # 更内层的函数声明 nonlocal 的名字可能被它另赋值
                    if isinstance(inside, ast.Nonlocal):
                        inner.update(dict.fromkeys(inside.names))
                visit(child, f"{name}.{child.name}" if name else child.name, scope_of(local, inner))
            elif isinstance(child, ast.Lambda):
                visit(child, name, scope_of(local, _bindings([], package, child.args)))
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{name}.{child.name}" if name else child.name, local)
            else:
                visit(child, name, local)

    visit(tree, "", {})
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    names: dict[str, list[int]] = {}
    sites: list[tuple[str, int, str]] = []

    def is_environ(node) -> bool:
        return ((isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name)
                 and node.value.id in os_names) or (isinstance(node, ast.Name) and node.id in environ_names))

    def is_getenv(node) -> bool:
        return ((isinstance(node, ast.Attribute) and node.attr == "getenv" and isinstance(node.value, ast.Name)
                 and node.value.id in os_names) or (isinstance(node, ast.Name) and node.id in getenv_names))

    for node in ast.walk(tree):
        key = None
        if is_environ(node):
            parent = parents.get(id(node))
            grand = parents.get(id(parent)) if parent is not None else None
            if isinstance(parent, ast.Subscript) and parent.value is node and isinstance(parent.ctx, ast.Load):
                key, at = parent.slice, parent
            elif (isinstance(parent, ast.Attribute) and parent.attr == "get" and isinstance(grand, ast.Call) and grand.func is parent
                  and grand.args):
                key, at = grand.args[0], grand
            elif (isinstance(parent, ast.Compare) and len(parent.ops) == 1 and isinstance(parent.ops[0], (ast.In, ast.NotIn))
                  and parent.comparators[0] is node):
                key, at = parent.left, parent
            else:
                at = parent if parent is not None else node
        elif is_getenv(node):
            parent = parents.get(id(node))
            if isinstance(parent, ast.Call) and parent.func is node and parent.args:
                key, at = parent.args[0], parent
            else:
                at = parent if parent is not None else node
        else:
            continue
        owner, local = owners.get(id(node), ("<模块>", {}))
        name = resolve(key, local, top, package) if key is not None else None
        if name is None or name.startswith("*"):   # 开头就是格式化部分的模式说不出读的是哪些变量
            sites.append((owner, node.lineno, ast.unparse(at)))
        else:
            names.setdefault(name, []).append(node.lineno)
    return _EnvReads(names, sites)


def _module_sources(root: Path):
    """root 之下生产模块的源码的取法：`gherkai_deploy_aws.names` → root/deploy_aws/gherkai_deploy_aws/names.py 的文字；不是扫描面上的
    模块、或 root 之下没有那个文件时为 None。"""
    def source(module: str) -> str | None:
        top, _, rest = module.partition(".")
        if top not in _PACKAGE_DIRS:
            return None
        base = root / _PACKAGE_DIRS[top] / Path(*rest.split(".")) if rest else root / _PACKAGE_DIRS[top]
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate.read_bytes().decode("utf-8")
        return None

    return source


def _env_scan_files() -> list[str]:
    """扫描面上的 `.py`（仓库相对路径）：git 列出的已跟踪与未被忽略的新文件，与查用例写法的工具列文件的是同一个函数。拿不到 git 时
    它抛出的说明照样让这条用例失败（全仓的写法护栏同样要 git）。"""
    from _case_forms import git_listed

    return [f for f in git_listed(_ENV_SCAN_ROOTS) if f.endswith(".py") and not f.startswith(_ENV_SCAN_SKIPPED)]


class _EnvGuard(NamedTuple):
    """环境变量护栏对一个扫描面的判定，四项都为空即通过：生产代码读、测试环境没有去掉的变量 {名字: [读它的位置…]}（加进
    `_test_environment.PRODUCTION_SETTINGS`，确有理由不去掉的写进 `ENVIRONMENT_KEPT`）；测试环境里列着、生产代码不再读的项；名字定不
    下来、没有登记的读取位置（登记进 `_ENV_READ_INDIRECTLY`）；登记了、已经没有读取的位置。"""
    not_taken_away: dict
    listed_but_not_read: list
    unregistered: list
    registered_but_gone: list


def _covered(name: str, listed) -> bool:
    """name（读到的名字，或带 `*` 的名字模式）落在 listed 的某一项里：与它相同，或与那一项的模式相配（读到的模式里的 `*` 按字面比）。"""
    import fnmatch

    return any(fnmatch.fnmatchcase(name, entry) for entry in listed)


def environment_guard(root: Path, paths) -> _EnvGuard:
    """环境变量护栏的判定：扫 root 之下的 paths（仓库相对路径）读环境变量的位置（`environment_reads`，另一个模块的常量也从 root 之下
    取），连同 `_ENV_READ_INDIRECTLY` 登记的间接读取，对照测试环境的各张清单。读到的名字由测试环境去掉或固定即算去掉：在
    `PRODUCTION_SETTINGS`、`AWS_FIXED`、`CACHE_FIXED`、`LIBRARY_SETTINGS`、`INTERPRETER_SETTINGS`、`LOCALE_SETTINGS` 或 `ENVIRONMENT_KEPT`
    里，或与其中带 `*` 的一项相配（`AWS_FIXED` 里的 `AWS_*` 即全部 `AWS_` 开头的变量）；`PRODUCTION_SETTINGS` 与 `ENVIRONMENT_KEPT` 的
    每一项要有读到的名字与它相同或相配。"""
    read: dict[str, list[str]] = {}
    unregistered, used = [], set()
    source = _module_sources(root)
    for path in paths:
        found = environment_reads((root / path).read_bytes().decode("utf-8"), path, source)
        for name, lines in found.names.items():
            read.setdefault(name, []).extend(f"{path}:{line}" for line in lines)
        for owner, line, code in found.sites:
            if (path, owner) in _ENV_READ_INDIRECTLY:
                used.add((path, owner))
            else:
                unregistered.append(f"{path}:{line}（{owner}）: {code}")
    for site, (names, _reason) in _ENV_READ_INDIRECTLY.items():
        for name in names:
            read.setdefault(name, []).append(f"{site[0]}（{site[1]}）")
    from _test_environment import CACHE_FIXED, INTERPRETER_SETTINGS, LIBRARY_SETTINGS, LOCALE_SETTINGS

    removed = (*PRODUCTION_SETTINGS, *AWS_FIXED, *CACHE_FIXED, *LIBRARY_SETTINGS, *INTERPRETER_SETTINGS, *LOCALE_SETTINGS,
               *ENVIRONMENT_KEPT)
    return _EnvGuard({name: where for name, where in sorted(read.items()) if not _covered(name, removed)},
                     sorted(entry for entry in (*PRODUCTION_SETTINGS, *ENVIRONMENT_KEPT)
                            if not any(_covered(name, (entry,)) for name in read)),
                     unregistered, sorted(set(_ENV_READ_INDIRECTLY) - used))


def test_the_test_environment_takes_away_every_environment_variable_the_production_code_reads():
    """生产代码读的每一个环境变量（按语法树扫出的，与登记的间接读取读到的）都由测试环境去掉或固定，或写明了不去掉的理由
    （`ENVIRONMENT_KEPT`）；`PRODUCTION_SETTINGS` 与 `ENVIRONMENT_KEPT` 的每一项都是生产代码读的；名字定不下来的位置都登记了，登记的位置
    都还在（四项的说明见 `_EnvGuard`）。执行测试的机器上设了这五个包读的哪些变量，用例的结论因此不变。照不出的：经参数交出的
    `os.environ` 在被调函数里按名字新读的变量（登记里写下的名字不随被调函数核对），与扫描面之外（Lambda）读的变量。"""
    assert typed(environment_guard(_REPO, _env_scan_files())) == _EnvGuard({}, [], [], []), (
        "四项依次是：生产代码读、测试环境没有去掉的变量（加进 _test_environment.PRODUCTION_SETTINGS，确有理由不去掉的写进 ENVIRONMENT_KEPT）；"
        "测试环境里列着、生产代码不再读的项；名字定不下来、没有登记的读取位置（登记进 _ENV_READ_INDIRECTLY）；登记了、已经没有读取的位置")


def _scan_surface_copy(tmp_path: Path, *, without=(), added: dict[str, str] | None = None) -> list[str]:
    """布置输入：把扫描面上的文件复制到 tmp_path 之下（去掉 without 里的几个），再加上 added（{仓库相对路径: 源码}）；返回副本里扫描面
    上的文件。"""
    paths = [p for p in _env_scan_files() if p not in without]
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes((_REPO / path).read_bytes())
    for path, text in (added or {}).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(text.encode("utf-8"))
    return sorted({*paths, *(added or {})})


def test_a_new_read_of_an_aws_variable_is_already_taken_away(tmp_path):
    """扫描面的副本里，生产代码新读一个 `AWS_` 开头的变量：测试环境去掉全部 `AWS_` 开头的变量，护栏不报。"""
    paths = _scan_surface_copy(tmp_path, added={"runtime/gherkai_runtime/new_setting.py": (
        "import os\n\n\ndef retries():\n    return os.environ.get('AWS_NEW_SDK_SETTING')\n")})
    assert typed(environment_guard(tmp_path, paths)) == _EnvGuard({}, [], [], [])


def test_a_new_read_of_another_variable_is_reported_with_where_it_is_read(tmp_path):
    """扫描面的副本里，Nova Act worker 新读一个别的变量：护栏报出它与读它的位置，别的三项为空。"""
    paths = _scan_surface_copy(tmp_path, added={"engines/novaact/gherkai_worker_novaact/lib/new_setting.py": (
        "import os\n\n\ndef chosen():\n    return os.environ.get('NOVA_NEW_SETTING')\n")})
    assert typed(environment_guard(tmp_path, paths)) == _EnvGuard(
        {"NOVA_NEW_SETTING": ["engines/novaact/gherkai_worker_novaact/lib/new_setting.py:5"]}, [], [], [])


def test_the_guard_gives_all_four_items_for_a_changed_scan_surface(tmp_path):
    """扫描面的副本里：去掉读隧道令牌的 runtime/gherkai_runtime/tunnel.py 与登记过间接读取的 cli/gherkai_cli/config.py，新加一个文件，
    其中读一个没有列出的变量、按参数读一个变量。护栏的四项依次是：那个没有列出的变量与读它的位置；清单里不再有人读的隧道令牌；名字
    定不下来、没有登记的那一处；登记了、已经没有读取的 config.py 那一处。"""
    paths = _scan_surface_copy(
        tmp_path, without=("runtime/gherkai_runtime/tunnel.py", "cli/gherkai_cli/config.py"),
        added={"cli/gherkai_cli/new_reads.py": (
            "import os\n\n\ndef unlisted():\n    return os.environ.get('GHERKAI_NOT_LISTED')\n\n\n"
            "def by_name(name):\n    return os.environ.get(name)\n")})
    assert typed(environment_guard(tmp_path, paths)) == _EnvGuard(
        {"GHERKAI_NOT_LISTED": ["cli/gherkai_cli/new_reads.py:5"]}, ["NGROK_AUTHTOKEN"],
        ["cli/gherkai_cli/new_reads.py:9（by_name）: os.environ.get(name)"], [("cli/gherkai_cli/config.py", "locate_config")])


def test_names_the_test_environment_handles_by_another_list_are_not_reported(tmp_path, monkeypatch):
    """扫描面的副本里，生产代码新读终端宽度 COLUMNS（在 `LIBRARY_SETTINGS` 里）、警告设置 PYTHONWARNINGS（在 `INTERPRETER_SETTINGS`
    里）、locale 的 LC_CTYPE（与 `LOCALE_SETTINGS` 的 `LC_*` 相配）与一个登记在 `ENVIRONMENT_KEPT` 里的名字，`ENVIRONMENT_KEPT` 另登记了
    一个没有人读的名字：前四个都算已由测试环境处置、不报，护栏只报出登记了、没有人读的那一个。"""
    monkeypatch.setitem(ENVIRONMENT_KEPT, "GHERKAI_KEPT_AND_READ", "这条用例登记的理由")
    monkeypatch.setitem(ENVIRONMENT_KEPT, "GHERKAI_KEPT_BUT_NOT_READ", "这条用例登记的理由")
    paths = _scan_surface_copy(tmp_path, added={"core/gherkai_core/new_reads.py": (
        "import os\n\n\ndef settings():\n    return (os.environ.get('COLUMNS'), os.environ.get('PYTHONWARNINGS'), os.environ.get('LC_CTYPE'),\n"
        "            os.environ.get('GHERKAI_KEPT_AND_READ'))\n")})
    assert typed(environment_guard(tmp_path, paths)) == _EnvGuard({}, ["GHERKAI_KEPT_BUT_NOT_READ"], [], [])


def test_a_name_read_through_a_constant_defined_in_another_module_of_the_scanned_tree_is_resolved_there(tmp_path):
    """扫描面的副本里新加两个文件：一个定义常量 NAME（一个没有列出的变量名），另一个 `from .new_names import NAME` 之后按它读环境变量。
    仓库里没有 new_names 这个模块：护栏从副本里取到那个常量，按名字报出那个变量与读它的位置。"""
    paths = _scan_surface_copy(tmp_path, added={
        "runtime/gherkai_runtime/new_names.py": "NAME = 'GHERKAI_NEW_UNLISTED'\n",
        "runtime/gherkai_runtime/new_reader.py": (
            "import os\n\nfrom .new_names import NAME\n\n\ndef chosen():\n    return os.environ.get(NAME)\n")})
    assert typed(environment_guard(tmp_path, paths)) == _EnvGuard(
        {"GHERKAI_NEW_UNLISTED": ["runtime/gherkai_runtime/new_reader.py:7"]}, [], [], [])


_ENV_SAMPLES = {
    "subscript": ("import os\ndef f():\n    return os.environ['A']\n", {"A": [3]}, []),
    "get": ("import os as _os\ndef f():\n    return _os.environ.get('A', 'x')\n", {"A": [3]}, []),
    "getenv": ("from os import getenv\ndef f():\n    return getenv('A')\n", {"A": [3]}, []),
    "in": ("import os\ndef f():\n    return 'A' in os.environ or 'B' not in os.environ\n", {"A": [3], "B": [3]}, []),
    "from-os-import-environ": ("from os import environ as env\ndef f():\n    return env.get('A')\n", {"A": [3]}, []),
    "f-string-pattern": ("import os\ndef f(engine):\n    return os.environ.get(f'GHERKAI_WORKER_{engine.upper()}_CWD')\n",
                         {"GHERKAI_WORKER_*_CWD": [3]}, []),
    "joined-literals": ("import os\n_P = 'GHERKAI_'\ndef f():\n    return os.getenv(_P + 'X')\n", {"GHERKAI_X": [4]}, []),
    "local-variable": ("import os\ndef f(engine):\n    key = f'GHERKAI_WORKER_{engine}_CMD'\n    return os.environ.get(key)\n",
                       {"GHERKAI_WORKER_*_CMD": [4]}, []),
    "module-constant": ("import os\nfrom typing import Final\nTOKEN: Final = 'T'\ndef f():\n    return os.environ.get(TOKEN, '')\n",
                        {"T": [5]}, []),
    "constant-of-another-module": ("import os\nfrom gherkai_deploy_aws import names\ndef f():\n    return os.environ.get(names.ASSETS)\n",
                                   {"ASSETS_DIR": [4]}, []),
    "constant-imported-relatively": ("import os\nfrom .names import ASSETS\ndef f():\n    return os.environ[ASSETS]\n",
                                     {"ASSETS_DIR": [4]}, []),
    "name-assigned-twice": ("import os\ndef f(flag):\n    key = 'A'\n    if flag:\n        key = 'B'\n    return os.environ.get(key)\n",
                            {}, [("f", 6, "os.environ.get(key)")]),
    "argument": ("import os\ndef f(name):\n    return os.environ.get(name)\n", {}, [("f", 3, "os.environ.get(name)")]),
    "whole-copy": ("import os\nclass C:\n    def run(self):\n        return dict(os.environ)\n", {}, [("C.run", 4, "dict(os.environ)")]),
    "handed-over": ("import os\ndef f(resolve):\n    return resolve(env=os.environ)\n", {}, [("f", 3, "env=os.environ")]),
    "written": ("import os\ndef f():\n    os.environ['A'] = '1'\n", {}, [("f", 3, "os.environ['A']")]),
    "argument-assigned-again": ("import os\ndef setting(name=None):\n    if name is None:\n        name = 'GHERKAI_STEPS_DIR'\n"
                                "    return os.environ.get(name)\n", {}, [("setting", 5, "os.environ.get(name)")]),
    "argument-shadows-a-constant": ("import os\nKEY = 'A'\ndef f(*, KEY):\n    return os.environ.get(KEY)\n", {},
                                    [("f", 4, "os.environ.get(KEY)")]),
    "inner-argument-shadows-an-outer-local": ("import os\ndef f():\n    key = 'A'\n    def g(key):\n        return os.environ.get(key)\n"
                                              "    return g\n", {}, [("f.g", 5, "os.environ.get(key)")]),
    "lambda-argument-shadows-a-constant": ("import os\nKEY = 'A'\nread = lambda KEY: os.environ.get(KEY)\n", {},
                                           [("<模块>", 3, "os.environ.get(KEY)")]),
    "comprehension-variable-shadows-a-constant": ("import os\nx = 'Z'\ndef f():\n    return [os.environ.get(x) for x in ('P', 'Q')]\n",
                                                  {}, [("f", 4, "os.environ.get(x)")]),
    "except-name-shadows-a-constant": ("import os\nKEY = 'A'\ndef f():\n    try:\n        return os.environ.get(KEY)\n"
                                       "    except OSError as KEY:\n        return KEY\n", {}, [("f", 5, "os.environ.get(KEY)")]),
    "match-capture-shadows-a-constant": ("import os\nKEY = 'A'\ndef f(value):\n    match value:\n        case str() as KEY:\n"
                                         "            return os.environ.get(KEY)\n", {}, [("f", 6, "os.environ.get(KEY)")]),
    "import-in-the-function-shadows-a-constant": ("import os\nKEY = 'A'\ndef f():\n    from json import KEY\n"
                                                  "    return os.environ.get(KEY)\n", {}, [("f", 5, "os.environ.get(KEY)")]),
    "global-rebinds-a-constant": ("import os\nKEY = 'A'\ndef change():\n    global KEY\n    KEY = 'B'\ndef f():\n"
                                  "    return os.environ.get(KEY)\n", {}, [("f", 7, "os.environ.get(KEY)")]),
    "nonlocal-rebinds-an-outer-local": ("import os\ndef f():\n    key = 'A'\n    def change():\n        nonlocal key\n        key = 'B'\n"
                                        "    change()\n    return os.environ.get(key)\n", {}, [("f", 8, "os.environ.get(key)")]),
    "f-string-without-a-literal-start": ("import os\ndef f(prefix):\n    return os.environ.get(f'{prefix}_TOKEN')\n", {},
                                         [("f", 3, "os.environ.get(f'{prefix}_TOKEN')")]),
    "constant-imported-in-the-function": ("import os\ndef f():\n    from .names import ASSETS\n    return os.environ[ASSETS]\n",
                                          {"ASSETS_DIR": [4]}, []),
}


@pytest.mark.parametrize("case", list(_ENV_SAMPLES))
def test_environment_reads_finds_each_form_of_reading_an_environment_variable(case):
    """每一种读法一格：按名字读到的写进名字（f-string 的格式化部分写成 `*`），名字定不下来的读取与别的用法记为位置；每一种绑定（参数、
    推导式的变量、except 与 match 捕获的名字、函数里的导入、global 与 nonlocal 声明）各一格，被绑定过不止一次、或被内层的绑定遮住的名字
    定不下来。"""
    source, names, sites = _ENV_SAMPLES[case]
    others = {"gherkai_deploy_aws.names": "ASSETS = 'ASSETS_DIR'\n"}
    assert environment_reads(source, "deploy_aws/gherkai_deploy_aws/m.py", others.get) == (names, sites)


def test_environment_reads_resolves_a_relative_import_inside_the_nova_act_worker():
    """Nova Act worker 的包在仓库里多一层目录（engines/novaact/gherkai_worker_novaact）：那里的相对导入按 worker 的包名还原，
    `from .constants import WARMUP` 在 lib 之下取到 gherkai_worker_novaact.lib.constants 的常量。"""
    source = "import os\nfrom .constants import WARMUP\ndef f():\n    return os.environ.get(WARMUP)\n"
    others = {"gherkai_worker_novaact.lib.constants": "WARMUP = 'GHERKAI_SESSION_WARMUP_URL'\n"}
    assert environment_reads(source, "engines/novaact/gherkai_worker_novaact/lib/m.py", others.get) == (
        {"GHERKAI_SESSION_WARMUP_URL": [4]}, [])


# ── 表格与树 ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _plain_output(monkeypatch):
    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)


_HINT = "未定位到 worker。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；或用 env GHERKAI_WORKER_MIDSCENE_CMD 显式指向它"
_HEADERS = ["引擎", "状态", "拉起命令", "来源", "说明"]
_ROWS = [["novaact", "可用", "/opt/venv/bin/python -m gherkai_worker_novaact", "env", "-"],
         ["midscene", "未定位到", "-", "-", _HINT],
         ["第三个", "不可用", "node bin.mjs", "path", "报出的 worker 协议版本是 1，本 CLI 是 2" * 3]]


@pytest.mark.parametrize("width", [None, 250, 120, 90, 80, 75, 69, 60, 45])
def test_parse_table_gives_back_every_cell_at_any_width(width):
    """同一张表按不同宽度渲染（不折行、刚好放下、说明列与命令列折成几行）：解析出的表头与各格都与渲染的输入相同。"""
    text = render_table(_HEADERS, _ROWS, wrap=[2, 4], width=width)
    folded = (2, 4) if width is not None and width < 200 else ()
    if folded:
        assert len(text.splitlines()) > len(_ROWS) + 3, text  # 确实折了行
    assert parse_table(text, folded=folded, end="") == Table(_HEADERS, _ROWS)


def test_a_folded_cell_equals_the_texts_that_fold_the_same_and_no_other():
    """折过行的格：折出同样各行的写法相等（「npm」恰好占满一行而后接空格，与没有空格的长词折断看不出差别），看得出差别的不等。"""
    text = render_table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npm i -g x"]], wrap=[1], width=32)
    [[_, cell]] = parse_table(text, folded=(1,), end="").rows
    assert cell.fragments == ("未定位到", "worker。装法：npm", "i -g x"), text
    assert cell == "未定位到 worker。装法：npm i -g x" and cell == "未定位到 worker。装法：npmi -g x"
    assert cell != "未定位到 worker。装法：npm -g x" and cell != "未定位到 worker。装法：npm i -g y"
    assert cell != "未定位到 worker。装法：npm i-g x" and cell != "未定位到worker。装法：npm i -g x"  # 不在折行处的空格照样要相同


def _folded_table() -> Table:
    """布置输入：上一条用例那张折了行的表（说明一格折成三行），按 folded=(1,) 解析。"""
    return parse_table(render_table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npm i -g x"]], wrap=[1], width=32), folded=(1,),
                       end="")


@pytest.mark.parametrize("expected, equal", [
    (Table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npm i -g x"]]), True),
    (Table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npmi -g x"]]), True),
    (Table(["引擎", "说明"], [["midscene", "未定位到 worker。装法：npm -g x"]]), False),
    (Table(["引擎", "说明"], [["midscene", _Text("未定位到 worker。装法：npm i -g x")]]), False),
    (Table(["引擎", "说明"], [[matching_text("mid.*"), "未定位到 worker。装法：npm i -g x"]]), True),
    (Table(["引擎", "说明"], [[matching_text("nova.*"), "未定位到 worker。装法：npm i -g x"]]), False),
], ids=["the-written-text", "a-writing-that-folds-the-same", "a-writing-that-folds-otherwise", "a-str-subclass",
        "matching-in-another-column", "matching-that-does-not-hold"])
def test_typed_compares_a_folded_cell_by_its_own_rule(expected, equal):
    """经 `typed` 比折了行的表：折行的格按它自己的规则比（期望是确切的 str，放进同样宽的列里折出同样的各行即相等），别的格照常按确切类型，
    期望里的匹配对象照常判定。"""
    assert [typed(_folded_table()) == expected, typed(_folded_table()) == typed(_folded_table())] == [equal, True]


def test_a_matching_object_on_a_folded_cell_is_given_the_text_the_cell_reads_back_as():
    """折行的格对着匹配对象时，判定函数拿到的是这一格推回的那一种读法（确切类型是 str）：这里「npm」恰好占满一行，推回的读法在折行处
    没有空格。"""
    seen: list = []
    noted = matching("<记下拿到的值>", lambda text: seen.append((type(text), text)) or True)
    got = typed(_folded_table()) == Table(["引擎", "说明"], [["midscene", noted]])
    assert (got, seen) == (True, [(str, "未定位到 worker。装法：npmi -g x")])


def test_parse_table_folds_back_full_width_text_without_spaces():
    text = render_table(["scope_id", "说明"], [["s1", "很长的说明" * 12], ["s2", "短"]], wrap=[1], width=50)
    assert parse_table(text, folded=(1,), end="") == Table(["scope_id", "说明"], [["s1", "很长的说明" * 12], ["s2", "短"]])


def test_parse_table_keeps_line_breaks_inside_a_cell_and_shows_none_as_a_dash():
    rows = [["r1", "第一行\n第二行", None], ["r2", "", "x\n\ny"]]
    assert parse_table(render_table(["run_id", "提示", "其它"], rows), end="") == Table(
        ["run_id", "提示", "其它"], [["r1", "第一行\n第二行", "-"], ["r2", "", "x\n\ny"]])


def test_parse_table_of_an_empty_table_has_no_rows():
    assert parse_table(render_table(["数据版本", "后端", "本次"], []), end="") == Table(["数据版本", "后端", "本次"], [])


def test_parse_table_tells_cells_apart_that_differ_only_in_one_column():
    one = parse_table(render_table(["a", "b", "c"], [["x", "yz", ""]]), end="")
    assert one == Table(["a", "b", "c"], [["x", "yz", ""]])
    assert one != Table(["a", "b", "c"], [["x", "y", "z"]]) and one != Table(["a", "b"], [["x", "yz"]])


def test_parse_table_keeps_a_bar_written_inside_a_cell():
    """格里的文字本身含竖线（两种框线各自的竖线）：它不在框线的竖线位置上，照样是格里的文字。"""
    assert parse_table(render_table(["a", "b"], [["x│y", "z"], ["p|q", "+"]]), end="") == Table(
        ["a", "b"], [["x│y", "z"], ["p|q", "+"]])


@pytest.mark.parametrize("text, message", [
    ("\x1b[31m╭───╮\x1b[0m", "输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）"),
    ("plain text", "不是表格：['plain text']"),
    ("a\nb\nc", "不是表格的框线：'a'"),
    ("╭───┬───╮\n│ a │ b │\n├───┼───┤\n│ x   y │\n╰───┴───╯", "第 4 格应是竖线：'│ x   y │'"),
    ("╭───┬───╮\n│ a │ b │\n├───┼───┤\n│   │ y │\n╰───┴───╯", "表格的第一行第一格是空的：'│   │ y │'"),
    ("+-------+\n| a | b |\n|---+---|\n| x   y |\n+-------+", "第 4 格应是竖线：'| x   y |'"),
    ("+-------+\n| a | b |\n|---+---|\n| x | y |\n+------+", "表格的几条框线不对齐"),
    ("+-------+\n│ a │ b │\n|---+---|\n│ x │ y │\n+-------+", "第 0 格应是竖线：'│ a │ b │'"),
    ("╭───┬───╮\n│ a │ b │\n|---+---|\n│ x │ y │\n╰───┴───╯", "表格没有表头下的分隔线"),
    ("╭───┬───╮\n│ a │ b │\n├───┼───┤\n│ x │ y │\n+-------+", "不是表格的框线：'+-------+'"),
], ids=["ansi", "one-line", "not-a-border", "bar-out-of-place", "first-cell-empty", "ascii-bar-out-of-place", "ascii-borders-differ",
        "ascii-border-with-rounded-bars", "rounded-border-with-an-ascii-separator", "rounded-table-with-an-ascii-bottom"])
def test_parse_table_rejects_text_that_is_not_a_plain_table(text, message):
    """不是表格的文字、竖线不在框线位置上的行、第一格空着的首行、上下框与分隔线对不上，以及一张表里两种框线混用，都抛出 ValueError。"""
    assert outcome(parse_table, text, end="") == Raised(ValueError, message)


@pytest.mark.parametrize("parse, render, end, message", [
    (parse_table, lambda: render_table(["run_id", "提示"], [["r1", "第一行\n"], ["r2", "x"]]), "",
     "表格的第 1 行（第一格是 'r1'）之下有一行各格全空：分不出是哪一格的文字以换行结尾，读不成确定的值"),
    (parse_output, lambda: "前言\n" + render_table(["run_id", "提示"], [["r1", "x"], ["r2", "第二行\n"]]) + "\n", "\n",
     "表格的第 2 行（第一格是 'r2'）之下有一行各格全空：分不出是哪一格的文字以换行结尾，读不成确定的值"),
    (parse_table, lambda: _rendered_on("ascii", render_table, ["id", "note"], [["r1", "line\n"]]), "",
     "表格的第 1 行（第一格是 'r1'）之下有一行各格全空：分不出是哪一格的文字以换行结尾，读不成确定的值"),
], ids=["data-row", "parse-output", "ascii"])
def test_parse_table_rejects_a_data_row_that_ends_in_a_line_blank_in_every_cell(parse, render, end, message):
    """被测代码让数据行里一格的文字以换行结尾，那一行之下多出一行各格全空：渲染出来看得见，却分不出是哪一格的文字以换行结尾，解析抛出
    ValueError，不当作补白略去。直接解析、经 parse_output 与 ASCII 框线各一格。"""
    assert outcome(parse, render(), end=end) == Raised(ValueError, message)


def test_parse_table_rejects_a_data_row_whose_cells_all_start_with_a_newline_as_the_row_above_ending_with_one():
    """数据行各格都以换行开头时，它的第一行各格全空、第一格空着，渲染出来与上一行有一格以换行结尾相同：分不出那一行空白属于哪一行，
    按上一行的规则抛出 ValueError；它是第一行时，按第一格空着的首行抛出。"""
    leading = render_table(["run_id", "提示"], [["r1", "x"], ["\nr2", "\ny"]])
    trailing = render_table(["run_id", "提示"], [["r1", "x\n"], ["r2", "y"]])
    first = render_table(["run_id", "提示"], [["\nr1", "\nx"]])
    assert (leading == trailing, outcome(parse_table, leading, end=""), outcome(parse_table, first, end="")) == (
        True, Raised(ValueError, "表格的第 1 行（第一格是 'r1'）之下有一行各格全空：分不出是哪一格的文字以换行结尾，读不成确定的值"),
        Raised(ValueError, "表格的第一行第一格是空的：'│        │      │'"))


def test_parse_table_keeps_a_blank_line_inside_a_cell_and_leaves_the_padding_of_the_other_cells_out():
    """一格的文字中间有空行、别的格只有一行：中间那一行各格全空，照旧是那一格里的空行；别的格下方的补白不进它们的文字。"""
    assert parse_table(render_table(["id", "a", "b"], [["r1", "甲\n\n乙", "丙"]]), end="") == Table(
        ["id", "a", "b"], [["r1", "甲\n\n乙", "丙"]])


@pytest.mark.parametrize("encoding, header, rows", [
    ("utf-8", ["a\nb", "c"], [["r1", "x"]]),
    ("utf-8", ["run_id", "提示\n"], [["r1", "x"]]),
    ("utf-8", ["run_id\n", "提示\n", ""], [["r1", "x\ny", ""]]),
    ("ascii", ["a\nb", "c"], [["r1", "x"]]),
    ("ascii", ["run_id", "note\n"], [["r1", "x"]]),
    ("ascii", ["run_id\n", "note\n", ""], [["r1", "x\ny", ""]]),
], ids=["shorter-cell", "ends-with-a-newline", "every-cell-ends-with-a-newline", "ascii-shorter-cell", "ascii-ends-with-a-newline",
        "ascii-every-cell-ends-with-a-newline"])
def test_parse_table_reads_the_header_aligned_to_the_bottom(encoding, header, rows):
    """渲染把表头底端对齐：较矮的表头格上方的空白是补白，不进它的文字；表头格末尾的换行渲染成它下方的空行，是格里的文字，有字的各格都以
    换行结尾、表头的最后一行各格全空时同样如此。整格没有字的表头格与数据格读成 ""。两种框线相同。"""
    assert parse_table(_rendered_on(encoding, render_table, header, rows), end="") == Table(header, rows)


@pytest.mark.parametrize("encoding, header", [
    ("utf-8", ["\nrun_id", "\n提示"]),
    ("ascii", ["\nrun_id", "\nnote"]),
], ids=["rounded", "ascii"])
def test_parse_table_rejects_a_header_whose_first_line_is_blank_in_every_cell(encoding, header):
    """表头各格的文字都以换行开头：表头的第一行各格全空，分不出是哪一格的文字以换行开头，解析抛出 ValueError，不当作补白略去。"""
    assert outcome(parse_table, _rendered_on(encoding, render_table, header, [["r1", "x"]]), end="") == Raised(
        ValueError, "表格的表头里，文字之上有一行各格全空：分不出是哪一格的文字以换行开头，读不成确定的值")


def test_parse_table_reads_a_header_folded_in_its_column_like_the_unfolded_one():
    """窄宽度下说明列的表头折成两行、别的表头格一行（渲染把它底端对齐）：经 `folded` 解析出的表头与宽度足够时读出的相同。"""
    rows = [["midscene", "not located. install: npm i -g x"]]
    narrow = render_table(["engine", "a long header note"], rows, wrap=[1], width=30)
    wide = render_table(["engine", "a long header note"], rows, wrap=[1])
    assert (narrow.split("\n")[1:3], parse_table(narrow, folded=(1,), end=""), parse_table(wide, end="")) == (
        ["│          │ a long header    │", "│ engine   │ note             │"],
        Table(["engine", "a long header note"], rows), Table(["engine", "a long header note"], rows))


def _sample_tree() -> TreeNode:
    root = TreeNode("run r1: aborted")
    job = root.add("job a  ✗ aborted")
    scenario = job.add("scenario 登录 (features/a.feature:3)")
    scenario.add("step 1 When 打开首页\n原因：页面没有响应")
    scenario.add("step 2 Then 看到标题")
    job.add("会话 sess-1\n  已停止")
    root.add("job b").add("    以空格开头的标签")
    return root


_SAMPLE_NODES = [(0, "run r1: aborted"), (1, "job a  ✗ aborted"), (2, "scenario 登录 (features/a.feature:3)"),
                 (3, "step 1 When 打开首页\n原因：页面没有响应"), (3, "step 2 Then 看到标题"), (2, "会话 sess-1\n  已停止"),
                 (1, "job b"), (2, "    以空格开头的标签")]


def test_parse_tree_gives_back_every_node_with_its_level():
    assert parse_tree(render_tree(_sample_tree()), end="") == Tree(_SAMPLE_NODES)


def test_parse_tree_tells_a_child_from_a_sibling():
    flat = TreeNode("root")
    flat.add("a")
    flat.add("b")
    nested = TreeNode("root")
    nested.add("a").add("b")
    assert parse_tree(render_tree(flat), end="") == Tree([(0, "root"), (1, "a"), (1, "b")])
    assert parse_tree(render_tree(nested), end="") == Tree([(0, "root"), (1, "a"), (2, "b")])


@pytest.mark.parametrize("text, message", [
    ("\x1b[2m├──\x1b[0m a", "输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）"),
    ("├── a", "不是一棵树：['├── a']"),
    ("`-- a", "不是一棵树：['`-- a']"),
    ("root\n│       └── too deep", "节点比上一个节点深了不止一层：'│       └── too deep'"),
    ("root\n|       `-- too deep", "节点比上一个节点深了不止一层：'|       `-- too deep'"),
    ("root\n├── a\nplain", "不是树的一行：'plain'"),
    ("root\n├── a\n`-- b", "不是树的一行：'`-- b'"),
    ("root\n+-- a\n└── b", "不是树的一行：'└── b'"),
    ("root\n+-- a\n│   `-- b", "不是树的一行：'│   `-- b'"),
], ids=["ansi", "starts-with-a-branch", "starts-with-an-ascii-branch", "too-deep", "ascii-too-deep", "not-a-tree-line",
        "ascii-branch-in-a-rounded-tree", "rounded-branch-in-an-ascii-tree", "rounded-guide-in-an-ascii-tree"])
def test_parse_tree_rejects_text_that_is_not_a_tree(text, message):
    """不是一棵树的文字、比上一个节点深了不止一层的节点、不是树的一行，以及一棵树里另一种写法出现在上一个节点的标签起点之前（引导线所在
    的那几格），都抛出 ValueError。"""
    assert outcome(parse_tree, text, end="") == Raised(ValueError, message)


@pytest.mark.parametrize("encoding, nodes", [
    ("utf-8", [(0, "root"), (1, "a\n+-- item"), (1, "c")]),
    ("ascii", [(0, "root"), (1, "a"), (2, "item"), (1, "c")]),
], ids=["utf-8", "ascii"])
def test_parse_tree_reads_what_starts_at_the_label_as_a_continuation_unless_it_is_a_branch_of_that_stream(encoding, nodes):
    """接在节点之下、从标签起点开始的文字是那个标签的续行，以另一种写法的分支开头也是；以这个输出流自己的分支开头时与子节点分不开，
    读成子节点：标签是「a」与「+-- item」两行时，两种输出流上解析的结果不同。"""
    root = TreeNode("root")
    root.add("a\n+-- item")
    root.add("c")
    assert parse_tree(_rendered_on(encoding, render_tree, root), end="") == Tree(nodes)


def test_parse_output_keeps_every_line_around_tables_and_trees():
    """一段输出里的文字行（含空行）、表格与树各成一段，次序不变；没有子节点的树就是一行文字。"""
    out = ("本机各引擎能否使用：\n" + render_table(["引擎", "状态"], [["novaact", "可用"]]) + "\n\n"
           + render_tree(_sample_tree()) + "\n" + render_tree(TreeNode("只有根")) + "\n末行\n")
    assert parse_output(out) == ["本机各引擎能否使用：", Table(["引擎", "状态"], [["novaact", "可用"]]), "", Tree(_SAMPLE_NODES),
                                 "只有根", "末行"]
    assert parse_output("") == []


@pytest.mark.parametrize("text, message", [
    ("末行没有换行", "输出的末行没有以换行结尾：'末行没有换行'"),
    ("\x1b[32mok\x1b[0m\n", "输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）"),
    ("╭───╮\n│ a │\n├───┤\n", "表格没有下框：'╭───╮'"),
    ("+---+\n| a |\n|---|\n", "表格没有下框：'+---+'"),
    ("+-------+\n| a | b |\n|---+---|\n| x | y |\n╰───┴───╯\n", "表格没有下框：'+-------+'"),
    ("root\n├── a\n`-- b\n", "不是树的一行：'`-- b'"),
], ids=["no-final-newline", "ansi", "table-without-a-bottom", "ascii-table-without-a-bottom", "ascii-table-with-a-rounded-bottom",
        "two-kinds-of-guides-in-a-tree"])
def test_parse_output_rejects_output_that_is_not_of_this_form(text, message):
    """末行没有换行、带颜色、表格没有下框，一张表里两种框线混用，以及一棵树里另一种写法出现在引导线的位置上，都抛出 ValueError。"""
    assert outcome(parse_output, text) == Raised(ValueError, message)


def _rendered_on(encoding: str, render, *args, **kwargs) -> str:
    """布置输入：标准输出的编码是 encoding 时 render(*args, **kwargs) 排出的文字（textui 按排版那一刻的标准输出选框线与转义）。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding=encoding))
        return render(*args, **kwargs)


def _deep_tree(root: str = "root") -> TreeNode:
    """布置输入：标签是 root 的根下四层的一条链（第一层的标签有两行），根下另有一个以空格开头的标签。"""
    tree = TreeNode(root)
    tree.add("a\n  second line").add("b").add("c").add("d")
    tree.add("    e")
    return tree


_DEEP_NODES = [(0, "root"), (1, "a\n  second line"), (2, "b"), (3, "c"), (4, "d"), (1, "    e")]
# 两种输出流上排出来的写法：表格的上框以什么开头，树里第一个引出节点的行以什么开头
_FRAMES_ON = {"utf-8": ("╭", "├── "), "ascii": ("+", "+-- "), "latin-1": ("+", "+-- ")}


@pytest.mark.parametrize("encoding", list(_FRAMES_ON))
def test_parse_table_reads_a_table_the_same_with_either_kind_of_border(encoding):
    """同一张表（多行的格、显示为「-」的 None、空格、格里的空格与竖线）在写得出与写不出圆角框线的输出流上渲染，解析出的 `Table` 相同；
    空表同样。"""
    table = _rendered_on(encoding, render_table, ["id", "note", "more"],
                         [["r1", "line one\nline two", None], ["r2", "", "x\n\ny"], ["r3", "a b|c", "+"]])
    empty = _rendered_on(encoding, render_table, ["data version", "backend"], [])
    assert (table[0], parse_table(table, end=""), empty[0], parse_table(empty, end="")) == (
        _FRAMES_ON[encoding][0], Table(["id", "note", "more"], [["r1", "line one\nline two", "-"], ["r2", "", "x\n\ny"], ["r3", "a b|c", "+"]]),
        _FRAMES_ON[encoding][0], Table(["data version", "backend"], []))


@pytest.mark.parametrize("encoding", list(_FRAMES_ON))
def test_parse_table_reads_a_folded_table_the_same_with_either_kind_of_border(encoding):
    """说明一格在格内折成三行的表，在两种输出流上解析出同样的 `Table`。"""
    text = _rendered_on(encoding, render_table, ["engine", "note"], [["midscene", "not located. install: npm i -g x"]], wrap=[1],
                        width=30)
    assert (text[0], len(text.split("\n")), parse_table(text, folded=(1,), end="")) == (
        _FRAMES_ON[encoding][0], 7, Table(["engine", "note"], [["midscene", "not located. install: npm i -g x"]]))


@pytest.mark.parametrize("root", ["root", "run r1\nsecond"], ids=["one-line-root", "two-line-root"])
@pytest.mark.parametrize("encoding", list(_FRAMES_ON))
def test_parse_tree_reads_a_tree_the_same_with_either_kind_of_guides(encoding, root):
    """根下四层、带多行标签与以空格开头的标签的树（根的标签一行或两行），在两种输出流上解析出同样的 `Tree`：引导线的写法按第一个引出
    节点的行认，根的续行不引出节点。"""
    text = _rendered_on(encoding, render_tree, _deep_tree(root))
    assert (text.split("\n")[root.count("\n") + 1][:4], parse_tree(text, end="")) == (
        _FRAMES_ON[encoding][1], Tree([(0, root), *_DEEP_NODES[1:]]))


@pytest.mark.parametrize("encoding", list(_FRAMES_ON))
def test_parse_output_reads_tables_and_trees_the_same_with_either_kind_of_frames(encoding):
    """一段输出里的文字行、表格与树在两种输出流上逐段解析出同样的结果。"""
    out = ("before\n" + _rendered_on(encoding, render_table, ["k", "v"], [["a", "1"]]) + "\n"
           + _rendered_on(encoding, render_tree, _deep_tree()) + "\nafter\n")
    assert parse_output(out) == ["before", Table(["k", "v"], [["a", "1"]]), Tree(_DEEP_NODES), "after"]


def test_parse_output_keeps_a_line_that_starts_with_a_plus_as_text_beside_an_ascii_table():
    """以「+」开头、却不是只由「+」与「-」组成且两端是「+」的行（计数、差异标记一类）照旧各成一行文字，不被当成 ASCII 表格的上框；
    紧挨着的 ASCII 表格照常解析。"""
    table = _rendered_on("ascii", render_table, ["k", "v"], [["a", "1"]])
    out = "+1 新增\n+--x\n+-x-+\n" + table + "\n+ 另一行\n"
    assert (table[0], parse_output(out)) == ("+", ["+1 新增", "+--x", "+-x-+", Table(["k", "v"], [["a", "1"]]), "+ 另一行"])


def test_parse_output_reads_an_ascii_table_and_a_tree_in_line_characters_in_one_output():
    """写不出圆角、写得出线条字符的输出流（Shift_JIS）上，textui 让表格用 ASCII 框线、树照旧用线条字符：同一段输出里的这两种照常解析。"""
    table = _rendered_on("shift_jis", render_table, ["k", "v"], [["a", "1"]])
    tree_text = _rendered_on("shift_jis", render_tree, _deep_tree())
    assert (table[0], tree_text.split("\n")[1][:4], parse_output(table + "\n" + tree_text + "\n")) == (
        "+", "├── ", [Table(["k", "v"], [["a", "1"]]), Tree(_DEEP_NODES)])

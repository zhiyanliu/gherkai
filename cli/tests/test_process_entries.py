"""起真实子进程的共用入口（cli/tests/_exits.py 的「起真实子进程」一段）自己的用例。

每格一条，从辅助的公开函数进入，出口整份比对：返回的 `WorkerExit`、交回的那一行、抛出物的确切类型与整句、让用例失败时的整句与写回
测试进程的两条流；以时长立名的几格另核用时。子进程都是 `sys.executable -c` 的小脚本（交给 Nova Act worker 描述符的那一格执行真实的
worker），都在用例结束之前结束；留下后代进程的几格由用例自己结束那个后代进程。
"""
from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _exits import (KEEP_OPEN, Raised, WorkerExit, matching_text, novaact_worker_exit, outcome, process_bytes, process_exit,
                    running_process, typed, wait_for_path, worker_env)

REPO = Path(__file__).resolve().parents[2]
_NOT_A_JOB = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_GONE = Raised(ProcessLookupError, "[Errno 3] No such process")
_SLEEP = "import time; time.sleep(60)"
_READY_THEN_SLEEP = "import time; print('就绪', flush=True); time.sleep(60)"
# 起一个继承两条输出流、执行 time.sleep(60) 的孙进程，写出一行，最后把孙进程的进程号写进 argv[1]（这个文件的修改时刻是子进程结束
# 之前的那一刻），然后退出
_LEAVES_A_GRANDCHILD = ("import subprocess, sys; g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                        "print('孙进程已起', flush=True); open(sys.argv[1], 'w').write(str(g.pid))")
# 写出自己的 SIGINT、SIGQUIT、SIGHUP 的处置与信号屏蔽字
_SIGNAL_STATE = ("import signal; names = {signal.SIG_DFL: 'SIG_DFL', signal.SIG_IGN: 'SIG_IGN'}; "
                 "print(*[names.get(signal.getsignal(s)) or signal.getsignal(s).__name__ for s in (signal.SIGINT, signal.SIGQUIT, "
                 "signal.SIGHUP)], [s.name for s in sorted(signal.pthread_sigmask(signal.SIG_BLOCK, []))])")


def _py(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def _read_to_eof(fd: int) -> bytes:
    chunks = []
    while chunk := os.read(fd, 65536):
        chunks.append(chunk)
    return b"".join(chunks)


def _written_back(monkeypatch) -> dict[str, io.StringIO]:
    """把测试进程的两条标准流换成内存里的文字流：辅助没有交回出口时写回的两条流落在这里，用例整份读出。在用例的函数体里调用（或经
    下面两个函数）：测试框架在夹具布置好之后、函数体执行之前才把自己捕获输出的流装回去。"""
    streams = {"out": io.StringIO(), "err": io.StringIO()}
    monkeypatch.setattr(sys, "stdout", streams["out"])
    monkeypatch.setattr(sys, "stderr", streams["err"])
    return streams


def _failed(monkeypatch, body) -> tuple[str, str, str]:
    """执行 body 一次，它须以 `pytest.fail` 结束；返回那一句说明与写回测试进程的标准输出、标准错误。"""
    written_back = _written_back(monkeypatch)
    with pytest.raises(pytest.fail.Exception) as failed:
        body()
    return failed.value.msg, written_back["out"].getvalue(), written_back["err"].getvalue()


def _raised(monkeypatch, body) -> tuple[object, str, str]:
    """执行 body 一次（以 `outcome` 取它抛出的）；返回它的结果与写回测试进程的标准输出、标准错误。"""
    written_back = _written_back(monkeypatch)
    got = outcome(body)
    return got, written_back["out"].getvalue(), written_back["err"].getvalue()


def _until_ended(proc, limit: float = 10) -> bool:
    """轮询 `running`，直到直接子进程结束或过了 limit 秒；返回最后一次的 `running`。"""
    deadline = time.monotonic() + limit
    while proc.running and time.monotonic() < deadline:
        time.sleep(0.01)
    return proc.running


@pytest.fixture
def grandchild(tmp_path):
    """留下孙进程的子进程在结束之前把孙进程的进程号写在这里；用例结束时结束那个孙进程（辅助把后代进程留给用例）。"""
    record = tmp_path / "grandchild.pid"
    yield record
    if record.exists():
        os.kill(int(record.read_bytes().decode("utf-8")), signal.SIGKILL)


def _since_the_child_ended(record: Path) -> float:
    """留下孙进程的子进程结束之前写下 record，从那一刻到现在过了多少秒。"""
    return time.time() - record.stat().st_mtime


# ── 附加描述符 ────────────────────────────────────────────────────────────────

def test_process_exit_hands_the_passed_descriptor_to_the_child_and_leaves_it_open():
    """交给子进程的描述符在子进程里同号可用：子进程往它写，用例从另一端整份读回；辅助交回之后这个描述符仍开着，用例接着往里写。"""
    r, w = os.pipe()
    try:
        got = process_exit(_py("import os, sys; os.write(int(sys.argv[1]), '子进程写的\\n'.encode())", str(w)), pass_fds=(w,))
        os.write(w, "用例自己写的\n".encode())
    finally:
        os.close(w)
    try:
        assert (got, _read_to_eof(r)) == (WorkerExit(0, "", ""), "子进程写的\n用例自己写的\n".encode())
    finally:
        os.close(r)


def test_novaact_worker_exit_hands_the_events_descriptor_to_the_worker():
    """EVENTS_FD 指向交给 worker 的描述符：空输入的那一条拒绝事件写到这个描述符上，标准输出为空。"""
    r, w = os.pipe()
    try:
        got = novaact_worker_exit(env=worker_env(EVENTS_FD=str(w)), pass_fds=(w,))
    finally:
        os.close(w)
    try:
        assert (got, _read_to_eof(r)) == (
            WorkerExit(0, "", f"worker: precheck failed — {_NOT_A_JOB}\n"),
            ('{"type": "scope_done", "scopeId": "unknown", "status": "error", "errorType": "precheck_failed", '
             f'"message": "{_NOT_A_JOB}"}}\n').encode())
    finally:
        os.close(r)


def test_running_process_hands_the_passed_descriptor_to_the_child():
    r, w = os.pipe()
    try:
        with running_process(_py("import os, sys; os.write(int(sys.argv[1]), b'to the fd\\n')", str(w)), pass_fds=(w,)) as proc:
            got = proc.wait()
    finally:
        os.close(w)
    try:
        assert (got, _read_to_eof(r)) == (WorkerExit(0, "", ""), b"to the fd\n")
    finally:
        os.close(r)


# ── 原始字节 ──────────────────────────────────────────────────────────────────

def test_process_bytes_takes_both_streams_as_the_bytes_written():
    code = "import sys; sys.stdout.buffer.write(b'\\xe4\\xb8\\xad\\xff bad\\n'); sys.stderr.buffer.write(b'caf\\xe9')"
    assert process_bytes(_py(code)) == WorkerExit(0, b"\xe4\xb8\xad\xff bad\n", b"caf\xe9")


def test_process_bytes_feeds_stdin_and_takes_the_encoding_the_child_writes():
    """stdin 与 env 同 process_exit：PYTHONIOENCODING 设成 latin-1 时子进程把读到的文字按 latin-1 写出。"""
    code = "import sys; sys.stdout.write(sys.stdin.buffer.read().decode('utf-8'))"
    assert process_bytes(_py(code), stdin="café\n", env=worker_env(PYTHONIOENCODING="latin-1")) == WorkerExit(0, b"caf\xe9\n", b"")


def test_running_process_with_raw_gives_bytes_lines_and_a_bytes_exit():
    code = "import sys; sys.stdout.buffer.write(b'\\xff ready\\n'); sys.stdout.flush(); sys.stdin.read(); sys.stderr.buffer.write(b'\\xfe')"
    with running_process(_py(code), stdin=KEEP_OPEN, raw=True) as proc:
        line = proc.wait_line("stdout", b"\xff ready\n")
        proc.close_stdin()
        got = proc.wait()
    assert (line, got) == (b"\xff ready\n", WorkerExit(0, b"\xff ready\n", b"\xfe"))


# ── 与运行中的进程交互 ────────────────────────────────────────────────────────

def test_running_process_waits_for_a_line_then_signals_and_takes_the_whole_exit():
    """等子进程写出就绪的一行，再对它发信号：它的处理器写一行、以 3 结束。整份出口里有等到的那一行。"""
    code = ("import signal, sys, time\n"
            "def stop(*_):\n"
            "    print('收到信号', flush=True)\n"
            "    sys.exit(3)\n"
            "signal.signal(signal.SIGUSR1, stop)\n"
            "print('就绪', flush=True)\n"
            "time.sleep(60)\n")
    with running_process(_py(code)) as proc:
        line = proc.wait_line("stdout", "就绪\n")
        proc.send(signal.SIGUSR1)
        got = proc.wait()
    assert (line, got) == ("就绪\n", WorkerExit(3, "就绪\n收到信号\n", ""))


def test_running_process_writes_stdin_in_pieces_then_closes_it():
    code = "import sys\nfor line in sys.stdin:\n    print('读到', repr(line), flush=True)\nprint('读完')\n"
    with running_process(_py(code), stdin=KEEP_OPEN) as proc:
        proc.write("第一段\n")
        first = proc.wait_line("stdout")
        proc.write(b"\xe7\xac\xac\xe4\xba\x8c")
        proc.write("段\n")
        proc.close_stdin()
        got = proc.wait()
    assert (first, got) == ("读到 '第一段\\n'\n", WorkerExit(0, "读到 '第一段\\n'\n读到 '第二段\\n'\n读完\n", ""))


# 等标准输入可读 1 秒，写出结果，再读到文件结束、写出读到了什么
_STDIN_STATE = ("import select, sys\n"
                "readable, _, _ = select.select([sys.stdin], [], [], 1)\n"
                "print('标准输入可读' if readable else '1 秒之内标准输入没有可读的', flush=True)\n"
                "print('读到', repr(sys.stdin.read()))\n")


def test_running_process_keeps_stdin_open_and_the_child_reads_no_end_of_file_until_it_is_closed():
    with running_process(_py(_STDIN_STATE), stdin=KEEP_OPEN) as proc:
        line = proc.wait_line("stdout")
        proc.close_stdin()
        got = proc.wait()
    assert (line, got) == ("1 秒之内标准输入没有可读的\n", WorkerExit(0, "1 秒之内标准输入没有可读的\n读到 ''\n", ""))


@pytest.mark.parametrize("stdin, read", [(None, ""), (b"\xe4\xb8\x80", "一"), ("给出的", "给出的")], ids=["none", "bytes", "str"])
def test_running_process_gives_an_empty_or_the_given_stdin_and_closes_it(stdin, read):
    """不给 stdin 时子进程读到的是空输入；bytes 与 str（按 UTF-8 编码）一次写完再关：子进程读得到文件结束。"""
    with running_process(_py(_STDIN_STATE), stdin=stdin) as proc:
        got = proc.wait()
    assert got == WorkerExit(0, f"标准输入可读\n读到 {read!r}\n", "")


def test_running_process_gives_worker_env_when_no_env_is_given(monkeypatch):
    """不给 env 时用 worker_env()：测试进程里设着的 RUN_ID 与 AWS_REGION 不传下去，关掉实例元数据凭证查询的那一项在。"""
    monkeypatch.setenv("RUN_ID", "from-the-test-process")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    code = "import os; print(*[repr(os.environ.get(k)) for k in ('RUN_ID', 'AWS_REGION', 'AWS_EC2_METADATA_DISABLED')])"
    with running_process(_py(code)) as proc:
        got = proc.wait()
    assert got == WorkerExit(0, "None None 'true'\n", "")


def test_running_process_ends_with_the_negative_signal_number_when_a_signal_ends_it():
    with running_process(_py(_READY_THEN_SLEEP)) as proc:
        proc.wait_line("stdout", "就绪\n")
        proc.send(signal.SIGTERM)
        got = proc.wait()
    assert got == WorkerExit(-signal.SIGTERM, "就绪\n", "")


def test_running_turns_false_once_the_child_has_ended_before_any_wait():
    """子进程写完一行就退出：没有调用 wait，`running` 也在它结束之后变为 False。"""
    with running_process(_py("print('写完')")) as proc:
        proc.wait_line("stdout", "写完\n")
        still_running = _until_ended(proc)
        got = proc.wait()
    assert (still_running, got) == (False, WorkerExit(0, "写完\n", ""))


def test_wait_line_looks_on_from_the_last_line_it_gave_and_skips_the_lines_that_do_not_match():
    """各条流各自往下看：交回过的与跳过的行不再看；expected 可以是匹配对象；流结束时末尾没有换行的那一段也是一行。"""
    code = "import sys; print('a'); print('b 1'); print('b 2'); print('c', file=sys.stderr); sys.stdout.write('末尾')"
    with running_process(_py(code)) as proc:
        lines = [proc.wait_line("stdout", matching_text(r"b \d\n")), proc.wait_line("stdout"), proc.wait_line("stderr"),
                 proc.wait_line("stdout", "末尾")]
        got = proc.wait()
    assert (lines, got) == (["b 1\n", "b 2\n", "c\n", "末尾"], WorkerExit(0, "a\nb 1\nb 2\n末尾", "c\n"))


def test_wait_closed_returns_when_both_streams_are_closed_while_the_child_runs_on():
    """子进程关掉自己的两条输出流之后接着执行：wait_closed 在它结束之前返回，这时它仍在执行；结束之后整份出口里是关闭之前写出的。"""
    code = "import os, sys; print('关闭之前', flush=True); os.close(1); os.close(2); sys.stdin.read()"
    with running_process(_py(code), stdin=KEEP_OPEN) as proc:
        closed = (proc.wait_closed(), proc.running)
        proc.close_stdin()
        got = proc.wait()
    assert (closed, proc.running, got) == ((None, True), False, WorkerExit(0, "关闭之前\n", ""))


def test_wait_for_path_returns_once_the_child_writes_the_ready_file(tmp_path):
    ready = tmp_path / "ready"
    code = "import sys, time; time.sleep(0.2); open(sys.argv[1], 'w').close(); sys.stdin.read()"
    with running_process(_py(code, str(ready)), stdin=KEEP_OPEN) as proc:
        waited = (wait_for_path(ready), ready.exists(), proc.running)
        proc.close_stdin()
        got = proc.wait()
    assert (waited, got) == ((None, True, True), WorkerExit(0, "", ""))


@pytest.mark.parametrize("given, resolved", [("never", "never"), ("link/never", "real/never")], ids=["relative", "through-a-link"])
def test_wait_for_path_fails_with_the_resolved_absolute_path(tmp_path, monkeypatch, given, resolved):
    """给出的是相对路径、或经过符号链接时，说明里是解析之后的绝对路径。"""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.chdir(tmp_path)
    assert _failed(monkeypatch, lambda: wait_for_path(Path(given), timeout=0.2)) == (
        f"wait_for_path 等待的 0.2 秒之内 {tmp_path.resolve() / resolved} 没有出现", "", "")


def test_two_running_processes_overlap_and_neither_holds_the_other_s_pipes():
    """两个块同时开着：后起的子进程不继承先起那个的管道，先关先起那个的标准输入，它照样读到文件结束；各自取回自己的出口。"""
    code = "import sys; print(sys.argv[1], flush=True); sys.stdin.read()"
    with running_process(_py(code, "一"), stdin=KEEP_OPEN) as first, running_process(_py(code, "二"), stdin=KEEP_OPEN) as second:
        lines = [first.wait_line("stdout"), second.wait_line("stdout")]
        first.close_stdin()
        got_first = first.wait()
        second.close_stdin()
        got_second = second.wait()
    assert (lines, got_first, got_second) == (["一\n", "二\n"], WorkerExit(0, "一\n", ""), WorkerExit(0, "二\n", ""))


def test_wait_after_the_block_gives_the_same_exit():
    with running_process(_py("print('写完')")) as proc:
        inside = proc.wait()
    assert (inside, proc.wait()) == (WorkerExit(0, "写完\n", ""), WorkerExit(0, "写完\n", ""))


@pytest.mark.parametrize("entry", ["running_process", "process_exit"])
def test_a_returned_exit_writes_nothing_back(monkeypatch, entry):
    """交回了出口的，两条流只在出口里，不写回测试进程。"""
    written_back = _written_back(monkeypatch)
    code = "import sys; print('出'); print('错', file=sys.stderr)"
    if entry == "process_exit":
        got = process_exit(_py(code))
    else:
        with running_process(_py(code)) as proc:
            got = proc.wait()
    assert (got, written_back["out"].getvalue(), written_back["err"].getvalue()) == (WorkerExit(0, "出\n", "错\n"), "", "")


@pytest.mark.parametrize("stdin", [None, b"x", KEEP_OPEN], ids=["none", "bytes", "keep-open"])
def test_the_entries_leave_no_descriptor_open_in_the_test_process(stdin):
    """块结束、一次执行到结束的入口返回之后，测试进程里开着的描述符与之前相同：输出管道、标准输入与辅助自己的管道都已关闭。"""
    before = sorted(os.listdir("/dev/fd"))
    with running_process(_py("print('写完')"), stdin=stdin) as proc:
        got = proc.wait()
    after_the_block = sorted(os.listdir("/dev/fd"))
    exited = process_exit(_py("print('写完')"), stdin=None if stdin is KEEP_OPEN else stdin)
    assert (got, exited, after_the_block, sorted(os.listdir("/dev/fd"))) == (
        WorkerExit(0, "写完\n", ""), WorkerExit(0, "写完\n", ""), before, before)


# ── 等不到、块结束时还在、块里抛出 ────────────────────────────────────────────

def test_wait_line_fails_with_the_streams_so_far_when_the_line_does_not_come_in_time(monkeypatch):
    pids = []

    def body():
        with running_process(_py("import time; print('别的', flush=True); time.sleep(60)")) as proc:
            pids.append(proc.pid)
            proc.wait_line("stdout", "别的\n")
            proc.wait_line("stdout", "就绪\n", timeout=0.3)

    assert (_failed(monkeypatch, body), outcome(os.kill, pids[0], 0)) == ((
        "running_process 的子进程在 wait_line 等待的 0.3 秒之内没有在标准输出上写出与 '就绪\\n' 相等的一行。至此的标准输出是 '别的\\n'，"
        "标准错误是 ''", "别的\n", ""), _GONE)


def test_wait_line_fails_at_once_when_the_stream_ends_without_the_line(monkeypatch):
    """等的流结束了（子进程读到标准输入的文件结束之后退出）：不等时限、也不等两条流关闭的那两秒，当场失败。"""
    elapsed = []

    def body():
        with running_process(_py("import sys; print('别的', flush=True); sys.stdin.read()"), stdin=KEEP_OPEN) as proc:
            proc.wait_line("stdout", "别的\n")
            started = time.monotonic()
            proc.close_stdin()
            try:
                proc.wait_line("stdout", "就绪\n")
            finally:
                elapsed.append(time.monotonic() - started)

    assert (_failed(monkeypatch, body), elapsed[0] < 1.5) == ((
        "running_process 的子进程的标准输出已经结束，没有写出与 '就绪\\n' 相等的一行。至此的标准输出是 '别的\\n'，标准错误是 ''",
        "别的\n", ""), True)


@pytest.mark.parametrize("closes", ["", "os.close(1); ", "os.close(2); "], ids=["neither", "only-stdout", "only-stderr"])
def test_wait_closed_fails_unless_both_streams_are_closed(monkeypatch, closes):
    """两条流都关闭才算：一条也没有关、或只关了其中一条，wait_closed 都等到它的 timeout 失败。"""
    def body():
        with running_process(_py(f"import os, sys; print('写了', flush=True); {closes}sys.stdin.read()"), stdin=KEEP_OPEN) as proc:
            proc.wait_line("stdout", "写了\n")
            proc.wait_closed(timeout=0.3)

    assert _failed(monkeypatch, body) == (
        "running_process 的子进程在 wait_closed 等待的 0.3 秒之内没有关闭两条输出流。至此的标准输出是 '写了\\n'，标准错误是 ''",
        "写了\n", "")


def test_wait_ends_the_child_and_fails_when_it_does_not_end_in_time(monkeypatch):
    pids = []

    def body():
        with running_process(_py(_READY_THEN_SLEEP)) as proc:
            pids.append(proc.pid)
            proc.wait_line("stdout", "就绪\n")
            proc.wait(timeout=0.3)

    assert (_failed(monkeypatch, body), outcome(os.kill, pids[0], 0)) == ((
        "running_process 的子进程在 wait 等待的 0.3 秒之内没有结束，已向它发出 SIGTERM（退出码 -15）。至此的标准输出是 '就绪\\n'，"
        "标准错误是 ''", "就绪\n", ""), _GONE)


def test_a_block_that_ends_with_the_child_still_running_ends_it_and_fails(monkeypatch):
    pids = []

    def body():
        with running_process(_py("import time; print('还在', flush=True); time.sleep(60)")) as proc:
            pids.append(proc.pid)
            proc.wait_line("stdout", "还在\n")

    assert (_failed(monkeypatch, body), outcome(os.kill, pids[0], 0)) == ((
        "running_process 的块结束时子进程还没有结束，已向它发出 SIGTERM（退出码 -15）。至此的标准输出是 '还在\\n'，标准错误是 ''",
        "还在\n", ""), _GONE)


@pytest.mark.parametrize("way, limit, sentence, out", [
    ("block-end", 0, "running_process 的块结束时子进程还没有结束，已向它发出 SIGTERM 与 SIGKILL（退出码 -9）。至此的标准输出是 "
                     "'就绪\\n'，标准错误是 ''", "就绪\n"),
    ("wait-timeout", 0.3, "running_process 的子进程在 wait 等待的 0.3 秒之内没有结束，已向它发出 SIGTERM 与 SIGKILL（退出码 -9）。"
                          "至此的标准输出是 '就绪\\n'，标准错误是 ''", "就绪\n"),
    ("block-time-limit", 0.5, "running_process 的子进程超过 0.5 秒（这个块的时限）没有结束，已向它发出 SIGTERM 与 SIGKILL（退出码 "
                              "-9）。至此的标准输出是 ''，标准错误是 ''", ""),
], ids=["block-end", "wait-timeout", "block-time-limit"])
def test_a_child_that_ignores_sigterm_gets_sigkill_five_seconds_after_it(monkeypatch, way, limit, sentence, out):
    """辅助结束子进程的三条路（块结束时还在、wait 等到自己的 timeout、到了块的时限）都先发 SIGTERM，5 秒之后仍在再发 SIGKILL。用时：
    前两格从等到就绪的一行算起，到了块的时限的一格从起子进程之前算起（块的时限从起子进程算起，子进程这时可能还没有写出一行）。"""
    started = []

    def body():
        started.append(time.monotonic())
        timed_out = way == "block-time-limit"
        with running_process(_py(_SLEEP if timed_out else _READY_THEN_SLEEP), ignored=(signal.SIGTERM,),
                             timeout=0.5 if timed_out else 120) as proc:
            if not timed_out:
                proc.wait_line("stdout", "就绪\n")
                started.append(time.monotonic())
            if way == "wait-timeout":
                proc.wait(timeout=0.3)
            elif timed_out:
                proc.wait()

    got = _failed(monkeypatch, body)
    elapsed = time.monotonic() - started[-1]
    assert (got, limit + 5 <= elapsed < limit + 7) == ((sentence, out, ""), True)


# 收到 SIGTERM 时写一行，之后照旧停在 time.sleep 里
_NOTES_SIGTERM = ("import signal, time\n"
                  "signal.signal(signal.SIGTERM, lambda *_: print('收到 SIGTERM', flush=True))\n"
                  "print('就绪', flush=True)\n"
                  "while True:\n"
                  "    time.sleep(60)\n")


def test_process_exit_past_its_timeout_sends_sigterm_then_sigkill_five_seconds_later_and_raises(monkeypatch):
    """一次执行到结束的入口超过时限：子进程先收到 SIGTERM（它写出的那一行在异常带着的标准输出里），5 秒之后仍在再收到 SIGKILL；照
    subprocess.run 抛出 TimeoutExpired，至此取到的两条流写回测试进程。"""
    cmd = _py(_NOTES_SIGTERM)
    started = time.monotonic()
    got = _raised(monkeypatch, lambda: process_exit(cmd, timeout=2))
    elapsed = time.monotonic() - started
    assert (got, got[0].error.output, got[0].error.stderr, 7 <= elapsed < 9) == (
        (Raised(subprocess.TimeoutExpired, f"Command '{cmd}' timed out after 2 seconds"), "就绪\n收到 SIGTERM\n", ""),
        "就绪\n收到 SIGTERM\n".encode(), b"", True)


def test_the_block_time_limit_ends_the_child_even_while_the_case_waits_on_its_own_pipe(monkeypatch):
    """用例自己等在子进程不写的管道上：到了块的时限辅助结束子进程，这次读随之读到文件结束；块结束时以超时失败。"""
    r, w = os.pipe()
    pids = []

    def body():
        try:
            with running_process(_py(_SLEEP), pass_fds=(w,), timeout=0.5) as proc:
                os.close(w)
                pids.append(proc.pid)
                assert os.read(r, 1) == b""
        finally:
            os.close(r)

    assert (_failed(monkeypatch, body), outcome(os.kill, pids[0], 0)) == ((
        "running_process 的子进程超过 0.5 秒（这个块的时限）没有结束，已向它发出 SIGTERM（退出码 -15）。至此的标准输出是 ''，标准错误"
        "是 ''", "", ""), _GONE)


@pytest.mark.parametrize("method, timeout", [("wait_line", None), ("wait_line", 30), ("wait_closed", None), ("wait_closed", 30),
                                             ("wait", None), ("wait", 30)])
def test_a_wait_that_reaches_the_block_time_limit_ends_the_child_and_fails_with_the_time_limit(monkeypatch, method, timeout):
    """不给 timeout、或给出的比块剩下的时限长：三种等待都等到块的时限，辅助结束子进程，以块的时限失败。"""
    def body():
        with running_process(_py(_SLEEP), timeout=1) as proc:
            if method == "wait_line":
                proc.wait_line("stdout", "不会来\n", timeout=timeout)
            else:
                getattr(proc, method)(timeout=timeout)

    assert _failed(monkeypatch, body) == (
        "running_process 的子进程超过 1 秒（这个块的时限）没有结束，已向它发出 SIGTERM（退出码 -15）。至此的标准输出是 ''，标准错误是 ''",
        "", "")


def test_a_write_blocked_on_a_full_pipe_ends_with_the_time_limit(monkeypatch):
    """子进程不读标准输入，用例往里写的比管道装得下的多：写一直等到块的时限，辅助结束子进程，写随之中止，以块的时限失败。"""
    def body():
        with running_process(_py(_READY_THEN_SLEEP), stdin=KEEP_OPEN, timeout=3) as proc:
            proc.wait_line("stdout", "就绪\n")
            proc.write(b"x" * (1 << 20))

    assert _failed(monkeypatch, body) == (
        "running_process 的子进程超过 3 秒（这个块的时限）没有结束，已向它发出 SIGTERM（退出码 -15）。至此的标准输出是 '就绪\\n'，"
        "标准错误是 ''", "就绪\n", "")


def test_a_write_to_a_child_that_has_ended_raises_the_broken_pipe(monkeypatch):
    """子进程已结束、不再读标准输入，块的时限也没有到：write 抛出写入遇到的 BrokenPipeError，至此取到的两条流写回测试进程。"""
    def body():
        with running_process(_py("print('写完')"), stdin=KEEP_OPEN) as proc:
            proc.wait_line("stdout", "写完\n")
            _until_ended(proc)
            proc.write(b"x\n")

    assert _raised(monkeypatch, body) == (Raised(BrokenPipeError, "[Errno 32] Broken pipe"), "写完\n", "")


def test_an_exception_in_the_block_ends_the_child_and_comes_out_as_it_was(monkeypatch):
    raised = LookupError("块里的异常")
    pids = []

    def body():
        with running_process(_py("import sys, time; print('写到一半', file=sys.stderr, flush=True); time.sleep(60)")) as proc:
            pids.append(proc.pid)
            proc.wait_line("stderr", "写到一半\n")
            raise raised

    got = _raised(monkeypatch, body)
    assert (got, got[0].error is raised, outcome(os.kill, pids[0], 0)) == (
        (Raised(LookupError, "块里的异常"), "", "写到一半\n"), True, _GONE)


_HELD = "它的后代进程仍持有输出管道：子进程结束 2 秒之后两条流仍没有都关闭。至此的标准输出是 '孙进程已起\\n'，标准错误是 ''"


@pytest.mark.parametrize("entry", ["running_process", "process_exit"])
def test_descendants_holding_the_output_pipes_end_the_wait_two_seconds_after_the_child(monkeypatch, entry, grandchild):
    """直接子进程结束之后，它起的孙进程继承了两条输出流、一直不关：两秒之后不再读，以写明这一点的一句失败；孙进程留给用例结束。"""
    def body():
        if entry == "process_exit":
            process_exit(_py(_LEAVES_A_GRANDCHILD, str(grandchild)))
        else:
            with running_process(_py(_LEAVES_A_GRANDCHILD, str(grandchild))) as proc:
                proc.wait()

    got = _failed(monkeypatch, body)
    assert (got, 2 <= _since_the_child_ended(grandchild) < 3.5) == (
        (f"{entry} 的子进程已结束（退出码 0），{_HELD}", "孙进程已起\n", ""), True)


@pytest.mark.parametrize("method, timeout, sentence", [
    ("wait_line", 0.5, "running_process 的子进程在 wait_line 等待的 0.5 秒之内没有在标准输出上写出与 '不会来\\n' 相等的一行，已结束"
                       "（退出码 0）。"),
    ("wait_line", None, "running_process 的子进程在这个块的时限（3 秒）之内没有在标准输出上写出与 '不会来\\n' 相等的一行，已结束"
                        "（退出码 0）。"),
    ("wait_line", 30, "running_process 的子进程在这个块的时限（3 秒）之内没有在标准输出上写出与 '不会来\\n' 相等的一行，已结束"
                      "（退出码 0）。"),
    ("wait_closed", 0.5, "running_process 的子进程在 wait_closed 等待的 0.5 秒之内没有关闭两条输出流，已结束（退出码 0）。"),
    ("wait_closed", None, "running_process 的子进程在这个块的时限（3 秒）之内没有关闭两条输出流，已结束（退出码 0）。"),
    ("wait_closed", 30, "running_process 的子进程在这个块的时限（3 秒）之内没有关闭两条输出流，已结束（退出码 0）。"),
], ids=["wait_line-own", "wait_line-none", "wait_line-past-the-block", "wait_closed-own", "wait_closed-none",
        "wait_closed-past-the-block"])
def test_a_wait_that_reaches_its_limit_after_the_child_ended_names_the_limit_and_the_descendants(monkeypatch, grandchild, method,
                                                                                               timeout, sentence):
    """直接子进程已结束、孙进程持有两条输出流：wait_line 与 wait_closed 等到时限时，说明写出等到的是自己的 timeout 还是块的时限
    （不给、或给出的比块剩下的长），写出子进程的退出码与后代进程仍持有输出管道。"""
    def body():
        with running_process(_py(_LEAVES_A_GRANDCHILD, str(grandchild)), timeout=3) as proc:
            proc.wait_line("stdout", "孙进程已起\n")
            _until_ended(proc)
            if method == "wait_line":
                proc.wait_line("stdout", "不会来\n", timeout=timeout)
            else:
                proc.wait_closed(timeout=timeout)

    assert _failed(monkeypatch, body) == (sentence + _HELD, "孙进程已起\n", "")


_NOT_UTF_8 = "import sys; sys.{}.buffer.write(b'\\xe4\\xb8\\xad\\xff bad\\n')"


@pytest.mark.parametrize("entry, stream, written_back", [
    ("running_process", "stdout", ("（running_process 取到的标准输出不是 UTF-8 的文字，共 9 个字节）\n", "")),
    ("running_process", "stderr", ("", "（running_process 取到的标准错误不是 UTF-8 的文字，共 9 个字节）\n")),
    ("process_exit", "stdout", ("（process_exit 取到的标准输出不是 UTF-8 的文字，共 9 个字节）\n", "")),
    ("process_exit", "stderr", ("", "（process_exit 取到的标准错误不是 UTF-8 的文字，共 9 个字节）\n")),
], ids=["running_process-stdout", "running_process-stderr", "process_exit-stdout", "process_exit-stderr"])
def test_a_stream_that_is_not_utf_8_raises_the_decoding_error_and_is_written_back_as_a_note(monkeypatch, entry, stream, written_back):
    """出口交不出来：抛出解码错误，解不了码的那条流写回的是写明这一点的一行。"""
    def body():
        if entry == "process_exit":
            process_exit(_py(_NOT_UTF_8.format(stream)))
        else:
            with running_process(_py(_NOT_UTF_8.format(stream))) as proc:
                proc.wait()

    assert _raised(monkeypatch, body) == (
        Raised(UnicodeDecodeError, "'utf-8' codec can't decode byte 0xff in position 3: invalid start byte"), *written_back)


# ── 信号处置与会话 ────────────────────────────────────────────────────────────

_DEFAULT_SIGNAL_STATE = "default_int_handler SIG_DFL SIG_DFL []\n"


@pytest.mark.parametrize("entry, expected", [
    ("running_process", WorkerExit(0, _DEFAULT_SIGNAL_STATE, "")),
    ("process_exit", WorkerExit(0, _DEFAULT_SIGNAL_STATE, "")),
    ("process_bytes", WorkerExit(0, _DEFAULT_SIGNAL_STATE.encode(), b"")),
], ids=["running_process", "process_exit", "process_bytes"])
def test_the_child_starts_with_the_default_signal_dispositions_and_nothing_blocked(entry, expected):
    """测试进程忽略着信号、屏蔽着信号时，子进程照样以缺省处置与空的屏蔽字起（见下一条用例）。"""
    if entry == "running_process":
        with running_process(_py(_SIGNAL_STATE)) as proc:
            got = proc.wait()
    else:
        got = {"process_exit": process_exit, "process_bytes": process_bytes}[entry](_py(_SIGNAL_STATE))
    assert got == expected


def test_the_default_dispositions_hold_when_the_test_process_ignores_and_blocks_signals():
    """起一个忽略 SIGINT、SIGQUIT、SIGHUP（像在非交互 shell 的后台、经 nohup 执行测试那样）并屏蔽 SIGUSR2 的测试进程，在其中执行上一条
    用例：它通过。第一行是那个测试进程自己的处置与屏蔽字。"""
    node = f"{Path(__file__).relative_to(REPO).as_posix()}::test_the_child_starts_with_the_default_signal_dispositions_and_nothing_blocked"
    code = f"{_SIGNAL_STATE}\nimport sys, pytest\nsys.stdout.flush()\nsys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', sys.argv[1]]))\n"
    with running_process(_py(code, node), cwd=REPO, ignored=(signal.SIGINT, signal.SIGQUIT, signal.SIGHUP),
                         blocked=(signal.SIGUSR2,)) as proc:
        got = proc.wait()
    assert typed(got) == WorkerExit(
        0, matching_text(r"SIG_IGN SIG_IGN SIG_IGN \['SIGUSR2'\]\n\.\.\. +\[100%\]\n3 passed in [0-9.]+s\n"), "")


def test_the_child_starts_with_the_listed_signals_ignored_and_blocked():
    with running_process(_py(_SIGNAL_STATE), ignored=(signal.SIGINT, signal.SIGHUP), blocked=(signal.SIGQUIT, signal.SIGUSR2)) as proc:
        got = proc.wait()
    assert got == WorkerExit(0, "SIG_IGN SIG_DFL SIG_IGN ['SIGQUIT', 'SIGUSR2']\n", "")


@pytest.mark.parametrize("new_session", [False, True])
def test_the_child_starts_in_a_new_session_only_when_asked(new_session):
    with running_process(_py("import os; print(os.getsid(0) == os.getpid())"), start_new_session=new_session) as proc:
        got = proc.wait()
    assert got == WorkerExit(0, f"{new_session}\n", "")


# ── 用法不对 ──────────────────────────────────────────────────────────────────

def _enter_with(**kwargs):
    with running_process(_py("pass"), **kwargs) as proc:
        proc.wait()


def _call_on_a_finished_child(method: str, *args, stdin=KEEP_OPEN):
    """以 stdin 起一个立即结束的子进程，等它结束之后调用句柄上的 method。"""
    with running_process(_py("pass"), stdin=stdin) as proc:
        proc.wait()
        if method == "close_twice":
            proc.close_stdin()
            proc.close_stdin()
        else:
            getattr(proc, method)(*args)


_NOT_SETTABLE = "running_process 的 {} 列的须是可以设为忽略、可以屏蔽的信号（SIGKILL 与 SIGSTOP 都不行），给出的 {} 不是"


@pytest.mark.parametrize("call, raised", [
    (lambda: _enter_with(stdin=123), Raised(TypeError, "running_process 的 stdin 须是 None、bytes、str 或 KEEP_OPEN，给出的是 123")),
    (lambda: _enter_with(ignored=signal.SIGINT), Raised(
        TypeError, "running_process 的 ignored 须是信号的元组、列表或集合，给出的是 <Signals.SIGINT: 2>")),
    (lambda: _enter_with(ignored=(signal.SIGKILL,)), Raised(ValueError, _NOT_SETTABLE.format("ignored", "<Signals.SIGKILL: 9>"))),
    (lambda: _enter_with(blocked=(signal.SIGSTOP,)), Raised(ValueError, _NOT_SETTABLE.format("blocked", repr(signal.SIGSTOP)))),
    (lambda: _enter_with(blocked=(0,)), Raised(ValueError, _NOT_SETTABLE.format("blocked", "0"))),
    (lambda: _enter_with(ignored=(True,)), Raised(ValueError, _NOT_SETTABLE.format("ignored", "True"))),
    (lambda: _enter_with(ignored=("SIGINT",)), Raised(ValueError, _NOT_SETTABLE.format("ignored", "'SIGINT'"))),
    (lambda: process_exit(_py("pass"), pass_fds=5), Raised(
        TypeError, "process_exit 的 pass_fds 须是描述符的元组、列表或集合，给出的是 5")),
    (lambda: process_exit(_py("pass"), stdin=KEEP_OPEN), Raised(
        TypeError, "process_exit 一次执行到结束，stdin 须是 None、bytes 或 str；要分次写标准输入时用 running_process")),
    (lambda: _call_on_a_finished_child("write", b"x", stdin=None), Raised(
        RuntimeError, "write 只用在以 stdin=KEEP_OPEN 起的子进程上，这个子进程的标准输入不是")),
    (lambda: _call_on_a_finished_child("close_twice"), Raised(RuntimeError, "标准输入已经关闭，不能再 close_stdin")),
    (lambda: _call_on_a_finished_child("wait_line", "out"), Raised(
        ValueError, "wait_line 等的流须是 'stdout' 或 'stderr'，给出的是 'out'")),
    (lambda: _call_on_a_finished_child("wait_line", "stdout", b"x\n"), Raised(
        TypeError, "wait_line 的 expected 须是整行的文字（str）、matching 或 matching_text 给出的匹配对象，或 None；给出的是 b'x\\n'")),
], ids=["stdin-of-another-type", "ignored-not-a-collection", "sigkill-ignored", "sigstop-blocked", "not-a-signal-blocked",
        "a-bool-ignored", "a-name-ignored", "pass-fds-not-a-collection", "process-exit-keeps-stdin-open", "write-without-keep-open",
        "close-twice", "unknown-stream", "bytes-line-without-raw"])
def test_using_the_entries_out_of_form_raises_with_one_sentence(call, raised):
    assert outcome(call) == raised

"""子进程 Engine adapter 集成测试（ADR 0026 机制层）。

用 tests/fixtures/echo_worker.py 当真子进程 spawn，验证 spawn/stdin/stdout/SIGTERM 整条管道
+ 与 schedule 配合，全程不接真引擎、不产生 AWS 费用。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from gherkai_core.adapters.subprocess_engine import SubprocessEngine
from gherkai_core.model import Job, RunMeta, RunResult, Scenario, ScopeDone, ScopeStarted, Status, Step, StepArgument
from gherkai_core.persist import result_without_record
from gherkai_core.project import TRUNCATION_CHECK_HINT
from gherkai_core.schedule import Execution, schedule, ScheduleOpts
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.fake_engine import FAR_DEADLINE, CollectSink, scope_done_processed

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (  # noqa: E402
    CallExit, Raised, WorkerExit, call_exit, json_lines, matching, outcome, process_exit, typed,
)

_WORKER = str(Path(__file__).parent / "fixtures" / "echo_worker.py")


def _rm(jobs: list[Job], run_id: str = "test-run") -> RunMeta:
    return RunMeta(run_id=run_id, created_at="", jobs=tuple(jobs), deadline_at=FAR_DEADLINE,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _summary(ex: Execution) -> RunResult:
    """没有记录的执行在内存里按同一套规则给出的 run 结果（`run --no-report` 同一条路径），断言 run 级状态与说明时用。"""
    return result_without_record(ex, ended_at="2030-01-01T00:00:00+00:00")


def _engine(mode: str) -> SubprocessEngine:
    import os
    env = {**os.environ, "WORKER_MODE": mode}
    return SubprocessEngine(cmd=[sys.executable, _WORKER], env=env)


def _job(scope_id: str = "s", timeout_s: float = 7200.0) -> Job:
    return Job(
        scope_id=scope_id, scope_name=scope_id, engine="novaact", timeout_s=timeout_s,
        scenarios=(
            Scenario(id=f"{scope_id}:0", name="sc", steps=(
                Step(0, "Given", '"https://x"'),
                Step(1, "When", "搜索"),
                Step(2, "Then", "进入页面"),
            )),
        ),
    )


# ---- 直接用 adapter：spawn → 喂 job → 读回事件 ----
def test_adapter_roundtrip_pass():
    engine = _engine("pass")
    handle, events = engine.run_scope(_job("s"))
    evs = list(events)  # 消费整个流（adapter 是纯 Event，无心跳——心跳在 schedule 层）
    types = [e.type for e in evs]
    assert types == ["scope_started", "scenario_started", "step_done", "step_done", "step_done", "scenario_done", "scope_done"]
    # Then step 带 votes
    then_ev = [e for e in evs if e.type == "step_done"][2]
    assert then_ev.votes is not None and then_ev.votes.yes == 3
    # scope_started 与 scope_done 都带 sessionId（ADR 0028：血缘随首事件即回传，scope_done 冗余兜底）
    assert isinstance(evs[0], ScopeStarted)
    assert evs[0].session_id == "echo-sess"
    scope_done = evs[-1]
    assert isinstance(scope_done, ScopeDone)
    assert scope_done.session_id == "echo-sess"


def test_raw_sink_failure_ends_the_event_stream_with_a_typed_error_and_leaves_the_worker_to_the_caller(tmp_path):
    """原始事件行落库失败（ADR 0042 决策七第 1 条）：落第二行时报磁盘写满，事件流到此为止——第一行照常交给调用方，写不进的那一行不交，
    之后的行不再读、不再落库；抛出的是带这个 job 标识与原错误的 `EventRecordWriteFailed`，消息是给使用方看的整句。worker 此时还活着
    （hang 形态只在收到停止请求时退出），由调用方停下并回收。实现退回吞掉异常继续读时读端一直等不到文件结束，10 秒后强杀 worker 让
    用例以失败结束、不挂住。"""
    import threading

    from gherkai_core.errors import EventRecordWriteFailed

    attempts: list[str] = []
    disk_full = OSError(28, "No space left on device")

    def sink(line: str) -> None:
        attempts.append(line)
        if len(attempts) == 2:
            raise disk_full

    handle, events = _engine("hang").run_scope(_job("s"), raw_sink=sink)
    watchdog = threading.Timer(10.0, handle.stop, (0.0,))
    watchdog.start()
    delivered: list[str] = []

    def consume() -> None:
        for e in events:
            delivered.append(e.type)

    try:
        got = outcome(consume)
        # 写不进的是第二行；到控制台核对会话的提示由终结函数按「事件流被截断过」另接，不在这一句里；worker 还活着：停止由调用方负责
        assert (got, delivered, attempts, got.error.scope_id, got.error.cause is disk_full, got.error.__cause__ is disk_full,
                handle.returncode()) == (
            Raised(EventRecordWriteFailed, "这个 job 的事件记录写不进报告目录（[Errno 28] No space left on device），已停止这个 job；"
                                           "请检查报告目录所在磁盘的空间与读写权限之后重新执行"),
            ["scope_started"],
            ['{"type": "scope_started", "scopeId": "s", "sessionId": "echo-sess"}', '{"type": "scenario_started", "scenarioId": "s:0"}'],
            "s", True, True, None)
    finally:
        watchdog.cancel()
        handle.stop(5.0)
    assert handle.returncode() is not None  # 停止之后进程已被回收
    assert len(attempts) == 2  # 之后的行不再读，也就不再落库


def _read_until_failure(mode: str):
    """按 mode 起 echo_worker，带记下每次落库调用的 raw_sink 读事件流，直到它抛出。返回 (交出的事件类型, 落库的行, 抛出的异常,
    异常抛出时 worker 是否还活着)。读端没有在坏行处停下时一直等不到文件结束：10 秒后强杀 worker，让用例以失败结束、不挂住；收尾时
    停下并回收 worker。"""
    import threading

    sunk: list[str] = []
    handle, events = _engine(mode).run_scope(_job("s"), raw_sink=sunk.append)
    watchdog = threading.Timer(10.0, handle.stop, (0.0,))
    watchdog.start()
    delivered: list[str] = []
    raised: BaseException | None = None
    try:
        try:
            for e in events:
                delivered.append(e.type)
        except BaseException as e:  # noqa: BLE001  原样交给用例断言
            raised = e
        alive = handle.returncode() is None
    finally:
        watchdog.cancel()
        handle.stop(5.0)
    assert handle.returncode() is not None  # 停止之后进程已被回收
    return delivered, sunk, raised, alive


def test_an_unparseable_line_ends_the_event_stream_without_being_recorded():
    """事件行解析不出（ADR 0042 决策七第 1 条）：worker 在 scope_started 与一条会话开启事件之后发出一行不是 JSON 的东西，同一次写入
    里紧跟这个会话的关闭事件。adapter 先解析、解析得出才落库：坏行之前的两条照常落库并交给调用方，坏行与之后的关闭事件都不落库、不
    交出。抛出的是带这个 job 标识与原错误的 `EventLineUnparseable`（事件流出异常的共同基类之下，不是 worker 退出的异常）：原错误是
    违约类型，说明是「worker 异常：」加「不是 JSON」那一句固定句，JSON 解析器的报错文字（随解释器版本变）只挂在违约的 `__cause__`
    上。worker 此时还活着，由调用方停下。先落库后解析的实现会把坏行交给 raw_sink。"""
    import json

    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation, EventStreamFailed, WorkerExitError

    delivered, sunk, err, alive = _read_until_failure("bad_line_after_session")
    assert delivered == ["scope_started", "session_opened"]
    assert [json.loads(line)["type"] for line in sunk] == ["scope_started", "session_opened"]  # 落库的都解析得出
    assert isinstance(err, EventLineUnparseable) and isinstance(err, EventStreamFailed)
    assert not isinstance(err, WorkerExitError)
    assert (err.scope_id, err.__cause__) == ("s", err.cause) and type(err.cause) is EventProtocolViolation
    assert isinstance(err.cause.__cause__, json.JSONDecodeError)
    assert str(err) == "worker 异常：事件行不是 JSON"
    assert alive  # worker 还活着：停止由调用方负责


def test_a_line_that_is_not_utf8_fails_alone_and_the_line_before_it_is_still_delivered():
    """一行非 UTF-8 的字节与排在它前面的一条合法事件在同一次写入里到达：adapter 按字节读、逐行解码，那条合法事件照常落库并交出，
    非 UTF-8 的那一行按解析不出处理（说明是「不是 UTF-8 文本」那一句固定句，解码器的原错误挂在违约的 `__cause__` 上）。按文本读时
    解码以缓冲块为单位，那条合法事件会随坏字节一起丢失。"""
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation

    delivered, sunk, err, alive = _read_until_failure("bad_bytes")
    assert delivered == ["scope_started", "scenario_started"]
    assert len(sunk) == 2
    assert isinstance(err, EventLineUnparseable) and type(err.cause) is EventProtocolViolation
    assert isinstance(err.cause.__cause__, UnicodeDecodeError)
    assert str(err) == "worker 异常：事件行不是 UTF-8 文本"
    assert alive


@pytest.mark.parametrize("mode", ["blank_line", "whitespace_line", "nbsp_line"])
def test_a_line_of_nothing_but_whitespace_or_padded_with_non_json_whitespace_ends_the_event_stream(mode):
    """空行、只有空白的行、JSON 之前带着不属于 JSON 空白的字符（U+00A0）的行，都原样交给协议解析、解析不出（ADR 0042 决策七第 1
    条）：事件流在这一行截断，它与同一次写入里紧跟的合法事件都不落库、不交出，活着的 worker 由调用方停下。读端在解析之前自行去掉
    两端空白时，前两种被跳过、第三种去掉空白之后落库，三种都不截断。"""
    import json

    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation

    delivered, sunk, err, alive = _read_until_failure(mode)
    assert delivered == ["scope_started"]
    assert [json.loads(line)["type"] for line in sunk] == ["scope_started"]
    assert isinstance(err, EventLineUnparseable) and type(err.cause) is EventProtocolViolation
    assert isinstance(err.cause.__cause__, json.JSONDecodeError) and str(err) == "worker 异常：事件行不是 JSON"
    assert alive


def test_whitespace_that_json_allows_around_an_event_is_accepted_and_recorded_as_sent():
    """JSON 允许出现在值两侧的空白（行首的空格、行尾的回车）由协议解析接受，读端不另作判断；落库的是 worker 发出的原文，只去掉
    行尾的那个换行符（ADR 0042 决策七第 1 条「落的仍是原始文本」）。"""
    delivered, sunk, err, _alive = _read_until_failure("padded_line")
    assert err is None and delivered == ["scope_started", "scenario_started", "scenario_started"]
    assert sunk[1].startswith("  {") and sunk[1].endswith("}\r")
    assert sunk[2].startswith("{") and sunk[2].endswith("}")


def test_line_to_event_parses_then_records_the_raw_text_without_the_newline():
    """逐行的处理（ADR 0042 决策七第 1 条）：解析得出之后才以原始文本调 raw_sink，只去掉行尾的那个换行符；不传 raw_sink 时只解析。"""
    from gherkai_core.adapters.subprocess_engine import line_to_event

    sunk: list[str] = []
    raw = b' {"type": "scope_started", "scopeId": "s", "sessionId": "\xe4\xbc\x9a"}\r\n'
    ev = line_to_event(raw, sunk.append, scope_id="s")
    assert isinstance(ev, ScopeStarted) and ev.session_id == "会"
    assert sunk == [' {"type": "scope_started", "scopeId": "s", "sessionId": "会"}\r']
    assert line_to_event(raw, None, scope_id="s") == ev


def test_line_to_event_wraps_a_protocol_violation_and_does_not_record_the_line():
    """不合协议的一行不落库：原错误是违约类型，说明是「worker 异常：」加违约的那一句。"""
    from gherkai_core.adapters.subprocess_engine import line_to_event
    from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation

    sunk: list[str] = []
    got = outcome(line_to_event, b'{"type": "step_started", "scenarioId": "s:0", "stepIndex": -1}\n', sunk.append, scope_id="job-a")
    assert (got, Raised.of(got.error.cause), got.error.__cause__ is got.error.cause, got.error.scope_id, sunk) == (
        Raised(EventLineUnparseable, "worker 异常：step_started 的 stepIndex 须为不超过 2 的 53 次方的非负整数，收到 -1"),
        Raised(EventProtocolViolation, "step_started 的 stepIndex 须为不超过 2 的 53 次方的非负整数，收到 -1"), True, "job-a", [])


def test_line_to_event_treats_a_defect_in_the_parsing_code_as_an_unparseable_line(monkeypatch):
    """解析代码自身出错（不是违约类型）同样按这一行解析不出处理：前台的调度循环与后台推进进程的启动器只认事件流出异常的基类才停
    worker，收窄到违约类型会让后台去等一个还活着的 worker。"""
    import gherkai_core.adapters.subprocess_engine as se
    from gherkai_core.errors import EventLineUnparseable

    defect = TypeError("解析代码的缺陷")

    def broken(_line: str):
        raise defect

    monkeypatch.setattr(se, "event_from_line", broken)
    got = outcome(se.line_to_event, b'{"type": "scope_started", "scopeId": "s"}\n', None, scope_id="s")
    assert (got, got.error.cause is defect) == (Raised(EventLineUnparseable, "worker 异常：解析代码的缺陷"), True)


def test_line_to_event_wraps_a_record_failure_after_parsing():
    from gherkai_core.adapters.subprocess_engine import line_to_event
    from gherkai_core.errors import EventRecordWriteFailed

    disk_full = OSError(28, "No space left on device")

    def sink(_line: str) -> None:
        raise disk_full

    got = outcome(line_to_event, b'{"type": "scope_started", "scopeId": "s"}\n', sink, scope_id="s")
    assert (got, got.error.scope_id, got.error.cause is disk_full) == (
        Raised(EventRecordWriteFailed, "这个 job 的事件记录写不进报告目录（[Errno 28] No space left on device），已停止这个 job；"
                                       "请检查报告目录所在磁盘的空间与读写权限之后重新执行"), "s", True)


def test_a_job_whose_event_cannot_be_recorded_is_stopped_and_recorded_as_error(tmp_path):
    """前台经真实组件（ADR 0042 决策七第 1 条）：真实的子进程 worker、事件记录器与 SQLite 事件库，写 scenario_started 那一条时库报
    写满。hang 形态的 worker 只在收到停止请求时退出，所以 schedule 返回即说明它被停下了；进程已不存在、没有留下孤儿。这个 job 记为
    error，归因 engine_error，说明是异常自带的那一句（带原错误）加核对提示；库里只有写不进的那一条之前的事件，之后另有停止完成后写的
    退出记录，它带真实的退出码与「事件流截断」一项（记录器在截断的异常经过它时写下）。
    schedule 在自己的线程里执行、有时限：实现退回吞掉异常继续时 worker 一直不退出，用例在时限到时失败，并在收尾时强杀留下的进程。"""
    import os
    import signal
    import sqlite3
    import threading

    from gherkai_core.adapters.event_log import EventRecordingEngine, SqliteEventLog

    class _FullOnScenarioStarted(SqliteEventLog):
        def append_event(self, scope_id, seq, line, emit_ts):
            if '"scenario_started"' in line:
                raise sqlite3.OperationalError("database or disk is full")
            super().append_event(scope_id, seq, line, emit_ts)

    pid_file = tmp_path / "pid"
    log = _FullOnScenarioStarted(tmp_path / "events.db")
    engine = EventRecordingEngine(SubprocessEngine(cmd=[sys.executable, _WORKER],
                                                   env={**os.environ, "WORKER_MODE": "hang", "WORKER_PID_FILE": str(pid_file)}),
                                  log)
    out: dict = {}
    runner = threading.Thread(target=lambda: out.setdefault("ex", schedule(
        _rm([_job("s")]), lambda name: engine, CollectSink(), opts=ScheduleOpts(grace_period_s=5.0, heartbeat_interval_s=0.1))),
        daemon=True)
    runner.start()
    runner.join(20)
    pid = int(pid_file.read_bytes().decode("utf-8").split()[0]) if pid_file.exists() else None
    try:
        assert not runner.is_alive(), "事件写不进之后 worker 没有被停下"
        assert pid is not None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError(f"worker 进程 {pid} 在 schedule 返回之后仍存活")
    finally:
        if pid is not None:  # 不论调度线程是否已返回，仍存活的 worker 一律强杀，免得断言失败时留下孤儿进程
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    [jr] = out["ex"].results
    cut = ("这个 job 的事件记录写不进报告目录（database or disk is full），已停止这个 job；请检查报告目录所在磁盘的空间与读写权限之后"
           "重新执行")
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", f"{cut}；{TRUNCATION_CHECK_HINT}")
    records = log.records()
    assert [r.event.type for r in records if r.kind == "event"] == ["scope_started"]
    [exit_rec] = [r.exited for r in records if r.kind == "exit"]
    # hang 形态收到停止请求即以 0 退出：前台库里的退出记录带真实退出码，截断一项是同一句；前台的退出记录不带超时标志
    assert (exit_rec.scope_id, exit_rec.exit_code, exit_rec.timed_out, exit_rec.truncation) == ("s", 0, False, cut)


# ---- adapter + schedule 端到端（跨进程，假 worker）----
def test_adapter_with_schedule_pass():
    engine = _engine("pass")
    result = schedule(_rm([_job("s")]), lambda name: engine, CollectSink())
    assert _summary(result).status == Status.PASSED
    assert result.results[0].status == Status.PASSED
    assert result.results[0].session_id == "echo-sess"


# ---- worker 崩（非零退出）→ schedule 记 error ----
def test_adapter_crash_is_error():
    engine = _engine("crash")
    result = schedule(_rm([_job("s")]), lambda name: engine, CollectSink())
    assert _summary(result).status == Status.ERROR
    assert result.results[0].status == Status.ERROR
    assert result.results[0].error_type == "engine_error"


# ---- worker 以 EX_WORKER_NETWORK(80) 退出 → adapter 翻 WorkerNetworkError → schedule 记 network_error ----
# 这是退出码→分类链路唯一的真跨进程 seam（ADR 0028），FakeEngine 直接 raise 绕不过它，必须真 spawn。
def test_adapter_network_exit_maps_to_network_error():
    from gherkai_core.errors import WorkerNetworkError
    engine = _engine("net")
    # 直接用 adapter：消费事件流应抛 WorkerNetworkError（returncode 80 翻译）
    handle, events = engine.run_scope(_job("s"))
    raised = None
    try:
        list(events)
    except WorkerNetworkError as e:
        raised = e
    assert raised is not None, "exit 80 应被 adapter 翻成 WorkerNetworkError"


def test_adapter_network_error_with_schedule_classified_and_retried():
    from gherkai_core.schedule import ScheduleOpts
    engine = _engine("net")
    # 经 schedule：记 network_error；开 network_retry=1 → 真重新 spawn worker（净跨进程验证）
    result = schedule(_rm([_job("s")]), lambda name: engine, CollectSink(),
                      opts=ScheduleOpts(network_retry=1, retry_sleep=lambda _s: None))
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "network_error"  # exit 80 → 真 seam → network_error


# ---- worker 卡死 → SIGTERM 停止（adapter handle.stop 直接测）----
def test_adapter_stop_hanging_worker():
    engine = _engine("hang")
    handle, events = engine.run_scope(_job("s"))
    # 先拿到第一个事件（worker 已起、进入死循环）。adapter 是纯 Event 流，无心跳。
    it = iter(events)
    first = next(it)
    assert first.type == "scope_started"  # 首事件现在是 scope_started（带 sessionId，ADR 0028）
    # stop：SIGTERM → worker 的 finally 清理 → 退出（宽限足够）
    t0 = time.monotonic()
    handle.stop(grace_period_s=5.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0  # worker 响应 SIGTERM 优雅退出，没等到宽限超时强杀


# ---- worker 无视 SIGTERM → adapter grace 超时 → SIGKILL 兜底（terminate→wait 超时→proc.kill 分支）----
def test_adapter_sigkill_backstop_on_deaf_worker():
    # deaf worker 装 SIG_IGN 忽略 SIGTERM、死循环不退——逼 SubprocessWorkerHandle.stop 走
    # TimeoutExpired→proc.kill() 兜底（其余 mode 都优雅退、不踩这条尾路径，本测试专补它）。
    engine = _engine("deaf")
    handle, events = engine.run_scope(_job("s"))
    it = iter(events)
    assert next(it).type == "scope_started"  # worker 已起、进入忽略信号的死循环
    # stop：SIGTERM 被忽略 → 等满 grace → SIGKILL 强杀。用短 grace 让测试快。
    t0 = time.monotonic()
    handle.stop(grace_period_s=0.5)
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.5  # 确实等满了 grace（SIGTERM 没生效、走到超时）
    assert elapsed < 3.0   # 但 SIGKILL 后随即返回、不会永远挂着
    # 进程确被强杀：adapter 的 proc.kill() 是异步 SIGKILL、不 wait，故给 OS 一点回收时间再确认终止。
    proc = handle._proc  # type: ignore[attr-defined]
    assert proc.wait(timeout=3.0) is not None  # 已终止（SIGKILL 下 returncode 为负 signal，非 None）
    assert proc.returncode != 0  # 被信号杀（非协作以退出码 0 退出）——SIGKILL 惯例 -9


def _in_process_table(pid: int) -> bool:
    """进程表里是否还有这个进程，僵尸也算在。只发 0 号信号、不回收它。"""
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("grace", [0.0, 0.3], ids=["forced", "grace-expired"])
def test_stop_has_reaped_the_worker_it_killed_when_it_returns(grace):
    """stop 对整组发出 SIGKILL 的两条路径（零宽限的强制停止、宽限到期的兜底）返回时，worker 已被回收、进程表里不再有它。回收由 stop
    自己做，不靠事件流读端：这里读端停在第一条事件之后，没有读到流结束（读端出错时同样不回收）。测试不调 poll 或 wait（那会顺带
    回收），只发 0 号信号看它在不在；没有被回收的僵尸在这个检查里仍算在，Linux 与 macOS 都是。"""
    handle, events = _engine("deaf").run_scope(_job("s"))
    assert next(iter(events)).type == "scope_started"  # worker 已起、忽略 SIGTERM
    pid = handle._proc.pid  # type: ignore[attr-defined]
    assert _in_process_table(pid)
    handle.stop(grace)
    assert not _in_process_table(pid)


# ---- ADR 0028「静默 worker 超时根治」条：worker 静默卡死（吐 started 后不再吐事件）→ schedule 的 _heartbeat_wrap 让 job_timeout 能触发 ----
# 真跨进程验证：silent worker 卡在死循环、fd3 零新事件。adapter 的事件流是纯阻塞读，靠 schedule 层
# _heartbeat_wrap（后台线程 + queue 超时）周期性醒来查 deadline——否则超时永不触发（曾致 300s 拖到 ~620s）。
def test_silent_worker_timeout_fires_via_heartbeat():
    engine = _engine("silent")
    t0 = time.monotonic()
    # job_timeout=1s：silent worker 吐完 scope_started/scenario_started 即静默；靠心跳，schedule 应在
    # ~1s（+ 一个心跳间隔 + grace）内超时杀掉，而非永久挂起。给宽松上限 15s 兜底（仍远小于"永不触发"）。
    result = schedule(
        _rm([_job("s", timeout_s=1.0)]), lambda name: engine, CollectSink(),
        opts=ScheduleOpts(grace_period_s=5.0, heartbeat_interval_s=0.2),
    )
    elapsed = time.monotonic() - t0
    assert result.results[0].status == Status.ERROR
    assert result.results[0].error_type == "timeout"  # 超时分类（非 engine_error）
    assert elapsed < 15.0, f"超时应靠心跳准时触发，实际耗时 {elapsed:.1f}s（疑似退回阻塞死等）"


# ---- 停止与收尾的真子进程护栏（ADR 0034 机制二：首次仲裁、内容完整后停止原因不改判、停止后有界消费）----


def _mode_job(scope_id: str, mode: str, timeout_s: float = 7200.0) -> Job:
    j = _job(scope_id, timeout_s=timeout_s)
    return Job(scope_id=j.scope_id, scope_name=f"mode:{mode}", engine=j.engine, scenarios=j.scenarios, timeout_s=timeout_s)


def test_fail_fast_stops_multiple_deaf_victims_in_parallel(tmp_path):
    """fail-fast 对多个仍在运行的真子进程：先全部落定再并行发停止请求。关掉心跳，victim 的线程阻塞在管道读上、看不到 abort_flag，
    只有主线程的 _stop_all 能停它们；victim 无视 SIGTERM（各自要等满宽限才被 SIGKILL），并行停的总耗时约等于一份宽限、串行停至少两份
    ——耗时上界把并行钉死；crash job 等两个 victim 都已装好 SIG_IGN 并发出 scope_started 才崩。两个 victim 都判 ABORTED。"""
    import os
    import threading

    gate = tmp_path / "crash-now"
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER],
                              env={**os.environ, "WORKER_MODE": "pass", "WORKER_CRASH_AFTER_FILE": str(gate), "WORKER_LOCK_DIR": str(tmp_path)})
    ready: set[str] = set()
    lock = threading.Lock()

    class _Sink(CollectSink):
        def __call__(self, job, ev):
            super().__call__(job, ev)
            if isinstance(ev, ScopeStarted) and job.scope_id in ("v1", "v2", "c"):
                with lock:
                    ready.add(job.scope_id)
                    if ready == {"v1", "v2", "c"}:
                        gate.write_text("go")  # 两个 victim 与 crash job 都已就绪：放 crash job 崩（它在 scenario_started 之后等这个文件）

    grace = 3.0
    jobs = [_mode_job("c", "crash"), _mode_job("v1", "deaf"), _mode_job("v2", "deaf")]
    sink = _Sink()
    stop_phase_start: list[float] = []

    def on_job_complete(jr):
        # crash job 的判定回调紧接着就是主线程的 _stop_all：从这里起算（crash job 自己退出时的日志收尾等待发生在它之前）
        if jr.scope_id == "c":
            stop_phase_start.append(time.monotonic())

    # 只量「victim 进程何时死掉」：victim 启动时在 <scope>.lock 上持有 flock，内核在它退出那一刻释放锁；测试线程轮询非阻塞加锁、
    # 加到即死亡时刻。按 pid 轮询不行：强杀后到被回收之前进程是僵尸、kill(pid, 0) 仍成功，而回收发生在 reader 读到 EOF、
    # 日志线程收尾之后——那些等待与并行无关，不能混进度量。锁文件由 victim 先在临时名上加锁再改名，出现即已上锁、无空读竞态。
    import fcntl
    import threading as _threading
    deaths: dict[str, float] = {}

    def watch(scope_id: str):
        lock_file = tmp_path / f"{scope_id}.lock"
        while not lock_file.exists():
            time.sleep(0.02)
        fd = os.open(lock_file, os.O_RDONLY)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.02)
                    continue
                deaths[scope_id] = time.monotonic()
                return
        finally:
            os.close(fd)

    watchers = [_threading.Thread(target=watch, args=(s,), daemon=True) for s in ("v1", "v2")]
    for t in watchers:
        t.start()
    result = schedule(_rm(jobs), lambda name: engine, sink, on_job_complete=on_job_complete,
                      opts=ScheduleOpts(max_concurrency=3, fail_fast=True, grace_period_s=grace, heartbeat_interval_s=0))
    for t in watchers:
        t.join(timeout=5.0)
    by = {jr.scope_id: jr for jr in result.results}
    assert (by["c"].status, by["c"].error_type) == (Status.ERROR, "engine_error")
    assert (by["v1"].status, by["v1"].error_type) == (Status.ABORTED, None) and (by["v2"].status, by["v2"].error_type) == (Status.ABORTED, None)
    assert len(stop_phase_start) == 1 and set(deaths) == {"v1", "v2"}, deaths
    spans = {s: deaths[s] - stop_phase_start[0] for s in deaths}
    # 并行停：两个 victim 都在约一份宽限后被强杀；串行逐个等宽限时后一个至少两份
    assert all(grace - 0.3 <= v for v in spans.values()), spans
    assert max(spans.values()) < 2 * grace - 0.3, spans


def _assert_process_gone(pid: int, within_s: float = 5.0) -> None:
    import os

    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError(f"进程 {pid} 仍存活")


def _wait_pids(pid_file, n: int, within_s: float = 5.0) -> list[int]:
    """等 pid 文件里出现至少 n 行（孙进程由它自己登记，可能比父进程晚一点）；到时返回当前已有的。"""
    deadline = time.monotonic() + within_s
    while True:
        pids = [int(x) for x in pid_file.read_bytes().decode("utf-8").split()] if pid_file.exists() else []
        if len(pids) >= n or time.monotonic() >= deadline:
            return pids
        time.sleep(0.05)


def _kill_quietly(pid: int) -> None:
    import os
    import signal as _signal

    try:
        os.kill(pid, _signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_concurrent_stop_calls_on_same_handle_are_safe():
    """同一 handle 的两次 stop 重叠（主线程的批量停与 worker 线程收尾时的幂等停）：都正常返回、不抛，进程被回收。"""
    import threading

    engine = _engine("deaf")
    handle, events = engine.run_scope(_job("s"))
    assert next(iter(events)).type == "scope_started"
    errors: list[BaseException] = []

    def stop():
        try:
            handle.stop(0.5)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    barrier = threading.Barrier(2)
    spans: dict[int, tuple[float, float]] = {}

    def stop_at_barrier(i: int):
        barrier.wait(timeout=5.0)  # 两个线程同一刻发起
        t0 = time.monotonic()
        stop()
        spans[i] = (t0, time.monotonic())

    threads = [threading.Thread(target=stop_at_barrier, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not any(t.is_alive() for t in threads) and not errors, errors
    # 两次调用确实重叠：后开始的在先结束的之前开始（deaf worker 让每次 stop 至少阻塞满宽限）
    assert max(s[0] for s in spans.values()) < min(s[1] for s in spans.values()), spans
    proc = handle._proc  # type: ignore[attr-defined]
    assert proc.wait(timeout=3.0) is not None and proc.returncode != 0


def test_done_then_deaf_fdholder_hits_drain_bound_and_is_judged_timeout(tmp_path):
    """强杀后事件管道仍不 EOF（孙进程持有写端）：reader 线程永远读不到 EOF，schedule 只能在排空上界到点结束消费、按退出码未知
    回判——deadline 已过记 timeout；耗时落在宽限加余量之后，不挂死。"""
    import os

    from gherkai_core.schedule import DRAIN_MARGIN_S

    pid_file = tmp_path / "pid"
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER],
                              env={**os.environ, "WORKER_MODE": "done_then_deaf_fdholder", "WORKER_PID_FILE": str(pid_file)})
    grace = 0.5
    t0 = time.monotonic()
    try:
        result = schedule(_rm([_job("s", timeout_s=1.0)]), lambda name: engine, CollectSink(),
                          opts=ScheduleOpts(grace_period_s=grace, heartbeat_interval_s=0.2))
        elapsed = time.monotonic() - t0
        jr = result.results[0]
        assert (jr.status, jr.error_type) == (Status.ERROR, "timeout"), (jr.status, jr.error_type, jr.message)
        assert grace + DRAIN_MARGIN_S <= elapsed < grace + DRAIN_MARGIN_S + 8.0, elapsed  # 等到了排空上界、之后不再等
        pids = _wait_pids(pid_file, 2)
        assert len(pids) == 2, pids  # 父进程与孙进程各一行（孙进程自己登记，父进程被强杀也不丢）
        _assert_process_gone(pids[0])  # worker 本体已被 SIGKILL
    finally:
        for pid in _wait_pids(pid_file, 2):  # 孙进程的 pid 由它自己写入：轮询等它登记完再回收（测试夹具自己的责任）
            _kill_quietly(pid)


def test_done_then_deaf_worker_is_killed_after_hurry_exit_and_judged_timeout(tmp_path):
    """内容完整（scope_done 已到）后 worker 挂死且无视 SIGTERM：deadline 到点时落定 timeout 并催停，宽限耗尽后 worker 被 SIGKILL，
    管道随之 EOF、退出码为负；非干净退出不算内容完整，判定跟随催停时落定的 timeout（与无状态路径的 timed_out 一致）；不挂死。"""
    import os

    pid_file = tmp_path / "pid"
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env={**os.environ, "WORKER_MODE": "done_then_deaf", "WORKER_PID_FILE": str(pid_file)})
    t0 = time.monotonic()
    result = schedule(_rm([_job("s", timeout_s=1.0)]), lambda name: engine, CollectSink(),
                      opts=ScheduleOpts(grace_period_s=0.5, heartbeat_interval_s=0.2))
    elapsed = time.monotonic() - t0
    jr = result.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout"), (jr.status, jr.error_type, jr.message)
    assert [sr.status for sr in jr.scenarios] == [Status.PASSED]  # 内容已完整的明细保留
    # 走的是 SIGKILL 后管道 EOF 的路，不是排空上界兜底：耗时远小于 deadline 加宽限加余量，且 worker 进程已被回收
    assert elapsed < 4.5, elapsed
    _assert_process_gone(int(pid_file.read_bytes().decode("utf-8").split()[0]))


def test_done_then_slow_worker_keeps_content_verdict_despite_deadline():
    """内容完整后收尾拖过预算、被催停后协作以 0 退出：判定按内容（PASSED），不记超时（ADR 0034 机制二「内容完整后停止原因
    不改判」）。"""
    engine = _engine("done_then_slow")
    t0 = time.monotonic()
    result = schedule(_rm([_job("s", timeout_s=1.0)]), lambda name: engine, CollectSink(),
                      opts=ScheduleOpts(grace_period_s=5.0, heartbeat_interval_s=0.2))
    elapsed = time.monotonic() - t0
    jr = result.results[0]
    assert (jr.status, jr.error_type) == (Status.PASSED, None), (jr.status, jr.error_type, jr.message)
    assert elapsed < 10.0, elapsed


def test_bad_event_line_stops_the_still_running_worker(tmp_path):
    """事件行解析失败（worker 违约）后 worker 还活着：schedule 记未知退出、并向它发停止请求，进程被回收、不留孤儿。判定出自截断，说明是
    「worker 异常：」加违约的那一句，之后接核对提示。"""
    import os

    pid_file = tmp_path / "pid"
    env = {**os.environ, "WORKER_MODE": "bad_line", "WORKER_PID_FILE": str(pid_file)}
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env=env)
    result = schedule(_rm([_job("s")]), lambda name: engine, CollectSink(),
                      opts=ScheduleOpts(grace_period_s=5.0, heartbeat_interval_s=0.2))
    jr = result.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error",
                                                      f"worker 异常：事件行不是 JSON；{TRUNCATION_CHECK_HINT}")
    pid = int(pid_file.read_bytes().decode("utf-8").split()[0])
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError(f"worker 进程 {pid} 在停止请求后仍存活")


@pytest.mark.parametrize("half_line", [False, True], ids=["killed", "killed-mid-line"])
def test_a_second_interrupt_kills_a_releasing_worker_and_the_verdict_follows_the_abort(tmp_path, monkeypatch, half_line):
    """内容已完整（调度循环已处理到 scope_done）、worker 正在释放时使用方连按两次中断：第一次中断不打断它的释放、不向它发停止请求；
    再次中断先落定中止，再对 worker 的进程组发 SIGKILL（ADR 0034 机制二「终结函数与真值表」stop_reason 条，ADR 0024 终止契约「使用方
    中断」条）。事件通道里留着一段没有换行符的半行时，强杀之后读端在 EOF 读到它，与强杀恰好截断正在写的一行是同一种输入：判定仍是中止，
    说明在中断那一句之后接截断的事实与核对提示；没有半行的 worker 以 -9 退出，说明只是中断那一句。worker 收到的若是 SIGTERM，它不写
    收尾的行、以 0 退出，判定会是 passed。两种都不留下 worker 进程。"""
    import json
    import os

    sent = [
        {"type": "scope_started", "scopeId": "s", "sessionId": "echo-sess"},
        {"type": "scenario_started", "scenarioId": "s:0"},
        *[{"type": "step_done", "scenarioId": "s:0", "stepIndex": i, "status": "passed"} for i in range(3)],
        {"type": "scenario_done", "scenarioId": "s:0", "status": "passed"},
        {"type": "scope_done", "scopeId": "s", "sessionId": "echo-sess"},
    ]
    lines = b"".join((json.dumps(e) + "\n").encode("utf-8") for e in sent)
    if half_line:
        lines += b'{"type": "step_'
    lines_file, stop_file, pid_file = tmp_path / "lines", tmp_path / "stop-lines", tmp_path / "pid"
    lines_file.write_bytes(lines)
    stop_file.write_bytes(b"")
    env = {**os.environ, "WORKER_MODE": "lines_until_stop", "WORKER_LINES_FILE": str(lines_file),
           "WORKER_STOP_LINES_FILE": str(stop_file), "WORKER_PID_FILE": str(pid_file)}
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env=env)
    scope_done = scope_done_processed(monkeypatch, "s")
    levels: list[int] = []

    def interrupt() -> int:
        # 调度循环处理完 scope_done（「已处理到 scope_done」的标志已置上，见 `scope_done_processed`）之后第一次中断；第一次中断
        # 处置完之后再次中断
        return 2 if levels else (1 if scope_done.is_set() else 0)

    result = schedule(_rm([_job("s")]), lambda name: engine, CollectSink(),
                      opts=ScheduleOpts(grace_period_s=5.0, heartbeat_interval_s=0.05, interrupt=interrupt,
                                        interrupt_poll_s=0.02, on_interrupt=levels.append))
    jr = result.results[0]
    assert levels == [1, 2]
    truncation = f"；事件流被截断：worker 异常：事件行不是 JSON；{TRUNCATION_CHECK_HINT}" if half_line else ""
    assert (jr.status, jr.error_type, jr.message) == (Status.ABORTED, None, "收到中断信号：本 job 被中止" + truncation)
    _assert_process_gone(int(pid_file.read_bytes().decode("utf-8").split()[0]))


# ---- ADR 0028「会话血缘随首事件回传」条：session_id 经 scope_started 提前回传 → 超时/中止 scope_done 缺席时仍记得到血缘 ----
def test_session_id_captured_from_scope_started_on_timeout():
    engine = _engine("silent")
    result = schedule(
        _rm([_job("s", timeout_s=1.0)]), lambda name: engine, CollectSink(),
        opts=ScheduleOpts(grace_period_s=5.0),
    )
    # silent worker 超时被杀、从未 emit scope_done——但 session_id 已随 scope_started 落到 result（ADR 0028）
    assert result.results[0].status == Status.ERROR
    assert result.results[0].session_id == "echo-sess", "超时路径下 session_id 应仍从 scope_started 捕获到"


# ---- 同条直接验证：scope_started 事件本身带 sessionId（协议层，不经超时）----
def test_scope_started_carries_session_id():
    engine = _engine("silent")
    handle, events = engine.run_scope(_job("s"))
    first = next(iter(events))  # adapter 事件流是纯 Event（心跳在 schedule 层，不在此）
    assert isinstance(first, ScopeStarted)
    assert first.session_id == "echo-sess"
    handle.stop(grace_period_s=5.0)  # 收尾杀掉 silent worker


def test_large_job_and_noisy_worker_do_not_deadlock():
    """pump 线程必须**先于**写 stdin 起：job JSON >64KB（DocString）× worker 读 stdin 前先吐 >64KB stdout 噪声，
    否则父卡 stdin.write（管道满）、子卡 stdout.write（无人读）互锁——把两行 Thread.start() 挪回 stdin 之后，本用例
    在真子进程下挂死、由 pytest 全局 --timeout 判红（macOS/Linux 管道缓冲 64KB，两侧各取 300KB 留足余量）。"""
    import os
    env = {**os.environ, "WORKER_MODE": "pass", "WORKER_NOISE_BYTES": str(300_000)}
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env=env)
    big = Step(0, "Given", "大参数", argument=StepArgument(kind="docString", content="y" * 300_000))
    job = Job(scope_id="s", scope_name="s", engine="novaact",
              scenarios=(Scenario(id="s:0", name="sc", steps=(big, Step(1, "When", "搜索"), Step(2, "Then", "进入页面"))),), timeout_s=300.0)
    _handle, events = engine.run_scope(job)
    types = [e.type for e in events]
    assert types[0] == "scope_started" and types[-1] == "scope_done" and types.count("step_done") == 3


def test_log_sink_receives_worker_logs_and_keeps_stderr_clean():
    """log_sink（ADR 0041 决策二）：给了文件句柄，worker 的 stdout/stderr 透传全写 sink（无颜色码）、本进程 stderr 不再出现
    `[worker …]` 行——`run --quiet` 靠它把 SDK 噪声挡在 agent 的上下文之外。"""
    import io
    import os

    sink = io.StringIO()
    env = {**os.environ, "WORKER_MODE": "pass", "WORKER_NOISE_BYTES": "64"}

    def run() -> list[str]:  # 构造引擎也在取两条流的范围之内
        engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env=env, log_sink=sink)
        _handle, events = engine.run_scope(_job("s"))
        types = [e.type for e in events]
        deadline = time.monotonic() + 5
        while not sink.getvalue().endswith("\n") and time.monotonic() < deadline:
            time.sleep(0.02)  # pump 是 daemon 线程，等它把噪声行写完
        return types

    assert call_exit(run) == CallExit(
        ["scope_started", "scenario_started", "step_done", "step_done", "step_done", "scenario_done", "scope_done"], "", "")
    assert sink.getvalue() == "[worker s:out] " + "x" * 64 + "\n"


def test_pump_log_masks_tunnel_credentials_in_sink_and_stderr():
    """worker 日志逐行转发时盖住隧道凭据（ADR 0035 决策 5）：写 log_sink 与写本进程 stderr 两条分支都要盖。

    直接喂 `_pump_log` 一个行迭代器：转发线程怎么接上这个函数已由上面那条真子进程用例覆盖，这里只锁逐行改写。"""
    import io

    from gherkai_core.adapters.subprocess_engine import _pump_log

    lines = ["navigate to https://u1:p1@h.example/login\n", "plain line\n"]
    sink = io.StringIO()
    assert call_exit(_pump_log, iter(lines), "s", "err", sink) == CallExit(None, "", "")
    assert sink.getvalue() == ("[worker s:err] navigate to https://***@h.example/login\n"
                               "[worker s:err] plain line\n")

    # 不给 sink：写本进程 stderr（不是终端，不上色）
    assert call_exit(_pump_log, iter(lines), "s", "out") == CallExit(
        None, "", ("[worker s:out] navigate to https://***@h.example/login\n"
                   "[worker s:out] plain line\n"))


# ---- worker 日志前缀的颜色（ADR 0047）：只标来源 scope、按 job 启动顺序分配、不含红绿、开关走统一策略 ----
import pytest as _pytest


def test_scope_colors_assigned_in_order_without_collision_and_stable():
    from gherkai_core.adapters import subprocess_engine as se

    scopes = [f"features/x.feature:{n}" for n in (6, 16, 24, 33, 41, 50, 62, 70)]
    colors = [se._scope_color(s) for s in scopes]
    assert colors == [33, 35, 34, 36, 93, 95, 94, 96]                 # 按首次出现顺序依次取色，前 8 个 scope 互不撞色
    assert [se._scope_color(s) for s in scopes] == colors             # 同一 scope 恒同色
    assert se._scope_color("features/x.feature:99") == 33             # 第 9 个起循环


def test_palette_excludes_verdict_and_default_colors():
    """红绿留给判定语义（通过绿 / 失败红），白与默认色留给 core 自身的行。"""
    from gherkai_core.adapters import subprocess_engine as se

    assert not {31, 91, 32, 92, 37, 39, 97} & set(se._ANSI_COLORS)
    assert len(se._ANSI_COLORS) == 8


def test_pump_log_colors_prefix_only_when_policy_says_so(monkeypatch):
    from gherkai_core.adapters import subprocess_engine as se

    # stderr 不是终端：默认不上色
    assert call_exit(se._pump_log, iter(["a\n"]), "s1", "err") == CallExit(None, "", "[worker s1:err] a\n")

    # FORCE_COLOR 非空：非终端也上色，色码来自注册表（不上色的那次不占色，s2 是首个登记的 scope、取第一色）
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert call_exit(se._pump_log, iter(["b\n"]), "s2", "out") == CallExit(None, "", "\033[33m[worker s2:out]\033[0m b\n")

    # 调用方给定的 color 优先（run_scope 在 job 启动时取色、两条流同色）
    assert call_exit(se._pump_log, iter(["c\n"]), "s2", "err", None, 36) == CallExit(
        None, "", "\033[36m[worker s2:err]\033[0m c\n")

    # NO_COLOR 非空：即使 FORCE_COLOR 也在，也不上色
    monkeypatch.setenv("NO_COLOR", "1")
    assert call_exit(se._pump_log, iter(["d\n"]), "s2", "err") == CallExit(None, "", "[worker s2:err] d\n")


# ---- worker 日志里的非 UTF-8 字节：转发线程替换后照常转发，不让 worker 卡在写管道上 ----

# 假 worker：stdout 与 stderr 各先写一段非法 UTF-8 字节，再写 100KB 文本（超过约 64KB 的管道缓冲），最后才发事件。
# 转发线程若因解码错误退出，这条管道就没人再读，worker 阻塞在写上，事件永远发不出来。
_BAD_BYTES_WORKER = r"""
import json, os, sys
job = json.loads(sys.stdin.readline())
for out in (sys.stdout.buffer, sys.stderr.buffer):
    out.write(b"bad \xff\xfe bytes\n" + b"z" * 100_000 + b"\n")
    out.flush()
scope_id = job["scope"]["id"]
with os.fdopen(int(os.environ["EVENTS_FD"]), "w", encoding="utf-8") as ev:
    ev.write(json.dumps({"type": "scope_started", "scopeId": scope_id, "sessionId": "bad-bytes"}) + "\n")
    ev.write(json.dumps({"type": "scope_done", "scopeId": scope_id, "sessionId": "bad-bytes"}) + "\n")
"""


def _interleavings(first: list[str], second: list[str]) -> set[str]:
    """两列行各自保持先后、相互任意交错拼成的全部文字。"""
    if not first or not second:
        return {"".join(first + second)}
    return ({first[0] + rest for rest in _interleavings(first[1:], second)}
            | {second[0] + rest for rest in _interleavings(first, second[1:])})


@_pytest.mark.parametrize("to_file", [False, True], ids=["stderr", "log_sink"])
def test_non_utf8_worker_output_is_replaced_and_does_not_stall(to_file, tmp_path):
    """worker 的 stdout / stderr 出现非 UTF-8 字节时，事件流在有界时间内结束，坏字节以替换字符转发。

    写本进程 stderr（sink=None）与写 log_sink 文件句柄两条分支各覆盖一次。"""
    import threading

    sink = open(tmp_path / "worker.log", "w", encoding="utf-8") if to_file else None

    def run() -> list[str]:  # 构造引擎也在取两条流的范围之内
        engine = SubprocessEngine(cmd=[sys.executable, "-c", _BAD_BYTES_WORKER], log_sink=sink)
        handle, events = engine.run_scope(_job("s"))
        types: list[str] = []
        consumer = threading.Thread(target=lambda: types.extend(e.type for e in events), daemon=True)
        consumer.start()
        consumer.join(15.0)
        if consumer.is_alive():
            handle.stop(grace_period_s=0)  # 收尾：强杀卡住的 worker，让消费线程随管道关闭结束
            consumer.join(5.0)
            _pytest.fail("worker 日志里的非 UTF-8 字节让事件流停住了")
        return types

    got = call_exit(run)
    # 两条流各由一个转发线程写，两者之间的先后用例固定不了：按要素比（每条流的两行各自按序、两条流相互交错）
    forwarded = matching("两条流各自的两行按序交错", _interleavings(
        ["[worker s:out] bad \ufffd\ufffd bytes\n", "[worker s:out] " + "z" * 100_000 + "\n"],
        ["[worker s:err] bad \ufffd\ufffd bytes\n", "[worker s:err] " + "z" * 100_000 + "\n"]).__contains__)
    if sink is not None:
        sink.close()
        assert typed((got, (tmp_path / "worker.log").read_bytes().decode("utf-8"))) == (
            CallExit(["scope_started", "scope_done"], "", ""), forwarded)
    else:
        assert typed(got) == CallExit(["scope_started", "scope_done"], "", forwarded)


# ---- 进程组与所属进程号（ADR 0024 终止契约「使用方中断」「父进程消失」条）----

def _wait_dead(pid: int, timeout_s: float = 5.0) -> bool:
    """等到 pid 不再存在（已被回收）。"""
    import os
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# 包装进程（模拟定位链里 uvx / npx 这类进程）：用 Python 而不是 sh 起孙进程——POSIX 规定非交互 shell 的异步命令在任何显式重定向之前就把
# stdin 指向 /dev/null，dash（Linux 的 sh）照此执行，`"$0" "$1" <&0 &` 里的 `<&0` 复制到的已是 /dev/null，孙进程读不到 job（CI 实遇；
# macOS 的 sh 不这样做，本机测试过了）。Python 的 Popen 缺省继承 stdin、stdout、stderr，事件管道按 EVENTS_FD 显式继承。
_WRAPPER_WAIT = ("import os, subprocess, sys; p = subprocess.Popen(sys.argv[1:], pass_fds=[int(os.environ['EVENTS_FD'])]); "
                 "sys.exit(p.wait())")  # 组长等孙进程结束（uvx / npx 的常态）
_WRAPPER_EXIT = ("import os, subprocess, sys; subprocess.Popen(sys.argv[1:], pass_fds=[int(os.environ['EVENTS_FD'])]); "
                 "sys.exit(0)")  # 组长起完孙进程立即退出（组长先于 worker 消失的形态）


def _wrapper_engine(mode: str, wrapper: str, pid_file: str) -> SubprocessEngine:
    """经包装进程起假 worker：真正的 worker 是孙进程。wrapper 取 _WRAPPER_WAIT 或 _WRAPPER_EXIT。"""
    import os
    env = {**os.environ, "WORKER_MODE": mode, "WORKER_PID_FILE": pid_file}
    return SubprocessEngine(cmd=[sys.executable, "-c", wrapper, sys.executable, _WORKER], env=env)


def _grandchild_pid(pid_file: str) -> int:
    return int(Path(pid_file).read_bytes().decode("utf-8").split()[0])


def test_the_job_line_reaches_the_worker_stdin_whole(tmp_path):
    """本机起 worker 时写进它 stdin 的 job 行读回整份：worker 收到的字节恰是一行以换行结尾的 JSON，内容与逐键写出的 job 行相等，与
    云端写进 jobs-in/ 对象的是同一行（ADR 0024「worker 协议版本与 job 行的键」）。这里的 worker 把 stdin 原样写进一个文件再退出。"""
    import os

    from tests.test_fargate_engine import DEVICE_APP_JOB_LINE, _device_app_job

    received = tmp_path / "stdin.bin"
    script = ("import os,sys; open(os.environ['STDIN_COPY'], 'wb').write(sys.stdin.buffer.read()); fd=int(os.environ['EVENTS_FD']); "
              "os.write(fd, b'{\"type\": \"scope_done\", \"scopeId\": \"x\"}\\n')")
    engine = SubprocessEngine(cmd=[sys.executable, "-c", script], env={**os.environ, "STDIN_COPY": str(received)})
    _handle, events = engine.run_scope(_device_app_job())
    assert [e.type for e in events] == ["scope_done"]
    assert json_lines(received.read_bytes().decode("utf-8")) == [DEVICE_APP_JOB_LINE]


def test_worker_env_carries_owner_pid():
    """起 worker 时传入所属进程号 GHERKAI_PARENT_PID（取值为本进程 pid）：worker 据此核验所属进程是否存活。"""
    import os
    script = ("import os,sys,json; sys.stdin.readline(); fd=int(os.environ['EVENTS_FD']); "
              "os.write(fd, (json.dumps({'type':'scope_started','scopeId':'s','sessionId':os.environ['GHERKAI_PARENT_PID']})+'\\n').encode())")
    engine = SubprocessEngine(cmd=[sys.executable, "-c", script])
    _handle, events = engine.run_scope(_job("s"))
    evs = list(events)
    assert evs and evs[0].type == "scope_started"
    assert evs[0].session_id == str(os.getpid())


def test_force_stop_kills_whole_group_behind_wrapper(tmp_path):
    """零宽限的停止对整个进程组发 SIGKILL：包装进程是组长、worker 是孙进程时，孙进程同样被结束（否则它仍持有事件管道）。"""
    import os
    pid_file = str(tmp_path / "pids")
    engine = _wrapper_engine("deaf", _WRAPPER_WAIT, pid_file)
    handle, events = engine.run_scope(_job("s"))
    assert next(events).type == "scope_started"  # worker 已起、pid 文件已写
    worker_pid = _grandchild_pid(pid_file)
    assert worker_pid != handle._proc.pid  # 确是孙进程
    handle.stop(0.0)
    assert _wait_dead(worker_pid), "孙进程（真正的 worker）应被整组 SIGKILL 结束"
    handle._proc.wait(timeout=5)
    try:
        os.killpg(handle._proc.pid, 0)
        assert False, "进程组应已不存在"
    except ProcessLookupError:
        pass


def test_force_stop_kills_grandchild_after_leader_exited(tmp_path):
    """组长（包装进程）已退出、孙进程仍在：零宽限停止不以组长是否退出为条件，仍对整组发 SIGKILL。"""
    pid_file = str(tmp_path / "pids")
    engine = _wrapper_engine("deaf", _WRAPPER_EXIT, pid_file)
    handle, events = engine.run_scope(_job("s"))
    assert next(events).type == "scope_started"
    handle._proc.wait(timeout=5)  # 组长已退出
    worker_pid = _grandchild_pid(pid_file)
    assert not _wait_dead(worker_pid, 0.3)  # 孙进程还活着（无视 SIGTERM 的形态，只有 SIGKILL 能结束它）
    handle.stop(0.0)
    assert _wait_dead(worker_pid), "组长退出后孙进程仍应被整组 SIGKILL 结束"


def test_cooperative_stop_signals_whole_group_behind_wrapper(tmp_path):
    """协作停止的 SIGTERM 也发给整组：worker 不靠包装进程转发信号就能收到并走协作退出。"""
    pid_file = str(tmp_path / "pids")
    engine = _wrapper_engine("hang", _WRAPPER_WAIT, pid_file)
    handle, events = engine.run_scope(_job("s"))
    assert next(events).type == "scope_started"
    worker_pid = _grandchild_pid(pid_file)
    t0 = time.monotonic()
    handle.stop(5.0)
    assert _wait_dead(worker_pid), "孙进程应因收到 SIGTERM 协作退出"
    assert time.monotonic() - t0 < 4.0  # 没有等到宽限耗尽才 SIGKILL


def test_positive_grace_stop_kills_deaf_grandchild_after_grace_behind_wrapper(tmp_path):
    """正宽限的停止等的是整组消失：组长（包装进程）被 SIGTERM 结束后，无视 SIGTERM 的孙进程在宽限到期时被整组 SIGKILL。"""
    pid_file = str(tmp_path / "pids")
    engine = _wrapper_engine("deaf", _WRAPPER_WAIT, pid_file)
    handle, events = engine.run_scope(_job("s"))
    assert next(events).type == "scope_started"
    worker_pid = _grandchild_pid(pid_file)
    t0 = time.monotonic()
    handle.stop(1.0)
    assert _wait_dead(worker_pid), "孙进程应在宽限到期后被整组 SIGKILL 结束"
    elapsed = time.monotonic() - t0
    assert 1.0 <= elapsed < 4.0, elapsed  # 等满宽限才强杀，之后不再多等


def test_positive_grace_stop_kills_deaf_grandchild_when_leader_already_exited(tmp_path):
    """组长已退出、无视 SIGTERM 的孙进程仍在：正宽限的停止不因组长已退出而跳过，宽限到期整组 SIGKILL。"""
    pid_file = str(tmp_path / "pids")
    engine = _wrapper_engine("deaf", _WRAPPER_EXIT, pid_file)
    handle, events = engine.run_scope(_job("s"))
    assert next(events).type == "scope_started"
    handle._proc.wait(timeout=5)  # 组长已退出
    worker_pid = _grandchild_pid(pid_file)
    handle.stop(1.0)
    assert _wait_dead(worker_pid), "组长退出后孙进程仍应在宽限到期后被结束"


# ---- 运行期限与这次 run 的记录（ADR 0054 决策二、五）：真子进程在期限时刻被停、发现 run 已被别处结束时被停 ----

def test_real_worker_is_stopped_at_the_run_deadline_and_the_queued_job_never_starts(tmp_path):
    """期限落在执行中途：运行中的真 worker 在期限时刻收到停止请求（SIGTERM）退出，内容不完整，记 aborted、没有归因、说明是期限那一句；
    排队中的 job 已过停止启动的时刻，从未 spawn、不产出判定，来路是 deadline，到期的结束写记下它；run 按取法记 aborted、带「已超过允许
    运行的时间」。墙钟是系统墙钟加一个偏移，worker 进入执行之后把偏移拨快 60 秒，让「执行中途到期」在一两秒内发生，其余（子进程、
    信号、心跳醒来、事件流结束）都是真的。"""
    import os
    from datetime import datetime, timedelta, timezone

    from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE
    from gherkai_core.run_status import RUN_ENDINGS

    pid_file = tmp_path / "pids"
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env={**os.environ, "WORKER_MODE": "hang", "WORKER_PID_FILE": str(pid_file)})
    offset = {"s": 0.0}

    def wall() -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=offset["s"])

    class _Sink(CollectSink):
        def __call__(self, job, ev):
            super().__call__(job, ev)
            if ev.type == "scenario_started":
                offset["s"] = 60.0  # worker 已在执行：墙钟拨到离期限约一秒

    start = datetime.now(timezone.utc)
    meta = RunMeta(run_id="r", created_at="", jobs=(_job("s1"), _job("s2")),
                   deadline_at=(start + timedelta(seconds=61.5)).isoformat(),
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)  # 起 s1 时离停止启动的时刻还有 1.5 秒
    seen: list = []
    t0 = time.monotonic()
    result = schedule(meta, lambda name: engine, _Sink(), on_job_complete=seen.append,
                      opts=ScheduleOpts(max_concurrency=1, grace_period_s=5.0, heartbeat_interval_s=0.2, wall_clock=wall))
    elapsed = time.monotonic() - t0
    assert [jr.scope_id for jr in result.results] == ["s1"] and [jr.scope_id for jr in seen] == ["s1"]
    s1 = result.results[0]
    assert (s1.status, s1.error_type, s1.message) == (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)
    assert result.stopped_by == "deadline"
    assert (_summary(result).status, _summary(result).message) == (Status.ABORTED, RUN_ENDINGS["deadline"].run_message)
    pids = _wait_pids(pid_file, 1)
    assert len(pids) == 1, pids  # s2 的 worker 从未 spawn
    _assert_process_gone(pids[0])
    assert elapsed < 10.0, elapsed  # 在期限时刻停下，没有等 s1 自己的 7200 秒预算


def test_real_workers_are_stopped_when_the_run_is_found_ended_elsewhere(tmp_path, lock_holder):
    """前台执行期间另一个进程以结束写把 run 记为已结束（处置的那一行，真本机 store 与文件锁）：发起进程下一次写 job 状态时得知 run 级
    已结束，停手信号经等待循环读到，两个运行中的真 worker 收到停止请求退出、在执行事实里记 aborted（「这个 run 已被记为已结束」）。
    此后前台不存明细、不写终态，收尾不做结束写、抛 RunAlreadyEnded：记录保持那次结束写的结果（两个 job 记 aborted、带处置的说明），
    认领时刻保留，没有判定明细文件。"""
    import os
    from datetime import datetime, timezone

    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.errors import RunAlreadyEnded
    from gherkai_core.model import JobState, RunState
    from gherkai_core.persist import RunPersistence
    from gherkai_core.project import ENDED_ELSEWHERE_ABORT_MESSAGE

    root = tmp_path / "reports"
    pid_file = tmp_path / "pids"
    engine = SubprocessEngine(cmd=[sys.executable, _WORKER], env={**os.environ, "WORKER_MODE": "hang", "WORKER_PID_FILE": str(pid_file)})
    run_store = LocalRunStore(root, lock_holder=lock_holder)
    result_store = LocalResultStore(root)
    persistence = RunPersistence("r", run_store, result_store)
    meta = _rm([_job("a"), _job("b")], run_id="r")
    persistence.begin(meta, started_at="t0")
    started: list[str] = []
    settle = ("import sys\nfrom gherkai_core.adapters.run_store.local import LocalRunStore\nfrom gherkai_core.run_status import RUN_ENDINGS\n"
              "print(LocalRunStore(sys.argv[1]).end_run('r', RUN_ENDINGS['settle-advancer-exited'], ended_at='t5'))")
    settled: list[WorkerExit] = []

    class _Sink(CollectSink):
        def __call__(self, job, ev):
            super().__call__(job, ev)
            if isinstance(ev, ScopeStarted):
                started.append(job.scope_id)
                if len(started) == 2:  # 两个 worker 都在执行：另一个进程把 run 记为已结束，随后这条事件的 job 状态写才落下
                    settled.append(process_exit([sys.executable, "-c", settle, str(root)], timeout=30))

    t0 = time.monotonic()
    result = schedule(meta, lambda name: engine, _Sink(), on_job_complete=persistence.on_job_complete, on_event=persistence.on_event,
                      opts=ScheduleOpts(max_concurrency=2, grace_period_s=5.0, heartbeat_interval_s=0.2, interrupt_poll_s=0.1,
                                        wall_clock=lambda: datetime(2030, 1, 1, 8, 0, tzinfo=timezone.utc), record=persistence))
    elapsed = time.monotonic() - t0
    assert settled == [WorkerExit(0, "True\n", "")]
    assert [(jr.scope_id, jr.status, jr.message) for jr in result.results] == [
        ("a", Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE), ("b", Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)]
    assert result.stopped_by == "ended-elsewhere" and persistence.ended_elsewhere()
    assert outcome(persistence.finalize, result) == Raised(
        RunAlreadyEnded, "run r 在本次执行结束之前已被记为已结束（aborted），本次的结果没有覆盖它")
    # 认领时刻取注入的墙钟。后开始执行的 job 的执行中的写在结束写之后才落下（结束写在它的事件交给进度显示时就已写成），没有写成、
    # 不带会话；先开始执行的 job 的那一次写可能落在结束写之前（带上会话）或之后（没有写成），先后固定不了：它的会话按要素比
    session = matching("echo-sess 或没有", lambda v: v in ("echo-sess", None))
    assert typed(run_store.load_run_state("r")) == typed(RunState(
        run_id="r", status=Status.ABORTED,
        jobs={sid: JobState(scope_id=sid, status=Status.ABORTED, session_id=None if sid == started[1] else session,
                            claimed_at="2030-01-01T08:00:00+00:00", result_id=None,
                            message="执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）") for sid in ("a", "b")},
        started_at="t0", ended_at="t5", high_water_mark=None, message="执行这个 run 的 gherkai 进程已退出（已记为已结束）", claim_count=2))
    assert not (root / "r" / "jobs").exists()  # 得知 run 已结束之后不存明细：一份都没有，也没有被点名的
    pids = _wait_pids(pid_file, 2)
    assert len(pids) == 2, pids
    for pid in pids:
        _assert_process_gone(pid)
    assert elapsed < 15.0, elapsed  # 没有等两个 job 各自的 7200 秒预算

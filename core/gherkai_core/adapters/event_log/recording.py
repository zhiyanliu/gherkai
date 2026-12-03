"""把 SubprocessEngine 的原始事件行与退出记录旁路落 SqliteEventLog（ADR 0042 决策七、ADR 0034）。

两处用同一份写法：无状态批量运行的 SubprocessLauncher（launch 时直接传 raw_sink，退出记录由它的 _pump 写），以及本机同步 `run`
（组合根给引擎包一层 EventRecordingEngine，Engine port 形状不变、schedule 不知情）。存原始行、读回复用 wire.event_from_line，
零新序列化；seq 按到达序在该 scope 内单调递增，从库里已有的 max_seq 续号（同一 scope 重试或继续运行时幂等）；emit_ts 取到达时刻。

同步 run 的记录器也写**退出记录**：事件流自然结束或 worker 以非零退出码结束时按退出码写一条，被 schedule
主动停止（stop）时在停止完成后写——这样同步 run 的 events.db 与 detached 的形态相同（事件、退出记录与「事件流截断」一项），`explain`
的补取读到的事件流带着退出记录，不会把一个已结束的 job 当成仍在运行。事件流截断（`EventStreamFailed`）时，截断的异常经这一层交给
schedule，记录器在交出时另写「事件流截断」一项连同截断的原因，不依赖调度循环处理到这条异常（ADR 0034 机制二「事件流截断」小节「截断
的事实源」条）。退出信息与这一项是两组、各写一次，可以先后到达：停止返回时先写退出信息、排空期间才读到截断，或截断在先。

两种落库失败的处理不同。一条事件写不进时，`raw_sink` 的异常经 `subprocess_engine._read_events` 成为 `EventRecordWriteFailed`，
事件流到此为止，调度循环停掉 worker，判定跟随这个 job 的首次停止决定（ADR 0042 决策七第 1 条）。退出记录（两组的任一组）写不进时
不打断执行，只记一行日志：前台的判定不读它（见 `_ExitRecorder`）。
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator

from gherkai_core.adapters.event_log.sqlite import SqliteEventLog
from gherkai_core.adapters.subprocess_engine import SubprocessEngine, SubprocessWorkerHandle
from gherkai_core.errors import EventStreamFailed, WorkerExitError
from gherkai_core.model import Event, Job
from gherkai_core.ports import WorkerHandle

logger = logging.getLogger("gherkai_core.adapters.event_log.recording")


def make_raw_sink(event_log: SqliteEventLog, scope_id: str) -> Callable[[str], None]:
    """一个 scope 的原始事件行落库回调。闭包持 seq，读 fd3 的线程内单线程递增、无竞态。"""
    seq_box = [event_log.max_seq(scope_id)]

    def raw_sink(line: str) -> None:
        seq_box[0] += 1
        event_log.append_event(scope_id, seq_box[0], line, time.time())

    return raw_sink


class _ExitRecorder:
    """一个 job 的退出记录分两组、各写一次（ADR 0034 机制二「事件流截断」小节「截断的事实源」条），两组可以先后到达，后到的一组补到
    已有的记录上、不改写另一组（`SqliteEventLog` 按 scope_id 合并写入）。

    退出信息一组（`record`）：事件迭代结束（含非零退出码的异常）或 stop 完成时，谁先到谁写。唯一的例外是用真码覆盖未知码：stop 的
    强杀分支先返回、退出码还没就位时按未知写了一条，随后 schedule 排空事件流读到带码的 WorkerExitError——再写一次（同键合并写入），
    让记录与 launcher 经 wait 拿到的真码一致。
    「事件流截断」一组（`record_truncation`）：截断的异常经事件迭代交出时写下截断的原因，只写一次。

    两个调用方在不同线程（stop 由 schedule 的主线程调、事件迭代在该 scope 的读线程），两组的判重与落库在同一把锁里串行：否则停止线程
    判完「未写过」、落库前被挂起，事件线程先写了真码，停止线程恢复后再把它覆盖成未知码（同僚复核用真实 SQLite 控制线程交错复现）。
    任一组写不进时只记一行日志，两组合计至多一行。"""

    def __init__(self, event_log: SqliteEventLog, scope_id: str, handle: SubprocessWorkerHandle) -> None:
        self._event_log = event_log
        self._scope_id = scope_id
        self._handle = handle
        self._done = False
        self._recorded: int | None = None
        self._truncation_done = False
        self._warned = False  # 退出记录写不进的那一行日志只记一次（用真码覆盖未知码、另写截断一项时可能再写）
        self._lock = threading.Lock()

    def record(self, exit_code: int | None) -> None:
        with self._lock:
            if self._done and (exit_code is None or self._recorded is not None):
                return
            self._done = True
            self._recorded = exit_code
            self._write(lambda: self._event_log.record_exit(self._scope_id, exit_code))

    def record_truncation(self, reason: str) -> None:
        with self._lock:
            if self._truncation_done:
                return
            self._truncation_done = True
            self._write(lambda: self._event_log.record_truncation(self._scope_id, reason))

    def _write(self, write: Callable[[], None]) -> None:
        """在锁里调：写一组；写不进时只记一行日志。"""
        try:
            write()
        except Exception as e:
            # 前台的判定由调度循环从它读到的事件流得出、经 RunPersistence 落库，不读这条记录，所以写不进时不打断执行，只记一行日志。
            # 这与事件写不进时停掉 job 不同：那时后台推进进程的判定缺了输入（ADR 0042 决策七第 1 条）
            if not self._warned:
                self._warned = True
                logger.warning("job %s 的结束状态写不进报告目录（%s）；这次执行的判定不受影响", self._scope_id, e)


class _RecordingHandle:
    """包住 worker 句柄：stop 完成后补写退出记录（schedule 主动停止时事件迭代器被放弃、不会自然结束）。其余成员原样转发。"""

    def __init__(self, inner: SubprocessWorkerHandle, recorder: _ExitRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def stop(self, grace_period_s: float) -> None:
        try:
            self._inner.stop(grace_period_s)
        finally:
            self._recorder.record(self._exit_code_after_stop())

    # stop 已向整组发过信号。SIGKILL 兜底与二次中断两条路径上，引擎的 stop 发出 SIGKILL 之后只有界等组长被回收，到点仍可能没有
    # 取到退出码：这里再有界等一次
    _REAP_WAIT_S = 2.0

    def _exit_code_after_stop(self) -> int | None:
        rc = self._inner.returncode()
        if rc is None:
            try:
                rc = self._inner.wait(self._REAP_WAIT_S)
            except Exception:
                rc = None  # 仍拿不到：按退出码未知写（投影判 ERROR、非宽限，ADR 0034 机制二「退出码缺失」条），与 launcher 同一口径
        return rc

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _recording_events(events: Iterator[Event], recorder: _ExitRecorder, handle: SubprocessWorkerHandle) -> Iterator[Event]:
    """原样转交事件，在事件流结束时写退出记录。事件流截断（`EventStreamFailed`：事件写不进事件库、事件行解析不出）时先写「事件流
    截断」一项连同截断的原因，再原样抛给 schedule：worker 还活着，schedule 随后停它，退出信息在停止完成后写。其余异常原样抛出、
    这里不写。"""
    try:
        yield from events
    except WorkerExitError as e:  # 非零退出码（含被信号强杀的负码）：按异常上的码记，再原样抛给 schedule
        recorder.record(e.exit_code)
        raise
    except EventStreamFailed as e:
        recorder.record_truncation(str(e))
        raise
    except GeneratorExit:  # schedule 停止后放弃迭代：退出记录由 stop 完成后写
        raise
    else:
        recorder.record(handle.returncode() if handle.returncode() is not None else 0)  # 自然 EOF：adapter 只在码为 0 时正常结束


class EventRecordingEngine:
    """给 SubprocessEngine 包一层：run_scope 时把该 job 的原始事件行与退出记录落 SqliteEventLog，其余原样转发。

    只包 SubprocessEngine（raw_sink 是它的扩展形参、不在 Engine port 契约里）；定位失败的占位引擎不包，让它的安装指引
    照常在 run_scope 时抛出。
    """

    def __init__(self, inner: SubprocessEngine, event_log: SqliteEventLog) -> None:
        self._inner = inner
        self._event_log = event_log

    def run_scope(self, job: Job) -> tuple[WorkerHandle, Iterator[Event]]:
        handle, events = self._inner.run_scope(job, raw_sink=make_raw_sink(self._event_log, job.scope_id))
        recorder = _ExitRecorder(self._event_log, job.scope_id, handle)
        return _RecordingHandle(handle, recorder), _recording_events(events, recorder, handle)

    def __getattr__(self, name: str):  # 其余成员（如能力自述）原样转发
        return getattr(self._inner, name)

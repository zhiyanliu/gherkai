"""schedule 模块（ADR 0026）：Job[] → 并发运行 → 收流式事件 → 执行事实（`Execution`）。

job 间并行（maxConcurrency 上限）、失败隔离（默认）/ fail-fast（可配）、超时兜底、优雅停，并遵守运行期限与这次 run 的记录（ADR 0054
决策二、五）。schedule 只下逻辑「停」（handle.stop(grace)），不懂信号/进程——机制藏在 Engine adapter（ADR 0026）；也不碰 store：认领、
重试之前的读与停手信号经注入的 `RunRecord` 取得（ADR 0030 决定一）。schedule 不给出 run 的状态：它交出判出结果的 job 与余下的 job
不再启动的来源，run 与 job 的状态有记录时取运行态，没有记录时按同一套规则在内存里算出（`persist.result_without_record`）。

并发模型：每个 worker 一个线程，ThreadPoolExecutor(max_workers=maxConcurrency) 自然限制
同时运行的 worker 数（也就是同时活的 AgentCore 会话数，保护 AWS 配额与峰值消耗）。worker 线程内迭代 ADR 0024 事件流、
转 sink、归约成 JobResult。

两个时钟都由组合根经 ScheduleOpts 注入，schedule 自己不另取：
- 墙钟（opts.wall_clock）管与记录比较的时刻：job 的截止时刻（认领时刻加 job.timeout_s，与运行期限取较早者，跨重试共享，见
  `run_deadline.job_cutoff`）与停止启动的时刻。期限是别的机器也要拿来比较的时刻，单调时钟在系统休眠时不走（ADR 0054 决策二「检查用
  墙钟」一段）。停止启动一经观察到成立即记下、不撤销（见 `_StopStart`）；job 的截止时刻同样一经观察到已过即不撤销（见
  `_Worker._past_cutoff`）。
- 单调时钟（opts.clock）只管不进记录的时长：停止请求时刻与排空上界、各级时长。

起 worker 之前按序检查：已过停止启动的时刻、已发现 run 被别处记为已结束、run 已中止（fail-fast 或使用方中断），任一项命中即不启动、
不产出判定，这个 job 在运行态里留在 pending；都不成立才认领并起 worker。重试之前是同一次序，最后一步换成读一次 run 级状态：命中
「已发现 run 被别处结束」的，这一次的结果不被采用；命中其余各项的，保留上一次的判定并注明没有再重试。两处共用 `_Worker._hold` 一份
判断（ADR 0054 决策二「一次前台执行可能因三种原因停下」一段；ADR 0026「起 worker 与重试之前的检查」）。

余下的 job 不再启动的来源只登记一处（`_StartsStopped`），只记第一次：停止启动在第一次被检查观察到时登记，中止来源在中止标志第一次
登记来源时登记。它随 `Execution.stopped_by` 交给落库服务，作结束写的来路。

中止来源只在 run 的中止标志（`_AbortFlag`）登记一处，最先登记的来源决定被中止的 job 的说明：fail-fast 在判定得出时登记；发现 run 已被
别处结束在发现时登记，落库服务写 job 状态时的发现在那次落库回调返回之后当场读进来；使用方中断在等待循环轮询到它时登记，同一次轮询里
先读停手信号、再处理中断。

超时与 run 中止（fail-fast、使用方中断、发现 run 已被别处记为已结束）用**事件间检查**：每收一个事件（或 _heartbeat_wrap 的存活心跳）后查
墙钟是否已过本 job 的截止时刻、abort_flag 是否已置位，命中则按首次仲裁落定停止原因并 handle.stop(grace) 让 worker 退出。注入两个时钟使这些
路径可确定性单测。
注：worker 完全静默（卡在单次操作内、不吐事件）时，靠 _heartbeat_wrap（后台 reader 线程 + queue 超时，
ADR 0028）周期性交出 `_HEARTBEAT` 让本循环醒来查超时——否则裸 for-event 阻塞在读上、超时永不触发
（曾致 300s 超时拖到 ~620s 才被外层杀）。心跳在 schedule 层做一次、对所有 adapter 通用，端口保持纯
`Iterator[Event]`（不渗实现细节，ADR 0026）。心跳不归约、跳过即可。reader 线程只搬事件、不作停止决定：读到事件流截断时把异常排进
队列，停止原因由调度循环取到它的那一刻落定（ADR 0034 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场记下」条）。
停止请求发出之后，调度循环消费到排空上界为止；每次读取下一条之前检查，到点时关闭这个 job 的判定输入，把那一刻已在队列里的条目处理完
再终结（同一机制二「停止后继续有界消费完整事件流」条）。
"""
from __future__ import annotations

import threading
import time as _time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _wait_futures
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from gherkai_core.model import (
    Event,
    Job,
    JobResult,
    RunMeta,
    ScopeDone,
    ScopeStarted,
    SessionOpened,
    Status,
    StepDone,
)
from gherkai_core.errors import EventStreamFailed, WorkerExitError
from gherkai_core.ports import EngineResolver, JobSink, RunRecord, Sink
from gherkai_core.project import (
    AbortCause,
    Timing as _Timing,
    apply_device_metering,
    finalize_job,
    is_device_job,
    reduce_event,
)
from gherkai_core.run_deadline import JobCutoff, deadline_of, job_cutoff, past_stop_start, system_wall_clock
from gherkai_core.run_status import StopSource

import queue as _queue


class _Heartbeat:
    """存活心跳哨兵（schedule 私有，ADR 0028）：worker 活着但暂时没吐事件时，_heartbeat_wrap 注入它，
    让 _run_once 的事件循环醒来查 deadline/abort。**不是领域 Event**——不进 model/ports/wire，不归约、不 emit。
    """


_HEARTBEAT = _Heartbeat()


class _InputClosed:
    """判定输入已经关闭、关闭时已在队列里的条目都已交出的哨兵（schedule 私有）：事件循环见到它即停止消费，这个 job 的事件流没有正常
    结束，退出信息按未知处理（ADR 0034 机制二「停止后继续有界消费完整事件流」条）。与 `_Heartbeat` 一样不是领域事件。"""


_INPUT_CLOSED = _InputClosed()

# 关闭判定输入时放进队列的标记（见 `_HeartbeatFeed.close_input`）：按对象本身认出，与 reader 线程放进的条目不会混同
_CLOSE_MARK = object()


class _HeartbeatFeed:
    """`_heartbeat_wrap` 交出的事件源：迭代得到 adapter 的事件、静默心跳 `_HEARTBEAT`，事件流里的异常在取到它时抛出，事件流正常结束
    时迭代结束。只有这个 job 的调度循环一个消费者。

    关闭判定输入（`close_input`）之后不再等待新的条目：迭代依次交出关闭那一刻已在队列里的条目（事件照常交出、异常照常抛出、正常结束
    照常结束迭代），交完仍没有结束的交出 `_INPUT_CLOSED`，此后每次迭代都交出它。关闭之后 reader 线程才放进队列的条目不再交出，不进
    这个 job 的判定与说明。不起 reader 线程时（心跳间隔不大于 0）没有队列，关闭之后直接交出 `_INPUT_CLOSED`。

    关闭的那一刻由放进队列的关闭标记定下：队列先进先出，排在标记前面的是关闭时已在队列里的条目，后面的是关闭之后才放进来的。关闭只是
    一次入队，所用的时间与持锁的时间不随 reader 线程放条目的速度变长；把排在前面的条目逐条取出时，reader 线程同时放进来的都排在标记
    后面，不会混进要交出的条目里。"""

    def __init__(self, events, poll_interval_s: float, *, name: str) -> None:
        self._poll = poll_interval_s
        self._closed = False  # 判定输入已关闭（关闭标记已放进队列）
        self._drained = False  # 关闭标记已取到：关闭时已在队列里的条目都已交出
        if poll_interval_s <= 0:
            self._direct = iter(events)
            self._queue: _queue.Queue | None = None
            return
        self._direct = None
        self._queue = _queue.Queue()
        # 主侧不再拉取（排空上界到点、或事件流出异常之后）时 reader 线程仍可能阻塞在 next(events) 上，靠 schedule 已调的 handle.stop()
        # 让 adapter 侧终止事件流解除阻塞（子进程 adapter：SIGTERM 使 worker 退出，管道随之 EOF）。daemon 线程不挡进程退出；这里不 join
        # （停止尚未生效时不阻塞 schedule）。engine 无关（ADR 0026）。
        threading.Thread(target=self._read, args=(events,), name=name, daemon=True).start()

    def _read(self, events) -> None:
        """reader 线程：只搬运，不读任何一个时钟、不作停止决定（ADR 0028「静默 worker 超时根治」条）。"""
        assert self._queue is not None
        try:
            for ev in events:
                self._queue.put(("ev", ev))
        except BaseException as e:  # noqa: BLE001  内层任何异常（含 WorkerNetworkError 与事件流截断）排进队列，由主侧取到时抛出
            self._queue.put(("exc", e))
            return
        self._queue.put(("done", None))

    def __iter__(self) -> "_HeartbeatFeed":
        return self

    def __next__(self):
        if self._drained or (self._closed and self._queue is None):
            return _INPUT_CLOSED
        if self._queue is None:
            return next(self._direct)
        if self._closed:
            item = self._queue.get_nowait()  # 关闭标记还在队列里，排在它前面的条目都已到达：取出不等待
        else:
            try:
                item = self._queue.get(timeout=self._poll)
            except _queue.Empty:
                return _HEARTBEAT  # 静默：让 _run_once 醒来查 deadline/abort（ADR 0028）
        if item is _CLOSE_MARK:
            self._drained = True
            return _INPUT_CLOSED
        return self._deliver(item)

    @staticmethod
    def _deliver(item: tuple[str, object]):
        kind, payload = item
        if kind == "ev":
            return payload
        if kind == "exc":
            raise payload  # 透传内层异常（schedule 的 except WorkerExitError/Exception 据此分类）
        # done：内层正常迭代完（adapter 的事件流自然终止，engine 无关，ADR 0026）——子进程 adapter 是管道 EOF 之后无条件 proc.wait()
        # 读到 returncode 0（ADR 0024「事件流结束信号」条：内容完整与进程终止两件都要）；非零退出码（含被信号强杀的负码）经
        # wire.raise_for_worker_exit 走上面的 exc 分支、只有 exit==0 落在这里。
        raise StopIteration

    def close_input(self) -> None:
        """关闭判定输入：在队列末尾放进关闭标记，此后只交出排在它前面的条目（见类文档串）。条目的数量在放进标记的这一刻定下，交出它们
        不等 worker。只由调度循环调用，重复调用不再放标记。"""
        if self._closed:
            return
        self._closed = True
        if self._queue is not None:
            self._queue.put(_CLOSE_MARK)


def _heartbeat_wrap(events, poll_interval_s: float, *, name: str) -> _HeartbeatFeed:
    """把 adapter 的纯 `Iterator[Event]` 包成「事件 + 静默心跳」的事件源（ADR 0026/0028），name 是 reader 线程的名字。

    单线程无法在 `next(events)` 阻塞于管道读时被定时器唤醒，故把内层迭代搬到一个**后台 reader 线程**：它把事件（及内层抛出的异常）
    放进队列；主侧 `q.get(timeout)`——超时没拿到（worker 静默卡死）就交出 `_HEARTBEAT`，拿到事件就交出事件，拿到异常就抛出（透传给
    schedule 的 except，保 WorkerExitError（含子类 WorkerNetworkError）/EventStreamFailed 与其余异常的分类不变）。

    **为何在 schedule 层做一次、而非每个 worker/adapter**：心跳是「超时消费方（schedule 持有 deadline）对任何
    慢/静默流的通用兜底」，与引擎无关；放这里写一次，对子进程 adapter 与内存 FakeEngine 都适用，端口保持
    纯 `Iterator[Event]`（不渗实现细节）。事件正常流动时 q.get 即时返回、永不注入心跳——故 fake-clock 单测的
    时钟读取序列不变（reader 线程只搬事件、绝不读任何一个时钟）。

    poll_interval_s<=0 时退化为直接转发内层（不起线程）。心跳不只服务超时：fail-fast 的中止与停止后的排空上界
    （ADR 0034「停止后继续有界消费」）同样要靠心跳醒来检查。排空上界到点时调度循环经 `_HeartbeatFeed.close_input` 关闭判定输入。
    """
    return _HeartbeatFeed(events, poll_interval_s, name=name)


# 停止后继续消费事件流的排空上界余量（秒）：发出停止请求后最多再等停止宽限 grace_period_s 加这段余量（从请求时刻起算，stop() 自身的
# 阻塞计入其中、不另加），让 worker 收到停止请求后走完收尾（桌面与设备的会话都发 session_closed，要在这段里到达才能算进未确认集），
# 之后不再等（ADR 0034 机制二「停止后继续有界消费完整事件流」条）。停止后的等待预算就是 grace：本机句柄发 SIGTERM、等 grace、
# 到期对整组 SIGKILL，进程退出即事件流 EOF。余量住 core，不由组合根传入。
DRAIN_MARGIN_S = 5.0

# 起 worker 之前与重试之前的检查命中的那一项（`_Worker._hold`）：已过停止启动的时刻（deadline），其余三项与中止来源（AbortCause）同名。
# 取值就是余下的 job 不再启动的来源（`run_status.StopSource`）：每个没有启动的 job 都在这里命中过一项。
_Hold = StopSource

# 重试被拦下、上一次的结果作为终态写下时追加在它的说明后面的原因（ADR 0054 决策二「上一次尝试已经结束、正在等待重试的 job」一条）：按
# 检查次序取最先命中的一条。键是命中的那一项检查；命中「已发现 run 被别处结束」时这一次的结果不被采用，不注明。
_NOT_RETRIED: dict[_Hold, str] = {
    "deadline": "这个 run 已接近或超过允许运行的时间：未再重试",
    "interrupt": "收到中断信号：未再重试",
    "fail-fast": "fail-fast：其他 job 失败，未再重试",
}


def _note_not_retried(previous: JobResult, hit: _Hold) -> None:
    """在上一次判定的说明后注明没有再重试及最先命中的那条原因。"""
    previous.message = (f"{previous.message}；" if previous.message else "") + _NOT_RETRIED[hit]


@dataclass(frozen=True)
class Execution:
    """一次执行观察到的事实（`schedule` 的返回值，ADR 0026「接口」）。run 与 job 的状态不在其中：有记录时取运行态，没有记录时由
    `persist.result_without_record` 按同一套规则在内存里算出（ADR 0030 决定二）。

    - results：判出结果的 job（JobResult，按运行定义的次序）。没有启动的 job 不在其中；重试之前发现 run 已被别处结束、这一次的结果
      不被采用的 job 也不在其中。
    - stopped_by：余下的 job 不再启动的来源，最先登记的那一条（见 `_StartsStopped`）；None 表示没有。有 job 没有启动时它一定不为
      None：每个没有启动的 job 都在起 worker 之前的检查里命中过一项，命中的那一项在被观察到之前已经登记。
    - duration_ms：schedule 整体包住的 run 级时长（毫秒，按单调时钟计，含并发，ADR 0024「三级执行时长」）。
    """

    run_meta: RunMeta
    results: tuple[JobResult, ...]
    stopped_by: StopSource | None
    duration_ms: float


class _StartsStopped:
    """余下的 job 不再启动的来源的登记处：只记第一次（ADR 0054 决策二「最先成立」即最先登记）。停止启动的时刻在第一次被检查观察到时
    登记（`_StopStart`），三种中止来源在中止标志第一次登记来源时登记（`_AbortFlag`）；两边都在让别的线程看到这一项之前登记，看到它的
    检查因此不会早于登记。停止启动不能并进中止标志：中止标志一置位，执行中的 worker 就会被停下，而停止启动只拦启动、不停执行中的
    job。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.first: StopSource | None = None

    def note(self, source: StopSource) -> None:
        with self._lock:
            if self.first is None:
                self.first = source


@dataclass
class ScheduleOpts:
    max_concurrency: int = 4  # 同时运行的 worker 上限（保护 AWS 配额与峰值消耗）
    fail_fast: bool = False  # 任一 job 出错是否中止这个 run 的其余 job
    grace_period_s: float = 5.0  # 停止请求后等 worker 优雅退出的宽限秒；也是停止后的等待预算，排空上界取它加 DRAIN_MARGIN_S
    # grace 下限（引擎无关的纯数，ADR 0024 grace 硬约束）：调用方（组合根）声明「本 run 的 grace 至少要这么大」，
    # schedule 起 worker 前 enforce grace_period_s >= min_grace_s。**core 不认这个下限从何而来**（各引擎 worker 经
    # 能力自述报出自己的下限，组合根按 run 取最大值传入）——core 只校验「传入 grace ≥ 声明下限」这个引擎无关的关系，
    # 保 core 纯 reducer/引擎无知（ADR 0016/0026）。默认 0.0 表示无下限（不破现有直接构造 ScheduleOpts 的调用方）。
    min_grace_s: float = 0.0
    # 单调时钟（秒）：只用于不进记录的时长——停止请求时刻与排空上界、各级时长（可注入 fake clock 测 grace 与排空路径）
    clock: Callable[[], float] = _time.monotonic
    # 墙钟（带时区的 datetime，ADR 0054 决策二）：认领时刻、job 的截止时刻、停止启动的时刻都按它比较。组合根注入与它写时间戳同源
    # 的墙钟，未注入时取系统墙钟；可注入假墙钟测超时与期限路径。
    wall_clock: Callable[[], datetime] = system_wall_clock
    # 这次 run 的记录（ADR 0054 决策五）：认领、重试之前的读与停手信号三项能力，组合根注入落库服务。None 表示没有记录的执行
    # （`run --no-report` 与测试）：不认领、不读，运行期限的规则照常生效。
    record: RunRecord | None = None
    # 网络瞬时故障的 job 级重试（ADR 0028）：仅对 error_type==network_error、「会话未起（零 step_done）」且目标不是设备
    # （ADR 0051 决策 2）的 job 重新起 worker、重试整个 job。默认 0 表示关（本地 smoke 不需要；CI/抖动环境可开）。
    network_retry: int = 0  # 额外重试次数（总尝试次数为 network_retry + 1）
    retry_sleep: Callable[[float], None] = _time.sleep  # 重试间隔（可注入 no-op，保 fake-clock 单测纯净）
    # 心跳轮询间隔（秒，ADR 0028）：worker 静默卡死（不吐事件）时，_heartbeat_wrap 每隔这么久让事件循环
    # 醒一次查 deadline/abort——否则裸迭代阻塞在读上、超时永不触发（曾致 300s 超时拖到 ~620s）。
    # 0.5s：足够细让 300s 级超时近准时，又不忙轮询。事件正常流动时不触发心跳（queue 即时拿到）。
    heartbeat_interval_s: float = 0.5
    # 使用方中断（ADR 0024 终止契约「使用方中断」条）：组合根注入的轮询回调，返回 0（无）/ 1（协作停止：走 fail-fast 同一条
    # _stop_all）/ 2（强制：对运行中 worker 调 handle.stop(0)）。schedule 只轮询这个整数、不懂信号；None 表示不轮询。
    # on_interrupt 在级别首次升高时被调（主线程），供组合根提示使用方。
    interrupt: Callable[[], int] | None = None
    on_interrupt: Callable[[int], None] | None = None
    # 等待 job 完成的循环醒来轮询的间隔（秒）：注入了 interrupt 或 record 时生效，使用方中断与停手信号同一节拍轮询；两者都没注入时
    # 不定时醒来，等待循环与此前完全相同。
    interrupt_poll_s: float = 0.5


class _AbortFlag(threading.Event):
    """run 中止标志，也是中止来源唯一的登记点（取值见 `project.AbortCause`）：fail-fast（某 job 已 error）、interrupt（使用方中断，ADR
    0024 终止契约）或 ended-elsewhere（发现 run 已被别处记为已结束，ADR 0054 决策五）。登记即置位；只有第一次登记的来源被记下，后到的
    不改写（与 stop_reason 的首次仲裁同一取向），「最先成立的来源」就是最先登记的那个（ADR 0054 决策二）。三种来源走同一条停止路、同一张
    真值表，只有判定消息按来源区分。第一次登记来源时同时登记进余下的 job 不再启动的来源（`_StartsStopped`）。读来源的一方读一次 `cause`
    作快照：不为 None 即已中止。"""

    def __init__(self, ledger: _StartsStopped) -> None:
        super().__init__()
        self._register_lock = threading.Lock()
        self._ledger = ledger
        self.cause: AbortCause | None = None

    def set(self, cause: AbortCause = "fail-fast") -> None:  # type: ignore[override]
        # 判空与赋值在同一把锁内：并发的两次登记只有一次记下来源。来源先进登记处、再写进 cause、最后置位：看到已置位或读到来源的一方，
        # 那一刻登记处里已有一条来源
        with self._register_lock:
            if self.cause is None:
                self._ledger.note(cause)
                self.cause = cause
        super().set()


class _StopStart:
    """「已过停止启动的时刻」（ADR 0054 决策二第 1 条）。任何一次检查观察到它成立就记下、不撤销：此后起 worker 之前与重试之前的检查都按
    已过处理，系统时钟回拨不会重新放行。第一次观察到成立时登记进余下的 job 不再启动的来源（`_StartsStopped`），结束写的来路用这个记下
    的事实，不再读一次墙钟：系统时钟回拨不会抹掉已经发生的停止启动。"""

    def __init__(self, wall_clock: Callable[[], datetime], deadline: datetime, ledger: _StartsStopped) -> None:
        self._wall_clock = wall_clock
        self._deadline = deadline
        self._ledger = ledger
        self._lock = threading.Lock()
        self._reached = False

    def check(self) -> bool:
        """检查一次：尚未记下时读一次墙钟判断，成立即登记并记下；已经记下时不再读墙钟、直接成立。读墙钟、登记与记下在同一把锁内
        完成，各线程的检查因此逐个进行：一次检查观察到成立之后，后面的每一次检查都按已过处理，登记处里也已有一条来源。"""
        with self._lock:
            if not self._reached and past_stop_start(self._wall_clock(), self._deadline):
                self._ledger.note("deadline")
                self._reached = True
            return self._reached


class _EndedElsewhere:
    """「已发现这个 run 被别处记为已结束」（ADR 0054 决策五）。认领被拒、重试之前读到 run 级终态时由 worker 线程当场记下；写 job 状态时
    得知 run 级已结束由落库服务记在注入的 `RunRecord` 里，调度循环在每次落库回调返回之后（同一个线程里）与等待循环的每次轮询时调
    `seen()` 把它读进来。成立之后不撤销，并以 ended-elsewhere 为来源登记进 run 中止标志（已有的来源不变），运行中的 job 据此按首次仲裁
    停下。没有记录的执行恒不成立。"""

    def __init__(self, record: RunRecord | None, abort_flag: _AbortFlag) -> None:
        self._record = record
        self._abort_flag = abort_flag
        self._flag = threading.Event()

    def note(self) -> None:
        self._abort_flag.set("ended-elsewhere")  # 先登记来源、再置标志：任何线程看到已成立时，来源已经登记
        self._flag.set()

    def seen(self) -> bool:
        if not self._flag.is_set() and self._record is not None and self._record.ended_elsewhere():
            self.note()
        return self._flag.is_set()


class _Worker:
    """单个 job 的执行体：在线程里运行，迭代事件流、转 sink、归约成 JobResult。"""

    def __init__(
        self,
        job: Job,
        engines: EngineResolver,
        sink: Sink,
        sink_lock: threading.Lock,
        opts: ScheduleOpts,
        abort_flag: _AbortFlag,
        ended: _EndedElsewhere,
        stop_start: _StopStart,
        run_deadline: datetime,
        on_event: Sink | None = None,
    ) -> None:
        self.job = job
        self.engines = engines
        self.sink = sink
        self.sink_lock = sink_lock
        self.opts = opts
        # 使用方再次中断已到（ADR 0024 终止契约）：之后对本 worker 的任何停止请求都用零宽限——句柄尚未返回时到达的强制请求由此不丢
        self._force_requested = threading.Event()
        self.abort_flag = abort_flag
        self.ended = ended
        self.stop_start = stop_start  # 停止启动是否已过（全部 worker 共用一份，一经成立不撤销）
        self.run_deadline = run_deadline  # 运行期限（RunMeta.deadline_at 解析成的墙钟时刻）
        # on_event：每个事件的旁路观察者（实时落库用），在 sink_lock **之外**调（故不把磁盘 RMW 串进进度显示临界区，
        # ADR 0030 决定三并发不变量；落库自身的线程安全由观察者自持锁保证，如 RunPersistence._lock）。与 sink 一样连同 self.job
        # 交出：事件属于读到它的这个 worker 的 job，不看事件体里的 scopeId（ADR 0030 决定一「回调的形态」小节）。
        self.on_event = on_event
        self.handle = None  # 暴露给 _stop_all / _force_all：run 中止时外部可停本 worker
        # stop_reason 首次仲裁（ADR 0034 机制二「终结函数与真值表」stop_reason 条）：第一次对本 job 作出停止决定的那一刻落定，之后
        # 任何分支只读不改。取值次序见 `_settle`。内容完整之后停止原因不改判，由终结函数保证，这里照常落定（ADR 0034 机制二「内容完整
        # 后停止原因不改判」）。
        self._stop_reason = "none"
        self._stop_lock = threading.Lock()
        # 本 job 的截止时刻与起作用的一方（认领时算出，跨重试共享，ADR 0054 决策二第 2 条）；None 只表示本 job 尚未认领
        self._cutoff: JobCutoff | None = None
        self._cutoff_reached = False  # 已有一次检查观察到墙钟过了本 job 的截止时刻：一经记下不撤销（见 _past_cutoff）
        self._finished = False  # 已返回的 worker 不再被 _stop_all 改写
        # 这一次尝试的停止原因已由终结之前的那次检查在停止锁里固定（见 `_fix_verdict_inputs`）：此后到来的强制停止与整批中止不再给它
        # 落定停止原因
        self._verdict_fixed = False
        # 这一次尝试里调度循环已处理到 scope_done（调度循环的视图）：这一条处理完时与交给终结函数的 scope_done 一同置上，读事件的一方
        # 读到而调度循环还没有处理完的、处理这一条时出错的都不算；这一次尝试里只增不减。整批中止不落到这样的 job 上（见
        # `decide_batch_stop`、`_settle` 的 abort_applies），截断时的仲裁与终结之前的检查看的也是这个标志；它的内容是否完整只由终结
        # 函数判断
        self._scope_done_seen = False
        # 首次向 worker 发停止请求的时刻（单调时钟）；排空上界从这里起算，stop() 自身的阻塞计入其中
        self._stop_requested_at: float | None = None

    def _past_cutoff(self) -> bool:
        """墙钟是否已过本 job 的截止时刻（「已过」取严格晚于，与 `run_deadline` 同一取法）。尚未认领时恒为 False。与停止启动同理
        （见 `_StopStart`），一经观察到成立即记下、不撤销：触发停止决定的检查与随后的首次仲裁各读一次墙钟，两次之间系统时钟回拨时，
        仲裁仍按已过落定为 timeout，不会落成 abort 而中止标志并没有登记来源。"""
        if not self._cutoff_reached and self._cutoff is not None and self.opts.wall_clock() > self._cutoff.at:
            self._cutoff_reached = True
        return self._cutoff_reached

    def _settle(self, *, abort_applies: bool, stream_failed: bool = False) -> bool:
        """首次仲裁（ADR 0034 机制二「终结函数与真值表」stop_reason 条），调用方持有 _stop_lock。worker 已返回、这一次尝试的终结输入
        已经固定（`_fix_verdict_inputs`）或此前已落定的不改，返回 False；否则按序落定并返回 True：这一刻已过截止时刻取 timeout（整批
        中止标志也已置时同样）；中止标志已置、且中止落到这个 job 上（abort_applies）取 abort；事件流截断（stream_failed）取 fault。三者
        都不成立即调用方违背了调用条件。第一次落定时记下停止请求时刻，排空上界从这里起算。

        abort_applies 是中止是否落到这个 job 上，由调用方按来源给出：中止标志（整批中止、事件间检查、终结之前的检查、截断时的仲裁）只
        落到调度循环还没有处理到 scope_done 的 job，已处理到的不打断它的释放；再次中断的强制停止落到每个还没有结束的 worker，含内容已
        完整、正在释放的 job，停止原因已由终结之前的那次检查固定的不在其列。"""
        if self._finished or self._verdict_fixed or self._stop_reason != "none":
            return False
        if self._past_cutoff():
            self._stop_reason = "timeout"
        elif abort_applies and self.abort_flag.is_set():
            self._stop_reason = "abort"
        else:
            assert stream_failed, "停止决定既没有越过截止时刻，也没有落到这个 job 的中止"
            self._stop_reason = "fault"
        if self._stop_requested_at is None:
            self._stop_requested_at = self.opts.clock()
        return True

    def decide_stop(self, *, stop: bool = True) -> str:
        """对本 job 落定停止原因（`_settle`），这一次落定时向 worker 发停止请求；返回落定的值。中止只落到调度循环还没有处理到
        scope_done 的 job。stop=False 只落定不发请求（调用方另行发出）。调用方只在已过截止时刻、或中止落到这个 job 上时调用，到不了
        fault（截断见 `decide_truncation`）。"""
        with self._stop_lock:
            first = self._settle(abort_applies=not self._scope_done_seen)
        if first and stop:
            self._stop()
        return self._stop_reason

    def decide_truncation(self) -> None:
        """事件流截断而决定停掉 worker（事件写不进事件库、worker 发出的事件不合协议、调度循环消费事件时遇到产品自身的缺陷，ADR 0042
        决策七第 1 条）：调度循环取到截断的这一刻同样是首次停止决定。此前已落定的不改；否则已过截止时刻的取 timeout，整批中止会落到这个
        job 上的取 abort，都不是的取 fault（已处理到 scope_done、截止时刻未过的 job 在整批中止之后被截断，同样取 fault）。有没有处理到
        scope_done 与整批中止看同一个标志（`_scope_done_seen`）：处理 scope_done 这一条时出错的，这一条不算处理到，处理它期间到来的
        整批中止已经落定中止，中止标志已置而还没有落定的在这里取 abort。落定之后，整批中止与宽限期间跨过截止时刻都不改写它。只落定，
        停止请求由调用方在终结之前发出。"""
        with self._stop_lock:
            self._settle(abort_applies=not self._scope_done_seen, stream_failed=True)

    def _fix_verdict_inputs(self, *, content_complete: bool) -> str:
        """终结之前的那次检查，并固定这一次尝试交给终结函数的停止原因；调度循环观察到这一次尝试结束（事件流到 EOF、拿到退出码、取到
        截断或别的异常、判定输入已关闭，或起 worker 失败）之后调用一次，返回固定下来的停止原因。

        检查：此前没有落定、内容又不完整（非零退出、退出码未知，或干净退出却没有 scope_done）的，这一刻已过截止时刻取 timeout，整批中止
        会落到这个 job 上（调度循环还没有处理到 scope_done）而中止标志已置的取 abort：卡在建连退避里不吐事件、事件间检查没有机会执行的
        worker 不能绕过超时预算（ADR 0028 竞态防护，归入同一仲裁规则）；调度循环已处理到 scope_done 的 job 在第一次中断之后自己以非零
        退出的，照它的退出判，与没有中止时相同（ADR 0034 机制二「终结函数与真值表」stop_reason 条）。只落定、不发停止请求：仲裁在停止
        请求之前，停止请求会阻塞到宽限到点，先停再仲裁会把停止前已成立的 abort 改写成 timeout。

        检查（读截止时刻与中止标志）与固定在同一把停止锁里完成，分界是这一刻：此后到来的强制停止不再落定（`_settle`），只照发零宽限
        的停止、清理进程组里可能还留着的进程（`_force`），此后才置的中止标志不落到这一次尝试上，判定按固定下来的停止原因与它的退出
        给；在这之前到来的强制停止照常落定（调度循环拿到退出码之后、取到停止锁之前同样），在这之前已置的中止标志按上面的检查落定。
        检查放在锁外时，检查之后、固定之前到来的再次中断会把已经自行退出的 worker 记成中止。"""
        with self._stop_lock:
            if self._stop_reason == "none" and not content_complete:
                abort_applies = not self._scope_done_seen
                if self._past_cutoff() or (abort_applies and self.abort_flag.is_set()):
                    self._settle(abort_applies=abort_applies)
            self._verdict_fixed = True
            return self._stop_reason

    def hurry_exit(self) -> None:
        """内容已完整（调度循环已处理到 scope_done）而截止时刻已过：同样落定 timeout，并催 worker 收尾（发停止请求，排空上界从这一刻
        起算）。终结函数对干净退出且有 scope_done 的 job 不拿它改判（判定已成，收尾拖过预算只该让它有界）；worker 之后非零退出、
        退出码未知或事件流被截断的，判定跟随这次落定（ADR 0034 机制二「内容完整后停止原因不改判」）。"""
        self.decide_stop()

    def decide_batch_stop(self) -> bool:
        """整批中止（schedule._stop_all）对本 job 的首次仲裁：句柄还没有返回的不在此列（句柄返回之后的那次检查按中止标志落定），
        调度循环已处理到 scope_done 的不落定、不打断它的释放（截止时刻已过也一样，到点由事件间检查落定）。返回这一次是否落定，落定的由
        调用方发停止请求（先全部落定、再并行发出，见 _stop_all）。"""
        with self._stop_lock:
            if self.handle is None or self._scope_done_seen:
                return False
            return self._settle(abort_applies=True)

    def _abort_cause(self) -> AbortCause:
        """交给终结函数的中止来源。停止原因只在中止标志已登记来源之后才会落定为 abort（截止时刻已过的落定为 timeout，见
        `_past_cutoff`），来源缺失即违背这一点，直接报错，不悄悄说成 fail-fast。停止原因不是 abort 时终结函数不读这一项。"""
        cause = self.abort_flag.cause
        if cause is not None:
            return cause
        assert self._stop_reason != "abort"
        return "fail-fast"  # 终结函数的缺省值；停止原因不是 abort，不会进说明

    def run(self) -> JobResult | None:
        """运行一个 job，含网络瞬时故障的选择性重试（ADR 0028）。返回 None 表示这个 job 的结果不进执行事实：起 worker 之前的检查命中
        任一项（含认领被拒）而没有启动，运行态保持 pending；或重试之前发现 run 已被别处记为已结束，这一次的结果不被采用（ADR 0054
        决策五）。

        重试门槛（三条件 AND，绝不放宽）：① 本次以 network_error 失败（worker 建连失败、
        重试耗尽）② 「会话未起」指本次零 step_done（证明 act 没执行、无副作用、不重复计费）③ job 目标不是设备（设备 worker
        在获取预算内自行退避，core 重新拉起 worker 会再付一次取设备开销，ADR 0051 决策 2）。
        满足门槛之后还要过重试之前的检查（见 `_retry_hold`）：命中已过停止启动的时刻或 run 已中止即不再重试，这一次的判定作为终态、注明
        原因；命中已发现 run 被别处记为已结束即不采用这一次的结果。退避之后、重新起 worker 之前再查一遍，最后加读一次 run 级状态。
        截止时刻在认领时算出、跨 attempt 共享（ADR 0028）：重试不重置，否则 N 次重试各拿一整份 timeout、绕过超时上限。
        """
        last: JobResult | None = None
        try:
            for attempt in range(self.opts.network_retry + 1):
                if attempt > 0:
                    # 仅在「上次可重试且重试之前的检查都没有命中」时走到这；退避用注入 sleep（保 fake-clock 纯净）
                    self.opts.retry_sleep(min(2.0 * attempt, 4.0))
                outcome = self._run_once(previous=last)
                if outcome is None:
                    return None  # 第一次 attempt 没有启动，或重新起 worker 之前发现 run 已被别处结束
                result, is_network, saw_step = outcome
                last = result
                # 可重试的条件是 network_error + 会话未起（零 step_done）+ 还有重试额度 + job 目标不是设备（ADR 0051 决策 2：远程访问
                # 会话的建连失败不做 job 级重试）
                retriable = is_network and not saw_step and attempt < self.opts.network_retry and not is_device_job(self.job)
                if retriable:
                    # 退避之前先查不读存储的几项：已命中就不必再等退避（读 run 级状态只在重新起 worker 之前做一次）
                    hit = self._retry_hold(read_record=False)
                    if hit is None:
                        continue
                    if hit == "ended-elsewhere":
                        return None  # 结果不被采用：不注明、不交给落库回调
                    _note_not_retried(result, hit)
                # 设备计量两键（ADR 0051 决策 7）在这个唯一的返回点统一填：起 worker 失败、保留上次判定这几条提前返回的判定同样带上，
                # 设备 job 没有会话记录时两键为 0.0 与 0；桌面 job 保持 None
                apply_device_metering(result)
                if self.opts.fail_fast and result.status == Status.ERROR:
                    # fail-fast 的中止标志在 worker 线程里、终局判定一出就置（不等主线程消费该 job 的完成结果）：排队中的下一个 job
                    # 在起 worker 前就能看到它、不启动（没花钱），而不是刚起来就被中止成 ABORTED。只在不再重试时置——可重试的
                    # 瞬时网络故障先重试、不触发 run 中止。主线程随后经 _stop_all 对仍在运行的 worker 落定 stop_reason 并发停止请求。
                    self.abort_flag.set("fail-fast")
                return result
            return last  # 不可达：循环末次迭代 retriable 必 False → 上面必 return；此处仅供类型收窄（否则视为可能隐式 return None）
        finally:
            with self._stop_lock:
                self._finished = True

    def _hold(self) -> _Hold | None:
        """起 worker 之前与重试之前共用的检查（ADR 0054 决策二）：按序返回最先命中的一项，都不命中返回 None。依次是：已过停止启动的
        时刻（一经成立不撤销，见 `_StopStart`）；已发现 run 被别处记为已结束；run 已中止，返回中止标志的来源快照（只读一次）。快照的
        来源是 ended-elsewhere 时照样按「已发现 run 被别处结束」处理：另一个线程可能恰在上一项检查之后才登记它，这时 run 并不是因为
        fail-fast 而中止。"""
        if self.stop_start.check():
            return "deadline"
        if self.ended.seen():
            return "ended-elsewhere"
        return self.abort_flag.cause

    def _retry_hold(self, *, read_record: bool) -> _Hold | None:
        """重试之前的检查（ADR 0054 决策二「上一次尝试已经结束、正在等待重试的 job」一条），次序与起 worker 之前相同（`_hold`）；
        read_record 时最后读一次 run 级状态（替代认领：重试不再认领），读到终态即记下 run 已被别处结束。返回最先命中的一项，都不命中
        返回 None；命中之后怎样处理由调用方按这一项决定（见 `run`）。读取失败照常抛出（按运行期落库失败处理）。"""
        hit = self._hold()
        if hit is None and read_record and self.opts.record is not None and not self.opts.record.still_open():
            self.ended.note()
            hit = "ended-elsewhere"
        return hit

    def _run_once(self, previous: JobResult | None = None) -> tuple[JobResult, bool, bool] | None:
        """单次执行 job。返回 (JobResult, 是否 network_error, 是否 emit 过 step_done)；结果不进执行事实时返回 None。

        previous 是上一次 attempt 的判定（只在重试时有）：重新起 worker 之前的检查（`_retry_hold`）命中已过停止启动的时刻或 run 已中止时
        保留它、注明没有再重试，不把已经运行过一次的 job 记成「未启动」；命中已发现 run 被别处结束时返回 None，这一次的结果不被采用。
        第一次 attempt 起 worker 之前按序检查（`_hold`，ADR 0054 决策二「一次前台执行可能因三种原因停下」一段）：任一项命中即不启动、
        返回 None，这个 job 在运行态里留在 pending → 都不命中才取墙钟作认领时刻并认领（有记录时；认领被拒即发现 run 已被别处结束、
        不启动）→ 由认领时刻算出截止时刻。认领紧贴起 worker，免得留下已认领却没有执行的 job；认领本身失败（存储不可达）照常抛出。
        判定与归因只由终结函数给出（ADR 0034 机制二）：本方法只准备输入——stop_reason（首次仲裁落定）、超时时起作用的是哪个截止时刻、
        退出信息（EOF 为 0 / WorkerExitError 取其退出码 / 其它异常为未知）、scope_done 事实、scenario 判定集、会话记录。
        作出停止决定后**不立即返回**：先把触发决定的那条事件照常处理，再继续消费直到 EOF、退出异常或排空上界
        （停止请求时刻加 grace 再加余量），停止后到达的 session_closed 才能被归约、未确认集才算得对。每次读取下一条之前查排空上界，
        到点即在停止锁里关闭判定输入，关闭那一刻已在队列里的条目（含排在其中的截断异常）照常处理完再终结，之后才到的不进判定与说明。
        一条事件的事实在它处理完之后才进终结函数的输入与停止仲裁（含有没有处理到 scope_done），处理中途出错的那一条不参与判定。终结
        之前在停止锁里作最后一次检查并固定停止原因（`_fix_verdict_inputs`），之后到来的强制停止与整批中止不再改写它。
        终结前只在事件流没有正常结束（排空上界到点、或普通异常）时补发停止请求：已到 EOF 或已拿到退出码说明 worker 已经退出。
        处理到 scope_done 之后，截止时刻到点照常落定 timeout 并催 worker 收尾（`hurry_exit`），整批中止不打断它的释放；内容完整的干净
        退出不因此改判，由终结函数保证。
        """
        job = self.job
        result = JobResult(job=job, status=Status.PASSED)
        scenario_status: dict[str, Status] = {}
        saw_step = False  # 是否观察到 step_done（会话已起、act 可能有副作用 → 不可 job 级重试，ADR 0028）
        saw_scope_started = saw_session_opened = False
        scope_done: ScopeDone | None = None
        # 时长追踪（core 用事件到达时间戳算时长，ADR 0024；用注入的单调时钟）：
        timing = _Timing()
        # 本次 attempt 的 stop_reason 从 none 起（上一 attempt 若被停就不会重试，故这里恒为 none）；上一 attempt 的 handle 也清掉——
        # 否则 _stop_all 会对着已退出的旧 handle 落定、而新 handle 起来后无人停它
        with self._stop_lock:
            self._stop_reason = "none"
            self._stop_requested_at = None
            self._scope_done_seen = False
            self._verdict_fixed = False
            self.handle = None

        if previous is not None:
            # 重新起 worker 之前（退避之后）再查一遍并读一次 run 级状态（在这里判断、不在退避之前判断——退避期间 run 可能已被中止或
            # 被别处结束，已运行过一次的 job 不能因此被当作没有启动）
            hit = self._retry_hold(read_record=True)
            if hit == "ended-elsewhere":
                return None  # 这一次的结果不被采用（ADR 0054 决策五）
            if hit is not None:
                _note_not_retried(previous, hit)
                return previous, False, saw_step
        else:
            if self._hold() is not None:
                # 不启动、不产出判定：worker 从未 spawn，这个 job 在运行态里留在 pending，执行中的 job 都结束之后由落库服务的结束写
                # 记 skipped，来路是 `Execution.stopped_by`（ADR 0031 决定三「结束写」小节）；发现 run 已被别处结束时记录已是终态、不写
                return None
            claimed_at = self.opts.wall_clock()  # 认领时刻：通过上面的检查之后、发出认领之前取（没有记录时同一位置取、不写）
            if self.opts.record is not None and not self.opts.record.claim(job.scope_id, claimed_at):
                self.ended.note()  # 认领被拒：run 已被别处记为已结束
                return None
            self._cutoff = job_cutoff(claimed_at, job.timeout_s, self.run_deadline)
        assert self._cutoff is not None  # 第一次 attempt 认领时已算出，重试共享

        try:
            engine = self.engines(job.engine)
            self.handle, raw_events = engine.run_scope(job)
        except Exception as e:  # 起 worker 失败（spawn 失败等）：「起不来」也是一种进程终止（ADR 0034 机制二 launch 失败补偿的同步版），
            # 以退出码未知进共用的终结流程——已过截止时刻或 run 已被中止的照常按首次仲裁落定，不绕过
            stop_reason = self._fix_verdict_inputs(content_complete=False)
            term = finalize_job(
                abort_cause=self._abort_cause(), timeout_cause=self._cutoff.by,
                job=job, stop_reason=stop_reason, exited=True, exit_code=None, exit_reason=f"起 worker 失败：{e}",
                saw_scope_started=False, saw_session_opened=False, scope_done=None, scenario_status={}, sessions=[],
                truncation=None,
            )
            result.status, result.error_type, result.message = term.status, term.error_type, term.message
            return result, False, saw_step
        # 起 worker 前的检查到 spawn 之间有一段无法原子化的窗口：run 中止恰在其中置位（或 _stop_all 已对本 job 落定）时 worker 已起——
        # 立即落定并向新 handle 发停止请求，让它尽早停（worker 收到信号前已执行的部分照常归约）。
        # 停止请求另起线程发：它会阻塞到 worker 退出或宽限到点，若在这里同步等、下面的 reader 线程还没起，worker 收尾时写事件管道
        # 无人读、管道写满即被卡死到强杀。
        if self.abort_flag.is_set() or self._stop_reason != "none":
            self.decide_stop(stop=False)
            threading.Thread(target=self._stop, name=f"gherkai-stop-{job.scope_id}", daemon=True).start()

        clock = self.opts.clock
        # 包心跳（ADR 0028）：worker 静默卡死时让下面的事件循环能周期性醒来查截止时刻 / abort / 排空上界，
        # 而非永久阻塞在 next(raw_events) 的管道读上。
        feed = _heartbeat_wrap(raw_events, self.opts.heartbeat_interval_s, name=f"gherkai-events-{job.scope_id}")
        drain_deadline: float | None = None  # 停止请求后的排空上界（请求时刻加 grace 加余量，见 DRAIN_MARGIN_S）
        input_closed = False  # 排空上界到点、判定输入已关闭：之后只处理关闭时已在队列里的条目
        exited = False
        exit_code: int | None = None
        exit_reason: str | None = None
        # 事件流截断的原因（「事件流被截断过」，ADR 0034 机制二「终结函数与真值表」）：None 表示没有截断。由调度循环在取出截断的异常
        # 或消费事件遇到别的异常时记下，交给终结函数
        truncation: str | None = None
        stop_needed = False  # 普通异常后 worker 可能还活着，收尾时要补发停止请求
        observer_error: BaseException | None = None  # on_event（实时落库）抛出的异常：不是 worker 的问题，下面原样重抛

        try:
            while True:
                if self._stop_requested_at is not None and drain_deadline is None:
                    drain_deadline = self._stop_requested_at + self.opts.grace_period_s + DRAIN_MARGIN_S
                if not input_closed and drain_deadline is not None and clock() > drain_deadline:
                    # 排空上界到点（只对**之前**发出的停止请求生效）：不再等 worker 的收尾事件，在这个 job 的停止锁里关闭判定输入。
                    # 关闭那一刻已在队列里的条目（含排在其中的截断异常）照常处理完再终结，之后才到的不进这个 job 的判定与说明（ADR
                    # 0034 机制二「停止后继续有界消费完整事件流」条）。截止的是关闭的那一刻：调度循环正在处理上一条时，关闭晚于到点。
                    # 检查排在每一次读取之前：过了上界不再发起可能阻塞的读取，否则在空队列上新等到的 EOF 或坏行会进判定（不起 reader
                    # 线程时同理：直接读事件流的下一条同样可能阻塞）
                    with self._stop_lock:
                        feed.close_input()
                    input_closed = True
                try:
                    event = next(feed)
                except StopIteration:
                    exited, exit_code = True, 0  # 事件流自然 EOF：worker 干净退出（adapter 对非零退出码抛 WorkerExitError）
                    break
                if isinstance(event, _InputClosed):
                    break  # 关闭时已在队列里的条目都已处理完而事件流没有结束（worker 可能仍在运行）：退出信息按未知处理
                if self._stop_requested_at is None:
                    cutoff_passed = self._past_cutoff()
                    if scope_done is None:
                        # 事件间检查：超时或 run 中止时首次仲裁落定并优雅停 worker（ADR 0026 / 0034 机制二）；触发决定的这条事件本身
                        # 照常处理（下面不 return），之后继续消费直到 EOF 或排空上界。
                        if cutoff_passed or self.abort_flag.is_set():
                            self.decide_stop()
                    elif cutoff_passed:
                        # 内容已完整：截止时刻到点同样落定 timeout，并催收尾、设排空上界，免得卡住的收尾拖住整个 run；终结函数对干净
                        # 退出不拿它改判。整批中止不打断它的释放阶段（ADR 0034 机制二「内容完整后停止原因不改判」）。
                        self.hurry_exit()

                # _Heartbeat 是 _heartbeat_wrap 的静默心跳（worker 卡住不吐事件时，让上面的检查能周期性执行，ADR 0028）。
                # 不是领域事件、不 emit、不归约——查完即跳过，等下一个真事件或心跳。
                if isinstance(event, _Heartbeat):
                    continue

                self._emit(event)
                if self.on_event is not None:
                    try:
                        self.on_event(self.job, event)  # 旁路观察者：在 sink_lock 外调（实时落库不阻塞别的 worker 进度显示）
                    except BaseException as e:  # noqa: BLE001  在这里单独捕获，不让下面的通用分支把它当成 worker 异常
                        observer_error = e
                        break
                    # 落库服务这次写 job 状态时若发现 run 已被别处结束，回调返回之后在本线程当场登记，不等等待循环的下一次轮询：
                    # 中止的说明取最先登记的来源（ADR 0054 决策二）
                    self.ended.seen()
                self._reduce(event, result, scenario_status, timing, clock())
                # 这一条处理完之后它的事实才进终结函数的输入与停止仲裁：处理中途出错的那一条按事件流在这一条截断处理、不参与判定（ADR
                # 0042 决策七第 1 条「前台的调度循环消费一条事件时」一句），先记下再处理会让出错那一条的内容进判定与说明
                if isinstance(event, StepDone):
                    saw_step = True  # 会话已起、有 act 执行 → 封掉 job 级重试（防重复副作用）
                if isinstance(event, ScopeStarted):
                    saw_scope_started = True
                if isinstance(event, SessionOpened) and event.origin != "attempted":
                    # 与无状态投影同一口径：只有结果未知的创建尝试不算已取到设备（ADR 0051 决策 4）。本路径到终结时恒已退出，
                    # 这个布尔不改变判定，只保证两条路径给终结函数的输入一致
                    saw_session_opened = True
                if isinstance(event, ScopeDone):
                    scope_done = event  # 内容完整信号（ADR 0024/0026）；带 status=error 即 scope 级判定（ADR 0051 决策 4）
                    with self._stop_lock:
                        self._scope_done_seen = True  # 此后整批中止对本 job 不落定、不打断它的释放（见 decide_batch_stop）
        except WorkerExitError as e:  # worker 以非零退出码结束（含网络故障的 80、被信号强杀的负码，ADR 0034 机制二）
            # 只取有类型的退出码；异常消息不进 exit_reason，消息由终结函数按码给出。
            exited, exit_code = True, e.exit_code
        except Exception as e:  # 迭代中其它异常（事件流出异常、sink 抛错等）：退出信息未知，worker 可能还活着 → 下面停它（别留孤儿进程）
            # 两种都按事件流在这一条截断处理（ADR 0042 决策七第 1 条）。事件流出异常（事件写不进事件库、事件行解析不出）时截断的原因
            # 取异常自带的整句，与后台推进进程写进退出记录的「事件流截断」一项是同一句，两种执行方式经终结函数得到同一个判定；其余异常
            # （产品自身的缺陷）的原因是「worker 异常：」加异常文本
            reason = str(e) if isinstance(e, EventStreamFailed) else f"worker 异常：{e}"
            exited, exit_code, exit_reason = True, None, reason
            truncation = reason
            stop_needed = True
            # 调度循环取到截断的这一刻就是这个 job 的停止决定（ADR 0034 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场
            # 记下」条）：此前已落定的不改，否则当场落定，截止时刻与这一刻比较；reader 线程读到它的那一刻不作决定。下面的停止请求会
            # 阻塞到 worker 退出或宽限到点，这期间到来的全体停止（fail-fast、使用方中断、发现 run 已在别处结束）与跨过的截止时刻都不
            # 改写它；不落定时它们会把这个 job 改判为中止或超时，写不进的那一句说明随之丢失
            self.decide_truncation()
        if observer_error is not None:
            # 运行期落库失败（ADR 0030 决定七）：不产生判定，以免把归因错误的 engine_error 写进结果；停掉本 worker 后重抛原异常
            # （保留原类型，组合根据此以退出码 1 报运行期落库失败），主线程在冒泡出 schedule() 前停掉其余运行中的 worker
            self._stop()
            raise observer_error
        # 判定输入关闭时事件流还没有结束（排空上界到点，worker 可能仍在运行）：终结前要补发停止请求，见下
        drain_timed_out = not exited
        if drain_timed_out:
            # 退出信息未知。先记下再仲裁——它同样是「内容不完整」（催停后卡死的 worker 该与无状态路径一样记超时）
            exited, exit_code, exit_reason = True, None, "停止后在排空上界内未等到 worker 退出"
        # 终结之前的那次检查与终结输入的固定（内容完整即带 scope_done 的干净退出，不再回判：判定已成）。之后到来的强制停止与整批中止
        # 不再改写停止原因
        stop_reason = self._fix_verdict_inputs(content_complete=exit_code == 0 and scope_done is not None)
        # 终结处不无条件再阻塞（ADR 0034 机制二「停止调用自身也有界」条）：只在事件流没有正常结束时补发停止请求。事件流已到 EOF 或
        # 已拿到退出码说明 worker 已经退出，再发一次不改变任何事实，只会把 job 的结束再推迟一次停止调用的阻塞。
        # stop() 幂等：排空上界到点时首次请求已发过，这里再确认一次；普通异常后可能从未发过。
        if drain_timed_out or stop_needed:
            self._stop()

        term = finalize_job(
            abort_cause=self._abort_cause(), timeout_cause=self._cutoff.by,
            job=job, stop_reason=stop_reason, exited=exited, exit_code=exit_code, exit_reason=exit_reason,
            saw_scope_started=saw_scope_started, saw_session_opened=saw_session_opened, scope_done=scope_done,
            scenario_status=scenario_status, sessions=result.sessions, truncation=truncation,
        )
        result.status, result.error_type, result.message = term.status, term.error_type, term.message
        return result, term.error_type == "network_error", saw_step

    def _emit(self, event: Event) -> None:
        with self.sink_lock:  # 多 worker 并发 → 串行化 sink 调用（sink 实现不必线程安全）
            self.sink(self.job, event)

    def _reduce(
        self, event: Event, result: JobResult, scenario_status: dict[str, Status],
        timing: "_Timing", now: float,
    ) -> None:
        # 归约逻辑提炼到 gherkai_core.project.reduce_event（同步 run 与无状态 submit 两路径共用一份，ADR 0034）。
        # 本方法保留为薄 delegate，不改行为（现有 test_schedule 为护栏）。
        reduce_event(event, result, scenario_status, timing, now)

    def _stop(self) -> None:
        if self.handle is not None:
            try:
                self.handle.stop(0.0 if self._force_requested.is_set() else self.opts.grace_period_s)
            except Exception:
                pass  # stop 兜底失败不应掩盖原始结果

    def _force(self) -> None:
        """使用方再次中断：零宽限的停止请求——子进程 adapter 即对 worker 的进程组发 SIGKILL（ADR 0024 终止契约「使用方中断」条）。
        先记下请求：句柄尚未返回（起 worker 中）的 worker 在句柄返回后的首次停止即用零宽限，停止原因由句柄返回之后的那次检查按中止
        标志落定。句柄已返回的，先在停止锁里落定、再发零宽限的停止：此前没有落定的按中止落定（这一刻已过截止时刻的取 timeout），内容
        已完整、正在释放的 job 也一样；强杀截出的半行到达时停止原因已经落定，强杀有没有截断正在写的一行，判定都跟随这次落定（ADR 0034
        机制二「终结函数与真值表」stop_reason 条）。停止原因已由终结之前的那次检查固定的（`_fix_verdict_inputs`）不再落定，判定按固定
        下来的停止原因与它的退出给；零宽限的停止照发，清理进程组里可能还留着的进程。中止标志在这之前已由第一次中断登记。"""
        self._force_requested.set()
        with self._stop_lock:
            if self.handle is None:
                return
            self._settle(abort_applies=True)
            handle = self.handle
        try:
            handle.stop(0.0)
        except Exception:
            pass


def schedule(
    run_meta: RunMeta,
    engines: EngineResolver,
    sink: Sink,
    opts: ScheduleOpts | None = None,
    on_job_complete: JobSink | None = None,
    on_event: Sink | None = None,
) -> Execution:
    """执行一次 run（RunMeta 即 definition），返回这次执行观察到的事实 `Execution`（ADR 0026）。

    run_meta: 一次 run 的 definition（run_id + created_at + jobs + 运行期限），由组合根生成 run_id + plan
              产出 jobs 后构造传入（schedule 不自己生成 id、不另取时钟——两个时钟都经 opts 注入，保 fake-clock 可确定性单测的
              纯归约定位；WebUI「提交即返回 runId」也要求 definition 先于批量运行存在，ADR 0027）。
              schedule 原样把 run_meta 放进 Execution，不从结果反推身份。
              deadline_at 读不出带时区的时刻即抛 ValueError（起任何 worker 之前；经读端的 definition 已核过，见 serialize）。
    engines:  按 job.engine 解析 Engine 的 resolver（schedule 对引擎数/引擎名无知）。
    sink:     接收 ADR 0024 原始流式事件的回调（与 Execution 里各 job 的 JobResult 是同一事件流的两个视图）。被 sink_lock 串行化（进度显示）。
              每条事件连同读到它的那个 worker 所属的 job 一起交出（sink(job, event)），归属由此定，不看事件体里的 scopeId
              （ADR 0030 决定一「回调的形态」小节）。
    on_job_complete: 每个产出判定的 job 完成时回调它**已归约好的 JobResult**（ADR 0030 实时写接缝）；结果不进执行事实的 job（没有
              启动的、重试之前发现 run 已被别处结束的）不回调。schedule 自己不碰任何 store——落库/写序由组合根注入的回调编排（默认
              None 表示 no-op，即零落盘路径：测试/--no-report/纯内存都不传，保 schedule 纯 reducer 与 fake-clock 可测）。
              **正常路径（产品）总会接 persistence**，None 不是常态。在等待循环所在的主线程中**串行**调用（非 worker 线程）。
    on_event: 每个事件的**旁路观察者**（实时落库 RUNNING 中间态用，ADR 0030）。与 sink 一样连同所属的 job 交出（on_event(job, event)）；
              区别在于 on_event 在 **sink_lock 之外**调——故落库的磁盘 RMW 不阻塞别的 worker 的进度显示（决定三并发不变量）。
              它仍在 worker 线程被调、多 worker 并发，故观察者须自持锁（如 RunPersistence._lock）。默认 None。

    返回的 Execution 见其文档串：判出结果的 job（按 run_meta.jobs 的次序）、余下的 job 不再启动的来源与整体墙钟时长；run 与 job 的
    状态不在其中。认领、重试之前的读与 on_event、on_job_complete 一样，抛出的异常在停掉运行中的 worker 之后冒泡出 schedule()（运行期
    落库失败）。
    """
    opts = opts or ScheduleOpts()
    # grace 硬约束（ADR 0024）：起任何 worker 前 enforce grace 合法且 ≥ 调用方声明的下限。
    # 引擎无关的纯关系校验——core 不认下限从何而来（组合根按引擎算好传入 min_grace_s）。任何前端都受此护栏。
    if opts.grace_period_s <= 0 or opts.grace_period_s < opts.min_grace_s:
        raise ValueError(
            f"停止宽限 grace={opts.grace_period_s}s 非法：须 > 0 且 ≥ {opts.min_grace_s}s"
            "（宽限短于声明的最短收尾宽限时，worker 可能在释放会话或保存产物之前被强制终止）"
        )
    run_deadline = deadline_of(run_meta)  # 契约型异常：读端已核过，直接构造的 RunMeta 带了读不出的值才会走到
    jobs = list(run_meta.jobs)
    sink_lock = threading.Lock()
    starts_stopped = _StartsStopped()  # 余下的 job 不再启动的来源：停止启动与中止标志共用这一处，只记第一次
    abort_flag = _AbortFlag(starts_stopped)
    ended = _EndedElsewhere(opts.record, abort_flag)
    stop_start = _StopStart(opts.wall_clock, run_deadline, starts_stopped)
    workers = [
        _Worker(job, engines, sink, sink_lock, opts, abort_flag, ended, stop_start, run_deadline, on_event=on_event)
        for job in jobs
    ]

    run_start = opts.clock()  # run 级时长起点（单调时钟，整体包住，含并发）
    job_results: list[JobResult] = []

    def _stop_all(cause: AbortCause = "fail-fast") -> None:
        # run 中止（fail-fast、使用方中断或发现 run 已被别处结束；ADR 0034 机制二首次仲裁）：先登记中止来源（已有来源时不改；排队中的
        # job 起 worker 前看到它即不启动、在运行态里留在 pending），再对每个仍在运行的 worker **当场**落定 stop_reason（截止时刻已过的
        # 取 timeout）；已返回、已落定或调度循环已处理到 scope_done 的 worker 不改（见 `_Worker.decide_batch_stop`）。
        # 先全部落定、再并行发停止请求：停止请求会阻塞到 worker 退出或宽限到点，边落定边停会让前一个 worker 消耗的宽限把后一个的
        # 仲裁推到它的截止时刻之后。停止请求各起一个线程（daemon、不等）；事件流没有正常结束的 worker，其线程收尾时会再补发一次。
        abort_flag.set(cause)
        decided_now = [w for w in workers if w.decide_batch_stop()]
        for w in decided_now:
            threading.Thread(target=w._stop, name=f"gherkai-stop-{w.job.scope_id}", daemon=True).start()

    def _force_all() -> None:
        # 使用方再次中断（ADR 0024 终止契约）：对每个未结束的 worker 记下强制请求，句柄已返回的先落定停止原因、再发零宽限的停止请求
        # （见 `_Worker._force`），各起一个线程、不等。句柄尚未返回的 worker 也要记（起 worker 中到达的第二次中断不能丢）：它的句柄返回后
        # 首次停止即用零宽限。
        for w in workers:
            if not w._finished:
                threading.Thread(target=w._force, name=f"gherkai-force-{w.job.scope_id}", daemon=True).start()

    batch_aborted = False  # fail-fast 引起的 run 中止只做一次
    ended_handled = False  # 发现 run 已被别处结束后的停止只做一次
    interrupt_level = 0  # 使用方中断的已处置级别（0 / 1 / 2），只升不降
    with ThreadPoolExecutor(max_workers=max(1, opts.max_concurrency)) as pool:
        future_to_worker = {pool.submit(w.run): w for w in workers}
        pending = set(future_to_worker)
        # 注入了 interrupt 或 record 时按短间隔醒来轮询：wait 到点返回空集、不抛（as_completed 的超时是 TimeoutError，而它在 Python 3.11
        # 起就是内建 TimeoutError 的别名，捕获它会把落库回调或 worker 线程抛出的 TimeoutError 一并吞掉）；都没注入时 timeout 为 None，
        # 循环与此前相同。
        poll = opts.interrupt_poll_s if (opts.interrupt is not None or opts.record is not None) else None
        while pending:
            completed, _ = _wait_futures(pending, timeout=poll, return_when=FIRST_COMPLETED)
            for future in completed:
                pending.discard(future)
                # 实时写接缝（ADR 0030）：job 一完成即回调它已归约好的 JobResult，供组合根落库（schedule 不碰 store）。
                # 主线程串行 fire。默认 None 表示 no-op。worker 线程里 on_event 的落库异常、认领与重试之前的读的失败都在 future.result()
                # 处重抛（ADR 0030 决定七）。两种异常都冒泡（落库失败是真问题），但**冒泡前先 stop 所有正在运行的 worker**——否则异常
                # 跳出 with、shutdown(wait=True) 会等正在运行的 worker 自然结束（远程会话持续计费：桌面为 AgentCore 浏览器会话、
                # 设备为 Device Farm 远程访问会话）。
                try:
                    jr = future.result()
                    if jr is not None:  # None：没有启动，或重试之前发现 run 已被别处结束、结果不被采用：不进结果、不回调
                        job_results.append(jr)
                        if on_job_complete is not None:
                            on_job_complete(jr)
                            ended.seen()  # 这次写 job 终态时的发现在回调返回之后当场登记（同 worker 线程里的 on_event）
                except BaseException:
                    _stop_all()  # 止血：掐掉正在运行的会话，别空转计费
                    raise
                # fail-fast：一个 job 崩（error）时中止这个 run 的其余 job：对所有正在运行的 worker 当场落定并发停止请求（ADR 0026）。
                # 不以 abort_flag 为条件——标志多半已由该 worker 线程先置（排队 job 据此不启动），这里负责的是运行中的 worker。
                if jr is not None and opts.fail_fast and jr.status == Status.ERROR and not batch_aborted:
                    batch_aborted = True
                    _stop_all()
            # 只在仍有**未完成**的 job 时处置中断与停手信号：全部 job 已完成（含已完成、尚未消费的）后才到的没有可停的 worker、判定已
            # 完整，不处置；组合根据 on_interrupt 是否被调过决定退出码，停手信号由落库服务自己记着、收尾时照样算数。
            # 中断级别先取快照、再看有没有未完成的 job：读到中断而此后仍有 job 未完成，这次中断就先于那个 job 的完成到达；反过来
            # 先看完成、后读中断，会把全部 job 完成之后才到的中断当作要处置的。
            level = opts.interrupt() if (opts.interrupt is not None and pending) else 0
            if any(not f.done() for f in pending):
                # 停手信号（ADR 0054 决策五）先于使用方中断处置：中止来源以最先登记的为准，上一次轮询之后成立的停手信号在这里先登记，
                # 上面取到的中断级别随后才登记（ADR 0054 决策二）。认领被拒、重试之前读到终态在 worker 线程里已当场登记，写 job 状态时的发现
                # 在落库回调返回之后已登记，这里是兜底并负责停下运行中的 worker：对它们按首次仲裁落定并发停止请求，排队中的 job 不再启动
                if not ended_handled and ended.seen():
                    ended_handled = True
                    _stop_all("ended-elsewhere")
                if level >= 1 and interrupt_level < 1:
                    interrupt_level = 1
                    _stop_all("interrupt")  # 协作停止：与 fail-fast 同一条路（运行中 worker 落定 abort、排队 job 不启动），消息按来源区分
                    if opts.on_interrupt is not None:
                        opts.on_interrupt(1)
                if level >= 2 and interrupt_level < 2:
                    interrupt_level = 2
                    _force_all()
                    if opts.on_interrupt is not None:
                        opts.on_interrupt(2)
    run_duration_ms = (opts.clock() - run_start) * 1000.0

    # 按 jobs 输入顺序排列结果，避免并发完成顺序影响输出
    order = {job.scope_id: i for i, job in enumerate(jobs)}
    job_results.sort(key=lambda jr: order.get(jr.scope_id, 0))

    # 只交出事实：run 与 job 的状态、合计都不在这里算。余下的 job 不再启动的来源取执行期间登记下的第一条、不再读墙钟：系统时钟回拨
    # 不会抹掉已经发生的停止启动
    return Execution(run_meta=run_meta, results=tuple(job_results), stopped_by=starts_stopped.first,
                     duration_ms=run_duration_ms)

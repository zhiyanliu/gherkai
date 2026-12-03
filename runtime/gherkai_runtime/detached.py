"""无状态批量运行的 local 执行接线（ADR 0034，本机后端）：SubprocessLauncher、推进循环与本机推进的装配。

组合根职责（local 执行环境特有）：把 core 的 reconciler（纯编排）接到真 subprocess 世界——
- **SubprocessLauncher**：机制四认领成功后被 reconciler 调，起一个 worker（复用 SubprocessEngine）、
  在独立线程里读它的 fd3 事件流旁路落 SqliteEventLog（赋 worker 段单调 seq）、worker 退出后 `handle.wait()`
  拿 exitcode 写 task_exited（扮演平台侧退出观察者，机制二 local 对位）；另按墙钟检查这个 job 的截止时刻，到点停 worker。
  事件流截断（事件写不进 SQLite、事件行解析不出）时当场落定停止原因并停掉 worker，退出记录带上「事件流截断」一项与仲裁记下的超时
  标志，判定跟随这个首次停止决定（ADR 0042 决策七第 1 条）。
  worker 不改、对 SQLite 无知（0034）。
- **本机后台推进进程**：`submit` 以新会话启动的进程（入口与建 run 的调用序在命令行工具里）。它用自己生成的那份运行定义经
  `assemble_local_run` 装配推进所需的各部分（在回报 `submit` 之前；装配不启动子进程），再经 `advance_local_run` 循环 tick 直到 run
  收尾、退出，不从记录读回运行定义（ADR 0035 决策 3「本机 `submit`」）。它是这个 run 唯一的推进器，持有生命期锁到进程退出（ADR 0034
  「推进器与触发源」）；它退出之后 run 不续，只能由处置方结束（`gherkai_runtime.settle`，ADR 0054 决策六到八），所以这里只有这一个
  调用方，没有别的进程接着推进（ADR 0034 被拒方案「本机接力，及其改法」）。

守窄腰：gherkai_core.reconcile 对「怎么起 worker」无知（经 Launcher 注入）；本模块在产品本体包 gherkai_runtime（组合根共享层，
ADR 0016「演进」节）、可 import SubprocessEngine/SqliteEventLog，core 不可。云端后端的 Launcher 是
`gherkai_core.adapters.cloud_launcher.CloudLauncher`（ECS RunTask），与本模块共用同一 `gherkai_core.reconcile.tick`。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, NamedTuple

from gherkai_core.adapters.event_log import SqliteEventLog, make_raw_sink
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.adapters.subprocess_engine import SubprocessEngine
from gherkai_core.errors import EventStreamFailed
from gherkai_core.model import Job, RunMeta
from gherkai_core.ports import ReportStore, ResultStore
from gherkai_core.reconcile import TickOutcome, tick, write_report_from_record
from gherkai_core.serialize import instant_to_iso
from gherkai_runtime import compose
from gherkai_runtime import names  # 叶子模块（零依赖，见其模块头）
from gherkai_runtime import settle

logger = logging.getLogger("gherkai_runtime.detached")

# 推进进程检查执行中 job 截止时刻的间隔（秒）：每个执行中的 job 一个检查线程，按这个间隔读一次墙钟。它只决定到点之后最多晚多少
# 发出停止请求，不进任何记录；超时的归因与说明由认领时刻、预算与期限重算，与检查的早晚无关。
_CUTOFF_CHECK_INTERVAL_S = 0.25


class _ExitOrCutoff:
    """一个 job 的「看到 worker 退出」与「到点决定」之间的互斥（ADR 0054 决策二后台推进条「截止时刻与说明」）。

    推进线程看到退出（读退出时刻、标记已退出、读超时标志）与检查线程的一次到点决定（确认还没有看到退出、读墙钟、已过截止时刻就置
    超时标志）各在同一把锁下一次做完，先后只有一种：推进线程先看到退出的，检查线程之后不再置标志，退出记录带的是看到退出那一刻的
    标志；检查线程先决定的，标志已经置上，退出时刻是推进线程随后读的那一刻。不互斥时，检查线程可以落在推进线程读过退出时刻、还没
    标记已退出的间隔里置上标志，记录成了「退出时刻不晚于截止时刻、却带超时标志」，投影判为超时，而前台在截止时刻之前看到同样的退出
    判的是 worker 自己的错误。

    推进线程发现事件流截断时的首次仲裁（`truncate`）与到点决定同在这把锁里，先后同样只有一种：检查线程先决定的保持超时，截断先落定的
    检查线程之后不再置标志。

    锁内只读墙钟与改标志：等进程、发停止请求（会等到停止宽限到点）、写退出记录都在锁外，停止请求发出之后推进线程照常看到退出。
    每个 job 一个实例，不同 job 之间互不阻塞。
    """

    def __init__(self, clock: Callable[[], datetime], cutoff_at: datetime) -> None:
        self._clock = clock
        self._cutoff_at = cutoff_at
        self._lock = threading.Lock()
        self._exited = threading.Event()
        self._timed_out = False

    def see_exit(self) -> tuple[datetime, bool]:
        """推进线程看到 worker 退出：读退出时刻、标记已退出、读超时标志，返回 (退出时刻, 超时标志)。"""
        with self._lock:
            exited_at = self._clock()
            self._exited.set()
            return exited_at, self._timed_out

    def truncate(self) -> tuple[datetime, bool]:
        """推进线程发现事件流截断：在与到点决定同一把锁里作这个 job 的首次仲裁（ADR 0034 机制二「事件流截断」小节「停止原因由在现场
        作决定的一方当场记下」条本机后台一项）。读墙钟；检查线程已决定超时停止的保持超时；否则这一刻墙钟严格晚于截止时刻就置上超时
        标志，未过的不置；随后标记已退出，检查线程不再决定。返回 (决定停止的那一刻, 超时标志)。

        截断的 job 的投影不比退出时刻（`project._reduce_scope`），截止之后才读到坏行的情形只靠这里置上的标志判为超时；推进线程在停止
        worker 之前调用它，停止的宽限跨过截止时刻不改成超时。"""
        with self._lock:
            decided_at = self._clock()
            if decided_at > self._cutoff_at:
                self._timed_out = True
            self._exited.set()
            return decided_at, self._timed_out

    def stop_due(self) -> bool:
        """检查线程的一次到点决定：还没有看到退出、且墙钟严格晚于截止时刻时置超时标志并返回 True，停止请求由调用方在锁外发出；
        已经看到退出（不再读墙钟）或还没到点时返回 False。"""
        with self._lock:
            if self._exited.is_set() or not self._clock() > self._cutoff_at:
                return False
            self._timed_out = True
            return True

    def wait_for_exit(self, timeout_s: float) -> bool:
        """至多等 timeout_s 秒，推进线程看到退出即返回 True。"""
        return self._exited.wait(timeout_s)


class SubprocessLauncher:
    """local Launcher（ADR 0034 机制四回调 + 机制二退出观察者）。

    launch(job, cutoff_at=…)：起 worker（resolver 按 engine 选 SubprocessEngine）→ 后台线程消费 fd3 事件流落 SQLite +
    退出后写 task_exited。非阻塞返回（reconciler 继续 tick，不等 worker 运行结束——那是 fire-and-forget，事件
    异步落 SQLite、下轮 tick 从 SQLite 重放看到进展）。

    同时 enforce 截止时刻：cutoff_at 是 tick 在认领时算好的截止时刻（认领时刻加 job 预算，以运行期限封顶）。
    每个执行中的 job 一个检查线程，按短间隔读注入的墙钟，过了
    cutoff_at 即先置 timed_out 标志再 handle.stop(引擎停止宽限期)（协作停，保会话清理、不持续计费）；停止在检查线程里等完，不阻塞
    推进循环。worker 退出后 _pump 的 record_exit 带上标志与它看到退出的那一刻（退出时刻，读同一个注入的墙钟），project 按起作用的
    截止时刻判：job 的预算到点为 ERROR+timeout，运行期限截断为 ABORTED；起作用的是哪一个由运行态里的认领时刻、预算与期限重算
    （ADR 0034「job timeout」节执行方式表的 local 后台推进进程一行，ADR 0054 决策二后台推进条「截止时刻与说明」）。看到退出与
    到点决定经 `_ExitOrCutoff` 互斥，已经看到退出之后检查线程不再置标志。启动器只记这两项事实、不比较截止时刻：worker 在截止时刻之后、下一次检查之前自己退出时，
    退出记录不带标志，由投影按退出时刻晚于截止时刻判为超时，与前台终结之前的那次检查、云端
    后台的退出记录是同一个判断（内容完整的照旧不改判，由终结函数保证；ADR 0054 决策二后台推进条「截止时刻与说明」）。事件流截断的
    job 例外：停止原因由启动器在发现截断的那一刻当场仲裁、记进超时标志，投影照记下的取（见 `_pump`）。按墙钟而不按
    单调时钟：截止时刻由认领时刻这个墙钟时刻算出，单调时钟在系统休眠时不走，合盖之后醒来的推进进程按墙钟才知道已经过了截止时刻
    （ADR 0054 决策二「检查用墙钟」一段）。检查一直持续到 worker 进程退出，不止到事件流结束：关了事件通道却不退出的 worker 过了截止
    时刻同样被停下。

    **绑死 SubprocessEngine（不是任意 `Engine`）**：launch 用 `run_scope(job, raw_sink=...)` 拿原始事件行，
    而 `raw_sink` 是 SubprocessEngine 的扩展形参、**不在 Engine port 契约里**（ADR 0034「Engine port 演进」）。
    故 resolver 的返回类型在此收窄——喂进别的 adapter 是运行时 TypeError，类型上先说明白。
    """

    def __init__(self, resolver: Callable[[str], SubprocessEngine], event_log: SqliteEventLog, *,
                 min_grace_fn: Callable[[str], float], clock: Callable[[], datetime], run_id: str, report_dir: Path) -> None:
        self._resolver = resolver
        self._event_log = event_log
        # 被推进的这个 run 的标识与解析之后的报告目录（绝对路径），**必传**：结束状态写不进时，日志给出把这个 run 记为已结束的
        # settle-runs 整条命令（`_pump`，ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）
        self._run_id = run_id
        self._report_dir = report_dir
        # engine→grace 下限，**必传**（`assemble_local_run` 传经 compose.engine_min_grace 取值的函数；测试传显式 fake）：timeout stop 用它当协作停
        # 宽限（grace 小于引擎自报的收尾下限时，worker 可能在释放会话或保存产物之前被强制终止，ADR 0024 grace 硬约束——
        # 超时停止也不豁免）。不留缺省：任何回落值都必然低于引擎下限（如 Nova 150s），漏注入宁可在构造期抛 TypeError，
        # 别让超时停止静默变成强制终止、丢掉会话清理（同 run_reconcile_loop 的 clock 立场）。
        self._min_grace_fn = min_grace_fn
        # 截止时刻检查与退出时刻读的墙钟，**必传**（组合根传 `compose.now`，与推进循环注入 tick 的是同一个读取点；测试传假墙钟），返回
        # 带时区的 datetime：截止时刻由同一个读取点取的认领时刻算出，检查与投影比较的才是同一个时钟。
        self._clock = clock

    def launch(self, job: Job, *, cutoff_at: datetime) -> None:
        scope_id = job.scope_id
        engine: SubprocessEngine = self._resolver(job.engine)
        # raw_sink：SubprocessEngine 读 fd3 每行原始 JSON、解析得出之后旁路调它——落 SQLite 存原样、按到达序续号；写法与同步 run 的
        # 记录器同一份（gherkai_core.adapters.event_log.recording，ADR 0042 决策七）。
        raw_sink = make_raw_sink(self._event_log, scope_id)

        # grace 下限要 spawn 一次 worker 自述才能取得（ADR 0024「引擎自报下限」）、**会抛**（旧 worker 不认入口 /
        # 定位不到 / 答非契约）——故必须问在起 worker **之前**：抛在 run_scope 之后就是「worker 已起、_pump 没起」，
        # tick 的 launch 失败补偿（退出码未知的退出记录）前提是「进程没起、平台观察者无从观察」，那时留下的是
        # 没人读 fd3、没人 wait、没人 stop 的孤儿 worker（真会话真计费）+ 泄漏的事件通道 fd。
        grace = self._min_grace_fn(job.engine)
        handle, events = engine.run_scope(job, raw_sink=raw_sink)
        watch = _ExitOrCutoff(self._clock, cutoff_at)
        # 不持线程引用：daemon 线程无人 join（循环何时结束由 tick 的结果决定，正常收尾时每 job 都有
        # _pump 写的退出记录），存下来只会随 job 数单调增长。
        threading.Thread(
            target=self._watch_cutoff, args=(handle, watch, grace), daemon=True,
            name=f"cutoff-{scope_id}",
        ).start()
        threading.Thread(
            target=self._pump, args=(scope_id, handle, events, watch, grace), daemon=True,
            name=f"launcher-{scope_id}",
        ).start()

    def _watch_cutoff(self, handle, watch: _ExitOrCutoff, grace: float) -> None:
        """一个 job 的截止时刻检查：推进线程看到 worker 退出之前，每隔 `_CUTOFF_CHECK_INTERVAL_S` 做一次到点决定，墙钟严格晚于截止
        时刻即停它，只停一次；已经看到退出的不再决定、直接结束。先查再等：启动调用本身拖过了截止时刻时，启动之后立即停。"""
        while not watch.stop_due():  # 到点时标志已在决定里置上：_pump 之后看到的退出必带它（归因链时序）
            if watch.wait_for_exit(_CUTOFF_CHECK_INTERVAL_S):
                return
        try:
            handle.stop(grace)  # 协作停（SIGTERM→grace→SIGKILL 兜底，adapter 既有语义）；在互斥之外发，等宽限期间 _pump 照常看到退出
        except Exception:
            pass  # stop 失败（如进程恰已退）→ 交给 _pump 的 wait 收敛

    def _pump(self, scope_id: str, handle, events, watch: _ExitOrCutoff, grace: float) -> None:
        """驱动一个 worker 的 fd3 事件流直到结束（落库在 raw_sink 里做）；结束后 handle.wait() 拿 exitcode 写 task_exited。

        迭代 events 只为驱动 fd3 读（每行解析得出之后触发 raw_sink 落库）——迭代产出的 Event 本身丢弃（我们要的是原始行、
        已落库）。worker 自己结束时的异常（_read_events 对非零退出码抛的 WorkerExitError：自行异常退出的正码与被信号强杀的负码
        都抛，网络故障码抛其子类 WorkerNetworkError）吞掉：下面 handle.wait() 拿真实 exitcode 写 task_exited，让 project 据「两件
        都要」判终态（机制二）。无论如何都尝试写退出记录——否则该 job 永远 RUNNING、reconciler 卡住不收尾。worker 退出之后才结束截止
        时刻检查（见类 docstring）。

        退出记录带两项事实：超时标志（检查线程已经到点决定停止），与退出时刻（拿到退出码之后读一次注入的墙钟，即推进进程看到 worker
        退出的那一刻；wait 拿不到退出码时同样记这一刻）。两项与标记已退出在 `_ExitOrCutoff.see_exit` 里一次读完，与检查线程的到点决定
        互斥。不在这里比较截止时刻：worker 在截止时刻之后、检查线程下一次到点决定之前自己退出（如异常退出）时，由投影按退出时刻判为
        超时（类 docstring）。

        事件流截断（`EventStreamFailed`：事件写不进事件库，或事件行解析不出，ADR 0042 决策七第 1 条）时 worker 还活着，两种走同一条
        路径：先经 `_ExitOrCutoff.truncate` 作首次仲裁（检查线程已决定的保持超时，否则这一刻已过截止时刻的置上超时标志）、结束截止
        时刻检查，再按停止宽限停掉 worker、回收它；退出记录在一条语句里写全：退出码未知、仲裁记下的超时标志、决定停止的那一刻，与
        「事件流截断」一项（异常自带的那一句；原因一列为空）。分两次写时推进循环可能在两次之间读到「退出码未知、不带截断」的记录，
        写下错误的终态。投影对截断的 job 照记下的超时标志取停止原因、不比退出时刻，停止的宽限跨过截止时刻不改成超时，给出与前台同一
        种情形相同的状态、归因与说明。解析不出的那一行没有进事件库（见 `subprocess_engine._read_events`），推进循环的投影照常读得出
        这个 job 的记录。

        退出记录也写不进（磁盘仍然写不进）时照常返回，只记一行日志：worker 已经结束，这个 job 在记录里停在执行中，由已有的途径结束
        （处置，ADR 0054 决策六到八）。每个 job 只写一次退出记录，这一行因此至多一行。
        """
        stream_failed: EventStreamFailed | None = None
        try:
            for _event in events:
                pass  # 落库已在 raw_sink 完成；此处只驱动 fd3 读到 EOF
        except EventStreamFailed as e:
            stream_failed = e  # worker 还活着：下面停它
        except Exception:
            pass  # worker 自己异常退出——exitcode 由下面 wait() 拿，经 task_exited 让 project 判 error
        finally:
            truncation = None
            if stream_failed is not None:
                exited_at, timed_out = watch.truncate()  # 首次仲裁：落定这一刻的停止原因，检查线程此后不再决定
                try:
                    handle.stop(grace)  # 与截止时刻到点同一种停法：先协作停止，宽限到点再强制结束
                except Exception:
                    pass  # 停止失败（如进程恰已退出）时由下面的 wait 收敛
                try:
                    handle.wait()  # 回收进程；退出码不进记录：这个 job 是被停下的，记录写退出码未知
                except Exception:
                    pass
                exit_code, truncation = None, str(stream_failed)
            else:
                try:
                    exit_code = handle.wait()
                except Exception:
                    # 拿不到退出码 → None（有退出记录却无码 → 投影判 ERROR，**不是**宽限态；ADR 0034 机制二「退出码缺失」条）
                    exit_code = None
                # 看到退出：结束截止时刻检查（检查已经决定的停止照常记为超时），落库在互斥之外
                exited_at, timed_out = watch.see_exit()
            try:
                self._event_log.record_exit(scope_id, exit_code, timed_out=timed_out, exited_at=exited_at, truncation=truncation)
            except Exception as e:
                # 可以记为已结束的时刻与 settle-runs 的帮助同一种说法（`settle.overdue_phrase`），命令经共用的那一处拼出
                logger.warning("job %s 的结束状态写不进报告目录（%s）；它的 worker 已结束，但记录里这个 job 仍在执行，这个 run 不会"
                               "自行结束。请检查报告目录所在磁盘的空间与读写权限；到了这个 run 的%s，可以用 %s 把它记为已结束",
                               scope_id, e, settle.overdue_phrase(),
                               compose.settle_runs_command(self._run_id, report_dir=self._report_dir))


def run_reconcile_loop(
    run_id: str,
    meta: RunMeta,
    event_log: SqliteEventLog,
    run_store: LocalRunStore,
    launcher: SubprocessLauncher,
    max_concurrency: int,
    *,
    clock: Callable[[], datetime],
    result_store: ResultStore,
    poll_interval_s: float = 0.5,
    report_store: ReportStore | None = None,
) -> None:
    """本机后台推进进程的推进循环：反复 tick 直到 run 收尾（ADR 0034「推进器与触发源」第 1 条）。调用方是 `advance_local_run`。

    clock：**必传**的墙钟（组合根传 `compose.now`；测试传 fake 保确定性），返回带时区的 datetime。tick 经它取时刻，这里写进报告的
    时刻经 `serialize.instant_to_iso` 从它写出，同一份 RunState 里只有一种时间戳写法，故不留缺省。launcher 的截止时刻检查读的是它构造
    时注入的墙钟，组合根两处传的是同一个读取点。
    循环按 tick 交回的结果（`TickResult.outcome`）分支（batch shape：运行结束即停、不常驻）：
    - `TickOutcome.COMMITTED`（这一方的写使 run 成为终态）：从记录生成 RunReport 后退出；
    - `TickOutcome.ENDED`（run 已结束、使它成为终态的不是这一方，如已被处置）：不写报告、直接退出。循环只按 run 级的结果结束，不依赖
      「每个 job 都会到终态」（ADR 0034 机制三「run 级状态只进不退」条④）；
    - `TickOutcome.CONTINUE`：等一个轮询间隔再 tick。

    result_store：**必传**的判定存储（组合根传 `compose.local_result_store` 装配的那一个，保存失败时退避重试；测试传临时目录里的
    本机文件存储或记录调用的替身），注入给 tick：每个 job 得出结果的那一轮，tick 为它生成一个标识、存下带这个标识的一份明细，再写下
    终态并点名它（ADR 0030 决定三「点名」条、「后台推进同守」条）。不留缺省：推进路径上没有「不存明细」这一支，否则由执行结果结束的
    job 写下不点名的终态，读者会把它当成由结束写结束的。保存的重试用尽时异常原样抛出、本循环随之结束，说明与退出码由调用方给出。
    report_store（可选，None 时不写报告）：RunReport（index/manifest）在这一方的写使 run 成为终态之后，由 `write_report_from_record`
    从记录生成（派生、失败隔离）：读运行态，各 job 的明细按运行态里点名的标识从 result_store 读回，由结束写结束的 job 没有明细、不读。
    """
    while True:
        # 结果里事件流截断、仍在执行的 job（`truncated_running`）在本机恒为空，这里不用：读事件通道的是 launcher，它遇到截断即停掉
        # worker、在 worker 退出之后写下带截断的退出记录（ADR 0034 机制三「run 级状态只进不退」条④）
        result = tick(run_id, meta, event_log, run_store, launcher, max_concurrency,
                      clock=clock, result_store=result_store)
        if result.outcome is TickOutcome.ENDED:
            return
        if result.outcome is TickOutcome.COMMITTED:
            # 报告从记录生成，入口是 core 唯一的一份，云端推进器 Lambda 调的是同一个。生成在终态写之后、失败无人重试，抛出去会让本进程
            # 带着未写的报告、按推进失败退出，而 run 已经是终态；所以读运行态、按点名的标识读回明细、组装与写报告整段在入口的失败隔离
            # 之内（ADR 0030 决定三「ReportStore.write 失败隔离」框，ADR 0034 机制三「run 级状态只进不退」条④）。
            write_report_from_record(meta, run_store, result_store, report_store, created_at=instant_to_iso(clock()))
            return
        time.sleep(poll_interval_s)


# ============================================================================
# 本机推进的装配：后台推进进程用它自己生成的运行定义
# ============================================================================


class LocalAdvancer(NamedTuple):
    """本机推进一个 run 所需的各部分（`assemble_local_run` 的结果），落点都在 `<report_dir>/<run_id>/`。"""

    event_log: SqliteEventLog
    run_store: LocalRunStore
    launcher: SubprocessLauncher
    result_store: ResultStore
    report_store: ReportStore


def assemble_local_run(meta: RunMeta, report_dir: str, *, region: str | None, profile: str | None,
                       cli_version: str | None) -> LocalAdvancer:
    """按这份运行定义装配本机推进一个 run 所需的各部分（ADR 0034）：事件库、RunStore、启动器、判定存储与报告存储。

    调用方是本机后台推进进程：用自己生成的那份运行定义，在建 run 之后、回报 `submit` 之前调用（装配失败时 `submit` 还没有输出
    「已提交」，ADR 0035 决策 3「本机 `submit`」）。请求头、预热地址、step 目录与 run 标识都取自传入的运行定义，本函数不从别处取它们。
    report_dir 是解析之后的绝对路径（提交进程交来的）：启动器的日志据它与 run 标识给出照抄的 settle-runs 命令。
    cli_version 是命令行工具自己的发行版本（取不到为 None），交给定位链第四级与停止宽限的查询（`compose.query_capabilities`）。

    返回的 `run_store` 不带锁的持有者，不能建 run（ADR 0030 决定四「持锁的描述符交给注入的持有者」条）：后台推进进程在调用它之前已用
    `compose.build_local_stores` 带着 `compose.process_lock_holder()` 建好 run，生命期锁由那一次交出的持有者持到进程退出。推进期间的写都
    经运行态的短锁，与持有者无关。

    **不启动子进程**：后台推进进程在回报之前调用它，回报之前起的子进程会继承接在 `submit` 标准错误上的描述符，经管道捕获 `submit`
    输出的调用方要等那个子进程退出才读到文件结束（ADR 0035 决策 3「输出」）。引擎在这里只是装配好，launch 时才起 worker；停止宽限的
    查询（`compose.engine_min_grace`，要起一次 worker 自述）同样只在 launch 时调用。事件库在这里建成，建库失败抛 `sqlite3.Error`
    或 OSError，原样交给调用方。
    """
    # region/profile 的解析链与前台 run 同源（`compose.resolve_aws_identity`；顺序见 ADR 0016 决策 C 与 ADR 0053
    # 决策 2）：配置文件那一层由 CLI 在启动后台推进进程之前解析好、经参数传入，本函数按 ADR 0053 决策 1 不读配置文件，
    # 只补环境变量与 profile 的末段回落。原样透传 None 时，profile-only/config-only 的使用方下 worker env 不注入 AWS_REGION，
    # Nova worker 的 AgentCore validate_region 见 None 即崩（exit 1、零事件；detached 实际运行复现）。
    # 单点在 `compose.resolve_aws_identity`（而非各调用方各写一份）：前台 run 与后台推进进程都经它。
    region, profile = compose.resolve_aws_identity(region, profile)

    root = Path(report_dir)
    run_id = meta.run_id
    log = SqliteEventLog(compose.events_db_path(root, run_id))
    # 产物落点 env 注入（同步 run 路径的 build_engines 一致）：nova/midscene 产物落 <report_dir>/<run_id>/ 下。
    nova_logs_dir = root / run_id / names.ARTIFACT_SUBDIR["novaact"]  # 子目录名单点（三宿主同名，ADR 0029）
    midscene_run_dir = root / run_id / names.ARTIFACT_SUBDIR["midscene"]
    engines = compose.build_engines(
        nova_logs_dir=nova_logs_dir, midscene_run_dir=midscene_run_dir,
        region=region, profile=profile,
        # 额外请求头取自运行定义（ADR 0035 决策 4）
        extra_http_headers=dict(meta.extra_http_headers) if meta.extra_http_headers else None,
        session_warmup_url=meta.session_warmup_url,  # 会话预热地址同样取自运行定义（ADR 0051 决策 13）
        # 使用方 step 目录取运行定义里的绝对路径（ADR 0037 决策 4），**绝不在此按工作目录重解析 `./steps`**：定义里记下的就是这个
        # run 用的那一套，按本进程的工作目录重解析会让用到的确定性 step 集与定义里记下的不同，判定不可复现。
        steps_dir=meta.steps_dir,
        # 本 run 的 id（ADR 0024「run_id + scope_id 注入 worker」条）：经 env RUN_ID 注给 worker，编码会话名的 run 段
        # （ADR 0051 决策 3、4）；取被推进的这个 run，宿主 shell 里的同名值由 build_engines 清掉
        run_id=run_id,
        cli_version=cli_version,
    )
    resolver = compose.make_resolver(engines)
    launcher = SubprocessLauncher(resolver, log,
                                  min_grace_fn=lambda engine: compose.engine_min_grace(engine, cli_version=cli_version),
                                  clock=compose.now, run_id=run_id, report_dir=root)
    # ResultStore + ReportStore（判定明细与报告，落点与 RunStore 同 <report_dir>/<run_id>/，对齐同步 run 路径）。判定存储走
    # compose.local_result_store：本机推进器用的判定存储只有这一个装配入口，保存失败的退避重试与前台 run 相同（ADR 0030 决定三
    # 「保存明细失败」条）
    from gherkai_core.adapters.report_store.local import LocalReportStore
    return LocalAdvancer(event_log=log, run_store=LocalRunStore(root), launcher=launcher,
                         result_store=compose.local_result_store(root), report_store=LocalReportStore(root))


def advance_local_run(advancer: LocalAdvancer, meta: RunMeta, *, poll_interval_s: float = 0.5) -> None:
    """本机后台推进进程推进一个 run：用传入的运行定义与装配好的各部分循环 tick 到 run 收尾（`run_reconcile_loop`），不从记录读回
    运行定义（ADR 0035 决策 3「本机 `submit`」）。

    并发上限取 meta.max_concurrency：后台推进进程生成的运行定义恒带它，为 None 即 ValueError（调用方的装配错误），在推进之前抛出。
    推进循环抛出时（保存判定明细的重试用尽、读写运行记录失败）异常原样交给调用方，说明与退出码由调用方给出。"""
    if meta.max_concurrency is None:
        raise ValueError(f"run {meta.run_id} 的运行定义没有并发上限，无法推进")
    run_reconcile_loop(meta.run_id, meta, advancer.event_log, advancer.run_store, advancer.launcher, meta.max_concurrency,
                       clock=compose.now, result_store=advancer.result_store, poll_interval_s=poll_interval_s,
                       report_store=advancer.report_store)


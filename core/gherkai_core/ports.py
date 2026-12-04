"""核心注入接口（ADR 0016，业界称 ports & adapters）：核心的主要注入口在此（另两个见末段），具体 adapter 由组合根注入。

四个 port（关注点拆开，不揉成上帝 module）：
- Engine        —— 真正运行一个 scope（spawn worker、讲 ADR 0024 协议）；实装只有子进程 adapter（云端起 task 的 FargateEngine 不走本 port）
- RunStore      —— 控制面：run/job 状态、血缘、起止（频繁读写，撑无状态批量运行与处置的条件写）
- ResultStore   —— 数据面：由执行结果结束的 job 的判定明细（每 scenario、step 的判定与投票），每次保存一份、用哪一份由运行态点名
- ReportStore   —— 归集报告产物为派生只读导航视图（RunReport：manifest + index，ADR 0027）

另有调度循环用的回调与能力类型（EngineResolver / Sink / JobSink / RunRecord），同样由组合根注入；RunRecord 的实现是 core 自己的落库服务
`persist.RunPersistence`，不是 adapter。本机 store 的探活另是一个小接口 `Preflight`，不在三个 store 端口上（见本模块末段）。

禁止：port 内部 env-sniff 自选实现（Midscene GlobalConfigManager 反模式）。adapter 一律组合根注入。
接口先定（逼清边界）；三个 store port 的 local + 云端 adapter 均已实装（RunStore: local/ddb、Result/ReportStore:
local/s3），组合根按 `--backend` 注入。Engine 只有子进程实装：同步 `run` 只有本机后端（ADR 0016 决策 A），云端的 task 由推进器经
`CloudLauncher` 调 `FargateEngine.start_scope` 起（ADR 0034「Engine port 演进」）。

**另两个 port 不在本模块**：`EventLog` 与 `Launcher` 定义在 `reconcile.py`、与消费它们的 reconciler 同处——
两个 port 的推进语义（reconciler 读全量 events 重放、认领成功后起一个 job）只服务无状态推进路径，与本模块那批
「同步 `run` 也用」的口生命周期不同；`EventLog` 的实装另被同步 `run` 用来落事件流与退出记录（组合根给引擎包一层
`EventRecordingEngine`，ADR 0042 决策七）、被 `explain` 用来读（本机经只读的 `SqliteEventReader`，它只有 `records()`、不是本 port 的实装；云端 `DdbEventLog`）
（ADR 0016「`EventLog` / `Launcher` 两个 port 定义在 `reconcile.py`」条；
亦见 ADR 0034「Engine port 演进」）。同样组合根注入、各两个实装：
`EventLog` 的实装是 `adapters/event_log/sqlite.py`（local）与 `adapters/event_log/ddb.py`（cloud）；`Launcher` 的
实装是 `runtime/gherkai_runtime/detached.py` 的 `SubprocessLauncher`（local）与 `adapters/cloud_launcher.py` 的
`CloudLauncher`（cloud）。盘点 core 的注入接缝时**两处都要看**。
"""
from __future__ import annotations

from datetime import datetime
from typing import Iterator, Protocol, Sequence

from gherkai_core.model import (
    DefinitionHeader,
    Event,
    Job,
    JobResult,
    JobState,
    ResourceUri,
    RunListing,
    RunMeta,
    RunResult,
    RunState,
    RunStateRead,
    Status,
)
from gherkai_core.run_status import CommitOutcome, RunEnding


# ============================================================================
# Engine port（ADR 0024/0026）：运行一个 scope，流式回事件，可优雅停
# ============================================================================


class WorkerHandle(Protocol):
    """一个正在运行的 worker 的句柄（schedule 持有，用于 stop）。

    不暴露进程/信号细节——「怎么停」的机制藏在 adapter 内部（ADR 0026「优雅终止」节）：子进程 SIGTERM→宽限→SIGKILL（真用运行期 grace，
    ADR 0024「终止契约」节机制层）。
    """

    def stop(self, grace_period_s: float) -> None:
        """请求优雅停止：adapter 内部翻成具体机制；worker 收到后停会话、退出（ADR 0024 终止契约）。"""
        ...


class Engine(Protocol):
    """执行引擎 port。

    schedule 经此起 worker；实装是单个参数化的 `SubprocessEngine`（spawn node 子进程 / spawn python 子进程，形状一致，ADR 0016
    「留口子：核心注入接口（ports）」节 Engine 条），schedule 对引擎无知。
    """

    def run_scope(self, job: Job) -> tuple[WorkerHandle, Iterator[Event]]:
        """起一个 worker 运行这个 job，返回 (句柄, ADR 0024 事件流迭代器)。

        事件流逐条产出（ADR 0024 流式）；迭代结束表示 worker 正常退出。
        句柄供 schedule 在超时/fail-fast 时 stop（ADR 0026）。

        **纯事件流**：adapter 只产领域事件，不掺心跳/哨兵——worker 静默卡死时迭代器自然阻塞在读上，
        由 schedule 层统一兜底（后台线程 + 超时唤醒查 deadline，ADR 0026/0028）。心跳是消费方策略，
        不进端口契约，也不必每个 adapter 各实现一遍。

        **本签名即全部契约**：`SubprocessEngine.run_scope` 另有 `raw_sink`（原始事件行旁路，供无状态路径把
        解析得出的行按原始文本落持久 events sink）——那是**该 adapter 的扩展形参、不在 port 契约内**（ADR 0034「Engine port 演进」节 raw_sink
        定位条）。要它的调用方须把类型收窄到具体 adapter（local 无状态
        路径的 `SubprocessLauncher` 即如此），别经 `Engine` 标注调它——那样换 adapter 只在运行时 TypeError。
        """
        ...


# EngineResolver：按 job.engine 解析出 Engine（schedule 对引擎数/引擎名无知，ADR 0026）
class EngineResolver(Protocol):
    def __call__(self, engine_name: str) -> Engine: ...


# Sink：接收 ADR 0024 原始流式事件的回调（pass-through，供进度/落地；与 RunResult 是同一事件流的两个视图，ADR 0026）。
# 调度把每条事件连同读到它的那个 worker 所属的 job 一起交出：一条事件属于哪个 job 由通道决定，实现按这个 job 定位，不读事件体里
# 的 scopeId（ADR 0030 决定一「回调的形态」小节，依据见 ADR 0024「字段语义」节 scopeId 条）。进度 sink 与 on_event 共用本协议。
class Sink(Protocol):
    def __call__(self, job: Job, event: Event) -> None: ...


# JobSink：每个 job 完成时的回调，收 schedule **已归约好的** JobResult（非原始 Event）——供实时落库（ADR 0030 决定一）。
# 与 Sink 同性质（都是注入回调、可注入 no-op、schedule 不碰 store），但粒度是「整 job 完成」而非「单个事件」。
# schedule 在主线程等待 job 完成的循环（`wait(FIRST_COMPLETED)`）里串行 fire，故实现无需自己加锁。
class JobSink(Protocol):
    def __call__(self, job: JobResult) -> None: ...


# RunRecord：调度循环服从这次 run 的记录所用的三项能力（ADR 0054 决策五「执行方服从记录」）。schedule 不碰 store（ADR 0030
# 决定一），有记录的执行由组合根注入落库服务（`RunPersistence` 实现本协议），没有记录的执行（`run --no-report`、测试）不注入。
class RunRecord(Protocol):
    def claim(self, scope_id: str, claimed_at: datetime) -> bool:
        """认领一个 job：只在 run 级未结束、这个 job 仍为 pending 时成立，认领时刻随认领写进运行态。每个 job 只在第一次起 worker
        之前调一次，claimed_at 是调用方在这次调用之前取的墙钟。返回 False 即认领被拒，调用方按「run 已被别处记为已结束」处理。
        存储不可达等失败照常抛出，调用方按运行期落库失败处理。"""
        ...

    def still_open(self) -> bool:
        """读一次 run 级状态：pending 或 running 时为 True，已是终态为 False。job 级重试重新起 worker 之前调用（重试不再认领）。
        读取失败照常抛出。"""
        ...

    def ended_elsewhere(self) -> bool:
        """停手信号：是否已发现这个 run 被别处记为已结束。认领被拒、`still_open` 读到终态、写 job 状态时得知 run 级已结束，三处的
        发现都汇到这里，成立之后不再撤销。写 job 状态时的发现要在那次落库回调返回之前成立：调度循环在回调返回之后当场读它，据此
        确定中止来源的先后。只读进程内的标记、不碰存储，调用方可以频繁轮询。"""
        ...


# ============================================================================
# 状态/结果/报告 port（ADR 0016 三层切分）。local adapter 均已建：RunStore 落 RunMeta(definition)+
# RunState(运行态)；ResultStore 落 JobResult(判定真值)；ReportStore 归集 RunReport(0027)。控制面的 jobId
# 仍 defer（待真实需求逼出）；起止时刻 / DDB 表 / 轮询读取面已由 v1.2 落地（ADR 0016/0034）。
# ============================================================================


class RunStore(Protocol):
    """控制面：一次 run 的 **definition（RunMeta）+ 运行态（RunState）**，不存判定明细（ADR 0016 三层切分）。

    definition（run_id/created_at/执行哪些 job）执行前确定；运行态（总 status/各 job status/血缘/起止）
    执行后产生。判定明细真值在 ResultStore（不在此）。local adapter 是 LocalRunStore（落 run_meta.json + run_state.json）。

    生命周期（ADR 0030 决定四）：create_run（开始：写 definition + 初始全 pending 态）→ try_claim_job（认领：job 记 running）→
    update_job_state（执行中的写：带上会话血缘）→ commit_job_states（带结果的 job 终态写，run 状态按取法随之写下，使 run 成为终态的那次
    写同时写下 ended_at）；run 要结束而仍有未结束的 job 时由 end_run（结束写）结束。run 的状态字段没有自己的写入逻辑，每个改变 job
    状态的写入口都在同一次写里按取法写它（ADR 0031 决定三）。前台执行（同步 `run`）与后台推进（reconciler）用同一组写入口；两者起
    worker 之前都先经 try_claim_job 认领（前台每个 job 只认领一次，ADR 0054 决策五），后台推进另用 project_state。

    **每个写入口对并发的别的写入方都是安全的**，调用方不靠进程内的锁保证正确：同一个 run 可能同时有多个写入方（前台执行者
    之外，还有云端后台推进的多个实例与处置方），本机 adapter 建 run 之后的各写入口在文件锁内读改写、云端 adapter 的每一次写都带条件。
    这不是事务保证：云端的 create_run 分三次写（jobs 对象、提交记录的头、运行态依次写下），project_state 先写标量、再逐 job 写；中间态对读的
    一方可见，中途失败时已写成的部分留在库里。本机的 create_run 先把两个文件写进暂存目录，写完才原子改名成 run 标识，列举与
    按标识的读写都不认以点开头的名字（ADR 0030 决定四）。**run 级终态不可变**
    （ADR 0054 决策五）：run 级状态只从 pending 到 running 再到终态，到了终态任何写入口都不再改它；没有无条件改写终态或整份
    重写运行态的入口。

    **各条件写入口判断 run 是否已结束只看 run 级状态**（ADR 0054 决策六末条）：按运行态的公共部分读出（`serialize.common_run_status`），
    已是终态即按各自「已结束」的返回值返回（`update_job_state`、`try_claim_job`、`project_state`、`end_run` 为 False，`commit_job_states`
    为 `ALREADY_ENDED`）、不写、记录原样不动，其余部分解析得了解析不了都一样；run 未结束而运行态读不出（公共部分读不出，或要按本格式
    解析其余部分而解析不了）的照常抛出（`serialize.UNREADABLE_RECORD_ERRORS` 的口径），公共部分读不出时抛的是
    `serialize.CommonPartUnreadable`，与 `load_run_state` 对同一条记录抛出的相同。云端的认领与投影的条件写在服务端按 run 级状态判断，
    不读记录。
    """

    # —— 生命周期写入口 ——
    def create_run(self, meta: RunMeta, initial_state: RunState) -> None:
        """写 definition 与初始运行态，只在这个 run 还不存在时成立（ADR 0054 决策五）：run 已存在则抛
        `errors.RunAlreadyExists`（FileExistsError 的子类）、不改任何已有的记录（本机的判据是以 run 标识命名的位置已是非空目录；云端的
        判据与各步留下什么见 `DynamoDBRunStore.create_run`）。调用方判断「run 已存在」只认这个类型：别的写失败照常抛出，其中也可能有普通的 OSError（本机与
        run 同名的位置被文件、符号链接或挂载点占着），那是写记录失败。初始运行态原样写入（通常由 `persist.initial_run_state` 给出），
        新建的运行态各 job 为 pending、认领计数为 0。运行定义里没有 job 即抛 ValueError、不写（`run_status.check_new_run`）：run 的终态
        只由 job 的终态写与结束写带出，没有 job 的 run 没有任何一次写能使它结束（ADR 0031 决定三「取法」）。

        云端实现分三次写（jobs 对象、提交记录的头、运行态），每次都带条件（ADR 0030 决定六「建 run 是条件写」条）。某次条件写的第一次
        请求已在服务端生效、响应没有回来，SDK 的重发被它写下的内容挡下时，云端认出这是这一次自己写成的、按建成处理，不报成 run 已存在。
        云端的读写错误按出在哪一步分两种：运行态这一步抛 `errors.RunCreationUncertain`（原错误在 `__cause__`），这个 run 有没有建成
        不确定，调用方要说明不确定、请使用者先按标识查看；此前各步的读写错误原样抛出，运行态还没有写，这个 run 确定没有建成。本机建
        run 是一次原子的改名，改名失败即没有建成，没有不确定的情形。

        本机实现另有三类失败（ADR 0054 决策三、四；类型在 `adapters/run_store/run_dir`）：报告目录所在的文件系统不合要求
        （`RunDirRejected`）、取生命期锁出错（`LifetimeLockUnavailable`）、建 run 用的暂存目录连续被别的进程占用
        （`StagingContended`）。本机实现还要求构造时注入锁的持有者（没有即 RuntimeError），并拒绝不能用作目录名的 run 标识
        （空的、以点开头的、含路径分隔符的、按文件系统编码超过 255 字节的，ValueError），都什么都不建。
        """
        ...

    def update_job_state(self, run_id: str, job_state: JobState) -> bool:
        """执行中的写（ADR 0030 决定四）：按 scope_id 写单个 job 的运行态，写的是认领之后的 running 与会话血缘。整项替换这个 job 条目里
        属于模型的键（给出的 job 态里没有值的键随之没有值），条目里不认识的属性原样保留（ADR 0030 决定四「改写运行态时原样保留不认识的
        部分」条）。

        - **参数**：写入的 job 态只能是 RUNNING、不带点名的标识与 job 级说明，否则抛 ValueError、不写（终态由 commit_job_states 与
          end_run 写下，pending 只由 create_run 写下，点名只由 commit_job_states 写下，job 级说明只由结束写写下；校验是
          `run_status.check_running_write`）。运行态不存在抛
          FileNotFoundError（须先 create_run）。
        - **条件**：run 未结束（ADR 0054 决策五），且库中这个 job 在运行态里、仍是 pending 或 running：已是终态的 job 不被改写（终态只
          写一次，ADR 0031 决定一·补），不在运行态里的 job 不写（不臆造 job，与认领、投影相同）。判断与写在同一次条件写里，本机在文件
          锁内，云端在同一次 update_item 的条件里，不先读后写（ADR 0034 机制三「run 级状态只进不退」条③）。
        - **作用**：同一次写按取法写 run 状态（ADR 0031 决定三），写下 running 之后即为 running。认领计数、HWM、起止时刻与 run 级
          message 不变。

        返回 run 在这次写时是否仍未结束：True 表示这次写判断的那一刻 run 为 pending 或 running，False 表示 run 已是终态、这次写没有
        写成。job 已是终态或不在运行态里而没有写时，返回值同样只看 run，run 仍未结束即为 True：job 已由别的写记下终态不说明 run 已
        结束，不是停手的理由。返回值由这次条件写本身给出，不是写前另读一次的结果。前台执行者据 False 得知 run 已被别处记为已结束、停止
        启动新的 job（ADR 0054 决策五「执行方服从记录」）。
        """
        ...

    def commit_job_states(self, run_id: str, job_states: Sequence[JobState], *, ended_at: str) -> CommitOutcome:
        """带结果的 job 终态写：把一个或多个由执行结果结束的 job 记为终态，一次条件写（ADR 0030 决定四）。

        - **作用**：库中已是终态的 job 不被改写（终态只写一次，ADR 0031 决定一·补；别的写入方点名的标识原样保留）；其余给出的 job
          与库中的条目按字段合并（ADR 0030 决定四）：状态取给出的终态；认领时刻以库中的为准，库中没有时取给出的；会话取给出的，没有
          给出时保留库中的，不以空值覆盖；点名的标识取给出的（`JobState.result_id`，与这个终态出自同一个执行结果的那一份明细，ADR 0030
          决定三「点名」条），给出的没有即不点名；job 级说明只由结束写写下，给出的不写下。合并按写的那一刻库中的条目做：调用方准备参数
          之后别的写为这个 job 写下的认领时刻留下，写下的会话只在给出的 job 没有会话时留下，两者都不被空值覆盖；云端重读再算时用的仍是
          给出的这组 JobState，点名的标识不变。同一次写里按取法写 run 状态（ADR 0031 决定三）；
          这次写使 run 成为终态时，同一次写下 ended_at（ISO 串，调用方经注入的时钟取，adapter 不取时钟）。认领计数、HWM、开始时刻与
          run 级说明不变。作用的定义是 `run_status.commit_applied`，两个 adapter 都按它算出要写下的运行态。
        - **条件**：run 未结束（ADR 0054 决策五）。判断只看写的那一刻的运行态：本机在文件锁内读、判断、写，云端以写入序号等于读到的
          值为条件整体替换 jobs、条件不成立即重读再算（ADR 0034 机制三②）；云端重读的次数有上限，用尽即抛错、不写（ADR 0030 决定六
          「STATE item 带写入序号」条），调用方按写不进运行态处理。
        - **返回**：`CommitOutcome.OPEN`（写成，run 仍未结束）、`ENDED_RUN`（写成，这次写使 run 成为终态）、`ALREADY_ENDED`（run 在
          这次写之前已是终态，运行态不变）。run 成为终态只发生一次，返回 ENDED_RUN 的写入方生成报告，不靠写后读回推断。
        - **参数错误**：job_states 为空、scope_id 重复、某个 job 不是终态，在读运行态之前抛 ValueError（`run_status.check_commit_write`）；
          run 未结束而某个 job 不在这个 run 的运行态里，同样抛 ValueError。都不写任何东西。run 已结束时不解析其余部分，不核给出的 job
          在不在运行态里，返回 `ALREADY_ENDED`。运行态不存在抛 FileNotFoundError（须先 create_run）。
        """
        ...

    def end_run(self, run_id: str, ending: RunEnding, *, ended_at: str) -> bool:
        """按本格式的模型算出的结束写：结束一个仍有未结束 job 的 run，一次条件写（ADR 0031 决定三「结束写」小节，ADR 0030 决定四）。
        只对与本方 run 记录格式版本相同的 run 调用。结束写的 error 变体（运行定义不可用、或 run 由别的格式写出时）不在端口上：它是
        DDB adapter 上另一个入口（`DynamoDBRunStore.end_run_as_error`），只写运行态的公共部分（ADR 0030 决定四「error 变体是另一个
        写入口」条）。

        - **作用**：运行态里是 pending 的 job 记 skipped、running 的记 aborted，各带 ending 给的一句说明。会话与认领时刻原样保留，已是
          终态的 job 不变（连同它们点名的标识；云端整体替换 jobs 时同样带上，条目里不认识的属性也并进去）。run 状态按取法随之成为终态，
          同一次写下 run 级说明（`ending.run_message`）与 ended_at（ISO 串，调用方给出）。认领计数、HWM 与开始时刻不变。判断只看运行态：
          不读事件，不写判定明细、不点名。作用的定义是 `run_status.ending_applied`。
        - **条件**：run 未结束；不结束执行中 job 的来路（`ending.ends_running_jobs` 为 False：执行方自己到期、fail-fast、使用方中断）
          另要求运行态里没有 running 的 job。两项都按写下时的运行态判断：本机在文件锁内判断，云端以写入序号等于读到的值为条件、条件
          不成立即重读再算，重读的次数用尽时同终态写一样抛错、不写。
        - **返回**：是否写成。run 已结束、条件不成立、运行态不存在，都返回 False、不改任何东西。写成即这次写使 run 成为终态，写成的一方
          生成报告。

        说明文字只是描述，adapter 不解释它：写成与否、各 job 记成什么只看运行态与 ending 的结构字段，不看说明有没有、是什么（说明表
        一行的形态由 `RunEnding` 构造时校验）。
        """
        ...

    def load_run_meta(self, run_id: str) -> RunMeta | None: ...

    # —— 读运行态的两种读法：同一条记录读一次，判据不同 ——
    def load_run_state(self, run_id: str) -> RunState | None:
        """读回完整的运行态：先过公共部分的解析、再按本格式解析整份记录（判据在 `serialize.full_run_state`），已结束的 run 也一样。
        要显示或用到整份运行态的调用方用它（`status`、`explain`、组装 run 的结果与报告、前台得知 run 已结束之后的说明）；要先判断 run
        是否已结束的调用方用 `load_run_state_unless_finished`。不存在返回 None；读到了内容而解析不了即抛出
        （`serialize.UNREADABLE_RECORD_ERRORS` 的口径；公共部分读不出时抛它的 `serialize.CommonPartUnreadable`，其余部分解析得了也一样），
        读取本身的失败照常抛出。"""
        ...

    def load_run_state_unless_finished(self, run_id: str) -> RunStateRead | None:
        """读一次运行态：先按公共部分读 run 级状态，已是终态即已结束、不解析其余部分；未结束的才按本格式完整解析，与 `load_run_state`
        同一处解析（判据在 `serialize.run_state_read`，结果的三种形态见 `RunStateRead`）。只对未结束的 run 动作、或只问 run 是否已结束的
        调用方用它：给出 run 标识的处置（`settle.settle_run`）按它判断已结束、读不出与往下判定，结束写没有写成之后的重读、推进器每一轮的
        第一次读、前台重试之前与收尾时的读同样按它判断已结束（ADR 0054 决策六末条、决策八「处置的次序」：run 是否结束只看 run 级状态，
        已是终态的不算读不出）。内容解析不了不抛出，以结果表示；不存在返回 None；读取本身的失败照常抛出。

        与 `load_run_state` 的分别：run 级状态已是终态而其余部分解析不了的记录，这里读作已结束，`load_run_state` 抛出；要显示完整运行态
        的调用方因而照旧按读不出说明。"""
        ...
    # —— 提交记录的头（ADR 0037 决策 7）：run 记录格式版本、写出版本与运行期限，一次读出（`DefinitionHeader`）。status / explain 在读
    #    任何别的东西之前先核记录格式版本，不带 --wait 的 status 再用期限给期限提示（ADR 0041 决策七「人读形态」）。不读整份 definition
    #    （云端整读另要取产物桶里的 jobs 对象，多一次 S3 请求与一份权限）。run 不存在返回 None；缺记录格式版本读作 0（1.5 之前写出、
    #    没有这个号的记录）；读到了内容而解析不了（本机的编码不对、不是 JSON 对象）或记录格式版本不是整数抛 DefinitionContractError；
    #    写出版本原样返回、类型不核；期限的取法见 `DefinitionHeader`。读取本身的失败照常抛出。——
    def peek_definition_header(self, run_id: str) -> DefinitionHeader | None: ...

    # —— 列举（ADR 0041 决策七「core 端口」）：`list-runs` 用，只读 ——
    def list_runs(self, statuses: Sequence[Status], *, limit: int | None) -> list[RunListing]:
        """列出经这些状态找到的 run，每项带读回的**当前** run 级状态与运行态、提交记录头部与运行期限，记录格式与本机相同、读得出的行另带
        detached 标记（`RunListing.detached`），按 run_id 降序、run_id 不重复。运行期限与头部同在提交记录里、同一次读出，只对记录格式与
        本机相同的 run 读（`serialize.listing_deadline`）。
        每一行先按运行态的公共部分读出 run 级状态（`RunListing.status`），再按头里的记录格式解析：与本机相同的按本格式完整解析，头读不到
        或记录格式不同的只经公共部分读（两端共用 `serialize.listing_row`）。下面说的「读回的状态」都指 run 级状态这一项。

        - **找**：云端按状态分组查索引：所请求的非终态共用一个分组、只查一次，所请求的终态各查同名的分组；本机没有索引，逐个 run
          目录读回后按读回的状态归入。`limit` 为正整数时每个状态取按 run_id 降序的前 `limit` 条可读的 run（云端在分组里补读到
          凑满或分组读完为止；非终态共用分组时按读回的状态分别计各状态的名额），为 None 时不截断。
        - **不按状态复筛**：返回的是读回时的状态，可能已不在 `statuses` 里（找到之后、读回之前换了状态，或云端索引尚未跟上），
          按所请求状态过滤是调用方的事。复筛会让两次调用之间换状态的 run 在两份结果里都被筛掉。**例外适用于经非终态分组找到的行**：读回为
          未被请求的非终态的行不列出（如只请求 pending 时读回为 running 的行）；读回已到终态的行照常列出、不计入非终态的名额。
          同一个 run 也经所请求的终态分组找到时，仍按终态分组不复筛的规则列出。本机本来就按读回的状态归入，两端规则相同。
        - **显示不了的行**（`RunListing.state` 为 None 而 `status` 有值：按本格式解析不了，或清单要显示的字段读不出）按它的 run 级状态
          归入、成员与可读的行同一条规则，不占 `limit` 的名额；所属状态凑满 `limit` 条可读的 run 之前遇到的才列出。
        - **run 级状态读不出的行**（`status` 为 None，公共部分读不出）没有状态可归，不参与归入与截取、不占名额，找到即列出。两端找到它
          的途径不同（方式固有的差别）：本机逐目录读，每次列举都读到；云端经状态分组查，只在它被归入的分组被查到、并且在凑满名额之前
          读到时才遇到（ADR 0041 决策七「不合约定的记录」④）。
        - **一致性**：云端行内容强一致（读回走强一致读），成员资格最终一致（索引只有最终一致读）：刚收尾的 run 可能短暂仍在
          非终态的分组、刚建的 run 可能短暂不在任何分组；读回时 run 已不在（运行态缺失）的行跳过。
        - **访问失败照常抛出**（本机目录不可读、云端权限 / 网络 / 索引缺失、批量读回重试耗尽），不给出缺行的清单。本机报告落点
          目录不存在时返回空列表。

        端口不认后端、不承载默认清单的口径（列哪些状态、终态取几条、两次调用怎么合并都在调用方）。
        """
        ...

    # —— 认领与投影（认领由前台执行者与后台推进共用，后台推进跨进程/跨实例并发调用）——
    # 返回是否写成，调用方（前台的落库服务、后台的 reconciler）据此决定要不要起 worker。
    def try_claim_job(self, run_id: str, scope_id: str, *, claimed_at: str | None = None) -> bool:
        """认领：仅当该 job 当前是 PENDING 且 run 未收尾才置 RUNNING，成功返回 True（机制四）。

        多个 reconciler 实例并发认领同一 pending job，只有一个 CAS 成功（返回 True）去真 RunTask/spawn，
        其余返回 False 跳过——严格 max_concurrency 的并发闸（不靠进程内线程池）。job 不存在/已非 pending/run 已收尾
        （run 级为终态）→ False，三种原因不区分。
        同一条条件写把 run 级置 RUNNING（ADR 0034 机制三「run 级状态只进不退」条①）：认领成功后 run 级即为 RUNNING；
        run 已收尾后不再接受新认领，此前已成功的认领不由此撤销。HWM 不变。
        认领成功时同一次写把认领计数加一（ADR 0034 机制三「run 级状态只进不退」条①）；认领失败不改它。
        云端实现的条件写在 job 条目里写下这次认领随机生成的认领标记；这次写的第一次请求已在服务端生效、响应没有回来，SDK 的重发被
        它写下的内容挡下时，凭随错误带回的条目里的标记认出这是这一次自己写成的、返回 True，调用方照常起 task（判据见
        `DynamoDBRunStore.try_claim_job`，ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）。标记是云端运行存储自己的属性，
        不进 JobState、不在本接口的参数里。本机在文件锁内一次读改写，没有这一情形。

        claimed_at（ISO 串，调用方注入时钟）：CAS 成功时随写 JobState.claimed_at——job timeout 的起算点
        （本机后台推进进程的截止时刻检查 / cloud tick 防御性超时扫 / status 显示时长）。
        """
        ...

    def project_state(self, run_id: str, state: RunState) -> bool:
        """投影写：把事件推演出的进度写进运行态，以 HWM 为条件（机制三①），写成返回 True。

        - **条件**：state.high_water_mark 不小于库中的 HWM、且库中 run 未结束才写，否则返回 False：读到更少事件（HWM 更小）的 stale
          实例的写被挡下，不把已推进的态覆盖回旧态。state.high_water_mark 为 None 按 0 处理，守卫与落库都用 0（最弱守卫：库中 HWM
          大于 0 时必被挡），后台推进恒带 HWM，不该走到这里。
        - **job 态不越过 running、不写 job 终态**：投影里已有结果的 job 写成 running，它的终态由终态写（commit_job_states）记下。
          各 job 态与库中现态按生命周期序逐 job 单调合并（机制三②）：库中已是终态或比投影更推进的 job 不变，不在运行态里的 job 不写
          （不臆造 job）。写入的只有 HWM、各 job 态与按下一条写的 run 状态；state 上的 run 级 status、started_at、ended_at、message、
          认领计数不用，库中值原样保留。
        - **run 状态**（ADR 0034 机制三「投影写的 run 状态按 0031 决定三的取法给出」一段与「② 的 job 级半边落地形态」一段，取法见
          ADR 0031 决定三）：这次写把某个 job 写成 running 时，run 状态随之写成 running；没有 job 被写成 running 时（零个 job、投影里
          全部 pending、投影里已离开 pending 的 job 在库中都已是终态）不写 run 状态、库中值原样保留。投影写下的 run 状态因而只会是
          running，认领写下的 running 也不被拿着旧 baseline 的全 pending 投影改回 pending。
        """
        ...


class ResultStore(Protocol):
    """数据面：由执行结果结束的 job 的判定明细，对 scenario、step 与归因负责（ADR 0016「留口子：核心注入接口」ResultStore 条）。

    每次保存一份、带写入方给出的标识（`named_details.new_result_id`），同一个 job 可以有多份、互不覆盖；用哪一份由运行态里这个 job
    的终态点名（`JobState.result_id`，ADR 0030 决定三「点名」条）。读者先读运行态、再按被点名的标识取那一份
    （`named_details.load_named_details`）；端口不提供列举：列举入口一旦在端口上，生产 code 就能绕过点名去读没被采用的明细，没被点名
    的明细不读、不列、不清理。job 与 run 的状态不取自这里，以运行态为准（ADR 0030 决定三「状态的权威是运行态」条）。

    adapter：本机 `LocalResultStore`（`<root>/<run_id>/jobs/<标识>.json`），云端 `S3ResultStore`（`<prefix><run_id>/jobs/<标识>.json`）；
    本机推进器的组合根在本机 adapter 外面套保存失败的退避重试（`RetryingResultStore`）。
    """

    def save_job_result(self, run_id: str, result_id: str, job: JobResult) -> None:
        """存下带这个标识的一份明细，原子写：读者要么读不到，要么读到完整的一份。同一个标识再存一次即覆盖（只发生在同一次保存的
        重试上，内容相同）。不带条件。"""
        ...

    def load_job_result(self, run_id: str, result_id: str) -> JobResult | None:
        """按标识取那一份；这个标识下没有明细时返回 None。别的读取失败（权限、网络）照常抛出。"""
        ...


class ReportStore(Protocol):
    """归集报告产物为一份**派生只读导航视图**（RunReport，ADR 0027）：manifest.json + index.html。

    纯派生：从记录（运行态加被点名的判定明细）组装出 RunResult 再生成，**永不作 CI 判定源**（状态的权威是运行态，ADR 0030 决定三）。
    run 与各 job 的状态、说明取 RunResult 里的运行态；有判定明细的 job 另读 report_refs + 各级标识（scope_id/scenario_id/step
    index）与 status/时长/成本 + job 级 engine/session_id + job/step 级 error_type·message（失败原因原文；step 级 message 见 ADR 0042
    决策三）+ step 级 votes/shortcircuited 渲染「人看」视图，由结束写结束的 job 只有状态与说明；
    不拿产物内容、不按 kind 分支（不透明搬运，ADR 0027）。
    """

    def write(self, run_id: str, result: RunResult, *, created_at: str = "") -> ResourceUri:
        """从组装好的 RunResult 归集出 <report_root>/<run_id>/{manifest.json, index.html}，返回 index.html 的 ResourceUri。

        返回 ResourceUri 而非 Path：本地 adapter 回 file://…/index.html，S3 adapter 回 s3://…/index.html
        ——同一签名容两种落点，消费端（cli/WebUI）只当 URI 用（不 stat/open）。这统一了 ReportRef.ref 与
        本方法返回值的语义：都是「带 scheme 的资源指针」（ADR 0027）。

        created_at: 组合根生成的时间戳字符串（core 不取时钟；进 manifest 信封）。

        index.html 的导航链接（href）指向产物原位、不拷贝产物：local adapter 把 run 树内的 file:// 产物
        相对化（目录可整体搬走、链接不断），树外的给 resolve() 之后编码的 file:// 绝对地址，带 scheme 的 href 等于 ref；S3 adapter
        的 href 等于 ref。以 file:// 开头或不带 scheme、却取不回本机绝对路径的 ref 生成不了链接，两个 adapter 都把 href 写成 null、
        入口页按文本显示这条引用。href 是 core 自算的导航链接、不受不透明铁律约束；ref 永远原样保留（铁律圈的是 ref，ADR 0027）。（产物拷贝式
        materialize 已否决。）
        """
        ...


# ============================================================================
# 探活（ADR 0030 决定七）：本机 store 的一个小接口，不在三个 store 端口上
# ============================================================================


class Preflight(Protocol):
    """探活：建 run 之前探一次 store 的后端是否可用（ADR 0030 决定七）。

    唯一的调用方是 `persist.RunPersistence.begin`（create_run 之前），它只由本机组合根装配（前台 `run`）。实现它的是本机三个 adapter
    （no-op：本地文件后端没有「表或桶不存在」的问题，目录随写随建）与本机判定存储外面的退避重试（`RetryingResultStore`，原样转交给
    被包住的那一个）。云端 adapter 只实现三个端口本身、不实现它：云端后端只有 `submit`，它在建 run 之前另做资源检查，不经 Store
    （`gherkai_runtime.compose.preflight_cloud_resources`，ADR 0033 preflight 节）。探活放在端口上时，云端 adapter 有一个明知不满足的
    方法，接口就不诚实。
    """

    def preflight(self) -> None: ...


# `RunPersistence` 要的三种 store：端口加探活。Python 的类型标注没有交集的写法，以继承两者的协议写出；它们不增加任何方法。


class RunStoreWithPreflight(RunStore, Preflight, Protocol):
    """`RunStore` 端口加 `Preflight`：本机的 `LocalRunStore`（`RunPersistence` 的 run_store）。"""


class ResultStoreWithPreflight(ResultStore, Preflight, Protocol):
    """`ResultStore` 端口加 `Preflight`：本机判定存储（`RunPersistence` 的 result_store，本机组合根给的是套了退避重试的那一个）。"""


class ReportStoreWithPreflight(ReportStore, Preflight, Protocol):
    """`ReportStore` 端口加 `Preflight`：本机的 `LocalReportStore`（`RunPersistence` 的 report_store）。"""

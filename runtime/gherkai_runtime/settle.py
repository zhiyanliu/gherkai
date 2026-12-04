"""run 处置（ADR 0054 决策六到八）：判定与动作只在这里，等待中的 `status --wait`、`settle-runs` 与云端的后端到期结束（推进 Lambda
在期限加 300 秒那一次定时触发里做的处置，ADR 0054 决策九第 1 条）三方都调它，各方不另写判定。处置目标按后端装配：本机是
`local_target`，云端是 `cloud_target`。

- **一次处置**（`settle_run`）按 ADR 0054 决策八「处置的次序」依次做：读一次提交记录（run 记录格式版本与本机不同即给出
  `other_version`；读得出的记下期限，读不出的即期限读不出）；读一次运行态，不碰锁（`RunStore.load_run_state_unless_finished`：先按
  公共部分读出的 run 级状态判断，已是终态即已结束、不解析其余部分；读不出即给出结果）；本机以只读方式打开 run 目录、对这次打开做边界
  检查、不阻塞地试拿（`LocalRunDirs.probe_run_dir`）；判定（`decide`），取一次墙钟，结束时刻用同一个读数；结束写；写成之后生成报告；
  最后关闭描述符，锁随之放开，所以锁持有到报告生成之后。云端没有打开、边界检查与试拿三步（`SettleTarget.run_dirs` 为 None）。
- **只有结束写改记录**：它自带 run 未结束的条件，前面各步之间别的一方插进来的变化都由它裁定，不在锁内重读运行态（ADR 0054「被拒
  方案」）；`dry_run` 只判定、不写，拿到的锁随即放开。
- **「不存在」即这个名字下已没有 run**（`RunGone`）：读运行态读到不存在，或之后打开 run 目录、结束写时这个名字下已没有目录或文件。
- **读写记录失败**（`RecordAccessFailed`）：读写本身的错误（本机的 OSError；云端的 AWS 错误、写入竞争的重读次数用尽、取 jobs 对象
  失败、列举没有读完）不是一种 reason，包成这一种带结构化类别的失败交给调用方（ADR 0054 决策三「结果的判读」、决策八「读写记录失败的
  类别」）。归类只在 `record_access_failure` 一处，两个入口与后端到期结束按类别选说明、不解析文字。读提交记录本身失败只在要处置时作数：
  照常读运行态，run 已结束（同样按 run 级状态）即 `already_finished`（`settle_run`）。
- **报告**：写成的一方按被处置的那个 run 标识生成（`reconcile.generate_report_from_record`，复制出来的 run 目录里它与提交记录里的
  标识不同，ADR 0054 决策七「报告」）；提交记录读不出的 run 没有报告。生成的失败隔离在这里，结果里带「报告是否生成」与没有生成的原因
  （类别与说明分开），不记日志：命令行一侧的两个入口在使用者的终端上说明、不把回溯打到终端（ADR 0039），后端到期结束把类别记进
  推进 Lambda 的日志。
- **不给 run 标识时处理哪些 run**：`unfinished_run_ids` 列出要处置的 run 与次序（范围按列举读回的 run 级状态定：未结束的与 run 级
  状态读不出的在其中，已是终态的不在；云端的列举要用 `cloud_target(listing=True)` 装配的目标，它先过索引就绪检查）。逐个处置与逐个清理暂存目录（`LocalRunDirs` 的
  `staging_names` 与 `sweep_staging_dir`，协议在 core 的 `run_dir.sweep_staging_dir`）的循环在命令行一侧：每一项之前看一次中断的
  标志，已处理的部分与列举出的 run 由命令自己记下（ADR 0016「run 处置」一句与紧邻的被拒方案）。

判定只看状态值与结构化字段（锁的结果、期限是否读得出、边界检查的结论），结果里的说明片段只供入口拼说明。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Protocol

from gherkai_core.adapters.run_store import run_dir
from gherkai_core.errors import NamedDetailMissing, UnsupportedDefinitionSchema
from gherkai_core.model import TERMINAL_STATUSES, RunMeta, RunStateRead, Status
from gherkai_core.ports import ReportStore, ResultStore, RunStore
from gherkai_core.reconcile import generate_report_from_record
from gherkai_core import run_deadline
from gherkai_core.run_deadline import deadline_of, past_overdue
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import UNREADABLE_RECORD_ERRORS, instant_to_iso
from gherkai_runtime import compose


def overdue_phrase() -> str:
    """可以按期限把 run 记为已结束的时刻的说法：「允许运行的时间之后再过 N 分钟」，N 由 `run_deadline.OVERDUE_MARGIN_S` 换算。处置原因的
    说明、`settle-runs` 与 `status --wait` 两个命令的帮助，以及本机后台推进进程写不进结束状态时的日志都用这一种说法（ADR 0054 决策八
    「settle-runs」一条）：期限之后、期限加这段时长之前的 run 已超过允许运行的时间，还不能按期限处置，所以不说成允许运行的时间本身。
    余量在调用时从 core 的那一处读，不在导入时取一份副本。"""
    return f"允许运行的时间之后再过 {run_deadline.OVERDUE_MARGIN_S / 60:g} 分钟"


class Reason(str, Enum):
    """处置结果的原因，取第一条成立的（ADR 0054 决策八「settle-runs」一条），值即 `settle-runs --json` 里 `runs[].reason` 的取值。
    次序即定义的次序。"""

    OTHER_VERSION = "other_version"                     # 提交记录由别的格式写出（记录格式版本与本机不同）：本机的 gherkai 不处置它
    UNREADABLE = "unreadable"                           # 运行态读不出（读运行态时公共部分读不出或未结束而其余部分解析不了，或结束写读到的解析不了）：无从做条件写
    ALREADY_FINISHED = "already_finished"               # 已结束（run 级状态已是终态），含结束写被别处抢先
    UNSUPPORTED_FILESYSTEM = "unsupported_filesystem"   # run 目录不过边界检查：没有试拿
    ADVANCER_EXITED = "advancer_exited"                 # 锁拿到了：管它的进程已不在
    PAST_DEADLINE = "past_deadline"                     # 已过运行期限加 300 秒
    LOCK_HELD = "lock_held"                             # 锁被持有（未必是推进器，另一个处置方也持有它）
    UNDETERMINED = "undetermined"                       # 锁不可用、或期限读不出（云端），期限一条也不成立
    WITHIN_DEADLINE = "within_deadline"                 # 云端：期限读得出、还没有过期限加 300 秒


class Outcome(str, Enum):
    """处置结果，值即 `settle-runs --json` 里 `runs[].outcome` 的取值。"""

    SETTLED = "settled"             # 这一次的结束写写成
    WOULD_SETTLE = "would_settle"   # dry_run：条件成立，没有写
    SKIPPED = "skipped"


class DefinitionRead(Enum):
    """读提交记录的结果。判定只看由它得出的期限是否读得出，以及是不是 OTHER_VERSION。"""

    READABLE = "readable"
    MISSING = "missing"               # 提交记录不存在
    OTHER_VERSION = "other_version"   # 头读得出、其中的 run 记录格式版本与本机不同
    MALFORMED = "malformed"           # 内容不是 JSON 对象、定义违约（含 deadline_at 缺失或不合法）
    ACCESS_FAILED = "access_failed"   # 读取本身失败：只出现在已结束的 run 的结果里（见 `settle_run`），未结束的抛 RecordAccessFailed


class ReportMissing(str, Enum):
    """处置写成之后报告没有生成的原因类别。说明另在 `ReportNotWritten.detail`。"""

    DEFINITION_UNREADABLE = "definition_unreadable"   # 提交记录读不出：报告按运行定义逐个列出 job，组装不出
    DETAIL_MISSING = "detail_missing"                 # 运行态点名的判定明细读不到
    RECORD_UNREADABLE = "record_unreadable"           # 记录读到了而解析不了，或运行态与运行定义对不上
    ACCESS_FAILED = "access_failed"                   # 读写报告目录里的文件失败（含 run 目录在结束写之后被删去）
    OTHER = "other"                                   # 别的异常


_SETTLE_ROUTES = {
    # 处置的两个 reason 对应结束写说明表里的两行（ADR 0031 决定三「结束写」小节）；两个条件同时成立时 decide 已取锁那一行
    Reason.ADVANCER_EXITED: "settle-advancer-exited",
    Reason.PAST_DEADLINE: "settle-past-deadline",
}

# 提交记录读不出时报告没有生成的说明片段（产品语言，入口拼进「报告没有生成：…」）
_DEFINITION_UNREADABLE_DETAIL = {
    DefinitionRead.MISSING: "这个 run 的提交记录不存在，报告要按提交记录列出各个 job",
    DefinitionRead.MALFORMED: "这个 run 的提交记录不完整或形态不对，报告要按提交记录列出各个 job",
}


class RunGone(LookupError):
    """这个名字下已没有 run：读运行态读到不存在（含标识不合名字规则），或之后打开 run 目录、结束写时这个名字下已没有目录或文件
    （ADR 0054 决策八「处置的次序」）。`run_id` 是被处置的标识。"""

    def __init__(self, run_id: str) -> None:
        super().__init__(run_id)
        self.run_id = run_id


class RecordFailure(str, Enum):
    """读写记录失败的类别（ADR 0054 决策八「读写记录失败的类别」）：入口按它与后端选「怎么办」那一句。"""

    CREDENTIALS = "credentials"                 # 凭证与权限：AWS 的拒绝访问一类、凭证无效或过期、找不到凭证；本机的 PermissionError
    CONTENDED = "contended"                     # 写入竞争：条件写重读再算的次数用尽
    THROTTLED = "throttled"                     # 限流
    LISTING_INCOMPLETE = "listing_incomplete"   # 列举没有读完（批量读回重试耗尽）
    RESOURCE_MISSING = "resource_missing"       # 表或索引不存在
    OTHER = "other"                             # 其余：网络不可达、超时与别的错误，本机其余的 OSError


class RecordAccessFailed(Exception):
    """处置或列举时读写记录本身失败（ADR 0054 决策八「读写记录失败的类别」）。原异常在 `error` 与 `__cause__` 里。

    - `category`：类别（`RecordFailure`）。
    - `jobs_object_unavailable`：失败出在读整份运行定义时取 jobs 对象的那一次读，且得到的是拒绝访问或「键不存在」（两者都归凭证与权限，
      说明在那一句之后补半句：权限无误时，可能是这个 run 的提交记录已不完整）。取 jobs 对象时的别的错误不带这一项。
    - `write_uncertain`：失败出在结束写这一步（`_end`，含写不成之后分辨原因的那一次重读），写成与否不确定（结束写是原子写，要么整条
      写成、要么没有改动）；不分类别与后端，不看最后抛出的异常带不带响应：AWS SDK 会自动重发，最后一次尝试的结果不代表此前每一次的
      结果，按异常的种类细分，每一种都要另证（ADR 0054 决策八「读写记录失败的类别」）。失败出在此前各步（都只读）时为假，这个 run 没有
      被本次处置改动。
    - `run_id`：出错的 run，列举时为 None。

    说明由入口按这几项选句，判断不看说明文字。"""

    def __init__(self, category: RecordFailure, error: BaseException, *, run_id: str | None = None,
                 jobs_object_unavailable: bool = False, write_uncertain: bool = False) -> None:
        super().__init__(str(error))
        self.category = category
        self.error = error
        self.run_id = run_id
        self.jobs_object_unavailable = jobs_object_unavailable
        self.write_uncertain = write_uncertain


# AWS 错误码到类别（ADR 0054 决策八「读写记录失败的类别」）：处置读写的是 runs 表（DynamoDB）与产物桶（S3），两个服务对同一情形
# 给的错误码不同，这里两边都收
_CREDENTIAL_CODES = frozenset({
    "AccessDenied", "AccessDeniedException", "UnrecognizedClientException", "UnrecognizedClient", "ExpiredToken",
    "ExpiredTokenException", "InvalidAccessKeyId", "InvalidClientTokenId", "InvalidToken", "SignatureDoesNotMatch",
    "InvalidSignatureException", "MissingAuthenticationToken", "MissingAuthenticationTokenException",
    "IncompleteSignatureException", "TokenRefreshRequired",
})
_THROTTLING_CODES = frozenset({
    "ThrottlingException", "ProvisionedThroughputExceededException", "RequestLimitExceeded", "SlowDown",
})
_RESOURCE_MISSING_CODES = frozenset({"ResourceNotFoundException"})


def _aws_category(error: BaseException) -> RecordFailure | None:
    """AWS 错误的类别；不是 botocore 的异常返回 None。收到了响应的按错误码分；没有收到响应的里，凭证一类（找不到凭证、取凭证失败）归
    凭证与权限，其余（网络、超时）归其余。"""
    if not compose.is_botocore_error(error):
        return None
    from botocore import exceptions as bx

    response = getattr(error, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code in _CREDENTIAL_CODES:
            return RecordFailure.CREDENTIALS
        if code in _THROTTLING_CODES:
            return RecordFailure.THROTTLED
        if code in _RESOURCE_MISSING_CODES:
            return RecordFailure.RESOURCE_MISSING
        return RecordFailure.OTHER
    credential_errors = tuple(getattr(bx, name) for name in (
        "NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError", "NoAuthTokenError",
        "TokenRetrievalError", "SSOTokenLoadError", "UnauthorizedSSOTokenError") if hasattr(bx, name))
    if isinstance(error, credential_errors):
        return RecordFailure.CREDENTIALS
    return RecordFailure.OTHER


def record_access_failure(error: BaseException, *, run_id: str | None = None,
                          ending: bool = False) -> RecordAccessFailed | None:
    """把读写记录本身的错误包成 `RecordAccessFailed`；不是这类错误（内容解析不了、装配错误等）返回 None，调用方按原来的口径处理。

    `ending` 为真表示错误出在结束写这一步，这一项原样成为写成与否不确定（`RecordAccessFailed.write_uncertain`），不随类别变。「不存在」
    不经这里：调用方先按这个名字下已没有 run 处理（`RunGone`）。命令行一侧对报告目录本身的读（边界检查、列出暂存目录）同样经这里归类。"""
    classified = _classify(error)
    if classified is None:
        return None
    category, jobs_object_unavailable = classified
    return RecordAccessFailed(category, error, run_id=run_id, jobs_object_unavailable=jobs_object_unavailable,
                              write_uncertain=ending)


def _classify(error: BaseException) -> tuple[RecordFailure, bool] | None:
    """读写记录本身的错误的类别与「jobs 对象取不到」这一项；不是这类错误返回 None。"""
    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete, RunStateWriteContended
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectFailure, JobsObjectUnreadable

    category = _aws_category(error)  # 先于 OSError：botocore 里没有收到响应的几种（读超时、连不上）同时是 OSError 的子类
    if category is not None:
        return category, False
    if isinstance(error, PermissionError):
        return RecordFailure.CREDENTIALS, False
    if isinstance(error, OSError):
        return RecordFailure.OTHER, False
    if isinstance(error, RunStateWriteContended):
        return RecordFailure.CONTENDED, False
    if isinstance(error, RunListingIncomplete):
        return RecordFailure.LISTING_INCOMPLETE, False
    if isinstance(error, JobsObjectUnreadable):
        # 拒绝访问与「键不存在」都归凭证与权限、补半句（「键不存在」不当作这个名字下已没有 run）；别的错误按原异常归类
        if error.failure in (JobsObjectFailure.MISSING, JobsObjectFailure.ACCESS_DENIED):
            return RecordFailure.CREDENTIALS, True
        cause = error.__cause__
        return (_aws_category(cause) if cause is not None else None) or RecordFailure.OTHER, False
    return None


def _wrapped(error: BaseException, *, run_id: str, ending: bool = False) -> None:
    """读写记录本身的错误即抛 `RecordAccessFailed`（原异常为 `__cause__`）；别的错误不处理，由调用方接着判断。"""
    failure = record_access_failure(error, run_id=run_id, ending=ending)
    if failure is not None:
        raise failure from error


class LocalRunDirs(Protocol):
    """本机 run 目录的专属入口（`LocalRunStore` 上、不在 RunStore 端口上，ADR 0030 决定四）：试拿生命期锁与清理暂存目录。"""

    def probe_run_dir(self, run_id: str) -> AbstractContextManager[run_dir.RunDirProbe]: ...

    def staging_names(self) -> list[str]: ...

    def sweep_staging_dir(self, name: str, *, dry_run: bool) -> run_dir.StagingSweep | None: ...


@dataclass(frozen=True)
class SettleTarget:
    """处置要用的各部分。`run_dirs`：本机是 run_store 本身（`LocalRunStore`），云端没有锁也没有暂存目录，为 None。"""

    run_store: RunStore
    result_store: ResultStore
    report_store: ReportStore
    run_dirs: LocalRunDirs | None


def local_target(report_root: str | Path) -> SettleTarget:
    """本机报告目录上的处置目标：`compose.build_local_stores` 装配的三个存储，不带锁的持有者（处置方不建 run）。report_root 是入口
    解析并检查过的那个路径。"""
    run_store, result_store, report_store, _artifacts = compose.build_local_stores(report_dir=report_root)
    return SettleTarget(run_store=run_store, result_store=result_store, report_store=report_store, run_dirs=run_store)


def cloud_target(*, table: str, bucket: str, report_dir: str, region: str | None = None, profile: str | None = None,
                 ddb_table=None, s3=None, listing: bool = False) -> SettleTarget:
    """云端后端上的处置目标：`compose.build_cloud_stores` 装配的三个存储，没有锁与暂存目录（`run_dirs` 为 None，ADR 0054 决策八「处置
    的次序」：云端没有打开、边界检查与试拿三步）。

    RunStore 带 jobs 对象的存取：判定读整份运行定义（ADR 0054 决策六），漏装时对每个 run 都报装配缺失。判定存储与报告存储在产物桶里
    `report_dir` 这个报告前缀之下，处置写成之后的报告写在这里。推进 Lambda 的后端到期结束传它自己的 `REPORT_DIR` 与已建的句柄
    （`ddb_table`、`s3`，句柄都注入时 region 与 profile 不起作用）；命令行一侧的云端处置传 `--report-dir` 与定位参数。

    `listing` 为真时目标还能列举 run（不给 run 标识的 `settle-runs`）：装配时先过与 `list-runs` 相同的索引就绪检查（ADR 0054 决策八
    「settle-runs」一条），不就绪抛 `compose.RunListIndexUnavailable`，DescribeTable 的 AWS 错误原样抛出。其余调用方不列举、不做这项检查。"""
    run_store, result_store, report_store = compose.build_cloud_stores(
        table=table, bucket=bucket, prefix=report_dir, region=region, profile=profile, ddb_table=ddb_table, s3=s3,
        listing=listing)
    return SettleTarget(run_store=run_store, result_store=result_store, report_store=report_store, run_dirs=None)


@dataclass(frozen=True)
class ReportNotWritten:
    """报告没有生成：`kind` 是类别，`detail` 是说明片段（产品语言，只供入口拼说明），`error` 是原异常（提交记录不存在时为 None）。"""

    kind: ReportMissing
    detail: str
    error: Exception | None = None


@dataclass(frozen=True)
class SettleResult:
    """一次处置的结果。判断只看 `outcome`、`reason` 与各结构化字段；说明由入口按它们选句。

    - `definition`：读提交记录的结果；`deadline` 在它为 READABLE 时是期限，否则为 None（期限读不出）；`definition_error` 是
      OTHER_VERSION（`UnsupportedDefinitionSchema`，带 found、supported、cli_version）与 MALFORMED 时读端的原异常，ACCESS_FAILED
      时是那次读写记录失败（`RecordAccessFailed`）。
    - `state_error`：UNREADABLE 时解析运行态的原异常（读运行态那一步或结束写没有写成之后那次重读的 `RunStateRead.error`，或结束写
      读到的）。
    - `boundary`：打开 run 目录之后对这次打开的边界检查（本机、走到这一步时）；UNSUPPORTED_FILESYSTEM 时据它说明文件系统类型或判断不了的原因。
    - `lock`、`lock_error`：试拿的结果与锁不可用时的原错误（本机、边界检查通过时）。
    - `report_written`：只在 SETTLED 时有值，报告是否生成；没有生成时 `report_missing` 带原因。
    """

    run_id: str
    outcome: Outcome
    reason: Reason
    definition: DefinitionRead
    deadline: datetime | None = None
    definition_error: Exception | None = None
    state_error: Exception | None = None
    boundary: run_dir.BoundaryCheck | None = None
    lock: run_dir.LockState | None = None
    lock_error: OSError | None = None
    report_written: bool | None = None
    report_missing: ReportNotWritten | None = None

    def __post_init__(self) -> None:
        # 参数形态的校验：报告的两项只在写成时出现、且互相对得上；不参与任何判定
        settled = self.outcome is Outcome.SETTLED
        if settled != (self.report_written is not None) or (self.report_written is False) != (self.report_missing is not None):
            raise ValueError(f"处置结果的报告字段与结果不相符：outcome={self.outcome}, report_written={self.report_written}, "
                             f"report_missing={self.report_missing}")


def decide(*, lock: run_dir.LockState | None, deadline: datetime | None, now: datetime) -> Reason:
    """由锁与期限决定的五个 reason（ADR 0054 决策六、八），按次序取第一条成立的：锁拿到了为 ADVANCER_EXITED；期限读得出且 now 严格
    晚于期限加 300 秒为 PAST_DEADLINE；锁被持有为 LOCK_HELD；锁不可用为 UNDETERMINED；lock 为 None（云端，没有锁）时期限读不出为
    UNDETERMINED、否则 WITHIN_DEADLINE。纯函数，now 由调用方读一次墙钟给出。"""
    if lock is run_dir.LockState.ACQUIRED:
        return Reason.ADVANCER_EXITED
    if deadline is not None and past_overdue(now, deadline):
        return Reason.PAST_DEADLINE
    if lock is run_dir.LockState.HELD:
        return Reason.LOCK_HELD
    if lock is run_dir.LockState.UNAVAILABLE or deadline is None:
        return Reason.UNDETERMINED
    return Reason.WITHIN_DEADLINE


def _read_definition(run_store: RunStore, run_id: str) -> tuple[DefinitionRead, RunMeta | None, Exception | None]:
    """读一次提交记录：(结果, 读得出时的运行定义, 读端的原异常)。记录格式版本与本机不同先于别的读不出判断：`UnsupportedDefinitionSchema` 也是
    「读不出」口径里的一类（ValueError 的子类）。读取本身的失败（含云端取 jobs 对象失败）抛 `RecordAccessFailed`，不算期限读不出
    （ADR 0054 决策六）：先于「内容不合法」判断，botocore 里继承 ValueError 的异常因此不会被当成定义违约。"""
    try:
        meta = run_store.load_run_meta(run_id)
    except UnsupportedDefinitionSchema as e:
        return DefinitionRead.OTHER_VERSION, None, e
    except Exception as e:
        _wrapped(e, run_id=run_id)
        if isinstance(e, UNREADABLE_RECORD_ERRORS):
            return DefinitionRead.MALFORMED, None, e
        raise
    if meta is None:
        return DefinitionRead.MISSING, None, None
    return DefinitionRead.READABLE, meta, None


def settle_run(target: SettleTarget, run_id: str, *, clock: Callable[[], datetime], dry_run: bool) -> SettleResult:
    """处置一个 run（次序见模块头）。这个名字下已没有 run 抛 `RunGone`；读写记录失败（含打开 run 目录时「不存在」之外的失败、云端取
    jobs 对象失败）抛 `RecordAccessFailed`：失败出在结束写这一步时写成与否不确定（`write_uncertain`），出在此前各步时这个 run 没有被
    本次处置改动（这些步只读）；之后生成报告的失败隔离在这里。其余情形都以 `SettleResult` 返回。

    读提交记录本身失败只在要处置时作数（`_finished_despite`）：照常读运行态，run 已结束即 ALREADY_FINISHED（definition 为
    ACCESS_FAILED），与读得出时同一结果；未结束才抛这个失败。已结束的 run 不处置，期限与运行定义都用不到；处置不因读不到用不到的记录而失败、
    说成没有把它记为已结束。入口随后怎样显示这个 run 照不带 `--wait` 的 `status` 的规则（ADR 0054 决策八「等待中的 status --wait」：
    run 已是终态时直接渲染），显示时自己要读的记录读不到，由显示那一步按它的规则报出。

    clock 是注入的墙钟（组合根传 `compose.now`），读两次：判定与结束时刻共用一个读数，报告的生成时刻另读一次。dry_run 给出判定那一刻
    的结果、不写；同一时刻不带它执行时，读运行态之后才结束的 run 由结束写得到 ALREADY_FINISHED，两者可能不同。"""
    try:
        definition, meta, definition_error = _read_definition(target.run_store, run_id)
    except RecordAccessFailed as failure:
        return _finished_despite(target.run_store, run_id, failure)
    if definition is DefinitionRead.OTHER_VERSION:
        return SettleResult(run_id, Outcome.SKIPPED, Reason.OTHER_VERSION, definition, definition_error=definition_error)
    deadline = None if meta is None else deadline_of(meta)
    read = {"definition": definition, "deadline": deadline, "definition_error": definition_error}

    state = _read_state(target.run_store, run_id)
    if state.finished:
        return SettleResult(run_id, Outcome.SKIPPED, Reason.ALREADY_FINISHED, **read)
    if state.unreadable:
        return SettleResult(run_id, Outcome.SKIPPED, Reason.UNREADABLE, state_error=state.error, **read)

    with ExitStack() as held:
        lock: run_dir.LockAttempt | None = None
        seen: dict = {}
        if target.run_dirs is not None:
            try:
                probe = held.enter_context(target.run_dirs.probe_run_dir(run_id))
            except run_dir.RunDirGone as e:
                raise RunGone(run_id) from e
            except OSError as e:  # 打开 run 目录时别的失败（ADR 0054 决策三「结果的判读」）
                _wrapped(e, run_id=run_id)
                raise
            seen["boundary"] = probe.boundary
            if probe.boundary.verdict is not run_dir.Boundary.INSIDE:
                return SettleResult(run_id, Outcome.SKIPPED, Reason.UNSUPPORTED_FILESYSTEM, **read, **seen)
            lock = probe.lock
            seen.update(lock=lock.state, lock_error=lock.error)
        now = clock()
        reason = decide(lock=None if lock is None else lock.state, deadline=deadline, now=now)
        if reason not in _SETTLE_ROUTES:
            return SettleResult(run_id, Outcome.SKIPPED, reason, **read, **seen)
        if dry_run:
            return SettleResult(run_id, Outcome.WOULD_SETTLE, reason, **read, **seen)
        ended = _end(target.run_store, run_id, reason, now=now)
        if ended is not None:
            return SettleResult(run_id, Outcome.SKIPPED, ended[0], state_error=ended[1], **read, **seen)
        missing = _generate_report(target, run_id, meta, definition, definition_error, clock=clock)
        return SettleResult(run_id, Outcome.SETTLED, reason, **read, **seen,
                            report_written=missing is None, report_missing=missing)


def _read_state(run_store: RunStore, run_id: str) -> RunStateRead:
    """处置读一次运行态（`RunStore.load_run_state_unless_finished`，ADR 0054 决策八「处置的次序」）：已结束、读不出与未结束而读得出由
    结果的结构化字段分出（已结束只看 run 级状态，其余部分解析得了解析不了都一样）。这个名字下已没有 run 抛 `RunGone`；读取本身的失败抛
    `RecordAccessFailed`；别的错误（装配错误之类）原样抛出。"""
    try:
        state = run_store.load_run_state_unless_finished(run_id)
    except Exception as e:
        _wrapped(e, run_id=run_id)
        raise
    if state is None:
        raise RunGone(run_id)
    return state


def _finished_despite(run_store: RunStore, run_id: str, failure: RecordAccessFailed) -> SettleResult:
    """读提交记录本身失败之后照常读运行态（读的次序与读法都与读得出时相同，`_read_state`）：run 已结束（按 run 级状态）返回
    ALREADY_FINISHED；这个名字下已没有 run 抛 `RunGone`；其余（未结束、运行态读不出、读运行态同样失败）抛这个失败：要处置时读不到
    运行定义即不处置，入口按读写记录失败说明（ADR 0054 决策六）。运行态读不出时不给 UNREADABLE：提交记录的头没有读到，分不出是不是
    别的格式写出的记录。读运行态时别的错误（装配错误之类）原样抛出。"""
    try:
        state = _read_state(run_store, run_id)
    except RecordAccessFailed:
        raise failure from failure.error
    if state.finished:
        return SettleResult(run_id, Outcome.SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.ACCESS_FAILED,
                            definition_error=failure)
    raise failure from failure.error


def _end(run_store: RunStore, run_id: str, reason: Reason, *, now: datetime) -> tuple[Reason, Exception | None] | None:
    """结束写。写成返回 None；没有写成返回 (UNREADABLE, 原异常) 或 (ALREADY_FINISHED, None)；这个名字下已没有 run 抛 `RunGone`。

    处置的两行结束执行中的 job，结束写只在 run 已结束或运行态不存在时写不成（`run_status.ending_applied`；已结束只看 run 级状态，
    其余部分解析得了解析不了都一样），所以写不成之后重读一次分出两者。重读与读运行态那一步是同一种读法
    （`RunStore.load_run_state_unless_finished`，run 是否结束只看 run 级状态）：重读到已结束即已结束（含被别处抢先）；重读到不存在即
    run 已不在；读不出给 UNREADABLE。重读到未结束而读得出说明结束写那一刻运行态不存在（终态不会变回未结束），现在这个名字下是另一个
    run，同样按原来那个已不在处理。

    云端条件写的响应丢失时，同样按已结束给出：本次的写其实已在服务端生效，SDK 重发时被写入序号的条件挡下，adapter 重读到终态、返回
    未写成，这里重读到的也是终态。这一方不生成报告，报告缺失是已接受的代价（ADR 0034 机制三「run 级状态只进不退」条④的「代价」：报告
    是派生产物），与推进器一侧取同一口径，不凭重读到的内容另认这次写是不是本方的。

    读写本身失败抛 `RecordAccessFailed`，都带上写成与否不确定：失败出在结束写这一步，写不成之后那一次重读也算在内（结束写已经发出）。"""
    try:
        if run_store.end_run(run_id, RUN_ENDINGS[_SETTLE_ROUTES[reason]], ended_at=instant_to_iso(now)):
            return None
    except (FileNotFoundError, NotADirectoryError) as e:
        raise RunGone(run_id) from e  # 写的中途这个名字下已没有目录或文件
    except Exception as e:
        _wrapped(e, run_id=run_id, ending=True)
        if isinstance(e, UNREADABLE_RECORD_ERRORS):
            return Reason.UNREADABLE, e  # 写的一方读到的运行态解析不了
        raise
    try:
        state = run_store.load_run_state_unless_finished(run_id)
    except Exception as e:
        _wrapped(e, run_id=run_id, ending=True)
        raise
    if state is not None and state.finished:
        return Reason.ALREADY_FINISHED, None
    if state is not None and state.unreadable:
        return Reason.UNREADABLE, state.error
    raise RunGone(run_id)


def _generate_report(target: SettleTarget, run_id: str, meta: RunMeta | None, definition: DefinitionRead,
                     definition_error: Exception | None, *, clock: Callable[[], datetime]) -> ReportNotWritten | None:
    """写成之后按被处置的 run 标识生成报告；生成了返回 None，没有生成返回原因。失败隔离在这里，不记日志、不抛出：报告是派生视图，
    处置已经写成（ADR 0054 决策七「报告」）。

    原因按实际得到的错误给出：云端读写判定明细与报告时的 AWS 错误（没有桶的列举权限时，取一个不存在的键得到的是拒绝访问）记为读写
    失败并带上原错误，与 `explain` 对同一情形的说法相同；推进 Lambda 上有列举权限，同一情形经读端得到「键不存在」，记为明细缺失。"""
    if meta is None:
        return ReportNotWritten(ReportMissing.DEFINITION_UNREADABLE, _DEFINITION_UNREADABLE_DETAIL[definition], definition_error)
    try:
        generate_report_from_record(run_id, meta, target.run_store, target.result_store, target.report_store,
                                    created_at=instant_to_iso(clock()))
    except NamedDetailMissing as e:
        return ReportNotWritten(ReportMissing.DETAIL_MISSING, str(e), e)
    except Exception as e:  # 派生视图的失败不改变处置已写成这一结果
        if compose.is_botocore_error(e):  # 先于「内容解析不了」：botocore 里有继承 ValueError 的异常
            return ReportNotWritten(ReportMissing.ACCESS_FAILED,
                                    f"读写这个 run 的判定明细或报告失败，需要产物桶里这些对象的读写权限：{e}", e)
        if isinstance(e, UNREADABLE_RECORD_ERRORS):
            return ReportNotWritten(ReportMissing.RECORD_UNREADABLE, f"这个 run 的记录读不出：{e}", e)
        if isinstance(e, OSError):
            return ReportNotWritten(ReportMissing.ACCESS_FAILED, f"读写这个 run 的记录或报告失败：{e}", e)
        return ReportNotWritten(ReportMissing.OTHER, f"生成报告时出错：{e}", e)
    return None


# ---- 不给 run 标识时：处理哪些 run ----


def unfinished_run_ids(target: SettleTarget) -> list[str]:
    """不给 run 标识时要处置的 run，按 run 标识降序（ADR 0054 决策八「settle-runs」一条）：按未结束的状态（pending、running）经
    `RunStore.list_runs` 列举，范围按列举项读回的 run 级状态（`RunListing.status`，公共部分解析读出）定。未结束的在范围之内，显示不了
    的也在（处置给出它的结果，如 `other_version` 或 `unreadable`）；已是终态的不在，其余部分解析得了解析不了都一样（已结束的 run 没有
    可处置的）：云端的状态分组索引是最终一致的，滞后时列出、读回已结束的不列（本机按读回的状态归类，本来就不列出），两个后端同一条规则。
    run 级状态读不出的行没有状态可归，列举途中读到的同样在范围之内；本机每次列举都读到它们，云端只找得到 `live` 分组里的（方式固有的
    差别，ADR 0041 决策七「不合约定的记录」④）。读写失败（含列举没有读完）抛 `RecordAccessFailed`。"""
    try:
        rows = target.run_store.list_runs([Status.PENDING, Status.RUNNING], limit=None)
    except Exception as e:
        failure = record_access_failure(e)
        if failure is not None:
            raise failure from e
        raise
    return [row.run_id for row in rows if row.status is None or row.status not in TERMINAL_STATUSES]


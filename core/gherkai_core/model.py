"""领域模型：worker↔core 协议（ADR 0024）+ plan 产出（ADR 0025）的纯数据结构。

无逻辑、无 I/O——只是 core 各模块之间、core↔worker 之间传递的形状。
parse 产出 Scenario/Step；scope 组装 Job；worker 回 Event 流；schedule 与无状态投影把它归约成各 job 的 JobResult；run 的结果
RunResult 从记录（运行态加判定明细）组装。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, NamedTuple, NewType, get_args

# 资源 URI：带 scheme 的统一资源指针（本地 file://、未来云端 s3://、https://）。
# 把一个本就存在的约定（见 ReportRef.ref / ReportStore.write）提升成命名类型——比裸 str
# 多一层意图（「这是带 scheme 的 URI、不是本地路径」），又不像 pathlib.Path 那样会把 s3:// 折坏
# （Path("s3://b/x") → "s3:/b/x"）。零运行时成本、零依赖：NewType 仅供命名/静态意图，运行时即 str。
ResourceUri = NewType("ResourceUri", str)

# 本模块里的封闭集合（ADR 0037 决策 7「加号的纪律」第 6 问里的 step 参数的 kind、引擎名、目标的 device 与 ui_kind、判定明细里
# scenario 与 step 级的状态值、会话的 origin 与 release、explain 解引用的产物 kind）各是一个公开的具名元组，在这里定义；引擎名另在
# runtime 的命名真源有一份同值的字面量（见下 `ENGINES`）。带 Literal 类型的，元组由类型取出，类型注解与取值只有一份。按它们核取值的解析处（集合外的值按违约处理，同一决策「读的一方」）：serialize 读运行
# 定义里的 step 参数与 job 的引擎名、读判定明细里 scenario 与 step 的状态值与会话的 origin 与 release，wire 的事件字段表核 origin 与
# release，scope 核 @device 标签；目标的两个维度经合法组合 VALID_TARGETS 核（target 核运行定义，compose 核能力自述）；explain 按
# EVIDENCE_REF_KIND 取证据。

# ============================================================================
# 输入侧：plan(ADR 0025) 产出、喂给 worker(ADR 0024 输入) 的形状
# ============================================================================

# step 多行参数的 kind（ADR 0025）：运行定义与 job 行里都是这两个值
StepArgumentKind = Literal["docString", "dataTable"]
STEP_ARGUMENT_KINDS: tuple[str, ...] = get_args(StepArgumentKind)


@dataclass(frozen=True)
class StepArgument:
    """step 的多行参数（DataTable / DocString），由 parse 从 pickle 重映射成自有形状（ADR 0025）。

    不透传 gherkin pickle 的子 dict 形状（`{docString:{content}}` / `{dataTable:{rows:[{cells:[{value}]}]}}`），
    归一成下面两种之一：kind="docString" 用 content；kind="dataTable" 用 rows（行×单元格的纯字符串二维表）。
    """

    kind: StepArgumentKind
    content: str | None = None  # docString 时有
    rows: tuple[tuple[str, ...], ...] | None = None  # dataTable 时有


@dataclass(frozen=True)
class Step:
    """一个 Gherkin step（已由 Compiler 展开、插值后的形状，ADR 0024/0025）。"""

    index: int  # scenario 内 0-based 书写序号（parse 合成；pickle 无此字段），回指键、不参与重排
    keyword: Literal["Given", "When", "Then"]  # 由 pickle type(Context/Action/Outcome) 映射
    text: str
    argument: StepArgument | None = None


@dataclass(frozen=True)
class Scenario:
    """一个 scenario（Outline 已展开成独立 Scenario，ADR 0025）。"""

    id: str  # <uri>:<行号>[:<example行号>]，RunStore/RunReport 关联键；计划阶段产出的至多 MAX_ID_BYTES 字节（按 UTF-8 计）
    name: str  # 标题（已插值；Outline 多个加 Examples 行标识以可区分）
    steps: tuple[Step, ...]


# ============================================================================
# 测试目标（ADR 0048）：device 与 ui_kind 两个维度合称目标，engine 是独立的第三个维度；应用目标带应用条目；
# 设备请求是具名结构、由组合根从配置解析成具体值后随 definition 走（core 只校验形态、不解释服务商状态）
# ============================================================================

# 获取预算的内建默认秒数（ADR 0051 决策 2）：项目配置可覆盖、上界 3600；设备 scope 的缺省墙钟与下限由它加下面两个附加秒数推出。
DEFAULT_ACQUIRE_TIMEOUT_S = 600.0
# 获取预算的上界（ADR 0051 决策 2）：项目配置 [devices] acquire-timeout-s 不得超过它，超过在读配置时拒绝。
MAX_ACQUIRE_TIMEOUT_S = 3600.0
# job 墙钟预算按目标的缺省与下限（ADR 0034「job timeout」节、0051 决策 2），三个数只在这里持有一份：桌面 scope 的缺省秒数；
# 设备 scope 的缺省是获取预算加 DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S，下限是获取预算加 MIN_DEVICE_JOB_TIMEOUT_EXTRA_S。
# 推算归组合根（它知道项目配置的获取预算），plan 层只按目标选用（ADR 0025「timeout 解析」节）；CLI 的 help 文案也引用这里。
DEFAULT_DESKTOP_JOB_TIMEOUT_S = 300.0
DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S = 900.0
MIN_DEVICE_JOB_TIMEOUT_EXTRA_S = 180.0
# job 墙钟预算的产品上限（ADR 0054 决策十）：对所有目标是同一个数。计划阶段解析出的有效预算超过它即拒绝，`--default-job-timeout`
# 给 0 或负数时取它。引擎与平台各自的限制留在引擎，core 不抄；两者的关系（本上限不大于任何引擎对任何目标能支持的最长预算）由
# cli/tests/test_job_timeout_cap.py 与 Midscene 侧的 job-timeout-cap.test.mts 守住。设备预算的下限最大为获取预算上界加
# MIN_DEVICE_JOB_TIMEOUT_EXTRA_S，即 3780 秒，在本上限之内。
MAX_JOB_TIMEOUT_S = 7200.0
# 一个 run 的规模上限（ADR 0025「一个 run 的规模上限：job 数、scope 标识与 scenario 标识的长度」）：一个 run 至多 MAX_JOBS_PER_RUN
# 个 job，按筛选之后的数计；每个 Job 的 scope 标识与其中每个 scenario 的标识各至多 MAX_ID_BYTES 字节，按 UTF-8 编码的字节数计、
# 不按字符数计。两个数对两个执行后端相同、不经 config 传入，由计划阶段在组装出 Job 列表之后检查（scope.plan）。依据是云端运行态
# 单条记录的大小上限与单条事件的大小（ADR 0025 同节；ADR 0024「字段语义」节「单条事件的大小」条）。
MAX_JOBS_PER_RUN = 500
MAX_ID_BYTES = 255
# 目标的 device 与 ui_kind 两个维度的取值（ADR 0048 决策 1）：@device 的合法取值由 TARGET_DEVICES 推出（scope），合法组合
# VALID_TARGETS 只用这两个维度里的取值
TargetDevice = Literal["desktop", "android", "ios"]
TARGET_DEVICES: tuple[str, ...] = get_args(TargetDevice)
UiKind = Literal["web", "app"]
UI_KINDS: tuple[str, ...] = get_args(UiKind)
# 合法的 (device, ui_kind) 组合（ADR 0048 决策 1）：桌面只有网页，不为桌面应用预留空位。运行定义的校验
# （target.validate_job_definition）与能力自述 targets 的校验（compose）都按它判。
VALID_TARGETS: frozenset[tuple[str, str]] = frozenset({
    ("desktop", "web"), ("android", "web"), ("android", "app"), ("ios", "web"), ("ios", "app"),
})


@dataclass(frozen=True)
class AppRef:
    """应用目标的应用条目（ADR 0048 决策 3）。两个形态：plan 形态只有别名与包名或 bundle id；run / submit 在组合根上传安装包后
    补齐 S3 位置三项（bucket / key / sha256 同进同出），definition 里只有完整形态。"""

    alias: str
    app_id: str  # Android 的包名或 iOS 的 bundle id
    bucket: str | None = None
    key: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class Target:
    """一个 scope 运行在什么上面（ADR 0048 决策 1）：设备与界面类型；ui_kind 为 app 时带应用条目。缺省即桌面网页。"""

    device: TargetDevice = "desktop"
    ui_kind: UiKind = "web"
    app: AppRef | None = None

    @property
    def is_desktop(self) -> bool:
        return self.device == "desktop"

    def as_text(self) -> str:
        """机读与 plan 文本共用的紧凑写法（ADR 0048 决策 5 的形态）：`desktop/web`、`android/app:shop`。"""
        base = f"{self.device}/{self.ui_kind}"
        return f"{base}:{self.app.alias}" if self.app is not None else base


@dataclass(frozen=True)
class DeviceFarmRequest:
    """向 AWS Device Farm 要哪台设备（ADR 0048 决策 3）：名字明说服务商、不起中立名；`device_arn` 与 `os_version` 二选一。
    取值域（billing_method 的枚举、os_version 的点分形态、ARN 的服务与资源类型段）由 CLI 校验，core 只校验形态。
    billing_method 没有缺省值、必须以关键字给出：它的内建缺省与枚举同在 CLI（`gherkai_cli.config.DEFAULT_BILLING_METHOD`），
    组合根总是写入具体值，core 不另持一份。"""

    project_arn: str
    device_arn: str | None = None
    os_version: str | None = None
    billing_method: str = field(kw_only=True)
    acquire_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S
    provider: Literal["aws-device-farm"] = "aws-device-farm"


# 引擎名（ADR 0016）：运行定义里 job 的 engine 只取这几个，读运行定义时按它核（`serialize.job_from_dict`），集合外的按定义违约。
# runtime 的命名真源另有一份同值的字面量（`gherkai_runtime.names.ENGINES`：那个模块零依赖、不 import core），测试钉住两者相同。
EngineName = Literal["novaact", "midscene"]
ENGINES: tuple[str, ...] = get_args(EngineName)


@dataclass(frozen=True)
class Job:
    """一个 job 就是一个 scope、一个会话边界，也就是 schedule 交给单个 worker 的活（ADR 0016/0024/0025）。"""

    scope_id: str  # 有 @scope:X 用 X；无标用 scenario 的 id；计划阶段产出的至多 MAX_ID_BYTES 字节（按 UTF-8 计）
    scope_name: str  # @scope 原值（人写名）；无标用 scenario 标题
    engine: str  # 已完成冲突校验的引擎名（如 "midscene"/"novaact"）
    scenarios: tuple[Scenario, ...]
    # AI 断言（Then）投票次数（治判定抖动，ADR 0014）：worker 执行该断言 N 次取多数票。
    # 默认 1（不抖动检测，结果/日志最直观）；调高（如 3 或 5）才启用抖动治理。组合根经 --assertion-votes 设，取值 1 到 5 由入口的
    # 参数校验保证（ADR 0014「现状与未决」），plan 层只透传。
    assertion_votes: int = 1
    # job 墙钟预算秒（ADR 0034「job timeout」节）：@timeout:N tag、显式给出的 --default-job-timeout，或 plan 层按目标补的缺省
    # （数值见上方 DEFAULT_DESKTOP_JOB_TIMEOUT_S 等常量）。恒为有限正数、不大于 MAX_JOB_TIMEOUT_S，没有「不超时」（ADR 0054
    # 决策十），故没有缺省值、构造时必须以关键字给出。载体是 definition（timeout 是「要运行什么」的预算约束），推进器各自 enforce；
    # worker 只在两处读它：建会话前与能力自述的 max_session_s 比较作自检，以及桌面 worker 据它设定浏览器会话的服务端存活上限
    # （ADR 0024 泄漏兜底条）；不计时、不自停。worker 协议里这个键仍允许为空（协议不升版），只是 core 不再产出空值。
    timeout_s: float = field(kw_only=True)
    # 测试目标（ADR 0048）：由 @device / @app 归约，缺省桌面网页；现有构造点不受影响。
    target: Target = Target()
    # 设备请求（ADR 0048 决策 3）：plan 形态为 None（不访问任何 AWS 服务）；run / submit 在组合根填入。非桌面目标当且仅当它存在
    # ——definition 写前与推进器读时由 gherkai_core.target.validate_job_definition 校验。
    device_request: DeviceFarmRequest | None = None


# ============================================================================
# 成本信封（ADR 0024）：engine 只报原生量（tokens / time_worked_s），core 只合计、不折美元
# ============================================================================


@dataclass(frozen=True)
class Cost:
    """step 级成本：engine 只报**原生量**，平铺、各 optional（ADR 0024）。

    原则：core 不算、不折美元、不判可信度——engine 提供什么就报什么，core 只各自合计。
    哪个量有值，本身就说明该 engine 按什么计费（Nova 报 time_worked_s、Midscene 报 tokens）；
    美元折算交给消费者（用自己 AWS 账户的真实费率），gherkai 不追会过期的单价表。
    """

    tokens: int | None = None          # LLM token 用量（Midscene/Bedrock 原生给；Nova 拿不到）
    time_worked_s: float | None = None  # agent 工作时长秒（Nova SDK 原生给；Midscene 无此概念）


# ============================================================================
# 输出侧：worker → core 的流式事件（ADR 0024，JSON Lines）
# ============================================================================


class Status(str, Enum):
    """判定状态（ADR 0024 三态）+ core 派生态/前置态（ADR 0031）。

    worker 经 wire 只报前三态（passed/failed/error，ADR 0024）；后四态是 **core 内态、永不进 wire**：
    - skipped/aborted：core 派生的 job 级**终态**（ADR 0031 决定一）。skipped 是从未认领、没有启动的 job，在 run 被结束写结束时记下；
      aborted 是已启动而被主动中止（fail-fast、使用方中断、发现 run 已被别处记为已结束）或被 run 的期限截断、内容不完整的 job，结束写
      里已认领而没有结果的 job 同样记它。aborted 也是 run 级的一个取值：全部 job 结束、没有 error 与 failed 而有 job 记 aborted 或
      skipped 的 run（取法见 `run_status.run_status_of`）。
    - pending/running：实时写的 job 与 run 级**生命周期前置态**（ADR 0031 决定一·补），只活在 JobState/RunState，
      不进 JobResult.status（终态判定只会是 passed/failed/error/skipped/aborted）、不参与 severity 比较。
    """

    PASSED = "passed"  # 测试通过
    FAILED = "failed"  # 断言投票没过，即测试发现了问题
    ERROR = "error"  # 引擎抛异常，即测试未能运行完成；运行定义不可用时结束写也把未结束的 job 记它
    SKIPPED = "skipped"  # core 派生终态：从未认领、worker 从未 spawn，由结束写记下。没执行/没花钱/可直接重新运行（ADR 0031 决定一）
    # core 派生终态：已启动而被主动中止（fail-fast、使用方中断、发现 run 已被别处结束）或被 run 的期限截断，以及结束写里已认领而没有
    # 结果的 job。有副作用/有现场可查（ADR 0031 决定一）
    ABORTED = "aborted"
    PENDING = "pending"  # 前置态：run 开始 create_run 时占位（ADR 0030/0031）；没有启动的 job 一直停在这里，直到被结束写记 skipped
    # 前置态：认领时写下（起 worker 之前，ADR 0034/0054）；前台执行收到 scope_started 或非 attempted 的 session_opened 后再刷一次，
    # 带上会话血缘（ADR 0030/0031/0051）
    RUNNING = "running"


# severity 数值序（ADR 0031 决定二）：**仅用于终态**的比较/排序/着色。
# 避开 'error'<'failed' 字母序反向坑——绝不拿 Status 字符串比大小，一律查这张表。
# 前置态 pending/running 不在此表（它们不是判定结论，不参与 severity 比较，ADR 0031 决定一·补）。run 级不按它取 max，
# 按 `run_status.run_status_of` 的取法（ADR 0031 决定二「run 级为何不按 severity 取 max」）。
_STATUS_SEVERITY: dict[Status, int] = {
    Status.SKIPPED: -1,  # 最轻：没执行，最该被无视
    Status.PASSED: 0,
    Status.FAILED: 1,
    Status.ERROR: 2,
    Status.ABORTED: 3,  # 最重：有现场，最该被人看
}

# 生命周期前置态（ADR 0031 决定一·补）：只这两个，「终态」由此取补。
_PRE_TERMINAL: frozenset[Status] = frozenset({Status.PENDING, Status.RUNNING})

# **终态集单一真源**（ADR 0031 决定一/一·补）：pending/running 之外的全部 Status。等待循环/退出码判定一律引它，
# 不各自枚举——正向白名单散写多份时，新增终态漏改哪份，那份就永远判不到终态（死等/假绿）。
# **定义取补而非正列**：新增终态自动入集（对未来新态稳健，同 `_render_status` 退出码判定的取补立场）；
# 只有新增**前置态**才需动 `_PRE_TERMINAL`（届时 run 状态的取法 `run_status.run_status_of` 同批核对）。
# 恒等于 `_STATUS_SEVERITY` 的键集（severity 只给终态定义，决定二）。
TERMINAL_STATUSES: frozenset[Status] = frozenset(Status) - _PRE_TERMINAL

# 判定明细里 scenario 级与 step 级的状态取值：worker 上报的三种判定（`wire.WIRE_STATUSES`），与 core 合成的 skipped（scope 内短路的 step、
# scope 级 error 之后零事件的 scenario，ADR 0031 决定六）。aborted 只在 job 级与 run 级出现，前置态不进判定明细。读判定明细时按它核
# （`serialize.job_result_from_dict`）。
DETAIL_STATUSES: tuple[str, ...] = (Status.PASSED.value, Status.FAILED.value, Status.ERROR.value, Status.SKIPPED.value)


def severity(status: Status) -> int:
    """终态的 severity 数值（ADR 0031）。前置态 pending/running 无 severity，调用即编程错误。"""
    return _STATUS_SEVERITY[status]


# errorType 规范化类别集（ADR 0024，可随真实失败样本扩充）。
# 本 Literal 是协议类别集的**单一事实源**（ADR 0024/0028），有意**不作字段注解**——wire 需容忍 worker
# 报的未知类别（引擎先报、core 后补枚举，不能遇到未知类别就反序列化失败），故各 error_type 字段一律标 str | None。
ErrorType = Literal[
    "assertion_failed",  # failed 态：断言没过
    "timeout",  # error 态：超时
    "guardrail",  # error 态：引擎护栏拦截
    "engine_error",  # error 态：引擎内部/通用异常（Midscene 通用 Error 归此）
    "navigation_error",  # error 态：导航失败
    "network_error",  # error 态：网络/SSL/连接层瞬时故障（建连失败，可重试，ADR 0028）
    # 设备目标按扩充规则加的五项（ADR 0051 决策 4 类别表、ADR 0024「errorType」条）：
    "precheck_failed",  # scope 级：执行前判定不可用（目标不受支持、job 墙钟预算超过会话上限、设备零候选、应用启动即自退…），重试不会变
    "acquire_timeout",  # scope 级：获取设备超过预算，稍后重试或调大获取预算
    "session_lost",  # scope 级：会话在执行中途被外部停止或到期，判定不完整、job 级不重试
    "capability_unavailable",  # step 级：这一步需要的能力当前目标上不提供（网页上下文、DeepLink…），改写 step 或换目标
    "release_failed",  # scope 级：会话未能确认停止、可能仍在计费；worker 不直接报，由 core 从会话事件配对推出
]


@dataclass(frozen=True)
class Votes:
    """AI 断言的投票 tally（ADR 0024「字段语义」节 votes 条）：yes 是投「是」的票数，total 是投票次数，两项都由 worker 报出。只在
    AI 断言的 step 上带是 worker 的义务；core 按 worker 报出的值存下、只显示，不据它做判断（不据它区分 AI 断言与其余 step）。
    协议核对只核这个值自身的取值范围：两项都是非负整数，total 至少为 1，yes 不超过 total（ADR 0024「事件的读法」条第 5 项）；票数与 step 的判定是否
    相容、total 是否等于 assertionVotes 都不核，它们是 worker 对自己所做之事的陈述，由官方 worker 的测试守（同条「不核」一段）。"""

    yes: int
    total: int


@dataclass(frozen=True)
class ReportRef:
    """原生报告产物指针（ADR 0027/0024/0010）。core 永远是**不透明搬运**——不读 kind 值、
    不 stat/fetch ref、不按 kind 分支。新引擎报任意 kind 都零改 core（扩展性契约）。

    kind:  **产物类型**（开放字符串，引擎自报）。约定值 "report"（完整报告页）/"trajectory"（轨迹页）/
           "summary"（数字汇总）/"evidence"（gherkai 自有 schema 的 step 级机读证据，ADR 0042 决策一）/
           "device_session"（远程访问会话的 scope 诊断文件：能力探测结论、执行所用的会话与设备、换台记录与各阶段
           时刻等，只作链接不解析，ADR 0051 决策 8），
           未来可 "video"/"trace"/"har"…（非枚举）。**粒度不由 kind 表达**，而由
           report_ref 挂在 StepResult/ScenarioResult/JobResult 哪一级表达（二者正交，ADR 0027）。
    ref:   统一指针（ResourceUri）——不假定是本地文件，也不保证是合法的 URI（协议只核它是字符串）。本地产物用 file:// 接原样的
           本机路径，不做百分号编码；worker 上传到 S3 的用 s3://；以后可以是 https://。读回与生成链接都按这种写法取回、不按 URI
           拆分与解码（ADR 0024「事件的读法」条第 8 项）。
    label: 可选人类可读锚文本；缺省由消费端（cli/WebUI 前端）回落 kind。
    """

    kind: str
    ref: ResourceUri
    label: str | None = None


# explain 解引用的产物 kind（ADR 0042 决策五）：kind 本身是开放字符串，但读取并解析内容的只有 gherkai 自有格式的机读证据，其余 kind
# 只当链接。解引用的 kind 是一个封闭集合，现在只有证据一个成员；按 kind 取证据的读方引用 EVIDENCE_REF_KIND。
EVIDENCE_REF_KIND = "evidence"
DEREFERENCED_REF_KINDS: tuple[str, ...] = (EVIDENCE_REF_KIND,)


# --- 事件（worker 按序流式 emit；core 假定有序，ADR 0024）---
# 三级 started/done 对齐：scope_started/scenario_started/step_started 与各自 *_done 配对。
# started 事件让 core 用事件到达时间戳算各级墙钟时长（性能指标，与 cost 正交）。


@dataclass(frozen=True)
class ScopeStarted:
    scope_id: str
    # 执行所用的会话 id（AgentCore 会话 id 或远程访问会话 ARN，ADR 0024 / 0051 决策 4）。建了会话的 job 由首个事件
    # session_opened 先行承载血缘（超时 / SIGTERM 中途打断、scope_done 从未发出时 core 仍记得到）；本字段一经取到即为
    # 代表会话，之后的 session_opened 不覆盖；scope_done 仍带它作冗余兜底。
    session_id: str | None = None
    type: Literal["scope_started"] = "scope_started"


@dataclass(frozen=True)
class ScenarioStarted:
    scenario_id: str
    type: Literal["scenario_started"] = "scenario_started"


@dataclass(frozen=True)
class StepStarted:
    scenario_id: str
    step_index: int
    type: Literal["step_started"] = "step_started"


@dataclass(frozen=True)
class StepDone:
    scenario_id: str
    step_index: int
    status: Status
    votes: Votes | None = None  # worker 只在 AI 断言的 step 上报；core 照报的存、不据它判断
    cost: Cost | None = None
    error_type: str | None = None  # ErrorType；failed/error 两态均可带
    message: str | None = None
    # step 级产物指针：两引擎都带 kind=evidence（gherkai 自有 schema 的机读证据，ADR 0042 决策一）；
    # Nova 另带本 step 各 act 的 kind=trajectory 轨迹页（ADR 0027）。
    report_refs: tuple[ReportRef, ...] = ()
    type: Literal["step_done"] = "step_done"


@dataclass(frozen=True)
class StepSkipped:
    """scope 内短路事件（ADR 0031 决定六 / 0024）：上游 step error 后，worker 跳过本 step、不调 AI。

    **独立事件、平行于 StepDone，不是 status 第 4 态**——wire 严格三态（ADR 0024），「这步没执行」是
    执行事实、非判定结论，故不塞进 StepDone.status。无 status/votes/cost 字段（没执行，无从谈判定/成本）。
    core 收到它 → 本地构造 StepResult(status=SKIPPED, shortcircuited=True)：SKIPPED 复用既有枚举（在
    StepResult 层直观表「没执行」），但由 core 本地赋、不经 wire（同 job 级 skipped/aborted 的 core 派生态性质）。
    """

    scenario_id: str
    step_index: int
    type: Literal["step_skipped"] = "step_skipped"


@dataclass(frozen=True)
class ScenarioDone:
    scenario_id: str
    status: Status
    report_refs: tuple[ReportRef, ...] = ()
    type: Literal["scenario_done"] = "scenario_done"


@dataclass(frozen=True)
class ScopeDone:
    scope_id: str
    session_id: str | None = None  # 会话血缘（AgentCore 会话 id 或设备远程访问会话 ARN）
    report_refs: tuple[ReportRef, ...] = ()
    # scope 级 error 的载体（ADR 0051 决策 4 / 0024「scope_done 的可选 status / errorType / message」）：被测对象未能就绪
    # （自检不通过、获取超时、会话预热被拒）或执行中途会话丢失时，worker 以 status=error 结束整个 scope。三者**同进同出**：
    # 正常路径三个都是 None、形态不变；status 只允许 ERROR（判定仍只由 status 承载，error_type 只回答原因）。
    # core 据此对 definition 中无事件的 scenario 合成 SKIPPED（ADR 0031 决定一），终结判定归 0034 机制二的真值表。
    status: Status | None = None
    error_type: str | None = None
    message: str | None = None
    type: Literal["scope_done"] = "scope_done"


# 会话的 origin 与 release（ADR 0051 决策 4）：session_opened 与 session_closed 里的取值，wire 的字段表按它们核
SessionOrigin = Literal["created", "discovered", "attempted"]
SESSION_ORIGINS: tuple[str, ...] = get_args(SessionOrigin)
SessionRelease = Literal["confirmed", "unconfirmed"]
SESSION_RELEASES: tuple[str, ...] = get_args(SessionRelease)


@dataclass(frozen=True)
class SessionOpened:
    """会话打开（ADR 0051 决策 4 / 0024「会话事件」；设备与桌面 worker 都发）：会话建立后立即发（origin=created；设备在 Create
    返回 ARN 后，桌面在 StartBrowserSession 返回后，桌面的 session_id 与 name 都取 AgentCore 会话 id、不带 device）；按名找回的
    孤儿会话（discovered，只有设备会出现，device 可缺）；结果未知且终结时仍未排除的创建尝试（attempted，session_id 为 None、
    只带会话名）。只出现在 scope_started 之前或 scope 的收尾段。device 对 core 不透明、原样搬运。"""

    scope_id: str
    name: str  # 会话名（配对键的回退；attempted 只有它）
    origin: SessionOrigin
    session_id: str | None = None
    device: dict | None = None  # {platform, model, osVersion, unit}，不透明
    type: Literal["session_opened"] = "session_opened"


@dataclass(frozen=True)
class SessionClosed:
    """会话处置结束（ADR 0051 决策 4、7）：每个会话恰一条；release 是否确认停止；observed_s 是 worker 观察到的占用秒数
    （缺则 None，None 不等于 0）；provider_minutes 是服务商回报的 {total, metered, unmetered} 快照，不透明、可缺。
    桌面会话不带 observed_s 与 provider_minutes。session_id 只作配对键、不进运行态，取值范围与另外三处（session_opened、
    scope_started、scope_done）相同：缺省，或非空字符串、至多 255 字节（ADR 0024「事件的读法」条第 14 项）。"""

    scope_id: str
    name: str
    release: SessionRelease
    session_id: str | None = None
    observed_s: float | None = None
    provider_minutes: dict | None = None
    type: Literal["session_closed"] = "session_closed"


Event = (
    ScopeStarted | ScenarioStarted | StepStarted | StepDone | StepSkipped | ScenarioDone | ScopeDone
    | SessionOpened | SessionClosed
)


# ============================================================================
# 判定明细（JobResult，归约事件流得出）与 run 的结果（RunResult，从记录组装，ADR 0016/0030）
# ============================================================================


@dataclass
class StepResult:
    """单个 step 的归约结果（core 保留 step 级粒度，ADR 0024）。

    duration_ms 是 step 墙钟时长（core 用 step_started→step_done 的事件到达时间戳算）。
    """

    index: int
    status: Status
    duration_ms: float | None = None  # 墙钟时长（性能指标，与 cost 的 time_worked_s 正交）
    votes: Votes | None = None
    error_type: str | None = None
    # step 级失败原因原文（worker 在 step_done 带的 message：断言未过的票数与断言文 / act 异常 `type: message`），
    # 从 StepDone 原样搬入、进 jobs/*.json（ADR 0042 决策三）。曾长期在归约时被丢，jobs 里的 step 只剩 error_type。
    message: str | None = None
    # step 级产物指针（原样搬自 StepDone，见那里的注释：两引擎的 kind=evidence + Nova 的 kind=trajectory）
    report_refs: tuple[ReportRef, ...] = ()
    # 与判定轴（status）正交的第二维（ADR 0031 决定六）：True 表示本 step 因上游 error 被 scope 内短路而跳过、没执行。
    # 仅在 status==SKIPPED（由 step_skipped 事件派生）时为 True；渲染层的连锁失败旁注据此判定（比"按 status 顺序猜"精确）。
    shortcircuited: bool = False


@dataclass
class ScenarioResult:
    """单个 scenario 的归约结果。"""

    scenario_id: str
    status: Status
    steps: list[StepResult] = field(default_factory=list)
    duration_ms: float | None = None  # 墙钟时长（scenario_started→scenario_done）
    report_refs: tuple[ReportRef, ...] = ()


@dataclass
class SessionRecord:
    """一个 job 开过或尝试过的一个会话（设备是远程访问会话，桌面是 AgentCore 浏览器会话；ADR 0051 决策 4、7）：
    由 session_opened / session_closed 归约，配对只在同一种键上成立（两侧都带 session_id 的按它配对，两侧都不带的按 name 配对；
    ADR 0024「配对键」条）。release 为 None 表示没收到 session_closed
    （终结时按未确认处理，落盘写 unconfirmed）。"""

    session_id: str | None
    name: str
    origin: str  # 取值集合见 SESSION_ORIGINS
    release: str | None = None  # 取值集合见 SESSION_RELEASES；None 表示未收到 session_closed
    observed_s: float | None = None
    provider_minutes: dict | None = None
    device: dict | None = None  # session_opened.device 原样（platform / model / osVersion / unit，对 core 不透明；scope 表头由它派生，ADR 0051 决策 8）

    @property
    def confirmed(self) -> bool:
        """是否已确认停止；attempted 的尝试永远不会被确认（ADR 0034 机制二未确认集 U 的成员判据）。"""
        return self.release == "confirmed" and self.origin != "attempted"


@dataclass
class JobResult:
    """单个 job（即 scope）的归约结果（数据面判定 + 持有它的 definition）。

    **持有 `job`（definition）而非重复抄它的字段**（ADR 0016 三层切分）：scope_id/scope_name/engine
    经 property 从 `job` 取，消除「抄字段抄漏」病根（旧版抄了 engine 漏了 scope_name）。
    本类只背**判定**：status/scenarios/session_id/cost/duration/report_refs/error_type/message。
    """

    job: Job  # 这个 job 的 definition（plan 产出；scope_id/scope_name/engine/scenarios 的唯一真值）
    status: Status  # 汇总：任一 scenario error→error；任一 failed→failed；全 passed→passed
    scenarios: list[ScenarioResult] = field(default_factory=list)
    session_id: str | None = None
    # 成本：core 只各自合计 engine 报的原生量（None 表示该引擎没报这个量）。美元折算交消费者。
    total_tokens: int | None = None  # scope 级 token 合计（如 Midscene）
    total_time_worked_s: float | None = None  # scope 级 agent 工作时长合计（如 Nova）
    duration_ms: float | None = None  # scope 墙钟时长（scope_started→scope_done；性能指标，与成本正交）
    report_refs: tuple[ReportRef, ...] = ()  # scope 级原生报告产物指针（来自 scope_done，进 RunReport，ADR 0024）
    error_type: str | None = None  # job 级失败（worker 崩/超时）时有
    message: str | None = None
    # 会话记录（ADR 0051 决策 4、7）：本 job 开过或尝试过的每个会话一项（设备 job 是远程访问会话，桌面 job 是 AgentCore
    # 浏览器会话；worker 没发会话事件时为空）。设备计量两键成对、只在设备 job 上有值（按 job 目标判，不按 sessions 是否
    # 非空判；None 表示非设备 job，序列化时省键）：device_observed_s 是 origin 为 created / discovered 且
    # observed_s 非 None 的各项之和，device_observed_missing 是同类 origin 里 observed_s 为 None 的项数；attempted 两键都不计。
    sessions: list[SessionRecord] = field(default_factory=list)
    device_observed_s: float | None = None
    device_observed_missing: int | None = None

    # definition 字段经 property delegate 给 job（读法稳定、存储唯一，ADR 0016）
    @property
    def scope_id(self) -> str:
        return self.job.scope_id

    @property
    def scope_name(self) -> str:
        return self.job.scope_name

    @property
    def engine(self) -> str:
        return self.job.engine


@dataclass(frozen=True)
class JobOutcome:
    """run 结果里的一个 job：状态与 job 级说明取运行态里的这一项（ADR 0030 决定三「状态的权威是运行态」条）；由执行结果结束的
    job 另带它的判定明细（detail），由结束写结束的 job 没有判定明细（ADR 0031 决定三「结束写」小节），detail 为 None，它的说明在
    state.message。"""

    job: Job  # 这个 job 的 definition（取自运行定义）
    state: JobState  # 运行态里的这一项：status、job 级说明、会话与认领时刻
    detail: JobResult | None = None  # 判定明细：scenario、step、归因与原生量；没有时为 None

    @property
    def scope_id(self) -> str:
        return self.job.scope_id

    @property
    def status(self) -> Status:
        return self.state.status


@dataclass
class RunResult:
    """一次 run 的结果，从记录组装（唯一一处是 `project.assemble_run_result`）：definition（run_meta）、运行态（state）与运行定义里
    每个 job 的 JobOutcome。前台 `run` 的文本汇总、`--json`、退出码与报告出自同一份。

    run 与各 job 的状态、说明都取运行态（ADR 0030 决定三「状态的权威是运行态」条），不在组装时另派生；判定明细只是 job 的附件，
    对 scenario、step 与归因负责。有记录时运行态读自记录，`run --no-report` 按同一组作用在内存里算出
    （`run_status.state_without_record`，ADR 0031 决定五「数据源」）。

    成本（ADR 0024）：core 不算、不折美元——只各自合计 engine 报的**原生量**
    （token 用量 / agent 工作时长）。哪个有值取决于哪些引擎报了它（Nova 报时长、Midscene 报 token）；
    美元折算交给消费者（用自己 AWS 账户的真实费率）。None 表示无任何引擎报这个量。合计只来自判定明细。
    """

    run_meta: RunMeta  # 这次 run 的 definition（run_id/created_at/jobs；执行前确定，不从结果反推）
    state: RunState  # 运行态：run 级 status、message 与起止，各 job 的状态
    jobs: list[JobOutcome]  # 运行定义里的全部 job，按运行定义的次序
    duration_ms: float | None = None  # 整个 run 的墙钟时长（含并发，不等于各 scope 时长之和）
    total_tokens: int | None = None  # 跨 job 的 token 合计（None 表示无引擎报 token）
    total_time_worked_s: float | None = None  # 跨 job 的 agent 工作时长合计（None 表示无引擎报时长）
    # 设备计量的 run 级合计（ADR 0051 决策 7）：各设备 job 两键之和；运行定义里没有设备 job 时为 None（序列化省键）。
    device_observed_s: float | None = None
    device_observed_missing: int | None = None

    @property
    def run_id(self) -> str:
        return self.run_meta.run_id

    @property
    def status(self) -> Status:
        """run 级状态：运行态里的值。"""
        return self.state.status

    @property
    def message(self) -> str | None:
        """run 级说明：运行态里的值，即 run 结束的原因（如「已超过允许运行的时间」）；没有时为 None。"""
        return self.state.message

    @property
    def details(self) -> list[JobResult]:
        """有判定明细的 job 的明细，按运行定义的次序。"""
        return [o.detail for o in self.jobs if o.detail is not None]


# ============================================================================
# definition（前置身份）与控制面运行态（ADR 0016 三层切分）
# ============================================================================


@dataclass(frozen=True)
class RunMeta:
    """一次 run 的 **definition**（前置身份，执行前由 plan 产出 + 组合根生成确定，不从 RunResult 反推）。

    含「要运行什么」的全部：run_id + created_at + 完整 Job 列表（Job 含 scope/engine/scenarios/steps）+ 运行期限。
    **不含 status/判定**（那是执行后才有，属控制面运行态 RunState / 数据面 ResultStore）。
    """

    run_id: str  # 组合根生成（RunReport 主键 / 未来 RunStore PK）
    created_at: str  # 组合根生成的时间戳（core 不取时钟）
    jobs: tuple[Job, ...]  # 这次运行哪些 job（完整 definition，来自 plan 产出）
    # 运行期限（ADR 0054 决策二）：UTC 的 ISO 时刻，组合根建 run 时由 created_at、各 job 的墙钟预算与停止宽限推出
    # （算式在 gherkai_runtime.deadline），之后不变。它是这个 run 的规则，所有执行方都要遵守、所有读者都看得到；每个 job 都有有限的
    # 预算，所以每个 run 都有期限，没有空值。读 definition 时核它是带时区的 ISO 时刻（serialize.run_meta_from_dict），不是即定义违约。
    deadline_at: str
    # 这个 run 的 worker 协议版本（ADR 0037 决策 7「各入口比什么」里「运行定义记下 worker_protocol_version」一段）：本机建 run 写本 CLI
    # 的 `wire.WORKER_PROTOCOL_VERSION`，云端提交写后端记下的值（提交时它已与本 CLI、所选镜像的值比过、相同）。必有、没有「不适用」的
    # 情形，所以没有缺省值；读 definition 时核它是整数（serialize.run_meta_from_dict），缺键、null 或不是整数即定义违约。拿它的值与本方
    # 比的只有后端的闸与 explain 的补取，别的读方只搬运。
    worker_protocol_version: int
    # 浏览器 context 级额外请求头（ADR 0035 决策 4，如 ngrok-skip-browser-warning）：组合根填充、engine
    # adapter 注 env、worker setExtraHTTPHeaders 消费——core 只搬运不消费语义。tuple pairs 保 frozen 惯例；
    # None 表示无（默认路径零变化）。载体是 definition：cloud detached 下要跨进程到 Lambda 重建 engine，必须随 META 持久化。
    extra_http_headers: tuple[tuple[str, str], ...] | None = None
    # 本 run 同时运行的 job 上限（ADR 0034 机制四）：run 级执行参数、载体 definition（推进器与提交进程可能
    # 分离，必须随 META 持久化才到得了推进器）——core 只搬运不消费，消费者是各推进器组合根（cloud 侧还会
    # 与部署侧 cap 取 min）。None 表示提交侧没有给出（推进器按各自口径回落）；落盘为 null（运行定义的必有键，不适用写 null，ADR 0037 决策 7）。
    max_concurrency: int | None = None
    # 使用方确定性 step 目录的绝对路径（ADR 0037 决策 4）：提交侧（run/submit 的 CLI 进程）解析成绝对路径后填这里
    # （取值顺序见该决策，配置文件那一层见 ADR 0053 决策 2），所有起 worker 的本机宿主都取 definition 里的这个值、经 env 注给
    # worker：前台 run 的进程与本机后台推进进程用自己生成的那份 definition。各宿主的 CWD 不必相同，
    # 只有随 definition 走才对它们一致，且「用到哪套确定性 step」影响判定可复现性、本就属 run 定义。core 只搬运不消费
    # （约定逻辑在组合根）。None 表示无使用方 step（worker 只有内建脚手架注册）；云端后端恒 None（steps 构建在定制镜像里，ADR 0038）。
    steps_dir: str | None = None
    # 本 run 用的 worker variant 名（ADR 0038「运行时与 preflight」）：**人读用**——回答「这次用的是哪套确定性
    # step 集」。人读面只有 definition 自身：落库的 META（云端后端下是 runs 表 META item；本机后端此字段恒 None、
    # 落盘为 null）与 `gherkai run --json` 顶层的 `run_meta`；status 输出当前不带它（文本与 `--json` 都只吐
    # RunState + artifacts），报告页同样不展示。机器起 task 一律看下面的 worker_task_defs。提交侧 preflight
    # 解析 `--worker-variant`（缺省取部署级默认指针）后填。None 表示本机后端。
    worker_variant: str | None = None
    # 引擎 → worker task-def **revision ARN**（ADR 0038 不变量「运行时只用 definition 里的显式 revision，
    # 永不用 family 取最新」）：提交侧 preflight 把 variant 解析成各引擎的精确 revision，写进 definition；
    # 起 task 的宿主（两个推进器 Lambda：kicker / reconciler）经 FargateEngine 原样用它 RunTask，于是一个 run 内
    # 镜像固定，期间别人重推同名 variant 不影响正在运行的 run。core 只搬运不消费（解析逻辑在组合根 compose）。
    # 载体是 definition：推进器与提交进程分离（ADR 0034），不随 META 持久化就到不了推进器。
    # None 表示本机后端；云端 definition 必有值，推进器读到 None 按定义违约标 error、不回落默认指针（ADR 0037 决策 7 不留兼容分支）。
    worker_task_defs: dict[str, str] | None = None
    # 写出这份 definition 的命令行工具版本（ADR 0037 决策 7）：**只记不比**——能不能读这份记录看 serialize 层的 run 记录格式版本，这里只为
    # 让「读不了这份记录」的提示能点名由哪个版本写出。未装成包取不到版本时为 None。core 只搬运。
    cli_version: str | None = None
    # 会话预热地址（ADR 0051 决策 13；本机 `--expose-local` 的隧道鉴权）：组合根起隧道之后填入，推进器从 definition 取出经 env
    # `GHERKAI_SESSION_WARMUP_URL` 注给 worker，worker 在第一个 scenario 之前导航一次换会话 cookie。载体是 definition 的理由
    # 同 extra_http_headers：起 worker 的宿主与持有隧道的本机进程可能不同机器。None 表示不经隧道。core 只搬运、不解释语义；
    # 带令牌，展示层按 ADR 0035 决策 5 脱敏。字段名与 env 名同词。
    session_warmup_url: str | None = field(default=None, repr=False)  # 含本次隧道令牌：不进 repr（打印 RunMeta 时不带出来）


@dataclass(frozen=True)
class JobState:
    """单个 job 的控制面运行态（执行后才有）。"""

    scope_id: str
    status: Status
    session_id: str | None = None  # 会话血缘（AgentCore 会话 id 或设备远程访问会话 ARN）
    # 认领时刻的 ISO 串（认领是把这个 job 从 pending 条件写成 running 的那一次写）。用途见 ADR 0034「job timeout」节
    # `JobState.claimed_at` 条：截止时刻的起算点（timeout 从此刻起算，含启动开销）、云端推进的防御性超时扫、status 显示已运行的时长、
    # explain 判断事件保留期与分辨没有明细的 job 认领过没有。后台推进为这个 job 写终态时由它与预算、期限重算超时的说明，所以这一轮
    # 读到的运行态里缺它的 job，推进步骤这一轮不为它存明细、不写终态（ADR 0054 决策二第 2 条与后台推进条「快照」）。
    claimed_at: str | None = None
    # 点名：这个 job 的终态点名的那一份判定明细的标识（ADR 0030 决定三「点名」条）。只由带结果的终态写写下，随终态只写一次、此后原样
    # 保留；由结束写结束的 job 与未结束的 job 没有它。读者据它按标识取明细（`named_details.load_named_details`），分辨「由执行结果
    # 结束」与「由结束写结束」只看有没有它。没有时为 None，落盘省键。
    result_id: str | None = None
    # job 级说明：只由结束写写下（ADR 0031 决定三「结束写」小节，取值见 `run_status.RUN_ENDINGS`），由结束写结束的 job 没有判定明细，
    # 它的说明只在这里；由执行结果结束的 job 不带它，说明在判定明细里。只是描述，任何判断都不看它（ADR 0031 决定一「状态是一切计算的
    # 唯一依据」条）。没有时为 None，落盘省键。
    message: str | None = None


@dataclass(frozen=True)
class RunState:
    """一次 run 的**控制面运行态**（status/血缘/起止；执行后产生，ADR 0016 控制面）。

    与 RunMeta（definition）分开：definition 执行前确定、不变；运行态随执行产生。实时写下随进度增量更新（ADR 0030 决定四）：
    create_run 写初始全 pending → 认领与执行中的写把 job 记为 running → 终态写（commit_job_states）把由执行结果结束的 job 记为终态
    并点名它的那一份判定明细（`JobState.result_id`），结束写（end_run）结束余下未结束的 job、不点名。run 的 status 没有自己的写入逻辑，每次改变 job 状态的写在同一次写里按取法写它（ADR 0031
    决定三「run 的状态字段没有自己的写入逻辑」条）。started_at/ended_at 按生命周期出现（create_run 填 started，使 run 成为终态的那次
    写填 ended）。

    **jobs 是 Map（scope_id → JobState），非 list**（ADR 0030 决定五）：实时按单个 job 刷状态需「按 scope_id
    定位」，list 只能按下标定位（DDB 更无法按属性值定位 list 元素）。Map 下各 scope 互不干扰、支持单元素更新。
    落盘的 run_state.json 里 jobs 是 list，内存里是按 scope_id 的映射，两者由 serialize 转换。
    """

    run_id: str
    status: Status
    jobs: dict[str, JobState]  # scope_id → JobState（Map，ADR 0030 决定五）
    started_at: str | None = None
    ended_at: str | None = None
    # 无状态批量运行的并发写守卫（ADR 0034 机制三）：reconciler 跨进程/跨 Lambda 并发投影写 RunState 时，
    # high_water_mark 是本次投影已处理的 worker 段 max seq。RunStore 条件写「我处理到的 seq ≥ 库中记录的才写」，
    # 挡 stale 实例的 lost-update（把 passed 刷回 running）。仅无状态路径（submit/reconciler）用；同步 run
    # 路径不做投影写，此字段留 None（不参与、不落盘键）。
    high_water_mark: int | None = None
    # run 级说明：run 结束的原因，随结束写（`RunStore.end_run`，句子取自 `run_status.RUN_ENDINGS`）的同一次条件写落库，让 `status`
    # 看得见原因（团队成员未必有 CloudWatch 的读权限）。写入方：执行方按运行期限、fail-fast 或使用方中断结束仍有 job 没有启动的 run
    # 时（ADR 0031 决定三「结束写」小节的说明表；RunResult.message 取的就是它）；云端推进器读不到可用的运行定义、或 run 由别的格式写出
    # 时（记录格式版本或运行定义记下的 worker 协议版本不是后端的、提交记录不完整或形态不对、没有记下 worker 镜像，四句原因在
    # `run_status`），经结束写的 error 变体写下。job 都由执行结果结束的 run 没有它。
    # 边界：job 级原因（判定、超时、中止、worker 退出）一律留在 job 上（判定明细与 explain）。omit-when-None（同 started_at）。
    message: str | None = None
    # 认领计数：这个 run 上认领成功的次数。建 run 时为 0，每次 try_claim_job 成功时在同一次原子写里加一，认领失败与其它写入口
    # 都不改它（ADR 0034 机制三「run 级状态只进不退」条①）。推进与收尾的写都不以它为条件：到期的结束写以写下时没有执行中的 job 为
    # 条件，读到运行态之后落下的认领由此挡住它。写端恒写（不省键），读端缺键读作 0；它随运行态序列化，属诊断用的键。
    claim_count: int = 0


class DefinitionHeader(NamedTuple):
    """提交记录的头（`RunStore.peek_definition_header` 的返回）：run 记录格式版本、写出版本与运行期限，三项同一次读出（ADR 0030 决定四
    对端口的列举，ADR 0037 决策 7）。`status` 与 `explain` 先拿前两项过记录格式版本的闸，不带 `--wait` 的 `status` 再用期限给期限提示
    （ADR 0041 决策七「人读形态」）。

    `schema_version` 缺键读作 0（1.5 之前写出、没有这个号的记录）；`cli_version` 是头里原样的写出版本：来自记录、不受信、类型不核，
    没有这一项时为 None，也可能不是字符串（用到它的说明不是字符串即写「未知」，`run_status`）。`deadline_at` 带时区，只对记录格式与
    本机相同的 run 读（`serialize.listing_deadline`），记录格式不同、没有这一项或不是合法的期限（取法见 `run_deadline.deadline_from_iso`）
    时为 None：期限在只读头的各处只用于提示与展示，读不到不是错误。"""

    schema_version: int
    cli_version: object
    deadline_at: datetime | None


@dataclass(frozen=True)
class RunListing:
    """列举 run 时的一项（`RunStore.list_runs` 的返回元素，ADR 0041 决策七「core 端口」）。一行读不读得出与各字段的取法都在
    `serialize.listing_row` 一处，两个 run store 共用。

    `run_id` 恒有：本机取自 run 目录名、云端取自索引返回的主键，不依赖运行态能否解析，供调用方排序与去重。
    `status` 是运行态公共部分解析的第一步读出的 run 级状态（`serialize.listed_status`）；公共部分读不出时为 None，这一行没有状态可归。
    清单的成员与不给 run 标识的处置的范围都按它定，所以它单列：`state` 为 None 时它仍可能有值。
    `state` 是读回的当前运行态，记录格式与本机相同的按本格式完整解析，标出记录格式的（头读不到或记录格式不同）只经公共部分读出；
    这一行显示不了（公共部分读不出、按本格式解析不了、清单要显示的字段读不出或类型不对）时为 None，即这一行无法读取。
    `detached` 是 run 的后台执行标记（ADR 0034），与运行态存在同一处、读回即有；它是执行环境属性，所以不进 RunState、只作为列举项的
    字段出现。只对记录格式与本机相同、读得出的行给出，其余（标出记录格式的行与无法读取的行）为 None。
    `header` 是提交记录头部那一对值（记录格式版本、写出版本），提交记录不存在或内容解析不了（含记录格式版本不是整数）时为 None；
    写出版本不是字符串时那一项为 None，头照旧（`serialize.listing_header`）。
    `deadline_at` 是提交记录里的运行期限（ADR 0054 决策二），带时区；与头部同一次读出，只对记录格式与本机相同的 run 读
    （`serialize.listing_deadline`），读不到（头读不到、记录格式不同、没有这一项或不是合法的期限）为 None。清单的期限提示
    用它（ADR 0041 决策七「人读形态」）。
    """

    run_id: str
    status: Status | None
    state: RunState | None
    detached: bool | None
    header: tuple[int, str | None] | None
    deadline_at: datetime | None


@dataclass(frozen=True)
class RunStateRead:
    """先按 run 级状态判断是否已结束的一次读运行态（`RunStore.load_run_state_unless_finished` 的返回）。判据在
    `serialize.run_state_read` 一处，两个 run store 共用。三种结果由结构化字段分出，判断不看任何说明文字：

    - **已结束**（`finished` 为真）：`status` 是公共部分读出的终态；其余部分不解析，`state` 与 `error` 都为 None（run 是否结束只看
      run 级状态，ADR 0054 决策六末条）。
    - **未结束且读得出**：`status` 是 pending 或 running，`state` 是按本格式完整解析的运行态（与 `load_run_state` 同一处解析）。
    - **读不出**（`unreadable` 为真）：`state` 为 None，`error` 是解析的原异常（`serialize.UNREADABLE_RECORD_ERRORS` 的口径）；
      `status` 在公共部分读得出、run 未结束而其余部分解析不了时是那个状态，公共部分读不出时为 None。
    """

    status: Status | None
    state: RunState | None = None
    error: Exception | None = None

    def __post_init__(self) -> None:
        # 参数形态的校验：三种结果各自的字段组合，不参与任何判定
        if self.finished:
            shaped = self.state is None and self.error is None
        elif self.error is not None:
            shaped = self.state is None
        else:
            shaped = self.status is not None and self.state is not None
        if not shaped:
            raise ValueError(f"运行态的读取结果字段不相符：status={self.status}, state={'有' if self.state is not None else '无'}, "
                             f"error={self.error!r}")

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def unreadable(self) -> bool:
        return self.error is not None

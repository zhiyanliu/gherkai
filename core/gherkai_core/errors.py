"""core 的类型化异常（ADR 0028）。

放 core 而非 adapter：schedule 要 catch 它做 network 重试判定，若定义在 adapter 里会让
core 反依赖 adapter（违反核心注入接口「adapter 一律由组合根注入」的约定，见 ports.py 模块头）。adapter 抛、core 接。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gherkai_core.model import RunState, Status


class WorkerExitError(RuntimeError):
    """worker 进程以非零退出码结束（ADR 0024「退出码约定」/ 0034 机制二「退出信息」）。

    子进程 adapter 经 `wire.raise_for_worker_exit` 把非零退出码翻成本异常（ADR 0028「关键不变量:退出码携带 network 信号」节），
    `exit_code` 带原码：正码多为 worker 自报（崩溃 / 会话清理失败的 1、Nova worker 加载使用方 steps 失败的 2、网络故障的 80）；
    被信号强杀时为负码（SIGKILL 为 -9）。云端后端的退出码不经本异常：退出观察者把它写成退出记录，推进器在投影里交给终结函数
    （缺退出码时落的平台侧哨兵与归因见 ADR 0034 机制二「退出码缺失」条）。

    终结函数据有类型的 `exit_code` 判「退出码非零」一行，不从消息文本里解析；消息由终结函数按码给出，异常消息不进 job 的说明。
    """

    def __init__(self, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class WorkerNetworkError(WorkerExitError):
    """worker 以「网络/SSL 瞬时故障」专用退出码退出（建连失败、重试耗尽，ADR 0028）。

    子进程 adapter 经 `wire.raise_for_worker_exit` 把该退出码翻成本异常；schedule 据此把 job 记 error_type="network_error"，
    并在「会话未起（零 step_done）」时选择性重试整个 job。是 WorkerExitError 的子类（exit_code 恒为网络故障退出码）。
    """

    def __init__(self, message: str, exit_code: int = 80) -> None:
        super().__init__(exit_code, message)


class EventProtocolViolation(ValueError):
    """worker 发出的一条事件不合协议：不是 UTF-8 文本、不是 JSON，或过不了协议核对（ADR 0024「事件的读法」条）；云端另有 events 表
    里的条目形态不合（ADR 0024「DynamoDB 作 events-out 传输」节「条目形态」条）。

    事件行的解析一处（`wire.decode_event_line` 与 `wire.event_from_line`）的全部核对都只抛本类型；云端读端（`DdbEventLog`）核条目
    形态时也抛它，说明写明是条目的哪一个属性、不合哪一条与实际的类型标记，不回显取值。只带说明：`str()` 即违约的那一句，写明哪一种
    事件、哪一个字段、不合哪一条，回显的取值已脱敏、截断并只含 ASCII；不带供逻辑用的结构化字段，调用方据类型分辨、不解析说明。解析器
    自身的原错误（解码错误、JSON 语法错误）挂在 `__cause__` 上，不进说明。是 ValueError 的子类，接 ValueError 的调用方照常接得住。
    """


class EventStreamFailed(RuntimeError):
    """本机后端执行期间，一个 job 的事件流出了异常而 worker 还活着（ADR 0042 决策七第 1 条）：一条事件写不进事件库
    （`EventRecordWriteFailed`），或 worker 发出的一行解析不出（`EventLineUnparseable`）。

    子进程 adapter 读事件通道时抛出这两个子类之一，事件流到此为止：出异常的那一行不交给调用方、不进事件库，之后的行不再读。前台的
    调度循环与后台推进进程的启动器都据本类型按停止宽限停掉这个 worker，判定跟随这个 job 的首次停止决定（ADR 0034 机制二「事件流
    截断」小节）：后台推进进程的判定由事件库投影得出，没有进库的那一行与之后的事件在判定里缺席，所以前台同样不采用它们，同一种情形
    两种执行方式得到同一个判定。

    消息是给使用方看的整句，`str()` 即得：它是这个 job 的事件流截断的原因，两种执行方式原样交给终结函数（前台由调度循环交出，后台
    写进退出记录的「事件流截断」一项），终结函数据此给出决定判定的那一句或截断的事实（`project.finalize_job`）。调用方据类型分辨，
    不解析消息；worker 自己以非零退出码结束是 `WorkerExitError`，不是本类型。`scope_id` 是这个 job 的标识，`cause` 是原错误（同时在
    `__cause__` 里）。
    """

    def __init__(self, message: str, scope_id: str, cause: BaseException) -> None:
        super().__init__(message)
        self.scope_id = scope_id
        self.cause = cause


class EventRecordWriteFailed(EventStreamFailed):
    """worker 的一条事件写不进报告目录里这个 run 的事件库：子进程 adapter 在旁路落库的回调抛错时抛出（ADR 0042 决策七第 1 条）。

    `cause` 是落库时的原错误。说明只写发生了什么与怎么处理磁盘；到控制台核对会话的提示不在这一句里，由终结函数按「事件流被截断过」
    这一事实另接（`project.TRUNCATION_CHECK_HINT`），不合协议的截断与判定出自超时或中止时同样带上（ADR 0034 机制二「事件流被截断过时
    无论判定为何」条）。
    """

    def __init__(self, scope_id: str, cause: BaseException) -> None:
        super().__init__(f"这个 job 的事件记录写不进报告目录（{cause}），已停止这个 job；请检查报告目录所在磁盘的空间与读写权限之后"
                         "重新执行", scope_id, cause)


class EventLineUnparseable(EventStreamFailed):
    """worker 在事件通道上发出的一行解析不出（ADR 0042 决策七第 1 条）：不是 UTF-8 文本、不是 JSON，或过不了协议核对（ADR 0024
    「事件的读法」条）。子进程 adapter 先解析、解析得出才落库，所以这一行不进事件库：本机「事件流被截断过」这一事实只记在退出记录
    的「事件流截断」一项里，坏行再进库就多出第二个事实源（ADR 0042 决策七第 1 条）。

    worker 违约时 `cause` 恒为 `EventProtocolViolation`，解码错误或 JSON 语法错误一类的原错误挂在它的 `__cause__` 上；解析代码
    自身出错时 `cause` 是那个异常，同样按这一行解析不出处理。说明是「worker 异常：」加 `cause` 的那一句，前台与后台逐字相同。
    """

    def __init__(self, scope_id: str, cause: BaseException) -> None:
        super().__init__(f"worker 异常：{cause}", scope_id, cause)


class UnsupportedDefinitionSchema(ValueError):
    """提交记录的 run 记录格式版本不是本读端的那一个（ADR 0037 决策 7）：这个 run 由别的格式写出，读端不读它的其余记录。

    读端只认一个值、只比是否相等，不分大小，也不为别的值留读法分支；缺这个号的记录读作 0。`found` / `supported` 是两边的记录格式
    版本，`cli_version` 是提交记录里原样的写出版本（只记不比；来自记录、不受信，可能缺席或不是字符串），供说明点名由哪个版本写出。
    给使用者的说明不取本异常的文字，在 `run_status` 一处按这几个字段拼出（`format_mismatch_view_message` 与
    `format_mismatch_settle_reason`）。
    """

    def __init__(self, found: int, supported: int, *, cli_version: object = None) -> None:
        super().__init__(f"提交记录的 run 记录格式版本是 {found}，本读端读写的是 {supported}")
        self.found = found
        self.supported = supported
        self.cli_version = cli_version


class DefinitionContractError(ValueError):
    """definition 的结构违约（ADR 0048 决策 3）：非桌面目标没有设备请求、应用条目不完整、设备请求字段不成对等。
    写 definition 之前（组合根）与推进器读 definition 时各核一次；plan 形态的 Job 不走它（那一形态本来就没有设备请求）。"""


class RunAlreadyExists(FileExistsError):
    """建 run 时这个 run 已经存在（`RunStore.create_run`，ADR 0054 决策五）：本机是把暂存目录改名成 run 标识时目标已是非空目录
    （ADR 0030 决定四），云端是头的条件写被挡下而认不出是这一次写成的、或 jobs 对象换了几次新键都被「键不存在才写」的条件挡下
    （逐步的判据见 `DynamoDBRunStore.create_run`，ADR 0030 决定六「建 run 是条件写」条）。被这一次调用自己先前已写成的结果挡下时
    云端认得出、按建成处理，不抛本类型。已有的记录都没有改；云端可能留下这一次写出、没有记录指向的 jobs 对象。

    是 FileExistsError 的子类，但调用方判断「run 已存在」只认本类型：本机与 run 同名的位置被文件、符号链接或挂载点占着时，改名以
    别的 OSError 失败（如 NotADirectoryError），报告目录的路径上有悬空的符号链接时建目录抛普通的 FileExistsError，那些是写记录
    失败，不是 run 已存在。`run_id` 供调用方写进说明；消息是整句，`str()` 即得。
    """

    def __init__(self, run_id: str) -> None:
        super().__init__(f"run {run_id} 已存在，不重新建立")
        self.run_id = run_id


class RunCreationUncertain(RuntimeError):
    """云端建 run 的最后一步（写运行态）以读写错误失败，这个 run 有没有建成不确定（`DynamoDBRunStore.create_run`，ADR 0030 决定六
    「建 run 的次序与失败时留下的」一项）。

    SDK 会自动重发出错的请求，最后得到的是错误也不说明此前的哪一次没有在服务端生效，所以不按错误的种类再分：运行态那一步的读写错误
    一律是本类型。运行态写成了，后端已开始执行这个 run；没有写成，这个 run 没有运行态、不被推进，按标识查不到它。此前各步（jobs
    对象、提交记录的头）的读写错误不包成本类型、原样抛出：那时运行态还没有写，这个 run 确定没有建成。

    `run_id` 供调用方写进说明，原错误在 `__cause__` 里。它不是 botocore 的异常：按 `gherkai_runtime.compose.is_botocore_error` 认
    云端读写失败的入口接不住它，建 run 的调用方须先于那一支显式接住它。本机建 run 是一次原子的改名，没有这种情形，不抛本类型。
    """

    def __init__(self, run_id: str) -> None:
        super().__init__(f"写入 run {run_id} 的运行状态时出错，不确定这个 run 有没有建成")
        self.run_id = run_id


class RunAlreadyEnded(RuntimeError):
    """前台执行收尾时 run 级已是终态：本次执行结束之前，别处已把这个 run 记为已结束（ADR 0054 决策五「执行方服从记录」）。

    `RunPersistence.finalize` 在两种情形下抛出：收尾时停手信号已经成立（执行中已发现 run 被别处结束），或收尾的结束写被已有的终态
    挡下。已有的终态不被覆盖，报告也不生成（报告只由使 run 成为终态的那次写的写入方生成）。得知 run 已结束之后，本次执行不再存判定
    明细、也不再写终态，结果以记录为准。

    `recorded` 是得知之后为说明读回的完整运行态，调用方据它说明记录里的状态与原因（run 级 `message`）；没有读回完整的运行态时为 None。
    `status` 是读到的 run 级状态：有 `recorded` 时取它的，否则是调用方给出的、只按公共部分读出的那一个（记录的其余部分解析不了时只有
    它），这时说明里只给状态、不给原因。它有两种来源：收尾的结束写被挡下之后判断 run 是否已结束时读到的（`RunPersistence.finalize`
    第 3 步）；停手信号已成立而完整读回失败时，另按 run 级状态读一次所得的终态（同一处第 2 步）。两者都没有（完整读回与 run 级状态
    都没有读出）时为 None，结论不变，只是说明里给不出记录的状态。
    """

    def __init__(self, run_id: str, recorded: RunState | None, *, status: Status | None = None) -> None:
        self.run_id = run_id
        self.recorded = recorded
        self.status = recorded.status if recorded is not None else status
        state = f"（{self.status.value}）" if self.status is not None else ""
        super().__init__(f"run {run_id} 在本次执行结束之前已被记为已结束{state}，本次的结果没有覆盖它")


class NamedDetailMissing(FileNotFoundError):
    """运行态里点名的那一份判定明细读不到（ADR 0030 决定三「点名」条），由 `named_details.load_named_details` 抛出。

    两种情形：这个标识下没有明细（`found_scope_id` 为 None）；读回的那一份属于另一个 job（`found_scope_id` 是它的 scope_id）。正常
    写序下被点名的那一份必已存下、且就是这个 job 的，读不到只会是存放处或运行记录被外部删改，所以按记录残缺处理，不把这个 job 当作没有
    明细。是 OSError 的子类：前台收尾由此落进运行期读写记录失败的出口，explain 以退出码 2 结束并给出这句说明。

    `run_id`、`scope_id`（运行态里的这个 job）、`result_id`（它点名的标识）与 `found_scope_id` 供调用方按需取用；消息是给使用方看的
    整句，`str()` 即得。
    """

    def __init__(self, run_id: str, scope_id: str, result_id: str, *, found_scope_id: str | None = None) -> None:
        if found_scope_id is None:
            why = "运行记录指向的那一份不在判定明细的存放处，可能已被删除"
        else:
            why = f"运行记录指向的那一份属于 job {found_scope_id}，不是这个 job 的，运行记录或判定明细可能被改动过"
        super().__init__(f"run {run_id} 中 job {scope_id} 的判定明细读不到（标识 {result_id}）：{why}")
        self.run_id = run_id
        self.scope_id = scope_id
        self.result_id = result_id
        self.found_scope_id = found_scope_id


class FeatureContractError(ValueError):
    """用例契约违约（feature 写法或配置违约），拒绝运行（ADR 0019/0025）：engine 冲突、多 @scope 值、步骤关键字判不出等。
    按「是什么」命名而不按「在哪一步被发现」命名：parse 与 scope 两层都会抛，run 与 plan 都会遇到，不专属 plan 阶段。

    定义在此（而非 scope.py）：parse 与 scope 两层都会抛（parse 抛会与 scope→parse 的依赖成环），
    共享错误类型归 errors.py（同 WorkerNetworkError 的安置理由）。scope.py re-export 保既有 import 路径。
    """

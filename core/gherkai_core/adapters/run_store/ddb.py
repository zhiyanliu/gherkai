"""DynamoDBRunStore（ADR 0030 决定六）：RunStore port 的 DynamoDB 实装。

对拍 `LocalRunStore` 的行为（同一批 round-trip/生命周期/报错语义），只换落点为 DDB。**云端 adapter，需 boto3**
（`gherkai-core[aws]` optional extra，缺它 import 本模块不崩、构造时才友好报错，守 [0016] 窄腰）。

表 schema（决定六）：单表、分区键字段 `run_id` + 排序键字段 `item_type`（取值 `'META'`/`'STATE'`）——
提交记录的头与 RunState **分两 item**（同 run_id、item_type 各异；同分区键下一次 Query 可一次捞回该 run 的两个 item）：
- **META item**（提交记录的头，ADR 0030 决定六「云端提交记录」条）：`{run_id, item_type='META', schema_version, cli_version,
  deadline_at, jobs_ref, meta_json=<运行定义去掉 jobs 之后的 json.dumps>}`（三个顶层属性是 meta_json 里同名键的副本，见 `create_run`）。
  运行定义的 jobs 整份在产物桶里的 jobs 对象（同包 `jobs_object.py`），`jobs_ref` 是它的 `s3://` 地址；头不随 job 数增长。提交记录
  **write-once（create_run）/ read-whole（load_run_meta）**，从不单元素更新，所以 meta_json 整体存 JSON 字符串。
- **STATE item**：`{run_id, item_type='STATE', status, status_group, started_at?, ended_at?, high_water_mark?, message?,
  claim_count, write_seq, jobs=<原生 Map>}`（`?` = omit-when-None；`message` 是 run 级说明，随结束写的两个入口 `end_run` 与
  `end_run_as_error` 写入；
  `high_water_mark` 与 `claim_count` 是本 item 的两个数值属性，读回 Decimal 转 int——前者只在无状态批量运行的投影写时有值，投影写的
  ConditionExpression 按它做数值守卫，见 ADR 0034 机制三；后者是认领计数，create_run 恒写、认领成功时原子加一、缺属性读作 0，
  见 ADR 0034 机制三「run 级状态只进不退」条①；`write_seq` 是写入序号，见 `_write_seq_increment`；`status_group` 是由
  run 级 `status` 派生的状态分组、状态分组索引的分区键，写入规则见 `status_group`），另有两个
  **可选顶层标记**：`detached`（后台执行标记，只作描述、不参与任何判断：只进 `list-runs --json` 的 `detached` 键，ADR 0034 端到端
  cloud 1b「触发过滤不看后台执行标记」、ADR 0041 决策七）与 `worker_task_def_arns`（ADR 0038，清理 pass 的运行中 run 引用检查经
  状态分组索引读 `live` 分组里各 run 的这个属性，DDB 侧要查得动才摊到顶层）。
  这类顶层附加属性只在 create_run 时写下；之后的写全是 update_item，不提及的属性原样保留。
  jobs **必须原生 Map** 才能 `SET jobs.#sid.<属性>` 按 scope_id 单元素刷；其 entry 全是 str（无 float），
  原生 Map 无 Decimal 顾虑。jobs 的写法有两种：认领、投影与 `update_job_state` 按 scope_id 逐属性写单个 job，条目里不认识的属性
  不提及；`commit_job_states`、`end_run` 与结束写的 error 变体 `end_run_as_error` 以写入序号为条件整体替换 jobs（ADR 0034 机制三②）：
  前两者的替换内容由按模型读到的运行态算出，读到的条目里不认识的属性并进去，error 变体只认运行态的公共部分、读到的条目原样复制
  （ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）。条目里另有一个不属于模型的属性：认领写下的认领标记 `claim_token`
  （见 `_CLAIM_TOKEN_ATTR`），前两者只把它并回写后仍为 running 的条目。

字段仍源于 `serialize`（单一真理源）：`run_meta_to_dict` 的产出拆成两份，jobs 进 jobs 对象、其余进 meta_json；STATE 的标量 + jobs 各 entry
的字段集取自 `run_state_to_dict`，只是 jobs 的**容器形状**在本 adapter 从 list 特化成 Map（非第二真理源）。

列举（`list_runs`，ADR 0041 决策七「云端实现」）经 runs 表的状态分组索引找 run_id（分区键 `status_group`、排序键 `run_id`，
只有 STATE item 带分组属性，ADR 0030 决定六），再用 `BatchGetItem` 强一致读回 STATE 与 META；索引名由组合根经构造参数注入
（命名真源在 runtime，core 不 import 它）。守 ADR 0038 的红线：runs 表随历史单调增长，本 adapter 不 Scan。

建表责任在 IaC/组合根、非本 adapter——adapter 假定表已存在（决定六；测试由 conftest fixture 建表）。
"""
from __future__ import annotations

import json
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from gherkai_core.adapters._boto import require_boto3
from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
from gherkai_core.errors import DefinitionContractError, RunAlreadyExists, RunCreationUncertain, UnsupportedDefinitionSchema
from gherkai_core.model import (
    TERMINAL_STATUSES,
    DefinitionHeader,
    JobState,
    RunListing,
    RunMeta,
    RunState,
    RunStateRead,
    Status,
)
from gherkai_core.run_deadline import deadline_from_iso
from gherkai_core.run_status import (
    CommitOutcome,
    RunEnding,
    check_commit_write,
    check_new_run,
    check_running_write,
    commit_applied,
    ending_applied,
)
from gherkai_core.serialize import (
    JOB_STATE_KEYS,
    RUN_RECORD_FORMAT_VERSION,
    UNFINISHED_STATUS_VALUES,
    UNREADABLE_RECORD_ERRORS,
    WRITE_SEQ_KEY,
    CommonPartUnreadable,
    common_run_status,
    definition_from_json,
    definition_schema_version,
    full_run_state,
    listed_status,
    listing_deadline,
    listing_header,
    listing_row,
    run_meta_from_dict,
    run_meta_to_dict,
    run_state_read,
    state_integer,
    write_seq_of,
)

# 排序键字段名（区分同一 run 的 definition/运行态 item，见决定六）——用 item_type 不用缩写 sk
_ITEM_TYPE_ATTR = "item_type"
_META = "META"    # item_type 取值：definition item
_STATE = "STATE"  # item_type 取值：运行态 item

# STATE item 顶层属性：本 run 用到的 worker task-def revision ARN 列表（ADR 0038「不变量」清理 pass 的
# 运行中 run 引用检查按它判断某 revision 是否仍被引用——definition 里也有同一批 ARN，但那在 meta_json
# 字符串内、DDB 查不动，故**同时**摊平成顶层属性，沿用 `detached` 顶层标记先例）。
# **写端在此、读端的命名真源在 `gherkai_runtime.names.STATE_WORKER_TASK_DEF_ARNS_ATTR`**：core 是窄腰下层、
# 不 import 组合根共享层，故字面量两处各有；漂移由 runtime 侧的对拍测试挡（那里能同时 import 两边）。
_WORKER_TASK_DEF_ARNS_ATTR = "worker_task_def_arns"

# STATE item 顶层属性：状态分组，runs 表状态分组索引的分区键（ADR 0030 决定六「runs 表只有一个 GSI」条）。META item 不带它，
# 索引的稀疏由此构造。写端在此、读端的命名真源在 `gherkai_runtime.names`（`STATE_STATUS_GROUP_ATTR`、`STATUS_GROUP_LIVE`），
# 字面量两处各有的理由与漂移护栏同上条。
_STATUS_GROUP_ATTR = "status_group"
_STATUS_GROUP_LIVE = "live"  # 非终态共用的分组值；不与任何 Status 值相同，终态分组取终态的状态值


def status_group(status: Status) -> str:
    """run 级状态 → 状态分组（ADR 0030 决定六）：非终态取 `live`，终态取该终态的状态值。

    写入规则：每一处写 run 级 `status` 的地方都由本函数从这次写入的 `status` 算出分组、写在同一次写里（put_item 经
    `_state_scalars`，update_item 经 `_run_status_assignment`）；不写 run 级 `status` 的写不碰分组属性，写之前缺它的记录写之后
    仍缺，这类写有投影的标量一步，以及投影里 pending 的那些 job 的逐 job 写。分组只服务这个索引；本机后端没有索引，不写它。
    """
    return status.value if status in TERMINAL_STATUSES else _STATUS_GROUP_LIVE


def _run_status_assignment(status: Status) -> tuple[str, dict, dict]:
    """update_item 里写 run 级 `status` 的 SET 片段，连同由它派生的状态分组（同一次写，写入规则见 `status_group`）。

    返回（片段, ExpressionAttributeNames, ExpressionAttributeValues），调用方并入各自的表达式；`#st` 与条件里的 `#st` 同指
    `status`，占位值名 `:rst` / `:rsg` 不与各调用方条件里的占位值重名。"""
    return ("#st = :rst, #sg = :rsg",
            {"#st": "status", "#sg": _STATUS_GROUP_ATTR},
            {":rst": status.value, ":rsg": status_group(status)})


# STATE item 顶层属性：写入序号（ADR 0030 决定六「STATE item 带写入序号」条、ADR 0034 机制三②）。只在 DDB 一侧有，不进 RunState：
# 本机的写在文件锁内读改写，不需要它。属性名 `serialize.WRITE_SEQ_KEY` 与读法 `serialize.write_seq_of` 在 core 的公共部分那一处（它属
# 云端的公共部分），这里只写它。


def _write_seq_increment() -> tuple[str, dict, dict]:
    """update_item 里把写入序号加一的 SET 片段（create_run 写初值 0；ADR 0030 决定六「STATE item 带写入序号」条）。

    改变了整体替换所写内容（jobs 与 run 状态）的写在同一次写里带上它：认领、终态写、结束写的两个入口，以及投影的逐 job 写（它只在这次
    写提及的字段与库中此刻的值至少一项不同时写成）。执行中的写 `update_job_state` 写成即带上、不比较内容。投影的标量一步只写 HWM，
    不带它：整体替换不写 HWM，那一步没有可被盖掉的内容。理由：整体替换 jobs 的写入口只以「序号等于读到的值」为条件，一次改变了这些
    内容而不加一的写若落在整体替换的读与写之间，就会被那次整体替换盖掉；不改变这些内容的写若也加一，只会把以序号为条件的写挤去重读
    （ADR 0034 机制三②与「逐 job 写：内容不变不写，注定不成立的不发」段）。缺属性按 0 起算（`if_not_exists`，同认领计数）。返回
    （片段, ExpressionAttributeNames, ExpressionAttributeValues），占位名 `#ws`、占位值 `:ws0` / `:ws1` 不与各调用方重名。"""
    return ("#ws = if_not_exists(#ws, :ws0) + :ws1", {"#ws": WRITE_SEQ_KEY}, {":ws0": 0, ":ws1": 1})


# 整体替换 jobs 的三个写入口条件不成立时重读再算（ADR 0034 机制三②）：每次条件不成立都说明读与写之间有别的写落下。至多重试
# _REPLACE_MAX_RETRIES 次，第 k 次重试之前等 _REPLACE_BACKOFF_S * 2 ** (k - 1) 秒：并发的投影按 job 逐个写、每次改变了内容的写都让
# 序号加一，一个 job 多的 run 上它持续的时间可能长于一次读与写，退避让这次写在它写完之后再读。全部重试用尽约等十秒，仍不成立即抛
# `RunStateWriteContended`。
_REPLACE_MAX_RETRIES = 10
_REPLACE_BACKOFF_S = 0.01


class RunStateWriteContended(RuntimeError):
    """`commit_job_states`、`end_run` 或 `end_run_as_error` 重读再算的次数用尽，每一次都被读与写之间落下的别的写挡下：这次没有写成，
    运行态不因它改变。调用方按写不进运行态处理（与存储不可达同类）。`table` 是 runs 表名，`run_id` 是这个 run，`attempts` 是写的
    次数。"""

    def __init__(self, table: str, run_id: str, attempts: int) -> None:
        super().__init__(f"写入运行状态表 {table} 里 run {run_id} 的状态时，连续 {attempts} 次都有同时进行的其他写入先落下，"
                         "这次没有写成；请稍后重试。")
        self.table = table
        self.run_id = run_id
        self.attempts = attempts


class RunStateUnreadable(ValueError):
    """读到的 STATE 读不出：闸的第一步（`read_state_common`）与结束写的 error 变体（`end_run_as_error`）读到的运行态公共部分读不出
    （`serialize.common_run_status`：run 级状态读不出，或 run 未结束而 jobs 的形态、各条目的状态或写入序号不合，见 `_common_status`）；
    或闸的第二步按本格式读其余部分读不出（`state_from_common`）。抛出它的写入口这次没有写，运行态不变。端口上的写入口读到公共部分读不出
    时不抛它，抛 `serialize.CommonPartUnreadable`，与 `load_run_state` 对同一条目抛出的相同（本机 adapter 同样如此），处置与显示完整
    运行态的命令因而对这条记录说同一句（ADR 0054 决策八「等待中的 status --wait」）。

    云端后端各入口共用的闸按「运行态读不出」处理它（ADR 0054 决策九「落实时，后端各入口先过同一道闸」第一步与第二步末项：只记
    日志、不写、不推进、不清扫），不按读写失败处理。它是 ValueError 的子类，落在 `serialize.UNREADABLE_RECORD_ERRORS` 的「读到了内容而解析不了」
    口径之内，按这一口径处理读不出的调用方（如处置）对它同样处理；单设一个类型，是为了让调用方与 STATE 不存在（返回 None 或 False）、
    run 已结束分得清。`table` 是 runs 表名，`run_id` 是这个 run。"""

    def __init__(self, table: str, run_id: str, what: str) -> None:
        super().__init__(f"读取运行状态表 {table} 里 run {run_id} 的状态记录时发现{what}，记录读不出，这次没有改写它。")
        self.table = table
        self.run_id = run_id


# 列举的读回（ADR 0041 决策七「云端实现」）：BatchGetItem 每次请求至多 100 个键（DynamoDB 服务限额）；返回的未处理键带退避
# 重试、次数有界，首次重试前等 _BATCH_GET_BACKOFF_S 秒、之后每次翻倍。
_BATCH_GET_MAX_KEYS = 100
_BATCH_GET_MAX_RETRIES = 5
_BATCH_GET_BACKOFF_S = 0.05
# 读回只取运行态、detached 标记、头部与运行期限要用的属性（写入序号在内：公共部分的解析对未结束的 run 核它的形态，与闸同一套判据）：
# META 的 meta_json 带额外请求头与会话预热地址，清单用不到，不随清单传回；worker_task_def_arns 只服务清理的引用检查。投影只减少传回的
# 数据，读量仍按整个 item 计。
_LISTING_ATTRS = ("run_id", _ITEM_TYPE_ATTR, "status", "started_at", "ended_at", "high_water_mark", "message", "claim_count",
                  "jobs", "detached", WRITE_SEQ_KEY, "schema_version", "cli_version", "deadline_at")


class RunListingIncomplete(RuntimeError):
    """列举 run 时批量读回重试耗尽、仍有 run 没有读回（ADR 0041 决策七「云端实现」）：不给出缺行的清单，调用方按读不到这个后端
    处理（`list-runs` 以退出码 2 结束）。`table` 是 runs 表名，`missing` 是没有完整读回的 run 数：重试耗尽那一批里剩下的，加上
    因此不再发出的后续各批里的；此前各批已完整读回的不计。按页补读时（`limit` 给出）每页单独读回，只计出错的这一页，还没有查到的
    后续各页不在其内。"""

    def __init__(self, table: str, missing: int, retries: int) -> None:
        super().__init__(f"读取运行状态表 {table} 时重试 {retries} 次后仍有 {missing} 个 run 没有读回（通常是读取被限流），"
                         "为免给出缺行的清单，这次没有列出；请稍后重试。")
        self.table = table
        self.missing = missing


def _schema_version_attr(item: dict) -> int:
    """META item 顶层的 schema_version 属性 → 整数：缺这个属性读作 0（1.5 之前写出、没有这个号的记录）；DDB 把数值还成 Decimal，须为整数值；
    显式 null（DDB 的 NULL 类型，读回为 None）、bool、字符串、带小数的值都是定义违约——与本机读头（serialize.definition_schema_version）
    同一口径：区分「缺键」与「值为 null」，不静默转换。"""
    from decimal import Decimal

    from gherkai_core.errors import DefinitionContractError

    if "schema_version" not in item:
        return 0
    v = item["schema_version"]
    if isinstance(v, bool):
        raise DefinitionContractError(f"META 的 schema_version 须为整数，现为 {v!r}")
    if isinstance(v, int):
        return v
    if isinstance(v, Decimal) and v == v.to_integral_value():
        return int(v)
    raise DefinitionContractError(f"META 的 schema_version 须为整数，现为 {v!r}")


# jobs Map 条目里属于 JobState 模型的属性（已知键集）：模型的键集登记在 `serialize.JOB_STATE_KEYS`，云端条目以 scope_id 为 Map 的键、
# 条目里没有 scope_id 这一项。整体替换 jobs 的两个按模型的写入口据它分出读到的条目里不认识的属性并进要写下的条目，执行中的写据它
# 逐属性写模型里的键（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）。
_JOB_ITEM_KEYS = JOB_STATE_KEYS - {"scope_id"}

# jobs Map 条目里的认领标记（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）：认领的那次条件写写下，每次认领随机生成
# `_CLAIM_TOKEN_BYTES` 个字节、以十六进制存成字符串；条件不成立时据它认出被这一次自己先前已生效的那次写挡下（`_stopped_by_its_own_claim`）。
# 它是云端运行存储自己的属性：不进 JobState，也不在 `_JOB_ITEM_KEYS` 之内（放进已知键集，执行中的写会把它当作这次没有值的模型键删去）。
# 标记只为 running 的 job 留，条目因它增加的字节以同时在执行的 job 数为界：终态写与按模型算出的结束写把这个 job 写成别的状态时去掉
# 标记，写后仍为 running 的条目并回读到的值（`_carried_job_attrs`）；投影的逐 job 写与执行中的写不提及它；结束写的 error 变体原样
# 复制条目，它结束的条目里标记留着，认自己的写时状态一项已把这样的条目排除。
_CLAIM_TOKEN_ATTR = "claim_token"
_CLAIM_TOKEN_BYTES = 8  # 64 位，十六进制 16 个字符


def _job_state_to_item(js: JobState) -> dict:
    """JobState → DDB Map entry（字段集同 serialize；session_id、claimed_at、点名的标识 result_id 与 job 级说明 message 用
    omit-when-None，读回 .get 得 None，ADR 0030 决定五、决定六）。键都在 `_JOB_ITEM_KEYS` 之内。

    按模型写 jobs 的各处都经这里（结束写的 error 变体原样复制读到的条目、只改未结束条目的 status 与 message，不经这里）：建 run 的
    初始条目与执行中的写写下的模型键没有标识（只由终态写写下）；终态写与按模型算出的结束写整体替换 jobs 时（`_replace_state`），
    已点名的 job 的标识随条目一并写回，结束写因此不抹去此前各 job 的点名。"""
    d: dict = {"status": js.status.value}
    if js.session_id is not None:
        d["session_id"] = js.session_id
    if js.claimed_at is not None:
        d["claimed_at"] = js.claimed_at
    if js.result_id is not None:
        d["result_id"] = js.result_id
    if js.message is not None:
        d["message"] = js.message
    return d


def _carried_job_attrs(entry: dict | None, status: Status) -> dict:
    """整体替换 jobs 时，从读到的一个 jobs Map 条目并回写下的条目的属性：不在已知键集内的属性（别的写方写下、本版本不认识的）原样
    保留，其中的认领标记只在写后这个 job 的状态 `status` 仍为 running 时保留（见 `_CLAIM_TOKEN_ATTR`）。条目不在时为空。"""
    carried = {k: v for k, v in (entry or {}).items() if k not in _JOB_ITEM_KEYS}
    if status != Status.RUNNING:
        carried.pop(_CLAIM_TOKEN_ATTR, None)
    return carried


def _job_state_from_item(scope_id: str, m: dict) -> JobState:
    return JobState(scope_id=scope_id, status=Status(m["status"]),
                    session_id=m.get("session_id"), claimed_at=m.get("claimed_at"), result_id=m.get("result_id"),
                    message=m.get("message"))


def _state_scalars(state: RunState) -> dict:
    """RunState 顶层标量 → DDB 属性（status + omit-when-None 的起止、hwm 与 message + 恒写的认领计数，对齐
    serialize.run_state_to_dict），另加由 status
    派生的状态分组（不在 serialize 里：它只服务 DDB 的索引，写入规则见 `status_group`）。"""
    d: dict = {"status": state.status.value, _STATUS_GROUP_ATTR: status_group(state.status)}
    if state.started_at is not None:
        d["started_at"] = state.started_at
    if state.ended_at is not None:
        d["ended_at"] = state.ended_at
    if state.high_water_mark is not None:
        d["high_water_mark"] = state.high_water_mark  # ADR 0034 机制三（数值属性；无状态批量运行投影写时有）
    if state.message is not None:
        d["message"] = state.message  # run 级消息（ADR 0037 决策 7）
    d["claim_count"] = state.claim_count  # 认领计数（ADR 0034 机制三「run 级状态只进不退」条①）：恒写，数值属性
    return d


def _run_state_from_item(item: dict) -> RunState:
    """STATE item → RunState（jobs 原生 Map → dict[scope_id, JobState]）。读运行态的两种读法与列举共用这一处，解析点只有一个。jobs 是
    判定轴上的属性、恒写：缺这个属性读不出（KeyError），不读成空（读成空会让结束写把这个 run 记成 passed，ADR 0037 决策 7「读的一方」）。"""
    jobs = {
        sid: _job_state_from_item(sid, m)
        for sid, m in item["jobs"].items()
    }
    return RunState(
        run_id=item["run_id"],
        status=Status(item["status"]),
        jobs=jobs,
        started_at=item.get("started_at"),
        ended_at=item.get("ended_at"),
        # 两个数值属性读回是 Decimal，与本机同一处读法转成 int（`serialize.state_integer`）：高水位缺属性为 None（还没有过投影写），
        # 认领计数缺属性读作 0
        high_water_mark=state_integer(item, "high_water_mark", missing=None),
        message=item.get("message"),
        claim_count=state_integer(item, "claim_count", missing=0),
    )


def _item_at_failed_condition(error) -> dict | None:
    """条件不成立的 update_item 或 put_item（带 `ReturnValuesOnConditionCheckFailure="ALL_OLD"`）带回的条目：条件判断那一刻的整个
    item，转成与 resource 层读回相同的形态；条目不存在、或错误里没有带回条目时为 None。boto3 的 resource 层只转换成功的响应，出错
    响应里的条目仍是带类型标注的原始形态。"""
    raw = error.response.get("Item")
    if raw is None:
        return None
    from boto3.dynamodb.types import TypeDeserializer
    return TypeDeserializer().deserialize({"M": raw})


def _stopped_by_its_own_claim(error, scope_id: str, token: str) -> bool:
    """条件不成立的认领是否被这一次自己先前已生效的那次写挡下（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）：随错误带回
    的条目里这个 job 是 running、认领标记等于这次写下的 `token`。错误里没有带回条目、条目里没有这个 job 时都不是。

    标记回答的是「这次写是不是这一次认领写的」：别的认领方写下的是它自己随机生成的标记，与这次写下的不等，认领时刻与这一次相同时
    也是如此；两次认领随机生成的标记恰好相同的情形不在防范之内。状态一项排除标记还在而 job 已不是 running 的条目（结束写的 error
    变体原样复制条目，它结束的条目里标记留着）。"""
    jobs = (_item_at_failed_condition(error) or {}).get("jobs")
    entry = jobs.get(scope_id) if isinstance(jobs, dict) else None
    return (isinstance(entry, dict) and entry.get("status") == Status.RUNNING.value
            and entry.get(_CLAIM_TOKEN_ATTR) == token)


def _header_from_item(item: dict) -> tuple[int, str | None]:
    """META item 顶层的（记录格式版本, 写出版本）：`peek_definition_header` 与列举共用。写出版本原样，类型不核。"""
    return _schema_version_attr(item), item.get("cli_version")


def _listed_from_live(row: RunListing, live: Sequence[Status]) -> bool:
    """经 `live` 分组找到的行是否列出（ADR 0041 决策七「云端实现」「本机与云端的不对称」）：按读回的 run 级状态（`RunListing.status`）
    判定，显示不了的行同样按它：读回为未被请求的非终态的不列出；读回已到终态的与 run 级状态读不出的照常列出、不复筛。"""
    return row.status is None or row.status in TERMINAL_STATUSES or row.status in live


# ---- 云端后端各入口共用的闸用到的两种读的结果（ADR 0054 决策九「落实时，后端各入口先过同一道闸」）。只在 DDB adapter 上 ----

@dataclass(frozen=True)
class StateCommonPart:
    """强一致读到的 STATE 条目按运行态的公共部分解读的结果（`DynamoDBRunStore.read_state_common`，闸的第一步；公共部分的形态见 ADR
    0037 决策 7「运行态的公共部分」）。

    status 是公共部分解析读出的 run 级状态（`serialize.common_run_status`）；item 是读到的整个条目，按本格式读其余部分时用
    （`DynamoDBRunStore.state_from_common`），不再读一次。"""

    run_id: str
    status: Status
    item: dict = field(repr=False, compare=False)

    @property
    def ended(self) -> bool:
        """run 是否已结束：只看 run 级状态（ADR 0037 决策 7：读方判断 run 是否结束只看 run 级 `status`，状态分组只供索引查询）。"""
        return self.status in TERMINAL_STATUSES


@dataclass(frozen=True)
class SubmissionHead:
    """强一致读到的提交记录的头（整个 META 条目，ADR 0030 决定六「云端提交记录」条），没有取 jobs 对象（`DynamoDBRunStore.read_head`，
    闸的第二步）。item 是读到的整个条目，拼回整份运行定义时用（`DynamoDBRunStore.meta_from_head`），头只读这一次。"""

    run_id: str
    item: dict = field(repr=False, compare=False)

    def schema_version(self) -> int:
        """头里的记录格式版本：顶层的数值属性 `schema_version`，缺这个属性读作 0，不是整数抛 DefinitionContractError。位置与读法属跨版本
        不变的约定（ADR 0037 决策 7），别的格式写出的 run 由此认出。"""
        return _schema_version_attr(self.item)

    @property
    def cli_version(self):
        """写出这份记录的命令行工具版本：顶层属性原样（可能缺席，类型不核），来自记录、不受信，只用于说明。"""
        return self.item.get("cli_version")

    def deadline(self) -> datetime:
        """头顶层的运行期限 `deadline_at`（meta_json 里同名键的副本，ADR 0054 决策二「落点是运行定义」一段），解析成带时区的 datetime；
        缺这个属性、不是字符串、不是带时区的合法时刻或由它推出的时刻越出可表示的范围，抛 DefinitionContractError。

        只给运行态读不出、不读整份运行定义的那一支用：后端到期结束遇到它时只取头里的记录格式版本与期限确认时刻（ADR 0054 决策九「落实时」
        一段第一步）。调用方先核记录格式版本是本格式的，再读它：别的格式的头不按本格式解读。解析与读整份运行定义时共用
        `run_deadline.deadline_from_iso`。"""
        value = self.item.get("deadline_at")
        try:
            return deadline_from_iso(value)
        except ValueError:
            raise DefinitionContractError(
                f"提交记录的头里的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 {value!r}）") from None


class DynamoDBRunStore:
    """RunStore 的 DynamoDB 实装（组合根注入 boto3 表资源 + 表名）。行为对拍 LocalRunStore。"""

    def __init__(self, table, *, jobs_objects: S3JobsObjects | None = None, detached: bool = False,
                 list_index_name: str | None = None) -> None:
        """table：boto3 dynamodb.Table 资源（组合根注入；建表责任在 IaC，adapter 假定已存在）。

        jobs_objects：提交记录里 jobs 对象的存取（ADR 0030 决定六「云端提交记录」条的「装配」一项）。要建 run 或读整份运行定义的组合根
        注入它；只读头的（不带 `--wait` 的 `status`、`list-runs` 等）可以不注入。None（默认）时 `create_run` 与 `load_run_meta` 在任何
        读写之前抛错（装配缺失），对所有 run 都抛、与 run 的内容无关；其余方法照常。没有把 jobs 内联进头的形态。

        detached：本组合根是否「无状态批量运行的 submit」——True 则 create_run 的 STATE item 带 `detached=true` 顶层标记。它只作描述
        （`list-runs --json` 的 `detached` 键），触发过滤与云端后端各入口都不看它（ADR 0034 端到端 cloud 1b「触发过滤不看后台执行
        标记」）。执行环境属性、不进 core 模型。

        list_index_name：列举用的状态分组索引名（ADR 0041 决策七；命名真源在 runtime，组合根注入）。只有 `list_runs` 用它；
        None（默认）时其余方法照常，调用 `list_runs` 即抛错（装配缺失）。就绪与否由组合根在装配时核，本 adapter 不查。
        """
        require_boto3("DynamoDBRunStore")
        self._table = table
        self._jobs_objects = jobs_objects
        self._detached = detached
        self._list_index_name = list_index_name

    def _require_jobs_objects(self) -> S3JobsObjects:
        """建 run 与读整份运行定义要用的 jobs 对象存取；没有注入即抛（装配缺失，与 `list_runs` 缺索引名同一种处理）。"""
        if self._jobs_objects is None:
            raise RuntimeError("本进程的 RunStore 没有配置提交记录里 job 列表的存取，建不了 run、也读不了整份提交记录"
                               "（配置缺失：起 RunStore 的地方须注入 jobs_objects）")
        return self._jobs_objects

    # ---- 生命周期写入口（ADR 0030 决定六）----

    def create_run(self, meta: RunMeta, initial_state: RunState) -> None:
        """run 开始：依次写 jobs 对象（运行定义的 jobs，产物桶里）、META（提交记录的头）、STATE（初始运行态，jobs 原生 Map），
        三次都是条件写，只在 run 不存在时整体成立（ADR 0030 决定六「建 run 是条件写」条，ADR 0054 决策五）。

        **次序是契约**：jobs 对象先于头，读者照头里的地址去取时它已在；头先于 STATE，kicker 由 STATE 的 INSERT 触发（ADR 0034 端到端
        cloud 1b 的写序不变量），触发时头必已在。

        **是否已存在只由这几次条件写裁定**，建 run 之前不先读：jobs 对象「键不存在才写」，META 与 STATE「条目不存在」。不覆盖已有的
        jobs 对象由它的条件写保证、不靠随机段不相撞：没有这个条件时，两次建 run 恰好得到同一个键，后到的一方会在它的头被拒之前就换掉
        先到一方的 jobs，写之前先读一次也挡不住读与写之间的另一方。

        **被这一次调用自己先前已写成的结果挡下时认出来、按建成处理**（ADR 0030 决定六「建 run 是条件写」条）：带条件的写第一次请求
        已在服务端生效、响应没有回来时，SDK 自动重发，重发被第一次写下的内容挡下。三步各自这样处理：
        - jobs 对象得到 412：换一个新键再写（`S3JobsObjects.put`），先前那个对象没有记录指向、留下。
        - 头被条件挡下：这次写带 `ReturnValuesOnConditionCheckFailure="ALL_OLD"`，条件不成立时错误里带回已有的头、不另读。带回的
          `jobs_ref` 等于这一次写下的地址，头即是这一次写成的，接着写 STATE；不等或没有带回条目，抛 `RunAlreadyExists`，不再写
          STATE。地址里的随机段是这一次调用生成的，别的调用写不出同一个地址。
        - STATE 被条件挡下：头已确认是这一次的，别的调用要先写成头才写得到 STATE，所以这个 STATE 只可能出自这一次先前的那次写，
          按建成返回、不读。前提是记录只经端口写入：绕过端口删去头而留下 STATE 时，它也按建成返回，已有的 STATE 不被覆盖。

        各步失败时留下的原样留下、不补偿：jobs 对象的写失败或被挡下，头与 STATE 都没有写，桶里可能留下这一次写成、没有记录指向的
        对象（也可能一个也没有写成）；头被别的 run 挡下，留下这一次写出、没有记录指向的 jobs 对象；头的写以读写错误失败，留下这次
        写出的 jobs 对象，其中一次请求可能已写下指向它的头；STATE 的写以读写错误失败，头与 jobs 对象留在原处，其中一次请求可能已写下
        STATE。STATE 写没写成即这个 run 建没建成：没有 STATE 的 run 不被推进，按 run 标识读 STATE 读不到，经状态分组索引也找不到它
        （分组只在 STATE 上）。所以 jobs 对象与头这两步的读写错误原样抛出：那时 STATE 还没有写，头即使已写下也不使这个 run 被推进或
        被查到，这个 run 确定没有建成；STATE 这一步的读写错误包成 `RunCreationUncertain`（原错误在 `__cause__`）：SDK 的重发使最后
        得到的错误不说明此前的请求没有生效，这个 run 有没有建成不确定。调用方按写记录失败报出，后一种说明不确定（ADR 0030 决定六
        「建 run 的次序与失败时留下的」一项）。

        没有注入 jobs 对象的存取即抛（装配缺失），先于没有 job 的运行定义的检查与任何读写。"""
        from botocore.exceptions import BotoCoreError, ClientError

        jobs_objects = self._require_jobs_objects()
        check_new_run(meta)  # 没有 job 的运行定义不建（先于任何写）
        run_id = meta.run_id
        meta_dict = run_meta_to_dict(meta)
        jobs_ref = jobs_objects.put(run_id, meta_dict.pop("jobs"))
        ccf = self._table.meta.client.exceptions.ConditionalCheckFailedException
        try:
            self._table.put_item(Item={
                "run_id": run_id,
                _ITEM_TYPE_ATTR: _META,
                # 记录格式版本、写出版本与运行期限是 meta_json 里同名键的副本（ADR 0037 决策 7、ADR 0054 决策二），值恒同（同一份
                # meta_dict）：只读头的各处用投影只取它们、不解析 meta_json、不取 jobs 对象
                "schema_version": meta_dict["schema_version"],
                "cli_version": meta_dict["cli_version"],
                "deadline_at": meta_dict["deadline_at"],
                "jobs_ref": jobs_ref,
                "meta_json": json.dumps(meta_dict, ensure_ascii=False),
            }, ConditionExpression="attribute_not_exists(run_id)", ReturnValuesOnConditionCheckFailure="ALL_OLD")
        except ccf as e:
            seen = _item_at_failed_condition(e)
            if seen is None or seen.get("jobs_ref") != jobs_ref:
                raise RunAlreadyExists(run_id) from e
            # 挡下它的头指向这一次写下的 jobs 对象：是这一次先前写成的头，接着写 STATE
        state_item = self._state_item(meta, initial_state)
        try:
            self._table.put_item(Item=state_item, ConditionExpression="attribute_not_exists(run_id)")
        except ccf:
            return  # 头是这一次的，挡下它的 STATE 只可能出自这一次先前的那次写
        except (BotoCoreError, ClientError) as e:
            raise RunCreationUncertain(run_id) from e

    def _state_item(self, meta: RunMeta, initial_state: RunState) -> dict:
        """create_run 的 STATE item：初始运行态原样写入，另带只在建 run 时写下的顶层标记与写入序号的初值 0。"""
        return {
            "run_id": meta.run_id,
            _ITEM_TYPE_ATTR: _STATE,
            **({"detached": True} if self._detached else {}),  # 后台执行标记：只作描述，触发过滤与后端各入口都不看它
            # worker revision ARN 摊平进 STATE（ADR 0038）：omit-when-None/空 —— 本机后端与旧 definition
            # 无此值时不落属性（清理 pass 的 `contains` 过滤对缺属性的 item 天然不匹配，语义即「未引用」）。
            # 值取 definition 的 worker_task_defs，**去重后排序**成 list：属性只服务「有没有引用某 ARN」的
            # 存在性判定，稳定顺序让 item 可比对（两引擎共用同一 revision 时不留重复项）。
            **({_WORKER_TASK_DEF_ARNS_ATTR: sorted(set(meta.worker_task_defs.values()))}
               if meta.worker_task_defs else {}),
            **_state_scalars(initial_state),
            WRITE_SEQ_KEY: 0,  # 之后改变了 jobs 或 run 状态的 update_item 加一（见 `_write_seq_increment`）
            "jobs": {sid: _job_state_to_item(js) for sid, js in initial_state.jobs.items()},
        }

    def update_job_state(self, run_id: str, job_state: JobState) -> bool:
        """执行中的写（语义见 RunStore port）：按 scope_id 逐属性写 STATE.jobs 里一个条目的模型键，只发**一次** update_item。写入的
        不是 running、带点名的标识或带 job 级说明，即抛 ValueError（`run_status.check_running_write`），不发写。

        **逐属性写模型里的键**（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）：已知键集（`_JOB_ITEM_KEYS`）里这次有值的键
        SET，这次没有值的键 REMOVE，与本机整项替换模型键的结果相同；条目里不认识的属性与认领标记（`_CLAIM_TOKEN_ATTR`）不提及、原样
        保留。不整个替换条目：那样会抹掉别的写方写下、本版本不认识的属性，也会抹掉认领标记，之后认领的重发认不出自己的写。

        #sid 用 ExpressionAttributeNames 承载任意 scope_id（含 / : 中文，绕开保留字/特殊字符）；条目里的各属性名同样经占位名。

        **条件与写在同一次 update_item 里，不先读后写**（ADR 0034 机制三「run 级状态只进不退」条③）：STATE 存在、run 级为 pending
        或 running（run 到终态之后不再接受写，ADR 0054 决策五）、这个 job 在 Map 里且为 pending 或 running（不臆造 job；终态只写
        一次，ADR 0031 决定一·补）。写成时同一次写把 run
        级写成 running（连同状态分组，见 `status_group`）：写下的 job 是 running、run 未结束，按取法 run 即为 running（ADR 0031
        决定三）。
        条件不成立时这次写带回条件判断那一刻的 STATE（`ReturnValuesOnConditionCheckFailure`），据它分辨原因，不另读：
        - 没有带回条目：STATE 不存在，抛 FileNotFoundError。
        - run 级已是终态：返回 False。判断按公共部分（`serialize.common_run_status`，与别的写入口同一处），其余部分解析得了解析不了
          都一样；公共部分读不出抛它的 `CommonPartUnreadable`。
        - 否则（这个 job 已是终态，或不在 Map 里）：不写，返回 True。
        返回值因而是条件判断那一刻 run 是否仍未结束，由条件写本身给出。写成时写入序号加一（见 `_write_seq_increment`）。
        """
        check_running_write(job_state)
        ccf = self._table.meta.client.exceptions.ConditionalCheckFailedException
        run_set, run_names, run_values = _run_status_assignment(Status.RUNNING)
        seq_set, seq_names, seq_values = _write_seq_increment()
        written = _job_state_to_item(job_state)
        # status 是 DDB 保留字；jobs.#sid.#st 与 run 级同名，共用占位名。其余模型键各用一个占位名，不必逐个核对哪些是保留字
        sets, removes = ["jobs.#sid.#st = :running"], []
        names = {"#sid": job_state.scope_id, **run_names, **seq_names}
        values = {":pending": Status.PENDING.value, ":running": Status.RUNNING.value, **run_values, **seq_values}
        for key in sorted(_JOB_ITEM_KEYS - {"status"}):
            names[f"#j_{key}"] = key
            if key in written:
                sets.append(f"jobs.#sid.#j_{key} = :j_{key}")
                values[f":j_{key}"] = written[key]
            else:
                removes.append(f"jobs.#sid.#j_{key}")  # 这次没有值的模型键删去；属性本来不在时这一项不改任何东西
        update = "SET " + ", ".join([*sets, run_set, seq_set]) + (" REMOVE " + ", ".join(removes) if removes else "")
        try:
            self._table.update_item(
                Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE},
                UpdateExpression=update,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ConditionExpression=("attribute_exists(run_id) AND #st IN (:pending, :running) "
                                     "AND jobs.#sid.#st IN (:pending, :running)"),
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
            return True
        except ccf as e:
            seen_item = _item_at_failed_condition(e)
        if seen_item is None:
            raise FileNotFoundError(f"update_job_state：STATE 不存在（须先 create_run）：{run_id}")
        return common_run_status(seen_item, cloud=True) not in TERMINAL_STATUSES

    # ---- 条件写（ADR 0034 机制三/四、ADR 0054 决策五）----
    # DDB 原生 ConditionExpression 做原子 CAS——对位 local 的 fcntl 文件锁（DDB 单 item 写天然原子、
    # 无需外部锁）。真 DDB 条件写行为由 ADR 0034 地基实测坐实（真 DDB 上 stale HWM 写被 CCF 挡、同 hwm 重复写
    # 幂等）；仓库内单测是 moto、与 local 逐条对拍（core/tests/test_conditional_writes.py）。
    # CCF=ConditionalCheckFailedException。

    def try_claim_job(self, run_id: str, scope_id: str, *, claimed_at: str | None = None) -> bool:
        """CAS：仅当 jobs[scope_id].status == 'pending' 且 run 未收尾才置 'running'（机制四）。CCF → False，被这一次自己先前已
        生效的那次写挡下时除外（见下）。

        同一条条件写把 run 级置 'running'（ADR 0034 机制三「run 级状态只进不退」条①）：顶层 `#st` 与 `jobs.#sid.#st`
        路径不重叠、可在同一更新表达式里写。条件不成立的三种原因（已被别的认领方认领、job 不在 Map 里、run 已收尾）不区分，
        都不该由这次认领起 task；run 已收尾后不再接受新认领，此前已成功的认领不由此撤销。HWM 不变。
        随写 claimed_at（timeout 起算点，ADR 0034「job timeout」节）——与 status 同一条原子条件写。run 级连同状态分组一起写
        （见 `status_group`）：条件保证写之前 run 级非终态，库中分组本来就是 live，这次是同值写。
        认领计数在同一条写里加一（ADR 0034 机制三「run 级状态只进不退」条①）：缺属性按 0 起算（`if_not_exists`，与读端缺键读作 0、local 的读改写对拍）。
        写入序号同样在这条写里加一（见 `_write_seq_increment`）。同一条写还在这个 job 的条目里写下这次调用随机生成的认领标记
        （`_CLAIM_TOKEN_ATTR`），它不是模型键，读回的 JobState 里没有它。

        **被这一次自己先前已生效的那次写挡下时认出来、返回 True**（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）：
        第一次请求已在服务端写成、响应没有回来时 SDK 自动重发，重发被第一次写下的 `running` 挡下。这次写带
        `ReturnValuesOnConditionCheckFailure="ALL_OLD"`，条件不成立时错误里带回条件判断那一刻的 STATE、不另读；带回的条目里这个 job
        是 running、认领标记等于这次写下的，才认作被自己挡下（`_stopped_by_its_own_claim`），不看认领时刻，也不看 SDK 报告的重发次数，
        不给认领时刻的认领同样认得出。认出来时调用方照常起 task；认领计数与写入序号只由第一次写加过一次，被挡下的那次没有写。
        """
        token = secrets.token_hex(_CLAIM_TOKEN_BYTES)
        run_set, run_names, run_values = _run_status_assignment(Status.RUNNING)
        seq_set, seq_names, seq_values = _write_seq_increment()
        update = "SET jobs.#sid.#st = :running, " + run_set + ", #cc = if_not_exists(#cc, :zero) + :one, " + seq_set
        values = {":running": Status.RUNNING.value, ":pending": Status.PENDING.value, ":zero": 0, ":one": 1, **run_values,
                  **seq_values}
        if claimed_at is not None:
            update += ", jobs.#sid.claimed_at = :ca"
            values[":ca"] = claimed_at
        update += f", jobs.#sid.{_CLAIM_TOKEN_ATTR} = :tk"
        values[":tk"] = token
        try:
            self._table.update_item(
                Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE},
                UpdateExpression=update,
                ExpressionAttributeNames={"#sid": scope_id, "#cc": "claim_count", **run_names, **seq_names},
                ExpressionAttributeValues=values,
                # 仅当该 job 当前是 pending、run 级未收尾才认领
                ConditionExpression="jobs.#sid.#st = :pending AND #st IN (:pending, :running)",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
            return True
        except self._table.meta.client.exceptions.ConditionalCheckFailedException as e:
            return _stopped_by_its_own_claim(e, scope_id, token)

    def project_state(self, run_id: str, state: RunState) -> bool:
        """投影写（语义见 RunStore port）：put_item 表达不了逐 job 的条件，拆成两步，先标量、后逐 job，每一步各自带条件。

        **标量一步只推进 HWM、不写 run 状态、不加写入序号**：条件是库中 HWM 不大于这次投影的 HWM（缺属性同样成立）且 run 未结束
        （机制三①）；条件不成立（stale，或 run 已结束）即返回 False，不发逐 job 写。HWM 不在整体替换所写的内容里，这一步不把写入序号
        加一（见 `_write_seq_increment`）。

        **逐 job 写**（ADR 0034 机制三「② 的 job 级半边落地形态」段）：对每个 job（无效果的 pending 项除外，见末段）**逐属性**
        `SET jobs.#sid.status/.session_id/.claimed_at`，写下的 job 态不越过 running：投影里已有结果的 job 按 running 写，它的终态只由
        终态写记下。每一次逐 job 写的条件有四项：库中 HWM 不大于这次投影的 HWM（与标量一步同一道闸）；库中这个 job 不比投影更推进
        （写 running 时库中为 pending 或 running，写 pending 时库中为 pending）；这次写提及的字段（状态，以及投影带了时的会话、认领
        时刻）至少一项与库中此刻的值不同；run 未结束。被挡下的 job 静默跳过，不区分是哪一项挡下的：库中这个 job 已更推进（库中已是终态
        的 job 不被改写，终态只写一次，ADR 0031 决定一·补）、HWM 已被更高的投影越过、run 已结束（终态写或结束写落在两步之间，ADR 0054
        决策五），这次写都不该落下；内容与库中相同，这次写不必落下；job 不在 Map 里同样被条件挡下，不臆造 job。逐 job 写也带 HWM 的
        条件，因为标量一步之后、逐 job 的各次写之间，HWM 更高的投影可能完成标量写并写下同一个 job 的新值（如执行中 job 的另一个代表
        会话），只看等级与 run 未结束会把旧值写回。

        **内容与库中相同不写**（ADR 0034 机制三「逐 job 写：内容不变不写，注定不成立的不发」段）：比较的是写那一刻库中的值，不是调用方
        读到的 baseline，所以读与写之间别的写方写下同等级而字段不同的值时，这次写照样落下、以本次投影为准。可能缺失的会话与认领时刻
        写成显式的 `attribute_not_exists(...) OR ... <> ...`，不依赖缺失属性的比较怎样求值。逐 job 写只在写成时把写入序号加一：内容不变
        的写若照样加一，以序号为条件的终态写与结束写会被它挤去重读，而它并没有可被整体替换盖掉的内容。
        逐属性而非整个条目：update_item 不碰未提及的属性，投影没带的 session_id 与 claimed_at（claimed_at 只由 try_claim_job 写下、
        事件推演不出）保留库中值，对拍 local 的「投影缺字段回填库中值」，正确性不依赖调用方总传 baseline；认领标记同样不提及、原样
        保留（`_CLAIM_TOKEN_ATTR`）。两步非原子，但每步各自带
        条件，先标量、后 jobs 的次序保证中间态只会是「标量新、job 旧」，等价于一次携带旧 job 视图的合法投影，下一轮投影即收敛。传入的
        run 级 status、started_at、ended_at、message 都不写，库中值保留（started_at 由 create_run 写下）。

        **run 状态随把 job 写成 running 的那次逐 job 写**（ADR 0034 机制三「投影写的 run 状态按 0031 决定三的取法给出」段）：这次写同时
        把 run 状态连同状态分组写成 running（见 `status_group`），条件保证写之前 run 未结束，库中的 run 状态是 pending 或 running。job
        被投影写成 running 与 run 状态成为 running 出自同一次写，没有 run 级领先于 job 级的中间态。标量一步、投影里 pending 的那些 job
        的写与被挡下的写都不写 run 状态：没有 job 被写成 running 时库中的 run 状态原样保留（与 local 对拍），认领写下的 running 也不被
        拿着旧 baseline 的全 pending 投影改回 pending。

        **无效果的 pending 项不发写**（ADR 0034 机制三「逐 job 写：内容不变不写，注定不成立的不发」段「投影里 pending、没有会话与
        认领时刻的 job 不发写」条）：投影里 status 为 pending、session_id 与 claimed_at 都为空的 job 跳过。这类写只提及状态，条件既
        要求库中该 job 为 pending（不比投影更推进），又要求状态与库中不同，两者不能同时成立，写注定被挡下；该 job 不在 Map 里时同样
        被挡下。所以跳过与发出结果相同，依据只在写表达式本身，与调用方是否传 baseline 无关；而每次写都按整个 STATE item 的大小计费。
        三个条件缺一不可：投影一旦带了会话或认领时刻，这次写就可能改变库中值，照常发出。local 不需要同样跳过（锁内整份写回一次，
        写入次数不随 job 数增长）。"""
        new_hwm = state.high_water_mark or 0
        seq_set, seq_names, seq_values = _write_seq_increment()
        bounds = {":pending": Status.PENDING.value, ":running": Status.RUNNING.value}
        # 标量一步与每一次逐 job 写共用的两项条件：库中 HWM 不大于这次投影的 HWM（缺属性同样成立），且 run 未结束
        hwm_ok = "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h)"
        run_open = "#st IN (:pending, :running)"
        ccf = self._table.meta.client.exceptions.ConditionalCheckFailedException
        try:
            self._table.update_item(
                Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE},
                UpdateExpression="SET high_water_mark = :h",  # 只推进 HWM：不写 run 状态与分组，不加写入序号
                ConditionExpression=f"{hwm_ok} AND {run_open}",  # 条件不成立：stale，或 run 已结束
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":h": new_hwm, **bounds},
            )
        except ccf:
            return False
        # 逐 job 单调条件写（ADR 0034 机制三②与「② 的 job 级半边落地形态」段）：生命周期序 pending < running < 终态，写下的 job 态不越过
        # running，仅当库中这个 job 不比投影更推进才写（同为 running 时取本次投影的值；库中已是终态的不改）。嵌套路径与顶层的 run 状态
        # 共用占位名 #st，写法与 try_claim_job 相同
        run_set, run_names, run_values = _run_status_assignment(Status.RUNNING)
        for sid, js in state.jobs.items():
            target = Status.RUNNING if js.status in TERMINAL_STATUSES else js.status  # 投影不越过 running
            if target == Status.PENDING and js.session_id is None and js.claimed_at is None:
                continue  # 无效果的 pending 项不发写（等价性论证见 docstring 末段）
            sets = ["jobs.#sid.#st = :st", seq_set]
            names = {"#sid": sid, "#st": "status", **seq_names}
            values = {":st": target.value, ":h": new_hwm, **bounds, **seq_values}
            if target == Status.RUNNING:
                # 库中这个 job 须为 pending 或 running；run 状态与分组随这次写写成 running。job 不在 Map 里时条件同样不成立（不臆造
                # job，与 local 同样静默跳过；逐属性 SET 的父路径不存在会 ValidationException，条件先把它挡成 CCF）
                job_cond = "jobs.#sid.#st IN (:pending, :running)"
                sets.append(run_set)
                names.update(run_names)
                values.update(run_values)
            else:
                job_cond = "jobs.#sid.#st = :pending"
            # 这次写提及的字段至少一项与库中此刻的值不同（可能缺失的属性写成显式的不存在或不等，见 docstring）
            differs = ["jobs.#sid.#st <> :st"]
            if js.session_id is not None:  # 为 None 即不提及，库中值保留（回填兜底）
                sets.append("jobs.#sid.session_id = :sess")
                values[":sess"] = js.session_id
                differs.append("attribute_not_exists(jobs.#sid.session_id) OR jobs.#sid.session_id <> :sess")
            if js.claimed_at is not None:
                sets.append("jobs.#sid.claimed_at = :cat")
                values[":cat"] = js.claimed_at
                differs.append("attribute_not_exists(jobs.#sid.claimed_at) OR jobs.#sid.claimed_at <> :cat")
            try:
                self._table.update_item(
                    Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE},
                    UpdateExpression="SET " + ", ".join(sets),
                    # 四项条件一律带上（ADR 0034 机制三「② 的 job 级半边落地形态」段）
                    ConditionExpression=f"{hwm_ok} AND {job_cond} AND ({' OR '.join(differs)}) AND {run_open}",
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                )
            except ccf:
                # 库中这个 job 已结束或更推进、HWM 已被更高的投影越过、内容与库中相同，或 run 已结束：保留库中值，不回退
                continue
        return True

    # ---- run 的状态只由 job 的终态算出（ADR 0031 决定三）：两个写入口的作用由 run_status 给出，这里只负责读、写的条件与重试 ----
    # 两者的步骤相同：强一致读 STATE，先按公共部分判断 run 是否已结束（`serialize.common_run_status`，与 error 变体同一处判据，读不出
    # 抛它的 `CommonPartUnreadable`），已结束即按各自的返回值返回、不解析其余部分；未结束的按 run_status 的纯函数从读到的运行态算出要
    # 写下的运行态，再以「写入序号等于读到的值、run 未结束」为条件整体替换 jobs 并写下 run 状态（连同状态分组）；条件不成立即重读再算
    # （ADR 0034 机制三②），次数上限见 `_REPLACE_MAX_RETRIES`。

    def commit_job_states(self, run_id: str, job_states: Sequence[JobState], *, ended_at: str) -> CommitOutcome:
        """带结果的 job 终态写（语义见 RunStore port）：先核不依赖运行态的参数（`run_status.check_commit_write`），每一轮按读到的运行态
        经 `run_status.commit_applied` 算出这次写的作用与结果。

        run 已结束（按公共部分读出的 run 级状态，其余部分解析得了解析不了都一样）时不写、返回 ALREADY_ENDED；给出的 job 在库中都已是
        终态时运行态不变，同样不写、返回 OPEN。否则发一次条件写（见 `_replace_state`），写成即返回这一轮算出的结果，被挡下即重读再算：
        重读到 run 已结束返回 ALREADY_ENDED。每一轮都按这一轮读到的条目合并给出的 job（规则见 `run_status.commit_applied`）：读与写之间
        别的写为它写下的认领时刻在重读之后留下，写下的会话只在给出的 job 没有会话时留下，两者都不被空值覆盖；每一轮用的都是同一组给出的
        job，点名的标识因此不随重读改变。读不到 STATE 抛 FileNotFoundError；参数不合要求时在任何写之前抛 ValueError；公共部分读不出（含
        写入序号不是整数）抛 `CommonPartUnreadable`、不写。重试用尽抛 `RunStateWriteContended`。"""
        job_states = tuple(job_states)
        check_commit_write(job_states)
        for attempt in range(_REPLACE_MAX_RETRIES + 1):
            self._back_off(attempt)
            item = self._read_state_item(run_id)
            if item is None:
                raise FileNotFoundError(f"commit_job_states：STATE 不存在（须先 create_run）：{run_id}")
            if common_run_status(item, cloud=True) in TERMINAL_STATUSES:
                return CommitOutcome.ALREADY_ENDED
            before = _run_state_from_item(item)
            after, outcome = commit_applied(before, job_states, ended_at=ended_at)
            if after is None or after == before:
                return outcome
            if self._replace_state(run_id, item, before, after):
                return outcome
        raise RunStateWriteContended(self._table.name, run_id, _REPLACE_MAX_RETRIES + 1)

    def end_run(self, run_id: str, ending: RunEnding, *, ended_at: str) -> bool:
        """结束写（语义见 RunStore port）：每一轮按读到的运行态经 `run_status.ending_applied` 算出要写下的运行态。

        STATE 不存在、run 已结束（按公共部分读出的 run 级状态，其余部分解析得了解析不了都一样）、或结束写不成立（不结束执行中 job 的
        来路，即 `ending.ends_running_jobs` 为 False，遇到 running 的 job）时返回 False、不写。否则发一次条件写（见 `_replace_state`），
        写成返回 True，被挡下即重读再算：重读到 run 已结束返回 False；不结束执行中 job 的来路重读到读之后落下、还没有结果的认领（出现了
        running 的 job）时，重算得出不成立、返回 False（ADR 0054 决策二后台推进条「收尾与报告」：按继续推进处理）。公共部分读不出（含写入
        序号不是整数）抛 `CommonPartUnreadable`、不写。重试用尽抛 `RunStateWriteContended`。"""
        for attempt in range(_REPLACE_MAX_RETRIES + 1):
            self._back_off(attempt)
            item = self._read_state_item(run_id)
            if item is None:
                return False
            if common_run_status(item, cloud=True) in TERMINAL_STATUSES:
                return False
            before = _run_state_from_item(item)
            after = ending_applied(before, ending, ended_at=ended_at)
            if after is None:
                return False
            if self._replace_state(run_id, item, before, after):
                return True
        raise RunStateWriteContended(self._table.name, run_id, _REPLACE_MAX_RETRIES + 1)

    # ---- 结束写的 error 变体：只写运行态的公共部分（ADR 0030 决定四「error 变体是另一个写入口」条、决定六「两个写入口的步骤」，
    # ADR 0031 决定三「结束写」小节「运行定义不可用、或 run 由别的格式写出时」条）。不在 RunStore 端口上，本机 adapter 没有它 ----

    def end_run_as_error(self, run_id: str, reason: str, *, ended_at: str) -> bool:
        """结束写的 error 变体：把每个未结束的 job 与 run 记为 error，原因与结束时刻由调用方给出。返回是否写成，写成即这次写使 run
        成为终态。只由云端推进器调用：运行定义不可用、或 run 由别的格式写出时（原因取 `run_status` 里的那几句之一）。

        不按本格式的模型解读运行态，也不经 `run_status.ending_applied`：同格式与别的格式写出的 run 都由它结束，所以只读公共部分（run
        级 status、jobs 各条目的 status）与写入序号，判据与闸的第一步同一处（`serialize.common_run_status`）；写的是读到的原始条目，
        不是解析出的视图：条目原样复制，只改未结束的条目。每一轮的步骤：
        1. 强一致读整个 STATE。不存在即返回 False。公共部分读不出即抛 `RunStateUnreadable`、不写（缺状态分组不算读不出，ADR 0030
           决定六「runs 表只有一个 GSI」条）。run 已结束即返回 False、不写：记录保持先使 run 成为终态的那一方的结果；已结束只看 run 级
           状态，其余部分读得出读不出都一样。
        2. 一次 update_item：jobs 以读到的各条目整体替换，状态为 pending 或 running 的条目把 status 写成 error、message 写成 reason，条目
           里其余属性（含认领标记，见 `_CLAIM_TOKEN_ATTR`）与已结束的条目原样复制；run 级 status 与状态分组写成 error，ended_at、message
           写成调用方给的值，写入序号加一；STATE 的其余属性不提及。条件与另两个整体替换的入口相同：写入序号等于读到的值且 run 未结束
           （`_conditional_replace`）。
        3. 条件不成立即重读、回到第 1 步，次数上限与另两个入口相同，用尽抛 `RunStateWriteContended`。超出单条记录大小上限之类不是条件
           不成立的错误原样抛出、不重读。"""
        for attempt in range(_REPLACE_MAX_RETRIES + 1):
            self._back_off(attempt)
            item = self._read_state_item(run_id)
            if item is None:
                return False
            if self._common_status(run_id, item) in TERMINAL_STATUSES:
                return False
            # 未结束：公共部分的解析已核过 jobs 是 Map、各条目的状态是七个取值之一、写入序号的形态
            replaced = {sid: ({**entry, "status": Status.ERROR.value, "message": reason}
                              if entry["status"] in UNFINISHED_STATUS_VALUES else entry)
                        for sid, entry in item["jobs"].items()}
            seen_seq = self._seen_write_seq(run_id, item)
            run_set, run_names, run_values = _run_status_assignment(Status.ERROR)
            seq_set, seq_names, seq_values = _write_seq_increment()
            sets = ["jobs = :jobs", run_set, "ended_at = :e", "#msg = :m", seq_set]
            names = {**run_names, **seq_names, "#msg": "message"}
            values = {":jobs": replaced, ":e": ended_at, ":m": reason, ":pending": Status.PENDING.value,
                      ":running": Status.RUNNING.value, **run_values, **seq_values}
            if self._conditional_replace(run_id, seen_seq, sets, names, values):
                return True
        raise RunStateWriteContended(self._table.name, run_id, _REPLACE_MAX_RETRIES + 1)

    def _common_status(self, run_id: str, item: dict) -> Status:
        """读到的 STATE 按运行态的公共部分解析（`serialize.common_run_status`，判据只在那一处），返回 run 级状态；读不出即抛
        `RunStateUnreadable`，闸凭这个类型按读不出的记录处理。只核公共部分：别的属性 error 变体原样复制、不解读。闸的第一步与 error 变体
        经它；端口上的写入口直接调 `common_run_status`，读不出抛的是 `CommonPartUnreadable`（见 `RunStateUnreadable`）。"""
        try:
            return common_run_status(item, cloud=True)
        except CommonPartUnreadable as exc:
            raise RunStateUnreadable(self._table.name, run_id, exc.what) from exc

    def _seen_write_seq(self, run_id: str, item: dict) -> int | None:
        """读到的 STATE 里的写入序号，三个整体替换 jobs 的写入口共用这一种读法（`serialize.write_seq_of`，与公共部分的解析同一处）：没有
        这个属性为 None（条件取「仍没有这个属性」）；有则须为整数值，在而为 null 同样不是，否则抛 `RunStateUnreadable`。"""
        try:
            return write_seq_of(item)
        except CommonPartUnreadable as exc:
            raise RunStateUnreadable(self._table.name, run_id, exc.what) from exc

    @staticmethod
    def _back_off(attempt: int) -> None:
        """第 attempt 次写之前的等待：第一次（attempt 为 0）不等，此后按 `_REPLACE_BACKOFF_S` 翻倍。"""
        if attempt:
            time.sleep(_REPLACE_BACKOFF_S * 2 ** (attempt - 1))

    def _replace_state(self, run_id: str, seen: dict, before: RunState, after: RunState) -> bool:
        """一次条件写：把 STATE 从读到的 `before` 改成 `after`。写成返回 True；条件不成立返回 False，不改任何东西。

        写的内容：整体替换 jobs（不按 job 逐个写：逐个加条件的表达式随 job 数增长，ADR 0034 机制三②；每个条目带上它点名的标识，
        见 `_job_state_to_item`），run 状态连同状态分组（见 `status_group`；
        run 在这次写里成为终态时分组随之由 live 换成终态值），`after` 与 `before` 不同的结束时刻与 run 级说明，写入序号加一。其余属性
        （开始时刻、HWM、认领计数、顶层附加属性）不提及、原样保留，两个纯函数也不改它们。

        每个条目是 `seen` 里同一个 scope_id 的条目中不在已知键集内的属性，加上按 `after` 写出的模型键（ADR 0030 决定四「改写运行态时
        原样保留不认识的部分」条）；其中的认领标记只并回 `after` 里仍为 running 的条目，这次写把 job 写成别的状态时标记随之去掉
        （见 `_carried_job_attrs`）。已知键不从读到的值并入：并入会把这次应当无值而省去的键按读到的旧值写回。

        条件：写入序号等于 `seen` 里读到的值（读到时没有这个属性即要求仍没有；读法见 `_seen_write_seq`），并且 run 未结束。前一项挡住
        读与写之间落下的、改变了 jobs 或 run 状态的写（这样的写都把序号加一）；后一项使「终态不可变」不只依赖每一次写都加了序号（ADR
        0054 决策五），它也挡住 STATE 已不在的情形。"""
        run_set, run_names, run_values = _run_status_assignment(after.status)
        seq_set, seq_names, seq_values = _write_seq_increment()
        sets = ["jobs = :jobs", run_set, seq_set]
        names = {**run_names, **seq_names}
        seen_jobs = seen.get("jobs") or {}
        jobs = {sid: {**_carried_job_attrs(seen_jobs.get(sid), js.status), **_job_state_to_item(js)}
                for sid, js in after.jobs.items()}
        values = {":jobs": jobs,
                  ":pending": Status.PENDING.value, ":running": Status.RUNNING.value, **run_values, **seq_values}
        if after.ended_at is not None and after.ended_at != before.ended_at:
            sets.append("ended_at = :e")
            values[":e"] = after.ended_at
        if after.message is not None and after.message != before.message:
            sets.append("#msg = :m")
            names["#msg"] = "message"
            values[":m"] = after.message
        return self._conditional_replace(run_id, self._seen_write_seq(run_id, seen), sets, names, values)

    def _conditional_replace(self, run_id: str, seen_seq, sets: list[str], names: dict, values: dict) -> bool:
        """整体替换 jobs 的三个写入口共用的那一次 update_item：在调用方给出的 SET 片段上加两项条件，写入序号等于读到的值 `seen_seq`
        （读到时没有这个属性即为 None，要求仍没有）且 run 未结束（ADR 0030 决定六「两个写入口的步骤」）。写成返回 True；条件不成立
        返回 False，不改任何东西；别的错误（如超出单条记录的大小上限）原样抛出、不重读。values 须已带 `:pending` 与 `:running`。"""
        if seen_seq is None:
            seq_condition = "attribute_not_exists(#ws)"
        else:
            seq_condition = "#ws = :seen"
            values = {**values, ":seen": seen_seq}
        try:
            self._table.update_item(
                Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE},
                UpdateExpression="SET " + ", ".join(sets),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ConditionExpression=f"#st IN (:pending, :running) AND {seq_condition}",
            )
            return True
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def _read_state_item(self, run_id: str) -> dict | None:
        """强一致读回整个 STATE item；不存在返回 None。"""
        return self._table.get_item(Key={"run_id": run_id, _ITEM_TYPE_ATTR: _STATE}, ConsistentRead=True).get("Item")

    def load_run_meta(self, run_id: str) -> RunMeta | None:
        """读整份运行定义（ADR 0030 决定六「云端提交记录」条的「读整份定义」一项）：强一致读头，按头里的 `jobs_ref` 取 jobs 对象，
        与 meta_json 拼回运行定义；头不在返回 None。没有注入 jobs 对象的存取即抛（装配缺失），先于任何读。

        先核头顶层的记录格式版本（与闸读的是同一个属性，ADR 0030 决定六「云端提交记录」条）：不是本读端的即抛
        `UnsupportedDefinitionSchema`（两边的号与写出版本都取自头的顶层），不解析 meta_json、不取 jobs 对象；顶层不是整数是定义违约。
        之后头缺 meta_json 或 `jobs_ref`、meta_json 里的记录格式版本与顶层的不同或另有 jobs、地址或 jobs 对象的内容形态不对、拼回的
        运行定义里有形态不对的字段，都是定义违约（`DefinitionContractError`）。取 jobs 对象的那一次读失败抛 `JobsObjectUnreadable`
        （带错误种类，见 `jobs_object`），它不是定义违约：读端若把可重试的故障当定义违约，会把它永久记成 error。

        等于 `read_head` 之后 `meta_from_head`：云端后端各入口共用的闸把这两步分开做，中间先看头里的记录格式版本。"""
        self._require_jobs_objects()
        head = self.read_head(run_id)
        if head is None:
            return None
        return self.meta_from_head(head)

    def read_head(self, run_id: str) -> SubmissionHead | None:
        """强一致读提交记录的头（整个 META 条目），不取 jobs 对象，不要 jobs 对象的注入；不存在返回 None，读取本身的错误原样抛出。

        云端后端各入口共用的闸的第二步用它（ADR 0054 决策九「落实时，后端各入口先过同一道闸」）：先看头里的记录格式版本
        （`SubmissionHead.schema_version`），不是本格式的不取 jobs 对象；是本格式的再经 `meta_from_head` 拼回整份运行定义，头只读这一次。
        运行态读不出时，后端到期结束只读头里的记录格式版本与期限（`SubmissionHead.deadline`），不拼回运行定义。
        只要记录格式版本、写出版本与期限的各处用 `peek_definition_header`（投影只取这三个属性）。"""
        item = self._table.get_item(Key={"run_id": run_id, _ITEM_TYPE_ATTR: _META}, ConsistentRead=True).get("Item")
        return None if item is None else SubmissionHead(run_id=run_id, item=item)

    def meta_from_head(self, head: SubmissionHead) -> RunMeta:
        """由 `read_head` 读到的头拼回整份运行定义：先核头顶层的记录格式版本，再解析 meta_json、核对其中的副本与顶层相同，再按头里的
        `jobs_ref` 取 jobs 对象，不另读头。没有注入 jobs 对象的存取即抛（装配缺失）。异常同 `load_run_meta`。闸在调用它之前已核过顶层的
        号是后端的，所以从闸来的调用不会得到 `UnsupportedDefinitionSchema`；顶层是本格式、副本不是时两处本该恒同而不同，按定义违约。

        jobs 对象取回之后，拼回运行定义时读到的内容形态不对（如额外请求头不是对象、job 列表里的 scenarios 为 null），按
        `serialize.UNREADABLE_RECORD_ERRORS` 的口径一律归为定义违约：`run_meta_from_dict` 对其中几种形态抛的是 AttributeError、
        TypeError 或 ValueError，不归类就会被调用方当成读取失败，云端推进器对这条记录一再重试、永远结束不了这个 run。只包这一步：
        取 jobs 对象时 S3 之外的异常（注入的句柄不对一类的装配错误）不是记录的内容，原样抛出。"""
        jobs_objects = self._require_jobs_objects()
        found = head.schema_version()
        if found != RUN_RECORD_FORMAT_VERSION:
            raise UnsupportedDefinitionSchema(found, RUN_RECORD_FORMAT_VERSION, cli_version=head.cli_version)
        item = head.item
        meta_json = item.get("meta_json")
        if not isinstance(meta_json, str):
            raise DefinitionContractError("提交记录的头缺 meta_json，或它不是字符串")
        meta_dict = definition_from_json(meta_json)
        if definition_schema_version(meta_dict) != found:
            raise DefinitionContractError("提交记录 meta_json 里的记录格式版本与头的顶层不同")
        if "jobs_ref" not in item:
            raise DefinitionContractError("提交记录的头缺 jobs_ref，找不到其中的 job 列表")
        if "jobs" in meta_dict:
            # job 列表只在 jobs 对象里：两处都有时不知道该信哪一份
            raise DefinitionContractError("提交记录的头里不应有 job 列表")
        meta_dict["jobs"] = jobs_objects.get(head.run_id, item["jobs_ref"])
        try:
            return run_meta_from_dict(meta_dict)
        except (UnsupportedDefinitionSchema, DefinitionContractError):
            raise
        except UNREADABLE_RECORD_ERRORS as exc:
            # 诊断只带异常的类型与原文，不附内容：运行定义里有隧道请求头与预热地址
            raise DefinitionContractError(f"提交记录里的运行定义形态不对（{type(exc).__name__}：{exc}）") from exc

    def peek_definition_header(self, run_id: str) -> DefinitionHeader | None:
        """META item 顶层的记录格式版本、写出版本与运行期限（语义见 RunStore port，ADR 0037 决策 7）；item 不存在返回 None，没有记录
        格式版本读作 0，它不是整数抛 DefinitionContractError，写出版本原样返回、类型不核。一次强一致的 GetItem，ProjectionExpression
        只取这三个属性：不拖回 meta_json、不取 jobs 对象，不要 jobs 对象的注入与产物桶的读权限。"""
        resp = self._table.get_item(
            Key={"run_id": run_id, _ITEM_TYPE_ATTR: _META},
            ConsistentRead=True,
            ProjectionExpression="#sv, #cv, #dl",
            ExpressionAttributeNames={"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"},
        )
        item = resp.get("Item")
        if item is None:
            return None
        header = _header_from_item(item)
        return DefinitionHeader(*header, listing_deadline(header, item.get("deadline_at")))

    def load_run_state(self, run_id: str) -> RunState | None:
        """读回运行态（从 STATE item，jobs 原生 Map → dict[scope_id, JobState]）；不存在返回 None。

        先过公共部分的解析、再完整解析（判据在 `serialize.full_run_state`）：公共部分读不出（如未结束的 run 的写入序号不是整数）抛它的
        `CommonPartUnreadable`，其余部分解析得了也一样。

        ConsistentRead=True（ADR 0030 决定六「读用 ConsistentRead=True」条）：使 run 成为终态的那次写之后立刻读（组装 run 的结果、
        生成报告）要读到这次写。
        """
        item = self._read_state_item(run_id)
        if item is None:
            return None
        return full_run_state(item, cloud=True, parse=_run_state_from_item)

    def load_run_state_unless_finished(self, run_id: str) -> RunStateRead | None:
        """强一致读一次 STATE，先按公共部分判断是否已结束（语义见 RunStore port，判据在 `serialize.run_state_read`，完整解析与
        `load_run_state` 同一处）。不存在返回 None；读取本身的错误原样抛出。"""
        item = self._read_state_item(run_id)
        if item is None:
            return None
        return run_state_read(item, cloud=True, parse=_run_state_from_item)

    def read_state_common(self, run_id: str) -> StateCommonPart | None:
        """强一致读 STATE，先只按运行态的公共部分解读（云端后端各入口共用的闸的第一步，ADR 0054 决策九「落实时，后端各入口先过同一道
        闸」）。不在 RunStore 端口上。

        结果分四种：不存在返回 None；公共部分读不出抛 `RunStateUnreadable`（判据与结束写的 error 变体、两个 run store 的列举是同一处，
        见 `serialize.common_run_status`；缺状态分组不算读不出）；读得出时返回 `StateCommonPart`，run 已结束与未结束由它的 `ended` 分开：
        run 级状态已是终态的即已结束，其余部分读得出读不出都一样。读取本身的错误原样抛出。条目只读这一次：之后按本格式读其余部分用的
        是这次读到的条目（`state_from_common`）。"""
        item = self._read_state_item(run_id)
        if item is None:
            return None
        return StateCommonPart(run_id=run_id, status=self._common_status(run_id, item), item=item)

    def state_from_common(self, common: StateCommonPart) -> RunState:
        """按本格式读运行态的其余部分（闸的第二步，头里的记录格式版本是本格式时）：解析 `read_state_common` 读到的同一个条目，不另读。
        读不出（`serialize.UNREADABLE_RECORD_ERRORS` 的口径）抛 `RunStateUnreadable`，闸按读不出的记录处理。"""
        try:
            return _run_state_from_item(common.item)
        except UNREADABLE_RECORD_ERRORS as exc:
            raise RunStateUnreadable(self._table.name, common.run_id, "其中的内容按本版本的格式读不出") from exc

    # ---- 列举（ADR 0041 决策七「云端实现」）----

    def list_runs(self, statuses: Sequence[Status], *, limit: int | None) -> list[RunListing]:
        """列举（语义见 RunStore port）：按状态分组 Query 索引（run_id 降序），run_id 先去重，再用 `BatchGetItem` 强一致读回每个
        run 的 STATE 与 META（同一批请求，不另起读取）。

        分组由 `status_group` 从所请求的状态算出：所请求的非终态都落在 `live` 分组，只查一次、最先查；所请求的终态各查同名的分组，
        按 `statuses` 的给定顺序。先查 `live` 与 CLI 两次调用的次序同一依据（ADR 0041 决策七「CLI 的合并」）：正常生命周期里
        run 只从 `live` 分组走向终态分组，先查 `live` 才不会漏掉两次查询之间收尾的 run。

        经 `live` 分组找到的行按读回的 run 级状态（`RunListing.status`，显示不了的行同样按它）判定是否列出（端口「不按状态复筛」的
        例外）：读回为所请求的非终态的列出，读回为未被请求的非终态的不列出，读回已到终态的与 run 级状态读不出的照常列出、不复筛。经所请求
        的终态分组找到的行不复筛，照常列出。

        `limit` 为 None 时每个分组分页读完，全部 run_id 收齐后一次读回。`limit` 给出时逐个分组按页补读：每页按还差的可读 run 条数
        取键、读回、解析，凑满或分组读完即停；其间遇到的无法读取的行照常列出、不占名额，读回时 STATE 已不在的行同样不占名额。
        `live` 分组按所请求的各非终态分别计名额：读回状态为某个所请求非终态的可读行计入该状态，该状态已凑满之后的同状态行不列出，
        显示不了的也一样（与本机每个状态只取前 `limit` 条可读的、之后的不读头一致），读回已到终态的行与 run 级状态读不出的行列出、不计入
        任何非终态的名额；每页取的键数是各状态还差的条数之和，各状态都凑满或分组读完即停。终态分组里，前面分组已读回过的 run 不再读回，
        它在本分组是否占名额按已读回的结果定。

        行内容以读回的 STATE 为准；索引里有键而 STATE 已不在的行跳过（item 已删，索引尚未跟上）。每一行先按运行态的公共部分读出 run 级
        状态（与闸同一处判据），再按 META 头里的记录格式解析（`serialize.listing_row`，完整解析与 `load_run_state` 同一处）；头部与
        `peek_definition_header` 同一读法，META 不在或头部解析不了（记录格式版本不是整数）为 None，写出版本不是字符串（如数值属性读回的
        Decimal）只让那一项为 None。Query 与读回的 AWS 错误原样抛出（索引缺失时 Query 以 ValidationException 失败）；读回的未处理键
        重试耗尽抛 `RunListingIncomplete`。
        """
        if self._list_index_name is None:
            raise RuntimeError("本进程的 RunStore 没有配置列举 run 用的索引名，列不出 run"
                               "（配置缺失：起 RunStore 的地方须注入 list_index_name）")
        if limit is not None and limit < 1:
            raise ValueError(f"limit 须为正整数或 None，现为 {limit!r}")
        wanted = list(dict.fromkeys(statuses))
        live = [s for s in wanted if status_group(s) == _STATUS_GROUP_LIVE]
        ended_groups = [status_group(s) for s in wanted if status_group(s) != _STATUS_GROUP_LIVE]
        if limit is None:
            rows = self._list_unbounded(live, ended_groups)
        else:
            rows = self._list_bounded(live, ended_groups, limit)
        rows.sort(key=lambda row: row.run_id, reverse=True)
        return rows

    def _list_unbounded(self, live: list[Status], ended_groups: list[str]) -> list[RunListing]:
        """`limit` 为 None 的列举：各分组分页读完，run_id 去重后一次读回，经 `live` 分组找到的行按 `_listed_from_live` 判定。"""
        from_live = self._query_whole_group(_STATUS_GROUP_LIVE) if live else []
        from_ended = [run_id for group in ended_groups for run_id in self._query_whole_group(group)]
        via_ended = set(from_ended)
        # 先去重再读回：同一 run 可能在索引传播期间同时出现在新旧两个分组，而 BatchGetItem 的同一请求里出现重复的键，整个请求以
        # ValidationException 失败
        rows = self._read_listing_rows(list(dict.fromkeys(from_live + from_ended)))
        return [row for row in rows if row.run_id in via_ended or _listed_from_live(row, live)]

    def _list_bounded(self, live: list[Status], ended_groups: list[str], limit: int) -> list[RunListing]:
        """`limit` 给出的列举：逐个分组按页补读（名额规则见 `list_runs`）。"""
        seen: set[str] = set()  # 已读回过的 run_id（去重理由同 `_list_unbounded`）
        read: dict[str, RunListing] = {}  # 已读回的行；STATE 已不在的不在其中
        listed: dict[str, RunListing] = {}

        def read_page(group: str, want: int, start: dict | None) -> tuple[list[str], dict | None]:
            page, start = self._query_index_page(group, want, start)
            fresh = [run_id for run_id in page if run_id not in seen]
            seen.update(fresh)
            read.update((row.run_id, row) for row in self._read_listing_rows(fresh))
            return page, start

        if live:
            counted = dict.fromkeys(live, 0)  # 各所请求非终态已凑到的可读条数
            start = None
            while True:
                page, start = read_page(_STATUS_GROUP_LIVE, sum(limit - n for n in counted.values()), start)
                for run_id in page:
                    row = read.get(run_id)
                    if row is None or not _listed_from_live(row, live):
                        continue
                    if row.status in counted:
                        if counted[row.status] >= limit:
                            continue  # 该状态已凑满：这一行排在它的前 limit 条可读的之后，显示得了与否都不列出
                        counted[row.status] += row.state is not None
                    listed[run_id] = row
                # 没有下一页即停：一页全是无法读取的行时也在这里结束，不因名额未满而反复查
                if start is None or all(n >= limit for n in counted.values()):
                    break
        for group in ended_groups:
            readable = 0
            start = None
            while True:
                page, start = read_page(group, limit - readable, start)
                for run_id in page:
                    row = read.get(run_id)
                    if row is None:
                        continue
                    listed[run_id] = row  # 经所请求的终态分组找到：不复筛，经 live 分组找到而未列出的这里同样列出
                    readable += row.state is not None
                if readable >= limit or start is None:
                    break
        return list(listed.values())

    def _query_whole_group(self, group: str) -> list[str]:
        """分页读完一个分组的 run_id（run_id 降序）。"""
        run_ids: list[str] = []
        start = None
        while True:
            page, start = self._query_index_page(group, None, start)
            run_ids.extend(page)
            if start is None:
                return run_ids

    def _read_listing_rows(self, run_ids: list[str]) -> list[RunListing]:
        """读回这些 run（须已去重）并解析成列举项，次序同 `run_ids`；STATE 已不在的 run 不出现。`run_ids` 为空时不发请求。"""
        items = self._batch_get_listing_items(run_ids)
        rows: list[RunListing] = []
        for run_id in run_ids:
            state_item = items.get((run_id, _STATE))
            if state_item is None:
                continue
            meta_item = items.get((run_id, _META))
            try:
                header = listing_header(*_header_from_item(meta_item)) if meta_item is not None else None
            except ValueError:  # 记录格式版本不是整数（DefinitionContractError）：头部解析不了，与本机同读作 None
                header = None
            # 运行期限与头部同在 META 里、同一批读回，只对记录格式与本机相同的 run 读（`listing_deadline`）
            deadline = listing_deadline(header, meta_item.get("deadline_at")) if meta_item is not None else None
            rows.append(listing_row(run_id, state_item, listed_status(state_item, cloud=True), header, deadline,
                                    cloud=True, parse=_run_state_from_item))
        return rows

    def _query_index_page(self, group: str, limit: int | None, start: dict | None) -> tuple[list[str], dict | None]:
        """按 run_id 降序读一个状态分组的一页 run_id：`limit` 给出时这一页至多取这么多条（一页可能更少），`start` 是上一页给出的
        续读起点。返回这一页的 run_id 与下一页的起点，没有下一页时起点为 None。"""
        kwargs: dict = {
            "IndexName": self._list_index_name,
            "KeyConditionExpression": "#sg = :g",
            "ExpressionAttributeNames": {"#sg": _STATUS_GROUP_ATTR},
            "ExpressionAttributeValues": {":g": group},
            "ScanIndexForward": False,
        }
        if limit is not None:
            kwargs["Limit"] = limit
        if start is not None:
            kwargs["ExclusiveStartKey"] = start
        resp = self._table.query(**kwargs)
        # 没有游标与空字典游标都按已到末页处理：空字典不标明续读的起点，用它续查不能推进分页，可能反复读同一段而不结束
        return [item["run_id"] for item in resp.get("Items", [])], resp.get("LastEvaluatedKey") or None

    def _batch_get_listing_items(self, run_ids: list[str]) -> dict[tuple[str, str], dict]:
        """强一致读回这些 run 的 STATE 与 META item，返回 {(run_id, item_type): item}；不在的 item 不出现。

        `run_ids` 须已去重。每次请求至多 `_BATCH_GET_MAX_KEYS` 个键（每个 run 两个键）；返回的未处理键带退避重试，
        至多 `_BATCH_GET_MAX_RETRIES` 次，耗尽抛 `RunListingIncomplete`、不返回缺行的结果。
        """
        client = self._table.meta.client
        table_name = self._table.name
        names = {f"#a{i}": attr for i, attr in enumerate(_LISTING_ATTRS)}  # 全部走 names：status、message 等是保留字
        keys = [{"run_id": run_id, _ITEM_TYPE_ATTR: item_type} for run_id in run_ids for item_type in (_STATE, _META)]
        read_options = {"ConsistentRead": True, "ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names}
        got: dict[tuple[str, str], dict] = {}
        for start in range(0, len(keys), _BATCH_GET_MAX_KEYS):
            batch = keys[start:start + _BATCH_GET_MAX_KEYS]
            for attempt in range(_BATCH_GET_MAX_RETRIES + 1):
                resp = client.batch_get_item(RequestItems={table_name: {"Keys": batch, **read_options}})
                for item in resp.get("Responses", {}).get(table_name, []):
                    got[(item["run_id"], item[_ITEM_TYPE_ATTR])] = item
                # 重试只发未处理的键，读取选项每次重新带上（强一致与投影不依赖响应里是否回带）
                batch = ((resp.get("UnprocessedKeys") or {}).get(table_name) or {}).get("Keys") or []
                if not batch:
                    break
                if attempt == _BATCH_GET_MAX_RETRIES:
                    # 没读回的 run 包括这一批剩下的与因此不再发出的后续各批里的（一个 run 只要有一个键没读回就计入）
                    unread = {k["run_id"] for k in batch} | {k["run_id"] for k in keys[start + _BATCH_GET_MAX_KEYS:]}
                    raise RunListingIncomplete(table_name, len(unread), _BATCH_GET_MAX_RETRIES)
                time.sleep(_BATCH_GET_BACKOFF_S * 2 ** attempt)
        return got

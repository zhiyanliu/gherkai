"""wire 协议（ADR 0024）：core↔worker 的 JSON 序列化层 + 退出码约定。

core 把 Job 序列化成 JSON 喂 worker stdin；worker 逐行吐 ADR 0024 事件到专用事件通道（fd，号经
EVENTS_FD 传给 worker；非 stdout——stdout 留给引擎 SDK 噪声，ADR 0024 三通道分离），
core 读行反序列化成 model.Event。这是两端（core 子进程 adapter + 语言无关的 worker）共用的形状约定。

事件行的解析与协议核对只在这里一处（`decode_event_line` 与 `event_from_line`，ADR 0024「事件的读法」条）：三种执行方式共用，
输入只有一行事件文本、不带 job 定义，违约只抛 `errors.EventProtocolViolation`；各事件类型认识的字段是一张声明式的表
（`EVENT_SPECS`），分派、核对次序与字段变异护栏都读它。

事件行之外，协议还有一条 **out-of-band 通道：worker 退出码**（桌面 worker 建连失败发生在 scope_started 之前、
不发 scope_done，事件通道上至多有会话事件、没有能承载失败原因的判定事件，ADR 0024「退出码约定」/ 0028）——
故 `EX_WORKER_NETWORK` 与「退出码 → 异常」的翻译也归这里，各 Engine adapter 只负责把自己传输里的码取出来交给它
（见文件末段）。

设计：Job 经手写映射写成 JSON；事件按 "type" 字段分派、按字段表取值回正确的 Event 子类。
保持手写映射（不靠 dataclasses.asdict 自动），因为 wire 形状是跨语言契约——
worker 可能是 Python 或 Node，两端都按这里的 JSON 形状实现，必须显式、稳定。
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from gherkai_core.errors import EventProtocolViolation, WorkerExitError, WorkerNetworkError
from gherkai_core.redact import redact_secrets
from gherkai_core.model import (
    SESSION_ORIGINS,
    SESSION_RELEASES,
    Cost,
    DeviceFarmRequest,
    Event,
    Job,
    ReportRef,
    ResourceUri,
    Scenario,
    ScenarioDone,
    ScenarioStarted,
    ScopeDone,
    ScopeStarted,
    SessionClosed,
    SessionOpened,
    Status,
    Step,
    StepArgument,
    StepDone,
    StepSkipped,
    StepStarted,
    Target,
    Votes,
)


# ============================================================================
# core → worker：Job 序列化
# ============================================================================


def _argument_to_json(arg: StepArgument | None) -> dict | None:
    if arg is None:
        return None
    if arg.kind == "docString":
        return {"kind": "docString", "content": arg.content}
    return {"kind": "dataTable", "rows": [list(r) for r in (arg.rows or ())]}


def _step_to_json(step: Step) -> dict:
    d: dict = {"index": step.index, "keyword": step.keyword, "text": step.text}
    arg = _argument_to_json(step.argument)
    if arg is not None:
        d["argument"] = arg
    return d


def _scenario_to_json(sc: Scenario) -> dict:
    return {
        "id": sc.id,
        "name": sc.name,
        "steps": [_step_to_json(s) for s in sc.steps],
    }


# worker 协议版本（ADR 0024「worker 协议版本与 job 行的键」、ADR 0037 决策 7）：worker 与它的执行方之间交换的内容只有这一个号，
# **两个方向各带**——能力自述的 `schema_version`（worker 到 core，由 compose 核）与 job 行的 `schemaVersion`（core 到 worker，由 worker
# 建会话前核）写的都是它。两边只比是否相等：读到的整数与自己的不等即按版本不同处置，不留读法分支；缺席或不是整数不读作 0
# （怎样处置见 ADR 0037 决策 7 总则 1）。一次改动要不要加号按 ADR 0037 决策 7「加号的纪律」判。两个 worker 各持一个同值常量，经 engines/fixtures/job-lines.json
# 的 golden 与它钉成相等。它与 run 记录格式版本（`serialize.RUN_RECORD_FORMAT_VERSION`）是两个号，各自编号，取值相同只是巧合。
# 值不取 1：1.4 的能力自述把 1 用作它自己的格式号，含义不同。
WORKER_PROTOCOL_VERSION = 2


def job_to_json(job: Job) -> dict:
    """Job → JSON dict（喂 worker stdin，ADR 0024 输入形状）。

    必有键恒写、不适用的值写 null（ADR 0024「worker 协议版本与 job 行的键」、0048 决策 3）：`schemaVersion` 恒写；`timeoutS` 供
    worker 建会话前与 max_session_s 比较作自检、桌面 worker 另据它设定浏览器会话的服务端存活上限；协议仍允许它为 null（不为去掉这个
    取值升协议版本），core 产出的 job 恒有预算（ADR 0054 决策十）；`target` 桌面也写 desktop/web；`deviceRequest` 非设备 job 写 null。
    字段集合由 Python 到 TS 的往返测试守（engines/fixtures/job-lines.json）。
    """
    return {
        "schemaVersion": WORKER_PROTOCOL_VERSION,
        "scope": {"id": job.scope_id, "name": job.scope_name},
        "engine": job.engine,
        "scenarios": [_scenario_to_json(sc) for sc in job.scenarios],
        # assertionVotes：AI 断言（Then）投票次数（治判定抖动，ADR 0014/0024）。worker 据此执行 N 次取多数票。
        # camelCase 与协议其余字段一致；前缀 assertion 点明只作用于 AI 断言（动作 step 无投票）。
        "assertionVotes": job.assertion_votes,
        "timeoutS": job.timeout_s,
        "target": _target_to_json(job.target),
        "deviceRequest": _device_request_to_json(job.device_request) if job.device_request is not None else None,
    }


def _target_to_json(t: Target) -> dict:
    out: dict = {"device": t.device, "uiKind": t.ui_kind}
    if t.app is not None:
        # 发给 worker 的应用条目是完整形态（definition 里只有完整形态，ADR 0048 决策 3）；五项都写出
        out["app"] = {"alias": t.app.alias, "bucket": t.app.bucket, "key": t.app.key, "sha256": t.app.sha256, "appId": t.app.app_id}
    return out


def _device_request_to_json(r: DeviceFarmRequest) -> dict:
    out: dict = {"provider": r.provider, "billingMethod": r.billing_method, "projectArn": r.project_arn,
                 "acquireTimeoutS": r.acquire_timeout_s}
    if r.device_arn is not None:
        out["deviceArn"] = r.device_arn
    if r.os_version is not None:
        out["osVersion"] = r.os_version
    return out


def job_to_line(job: Job) -> str:
    """Job → 单行 JSON 字符串（写 worker stdin）。"""
    return json.dumps(job_to_json(job), ensure_ascii=False)


# ============================================================================
# 标准 JSON 的读法
# ============================================================================
#
# 命令行工具与后端读别处写下的内容一律按标准 JSON 读，读法按内容的去向分两种（ADR 0037 决策 7「加号的纪律」里「读的一方」的「标准 JSON」
# 条），各读入口把它们抛出的 ValueError 归进自己已有的「读不出」一类：
# - `read_record_json`：会被原样写回记录的内容——各种记录（任何后端、任何版本的命令行工具或后端写下的）、交接行、要记进对应关系记录的
#   能力标注，以及 CI 脚本 `.github/scripts/worker_labels.py` 读镜像里的能力自述（它从中算出能力标注）；
# - `read_display_json`：只供显示的内容——证据文件，命令行工具读 worker 的能力自述与匹配查询的回答（ADR 0036「4.」「回答的读法」条）。
# 两种读法共用同一套文法与数值规则（`_parse`）：NaN、Infinity、-Infinity 三个字面量不属标准 JSON，解析器钩子 `reject_non_json_constant`
# 让它们出现在任何位置（含不认识的键里、被后一个重复键盖掉的值里）都按不是 JSON 处理；数值须是有限数，按双精度读成无穷的数字读不成；
# 位数超出解释器可读范围的整数字面量读不成。`read_record_json` 在此之上只多核字符串（含键）里没有不成对的代理项：这样的值要到写回记录的
# 那一刻才以编码错误冒出来；只供显示的内容里它有正当的来源（使用方 step 的模式、模型输出里的字符串），照常读出，写到标准输出与标准错误
# 时由命令行工具的入口写成转义（ADR 0041 决策三「写不出的字符」条）。文法合法而读不成的三种（读成无穷的数字、不成对的代理项、超出解释器
# 可读范围的整数）都是 `UnreadableJsonValue`，读入口照实说是哪一种，不说成不是合法的 JSON。
# 不经这两处的几处各有自己的读法：事件行按 ADR 0024「事件的读法」条读（文本预检之后直接用下面的钩子解析，不认识的键不遍历，认识的键由
# 字段表逐项核类型、能否按 UTF-8 编码与取值范围）；两个 worker 读 job 行与匹配查询的输入在各自的包里实现（ADR 0024「worker 协议版本与
# job 行的键」条）；两个引擎的 Dockerfile 里读能力自述的构建核对在镜像里另行实现；清理对账取 revision ARN 时宽松读（ADR 0038「SSM 参数
# 与命名真源」节「对应关系记录的读写」段）。

# `UnwritableJson.problem` 的两种取值：读出的值里有超出双精度浮点数范围、读成无穷的数字；字符串（含键）里有不成对的代理项
NON_FINITE_NUMBER = "non_finite_number"
LONE_SURROGATE = "lone_surrogate"


class NonStandardJsonConstant(ValueError):
    """JSON 文本里有 NaN、Infinity 或 -Infinity（`literal` 是读到的那一个）：由 `reject_non_json_constant` 在解析器里抛出，解析器原样
    向外传出。"""

    def __init__(self, literal: str) -> None:
        self.literal = literal
        super().__init__(f"{literal} 不属标准 JSON")


class UnreadableJsonValue(ValueError):
    """文本合 JSON 的文法，读不成的是其中的值：`UnwritableJson` 的两种与 `IntegerTooLong`。`str()` 是陈述是哪一种的半句，写法是
    「有……」，读入口接在自己的主语之后拼成说明（如「运行态里有不成对的代理项」）。这三种不说成不是合法的 JSON：使用者拿别的工具一查
    读得出（ADR 0037 决策 7「读的一方」的「标准 JSON」条）。"""


# `UnwritableJson` 的说明文字：陈述是哪一种的半句
_UNWRITABLE_TEXT = {
    NON_FINITE_NUMBER: "有超出双精度浮点数范围的数字",
    LONE_SURROGATE: "有不成对的代理项",
}


class UnwritableJson(UnreadableJsonValue):
    """文本里的值写不回标准 JSON 的 UTF-8 文本：`problem` 是 `NON_FINITE_NUMBER`（两种读法都抛：数字按双精度读成无穷，标准 JSON 没有它的
    写法）或 `LONE_SURROGATE`（只有 `read_record_json` 抛），`str()` 是陈述这一种的半句（`_UNWRITABLE_TEXT`）。"""

    def __init__(self, problem: str) -> None:
        self.problem = problem
        super().__init__(_UNWRITABLE_TEXT[problem])


class IntegerTooLong(UnreadableJsonValue):
    """JSON 文本里有位数超过解释器整数位数上限（`sys.get_int_max_str_digits()`）的整数字面量（两种读法都抛）：文本是合法的 JSON，这个数
    读不出。"""

    def __init__(self) -> None:
        super().__init__("有位数超出可读范围的整数")


def reject_non_json_constant(name: str) -> object:
    """交给 `json.loads` 的 `parse_constant`：解析器读到 NaN、Infinity、-Infinity 时调用它，抛 `NonStandardJsonConstant`。"""
    raise NonStandardJsonConstant(name)


def _read_integer(literal: str) -> int:
    """交给 `json.loads` 的 `parse_int`：位数超过解释器整数位数上限时 `int` 抛 ValueError，换成 `IntegerTooLong`。"""
    try:
        return int(literal)
    except ValueError as e:
        raise IntegerTooLong() from e


def _read_float(literal: str) -> float:
    """交给 `json.loads` 的 `parse_float`：带小数部分或指数的数字字面量按双精度读，读成无穷（超出双精度浮点数范围，如 `1e400`）时抛
    `UnwritableJson(NON_FINITE_NUMBER)`。"""
    value = float(literal)
    if math.isinf(value):
        raise UnwritableJson(NON_FINITE_NUMBER)
    return value


def _parse(text: str) -> object:
    """两种读法共用的文法与数值规则（见本节开头）。读不成一律抛 ValueError：文本不是 JSON（`json.JSONDecodeError`）、有 NaN 一类字面量
    （`NonStandardJsonConstant`）、有读成无穷的数字（`UnwritableJson`）、有超出解释器可读范围的整数字面量（`IntegerTooLong`）、嵌套深到
    解析器读不了。三个钩子在解析的当下核，所以这几种出现在任何位置都读不成。"""
    try:
        return json.loads(text, parse_constant=reject_non_json_constant, parse_int=_read_integer, parse_float=_read_float)
    except RecursionError as e:
        raise ValueError("JSON 的嵌套超出解析器能读的层数") from e


def read_display_json(text: str) -> object:
    """按标准 JSON 读只供显示的内容：证据文件，命令行工具读 worker 的能力自述与匹配查询的回答（ADR 0036「4.」「回答的读法」条）。

    文法与数值规则见 `_parse`，读不成时抛的也是它抛的那几种。字符串里不成对的代理项照常读出：使用方 step 的模式与描述、模型输出里的
    字符串可以带它，读入时拒绝会让能执行的 step 不能用、让整步证据看不到；这样的字符到了标准输出与标准错误由命令行工具的入口写成转义
    （ADR 0041 决策三「写不出的字符」条）。调用方手里是字节时先按 UTF-8 严格解码再交给它：字节串直接交给 `json.loads` 时它会自行认出
    BOM 与 UTF-16、UTF-32。"""
    return _parse(text)


def read_record_json(text: str) -> object:
    """按标准 JSON 读会被原样写回记录的内容：各种记录、交接行、要记进对应关系记录的能力标注，以及 CI 脚本算能力标注时读的能力自述。

    在 `read_display_json` 之上只多核一项：字符串（含键）里有不成对的代理项时抛 `UnwritableJson(LONE_SURROGATE)`（`"\\ud800"` 这样的
    转义读出来就是它）。这样的值写回记录时按 UTF-8 编码不了，要到写出的那一刻才以编码错误冒出来；判定用的是写记录时的序列化。读不成的
    其余情形与 `read_display_json` 相同；代理项在解析之后才核，同一段文本另有别的读不成的情形时报那一种。"""
    value = _parse(text)
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except RecursionError as e:
        raise ValueError("JSON 的嵌套超出解析器能读的层数") from e
    except UnicodeEncodeError as e:
        raise UnwritableJson(LONE_SURROGATE) from e
    return value


# ============================================================================
# worker → core：事件行的解析与协议核对（ADR 0024「事件的读法」条）
# ============================================================================
#
# 解析只有一处：本机前台的子进程读端先经 decode_event_line 把读到的字节解码，再与本机后台、云端两个读端一样调 event_from_line。
# 输入只有一行事件文本，不带 job 定义。核对的次序固定，同一行在三种执行方式里因此得出同一句违约说明：
#   1. 解码（只有读字节的子进程读端有这一步）：不是 UTF-8 文本即不合；
#   2. 文本预检（_precheck_text）：看整行，含不认识的键与被后一个重复键盖掉的值，嵌套层数与数字字面量的长度先遇到哪一种就报哪一种；
#   3. JSON 解析：NaN、Infinity、-Infinity 三个字面量出现在任何位置都按「不是 JSON」拒绝；
#   4. 顶层是对象，type 取值已知；
#   5. 按 EVENT_SPECS 里这种事件的字段表逐个核认识的键：每个字段先核类型，再核能否按 UTF-8 编码与数值范围，再核取值范围；
#      不认识的键（含 votes、cost、reportRefs 各项里不认识的子键）忽略、不遍历，只受第 2、3 步约束；
#   6. 字段关系（各事件类型的 relations，现有两处：scope_done 的三项同进同出，session_opened 的 origin 与 sessionId）。
# 「缺省」指键不在或值为 null，对所有可缺的字段成立，两种写法结论相同。全部违约只抛 errors.EventProtocolViolation。

# 嵌套层数与数字字面量长度的上限（第 1 项）：远低于受支持的解释器里 JSON 解析器自身的上限（递归深度、整数的位数），解析器自身的
# 上限因此碰不到（解析器读的数字正是预检量过的那一个，见 `_TEXT_TOKEN` 的说明），同一行在不同版本、不同设置的解释器上得出同一个
# 结论。层数从顶层对象算起，顶层对象是第 1 层。
MAX_EVENT_NESTING = 32
MAX_NUMBER_LITERAL_CHARS = 64
# 数值的绝对值上限（第 1 项）：双精度浮点数能逐个精确表示的整数到此为止；按解码之后的值核，只看生效的值
_MAX_MAGNITUDE = 2 ** 53
# 违约句里回显一个取值或键名时至多给出的字符数（「不合时」一段），超出的部分不回显、只报原长度
ECHO_MAX_CHARS = 40

# 会话标识的长度上限（ADR 0024「字段语义」节 sessionId 条的「长度上限」）：session_opened、session_closed、scope_started、scope_done
# 四处的 sessionId 同一个取值范围（第 14 项），至多这么多字节（按 UTF-8 计）。代表会话取自 session_opened、scope_started、
# scope_done 三处、写进运行态里这个 job 的条目，云端运行态是一条有大小上限的记录，一个 run 的 job 数上限要靠进条目的每个字段都有
# 上界才成立（ADR 0025「一个 run 的规模上限」）；session_closed 的 sessionId 只作配对键，同一个字段各处同一条。
MAX_SESSION_ID_BYTES = 255

# 解析入口的四句固定句（第 1 项）：只写不合哪一条，不写事件类型与字段、不回显取值，也不带解析器的报错文字（它随解释器版本变）
_NOT_UTF8 = "事件行不是 UTF-8 文本"
_NOT_JSON = "事件行不是 JSON"
_TOO_DEEP = f"事件行的嵌套超过 {MAX_EVENT_NESTING} 层"
_NUMBER_TOO_LONG = f"事件行里有超过 {MAX_NUMBER_LITERAL_CHARS} 个字符的数字"

# 文本预检的分词：字符串记号（未闭合的一直算到行尾，其中的括号与数字不计）、括号、数字类字符的一整段。字符串之外连续的数字、正负号、
# 小数点与 e、E 取成一整段，每一段只取开头合 JSON 数字文法的那一部分作数字字面量（可选的负号、整数部分为 0 或不以 0 开头的数字串、
# 可选的小数部分与指数部分，取得最长，与 JSON 解析器认数字的写法相同），按它的长度核；同一段里其后的字符不计入，也不从中重新起算
# （`0999`、`1.5.999` 里的 999 不是另一个数字），只可能让 JSON 解析失败、由下一步给出「不是 JSON」。JSON 解析器只在一段的开头起读
# 数字、读的也是这个最长的部分，所以它读的每一个数字都经过了这里的长度核对。
_TEXT_TOKEN = re.compile(r'"[^"\\]*(?:\\[\s\S][^"\\]*)*(?:"|\\?\Z)|[\[{]|[\]}]|[-+.0-9eE]+')
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
# Python 的 str 按 UTF-8 编码失败只有一种来路：含孤立的代理码元（第 13 项），查这一段码点即可
_SURROGATE = re.compile("[\ud800-\udfff]")


def decode_event_line(raw: bytes) -> str:
    """事件通道上读到的一行字节按 UTF-8 严格解码。不是 UTF-8 文本时以第 1 项四句固定句里的那一句抛 EventProtocolViolation，
    解码器的原错误挂在 `__cause__` 上。只有读字节的子进程读端调它：本机事件库与云端 events 表存的都是已解码的文本。行尾的换行符
    是传输的分行，由调用方去掉。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise EventProtocolViolation(_NOT_UTF8) from e


def event_from_line(line: str) -> Event:
    """worker 发出的一行事件文本 → model.Event（ADR 0024「事件的读法」条）。三种执行方式共用这一处：子进程读端读到的行（先经
    decode_event_line 解码），本机事件库与云端 events 表里存的事件文本。

    先做文本预检，再交给 JSON 解析（三个非 JSON 字面量在任何位置都拒绝），之后按 type 分派、按字段表逐项核对；次序见上方的分段说明。
    不合协议时只抛 EventProtocolViolation，句子写明哪一种事件、哪一个字段、不合哪一条；JSON 解析器的原错误挂在 `__cause__` 上。
    """
    _precheck_text(line)
    try:
        value = json.loads(line, parse_constant=reject_non_json_constant)
    except (json.JSONDecodeError, NonStandardJsonConstant) as e:
        raise EventProtocolViolation(_NOT_JSON) from e
    return _event_from_value(value)


def _precheck_text(line: str) -> None:
    """文本预检（第 1 项）：在字符串之外数括号的层数、量数字字面量的长度，从前往后先遇到哪一种超限就以那一句固定句拒绝。看的是整行
    的文本，含不认识的键与被后一个重复键盖掉的值。数字类字符的一整段只量开头合数字文法的部分（见 `_TEXT_TOKEN` 的说明）。"""
    depth = 0
    for m in _TEXT_TOKEN.finditer(line):
        head = line[m.start()]
        if head == '"':
            continue
        if head in "[{":
            depth += 1
            if depth > MAX_EVENT_NESTING:
                raise EventProtocolViolation(_TOO_DEEP)
        elif head in "]}":
            depth -= 1
        elif (number := _JSON_NUMBER.match(line, m.start(), m.end())) and number.end() - number.start() > MAX_NUMBER_LITERAL_CHARS:
            raise EventProtocolViolation(_NUMBER_TOO_LONG)


# ---- 违约句 ----


def _echo(value: object) -> str:
    """违约句里回显一个取值或键名（「不合时」一段）：对象与数组只报类型；字符串先经 redact_secrets 脱敏，再取前 ECHO_MAX_CHARS 个
    码点，超出的部分不回显、只报脱敏之后的长度，最后写成只含 ASCII 的 JSON 字符串字面量（非 ASCII 字符与孤立的代理码元写成
    `\\uXXXX`）；数、布尔与 null 按 JSON 的写法写出，同样截到 ECHO_MAX_CHARS 个字符；非有限数（解码溢出得到的无穷）不回显取值。
    先截断会截在凭据中间，脱敏规则就认不出它，所以先脱敏。写法不随解释器版本变。"""
    if isinstance(value, dict):
        return "对象"
    if isinstance(value, list):
        return "数组"
    if isinstance(value, float) and not math.isfinite(value):
        return "非有限数"
    if isinstance(value, str):
        text = redact_secrets(value)
        shown = json.dumps(text[:ECHO_MAX_CHARS], ensure_ascii=True)
        return shown if len(text) <= ECHO_MAX_CHARS else f"{shown}（共 {len(text)} 个字符）"
    text = json.dumps(value)
    return text if len(text) <= ECHO_MAX_CHARS else f"{text[:ECHO_MAX_CHARS]}（共 {len(text)} 个字符）"


def _kind_word(value: object) -> str:
    """顶层不是对象时，说出收到的是哪一种 JSON 值。"""
    if isinstance(value, list):
        return "数组"
    if isinstance(value, str):
        return "字符串"
    if isinstance(value, bool):
        return "布尔值"
    if value is None:
        return "null"
    return "数"


def _bad(etype: str, where: str, rule: str, value: object) -> EventProtocolViolation:
    """普通违约句：「<事件类型> 的 <字段位置> 须<规则>，收到 <回显>」。"""
    return EventProtocolViolation(f"{etype} 的 {_spaced(where, '须' + rule)}，{_received(value)}")


def _received(value: object) -> str:
    return _spaced("收到", _echo(value))


def _spaced(left: str, right: str) -> str:
    """接上两段文字：交界处有一侧是 ASCII（字段名、JSON 字面量）时隔一个空格，两侧都是中文时直接相接。"""
    return f"{left} {right}" if left[-1].isascii() or right[0].isascii() else left + right


def _or_list(choices: tuple[str, ...]) -> str:
    quoted = [json.dumps(c) for c in choices]
    return quoted[0] if len(quoted) == 1 else f"{'、'.join(quoted[:-1])} 或 {quoted[-1]}"


# ---- 取值函数：(值, 事件类型, 字段位置) → 取得的值；值已排除缺省 ----
# 「整数」是解码得到 int 的 JSON 数字（不含布尔，1.0 与 1e2 解出的是浮点数，不是整数）；「数」是整数或浮点数，不含布尔。

_INT_RULE = "为不超过 2 的 53 次方的非负整数"
_NUMBER_RULE = "为不超过 2 的 53 次方的非负有限数"
_OPAQUE_NUMBER_RULE = "为绝对值不超过 2 的 53 次方的有限数"


def _within_magnitude(number: int | float) -> bool:
    if isinstance(number, float) and not math.isfinite(number):
        return False
    return abs(number) <= _MAX_MAGNITUDE


def _check_encodable(text: str, etype: str, where: str) -> None:
    if _SURROGATE.search(text):
        raise _bad(etype, where, "能按 UTF-8 编码", text)


def _text(value: object, etype: str, where: str) -> str:
    if not isinstance(value, str):
        raise _bad(etype, where, "为字符串", value)
    _check_encodable(value, etype, where)
    return value


def _nonempty_text(value: object, etype: str, where: str) -> str:
    if not isinstance(value, str):
        raise _bad(etype, where, "为非空字符串", value)
    _check_encodable(value, etype, where)
    if not value:
        raise _bad(etype, where, "为非空字符串", value)
    return value


def _message(value: object, etype: str, where: str) -> str:
    # 先核、再脱敏：隧道凭据不进判定记录（ADR 0035 决策 5），盖住的是解码后的视图（含第三方 worker），原始事件行不改
    return redact_secrets(_text(value, etype, where))


def _session_id(value: object, etype: str, where: str) -> str:
    """四处 sessionId 同一个取值范围（第 14 项）：非空字符串、能按 UTF-8 编码、至多 MAX_SESSION_ID_BYTES 字节。只核类型与长度、
    不解析内容，它对 core 仍不透明。先核能否编码再计字节数。"""
    sid = _nonempty_text(value, etype, where)
    size = len(sid.encode("utf-8"))
    if size > MAX_SESSION_ID_BYTES:
        raise EventProtocolViolation(f"{etype} 的 {where} 须至多 {MAX_SESSION_ID_BYTES} 字节（按 UTF-8 计），收到 {size} 字节")
    return sid


def _nonneg_int(value: object, etype: str, where: str) -> int:
    if type(value) is not int or value < 0 or value > _MAX_MAGNITUDE:
        raise _bad(etype, where, _INT_RULE, value)
    return value


def _vote_total(value: object, etype: str, where: str) -> int:
    total = _nonneg_int(value, etype, where)
    if total < 1:
        raise _bad(etype, where, "至少为 1", total)
    return total


def _nonneg_number(value: object, etype: str, where: str) -> int | float:
    # 负零按零通过：两个官方 worker 都写不出它（Python 的 max(0, -0.0) 与 JS 的 Math.max(0, -0) 都得 0），不另做规整
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not _within_magnitude(value) or value < 0:
        raise _bad(etype, where, _NUMBER_RULE, value)
    return value


@dataclass(frozen=True)
class OneOf:
    """封闭集合里的取值（status、origin、release）：集合之外的新值拒绝、不静默忽略（「不合时」一段）。`choices` 是那个集合的具名
    常量本身（下面两个与 model 的 SESSION_ORIGINS、SESSION_RELEASES），字段变异护栏从字段表里取各个取值。取得的是字符串
    本身，要换成 model 的枚举的由事件的 `build` 换。"""

    choices: tuple[str, ...]

    def __call__(self, value: object, etype: str, where: str) -> str:
        if not isinstance(value, str) or value not in self.choices:
            raise _bad(etype, where, f"为 {_or_list(self.choices)}", value)
        return value


# step_done 与 scenario_done 的判定只许三态（ADR 0024「status 三态」、0031 决定四）：skipped、aborted、pending、running 是 core 内态，
# 由 core 本地赋、不经 wire（scope 内短路另走独立的 step_skipped 事件）
WIRE_STATUSES: tuple[str, ...] = (Status.PASSED.value, Status.FAILED.value, Status.ERROR.value)
# scope_done 的 status 只取 error（ADR 0051 决策 4）：正常结束的 scope 不带 status
SCOPE_DONE_STATUSES: tuple[str, ...] = (Status.ERROR.value,)


def _opaque_object(value: object, etype: str, where: str) -> dict:
    """不透明对象（device、providerMinutes）：须为对象，键与类型不核，内部的数值与字符串、以及键名照第 1、13 项核。按文档顺序遍历，
    先遇到的不合先报；位置只给出认识的字段名与出问题的那一个键或下标，不逐层列出路径，句子的长度因此有固定的上界。原样交出。"""
    if not isinstance(value, dict):
        raise _bad(etype, where, "为对象", value)
    _check_opaque_contents(value, etype, where)
    return value


def _check_opaque_contents(node: dict | list, etype: str, field: str) -> None:
    pairs = node.items() if isinstance(node, dict) else enumerate(node)
    for key, item in pairs:
        if isinstance(key, str) and _SURROGATE.search(key):
            raise _bad(etype, f"{field} 里的键名", "能按 UTF-8 编码", key)
        if isinstance(item, (dict, list)):
            _check_opaque_contents(item, etype, field)
        elif isinstance(item, str):
            if _SURROGATE.search(item):
                raise _bad(etype, _opaque_where(field, node, key), "能按 UTF-8 编码", item)
        elif isinstance(item, (int, float)) and not isinstance(item, bool) and not _within_magnitude(item):
            raise _bad(etype, _opaque_where(field, node, key), _OPAQUE_NUMBER_RULE, item)


def _opaque_where(field: str, node: dict | list, key: object) -> str:
    return f"{field} 里 {_echo(key)} 的值" if isinstance(node, dict) else f"{field} 里下标 {key} 的值"


# ---- 字段表 ----


@dataclass(frozen=True)
class FieldSpec:
    """一种事件认识的一个键（ADR 0024「事件的读法」条的清单）。`required` 为假的键可以缺省（键不在或值为 null）。

    `shape` 决定怎样取值：`value` 由 `read`（取值函数）核对并取出；`object` 须为对象、按子表 `fields` 逐项取值之后经 `build` 组装成
    model 的值（votes、cost）；`array` 须为数组、每一项是对象、按子表逐项取值之后各经 `build` 组装（reportRefs）；`opaque` 是不透明
    对象，内部只核数值、字符串与键名（device、providerMinutes）。子表里不认识的键同样忽略。
    """

    key: str
    required: bool
    shape: Literal["value", "object", "array", "opaque"] = "value"
    read: Callable[[object, str, str], object] | None = None
    fields: tuple["FieldSpec", ...] = ()
    build: Callable[[dict[str, object], str, str], object] | None = None


@dataclass(frozen=True)
class Together:
    """几个可缺的键同进同出：要么都缺省，要么都给出（scope_done 的 status、errorType、message，第 11 项）。各键自身的取值范围由
    字段表核，这里只核给出了哪几个。"""

    keys: tuple[str, ...]

    def check(self, values: dict[str, object], etype: str) -> None:
        given = [k for k in self.keys if values[k] is not None]
        if given and len(given) != len(self.keys):
            raise EventProtocolViolation(
                f"{etype} 的 {'、'.join(self.keys)} 须同时给出或同时缺省，只给出了 {'、'.join(given)}")


@dataclass(frozen=True)
class GivenWhen:
    """一个可缺的键给不给出由另一个键的取值决定（session_opened 的 origin 与 sessionId，第 12 项）：`by` 取 `given_for` 之一时
    `key` 须给出，取 `absent_for` 之一时 `key` 须缺省。"""

    key: str
    by: str
    given_for: tuple[str, ...]
    absent_for: tuple[str, ...]

    def check(self, values: dict[str, object], etype: str) -> None:
        by_value, value = values[self.by], values[self.key]
        if by_value in self.absent_for and value is not None:
            raise EventProtocolViolation(f"{etype} 的 {self.by} 为 {_echo(by_value)} 时 {self.key} 须缺省，{_received(value)}")
        if by_value in self.given_for and value is None:
            raise EventProtocolViolation(f"{etype} 的 {self.by} 为 {_echo(by_value)} 时缺少 {self.key}")


@dataclass(frozen=True)
class EventSpec:
    """一种事件的字段表：认识的键按 `fields` 的次序核对（核对的次序因此固定），再核 `relations` 里的字段关系，之后经 `build`
    由取得的值（按键名，缺省的为 None）组装成 model 的事件。"""

    fields: tuple[FieldSpec, ...]
    build: Callable[[dict[str, object]], Event]
    relations: tuple[Together | GivenWhen, ...] = ()


def _votes(v: dict[str, object], etype: str, where: str) -> Votes:
    # votes 这个值自身的取值范围（第 5 项）：不与 assertionVotes 比、也不与 status 比，那是 worker 的陈述，core 照它报的记
    if v["yes"] > v["total"]:
        raise EventProtocolViolation(f"{etype} 的 {where}.yes 须不超过 {where}.total（{v['total']}），收到 {v['yes']}")
    return Votes(yes=v["yes"], total=v["total"])


def _cost(v: dict[str, object], _etype: str, _where: str) -> Cost:
    # 只认 engine 报的原生量（平铺、各自可缺，ADR 0024「成本信封」）：tokens 与 time_worked_s，没有折算的美元
    return Cost(tokens=v["tokens"], time_worked_s=v["time_worked_s"])


def _report_ref(v: dict[str, object], _etype: str, _where: str) -> ReportRef:
    # 不透明搬运（ADR 0027）：原样读 kind、ref、label，不按 kind 分支、不按 URI 拆 ref；ResourceUri 只为命名意图，运行时仍是该字符串
    return ReportRef(kind=v["kind"], ref=ResourceUri(v["ref"]), label=v["label"])


_SCOPE_ID = FieldSpec("scopeId", True, read=_nonempty_text)  # 只核不用：事件的归属由通道决定（ADR 0024「字段语义」节 scopeId 条）
_SESSION_ID = FieldSpec("sessionId", False, read=_session_id)
_SCENARIO_ID = FieldSpec("scenarioId", True, read=_nonempty_text)
_STEP_INDEX = FieldSpec("stepIndex", True, read=_nonneg_int)
_NAME = FieldSpec("name", True, read=_nonempty_text)  # 会话名：sessionId 缺省时的配对键
_REPORT_REFS = FieldSpec("reportRefs", False, shape="array", build=_report_ref, fields=(
    FieldSpec("kind", True, read=_nonempty_text),
    FieldSpec("ref", True, read=_text),
    FieldSpec("label", False, read=_text),
))

# 各事件类型认识的字段（ADR 0024「事件的读法」条第 2 到 14 项）：分派、核对次序与字段变异护栏都读这一张表，不另列字段清单。
# type 是分派的键，不在各事件的字段里。
EVENT_SPECS: Mapping[str, EventSpec] = MappingProxyType({
    "scope_started": EventSpec(
        fields=(_SCOPE_ID, _SESSION_ID),
        build=lambda v: ScopeStarted(scope_id=v["scopeId"], session_id=v["sessionId"]),
    ),
    "scenario_started": EventSpec(
        fields=(_SCENARIO_ID,),
        build=lambda v: ScenarioStarted(scenario_id=v["scenarioId"]),
    ),
    "step_started": EventSpec(
        fields=(_SCENARIO_ID, _STEP_INDEX),
        build=lambda v: StepStarted(scenario_id=v["scenarioId"], step_index=v["stepIndex"]),
    ),
    "step_done": EventSpec(
        fields=(
            _SCENARIO_ID, _STEP_INDEX,
            FieldSpec("status", True, read=OneOf(WIRE_STATUSES)),
            FieldSpec("votes", False, shape="object", build=_votes, fields=(
                FieldSpec("yes", True, read=_nonneg_int),
                FieldSpec("total", True, read=_vote_total),
            )),
            FieldSpec("cost", False, shape="object", build=_cost, fields=(
                FieldSpec("tokens", False, read=_nonneg_int),
                FieldSpec("time_worked_s", False, read=_nonneg_number),
            )),
            FieldSpec("errorType", False, read=_text),  # 类别集保持开放（ADR 0024「字段语义」节 errorType 条）
            FieldSpec("message", False, read=_message),
            _REPORT_REFS,  # step 级产物：两引擎的 kind=evidence 与 Nova 的 kind=trajectory（ADR 0042 决策一、ADR 0027）
        ),
        build=lambda v: StepDone(
            scenario_id=v["scenarioId"], step_index=v["stepIndex"], status=Status(v["status"]), votes=v["votes"], cost=v["cost"],
            error_type=v["errorType"], message=v["message"], report_refs=v["reportRefs"] or (),
        ),
    ),
    # scope 内短路（ADR 0031 决定六）：独立的事件，没有 status、votes、cost；core 据此本地赋 StepResult(SKIPPED, shortcircuited=True)
    "step_skipped": EventSpec(
        fields=(_SCENARIO_ID, _STEP_INDEX),
        build=lambda v: StepSkipped(scenario_id=v["scenarioId"], step_index=v["stepIndex"]),
    ),
    "scenario_done": EventSpec(
        fields=(_SCENARIO_ID, FieldSpec("status", True, read=OneOf(WIRE_STATUSES)), _REPORT_REFS),
        build=lambda v: ScenarioDone(scenario_id=v["scenarioId"], status=Status(v["status"]), report_refs=v["reportRefs"] or ()),
    ),
    # scope 级 error 的三项（ADR 0051 决策 4）同进同出、status 只取 error：core 要按 status 分支，猜不得
    "scope_done": EventSpec(
        fields=(
            _SCOPE_ID, _SESSION_ID, _REPORT_REFS,
            FieldSpec("status", False, read=OneOf(SCOPE_DONE_STATUSES)),
            FieldSpec("errorType", False, read=_nonempty_text),  # scope 级 error 必有归因，使用方据它处置
            FieldSpec("message", False, read=_message),  # 预热失败的说明可能带地址（ADR 0035 决策 5）
        ),
        relations=(Together(("status", "errorType", "message")),),
        build=lambda v: ScopeDone(
            scope_id=v["scopeId"], session_id=v["sessionId"], report_refs=v["reportRefs"] or (),
            status=Status.ERROR if v["status"] is not None else None, error_type=v["errorType"], message=v["message"],
        ),
    ),
    # 会话打开（ADR 0051 决策 4）：origin 是封闭集合，core 按它分支（attempted 不写代表会话、永远在未确认集里）；device 不透明
    "session_opened": EventSpec(
        fields=(
            _SCOPE_ID, _SESSION_ID, _NAME,
            FieldSpec("origin", True, read=OneOf(SESSION_ORIGINS)),
            FieldSpec("device", False, shape="opaque"),
        ),
        # 两组的并恰好是 SESSION_ORIGINS（core 的 test_wire 核对）：给 origin 加值时要同时定它带不带 sessionId
        relations=(GivenWhen("sessionId", by="origin", given_for=("created", "discovered"), absent_for=("attempted",)),),
        build=lambda v: SessionOpened(scope_id=v["scopeId"], name=v["name"], origin=v["origin"], session_id=v["sessionId"],
                                      device=v["device"]),
    ),
    # 会话处置结束（ADR 0051 决策 4、7）：observedS 缺省时保持 None、不改成 0（null 不等于 0）；providerMinutes 不透明
    "session_closed": EventSpec(
        fields=(
            _SCOPE_ID, _SESSION_ID, _NAME,
            FieldSpec("release", True, read=OneOf(SESSION_RELEASES)),
            FieldSpec("observedS", False, read=_nonneg_number),
            FieldSpec("providerMinutes", False, shape="opaque"),
        ),
        build=lambda v: SessionClosed(scope_id=v["scopeId"], name=v["name"], release=v["release"], session_id=v["sessionId"],
                                      observed_s=v["observedS"], provider_minutes=v["providerMinutes"]),
    ),
})


def _event_from_value(value: object) -> Event:
    """JSON 解析得出的值 → model.Event：顶层是对象、type 取值已知，再按这种事件的字段表逐项核对、核字段关系、组装。

    只有 event_from_line 调它：文本预检与三个非 JSON 字面量只能在文本上核，另开一个从解码之后的值进来的入口就成了第二种解析。
    认识的键只经 `get` 从解码得到的对象上取。"""
    if not isinstance(value, dict):
        raise EventProtocolViolation(f"事件行的顶层须为对象，收到的是{_kind_word(value)}")
    etype = value.get("type")
    if etype is None:
        raise EventProtocolViolation("事件缺少 type")
    spec = EVENT_SPECS.get(etype) if isinstance(etype, str) else None
    if spec is None:
        raise EventProtocolViolation(f"事件的 type 取值未知，{_received(etype)}")
    values = _read_fields(spec.fields, value, etype, "")
    for relation in spec.relations:
        relation.check(values, etype)
    return spec.build(values)


def _read_fields(fields: tuple[FieldSpec, ...], obj: dict, etype: str, prefix: str) -> dict[str, object]:
    """按字段表的次序逐个取认识的键：缺省的必有键报「缺少」，缺省的可缺键取 None，其余按 shape 核对并取值。"""
    out: dict[str, object] = {}
    for spec in fields:
        where = prefix + spec.key
        value = obj.get(spec.key)
        if value is None:
            if spec.required:
                raise EventProtocolViolation(f"{etype} 缺少 {where}")
            out[spec.key] = None
        else:
            out[spec.key] = _read_value(spec, value, etype, where)
    return out


def _read_value(spec: FieldSpec, value: object, etype: str, where: str) -> object:
    if spec.shape == "value":
        return spec.read(value, etype, where)
    if spec.shape == "opaque":
        return _opaque_object(value, etype, where)
    if spec.shape == "object":
        if not isinstance(value, dict):
            raise _bad(etype, where, "为对象", value)
        return spec.build(_read_fields(spec.fields, value, etype, f"{where}."), etype, where)
    if not isinstance(value, list):
        raise _bad(etype, where, "为数组", value)
    items = []
    for i, item in enumerate(value):
        at = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise _bad(etype, at, "为对象", item)
        items.append(spec.build(_read_fields(spec.fields, item, etype, f"{at}."), etype, at))
    return tuple(items)


# ============================================================================
# worker → core：退出码（out-of-band 信号，ADR 0024「退出码约定」/ 0028）
# ============================================================================

# worker 网络故障专用退出码：桌面 worker 建连失败、重试耗尽时以这个退出码退出（失败发生在 scope_started 之前、不发 scope_done，
# 事件通道上至多有各次尝试的会话事件，没有能承载失败原因的判定事件；设备 worker 的执行前失败走 scope_done，不使用这个退出码）。
# 值避开 POSIX sysexits(64-78)/shell 保留(126-128+n)/信号区。**两个引擎 worker 各自硬编码同一个值**
# （Nova: engines/novaact/gherkai_worker_novaact/run_scope.py；Midscene: engines/midscene/src/worker/run-scope.mts
#  ——语言边界抄不掉）；core 侧只此一处，Engine adapter 一律 import 本常量与下面的翻译函数，别各抄一份
# （抄一份即两处漂移，靠注释维持一致的人工约束）。
EX_WORKER_NETWORK = 80


def raise_for_worker_exit(rc: int, *, code_label: str) -> None:
    """worker 退出码 → 异常（协议翻译的单一事实源，同步路径的子进程 adapter 调它，ADR 0028「关键不变量:退出码携带 network 信号」节）。

    80 → `WorkerNetworkError`（schedule 记 network_error、可重试整 job，ADR 0028）；其余非零（含负码：被信号强杀，
    SIGKILL 为 -9）→ `WorkerExitError`（带原码；进程非干净终止本身即终态信号，ADR 0034 机制二）；0 → 不抛。
    终结函数据异常上的 exit_code 判「退出码非零」一行，不从消息文本解析。后台推进的退出码不经这里：观察者写成退出记录，
    由终结函数在投影里判定（ADR 0034 机制二）。

    code_label 只进消息文本：诊断行说出退出码取自哪个字段（子进程 adapter 传 `returncode`，也是既有测试匹配的措辞）。
    """
    if rc == EX_WORKER_NETWORK:
        raise WorkerNetworkError(f"worker 建连失败（网络/SSL 瞬时故障），退出码 {rc}", rc)
    if rc != 0:
        raise WorkerExitError(rc, f"worker 异常退出 {code_label}={rc}")

"""建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）：把 job 行的原始字节读成 job，依次核协议版本、
job 行的形态、测试目标与 job 墙钟预算。

任一项不合都返回 `Refusal`：说明是一句只陈述事实的产品语言，worker 据此发 `scope_done{status: error, errorType: precheck_failed,
message}`、不发 scope_started、零会话费用退出（ADR 0051 决策 4 的执行前失败）。各句与 Midscene worker 的 lib/precheck.mts 逐字相同，
同一行 job 在两个 worker 上得到同一个放行或拒绝，由 engines/fixtures/worker-refusals.json 对拍。纯函数、不读 env、不建会话。

读法与次序（ADR 0024 同一条；文本预检与「事件的读法」条核对清单第 1 项同一条规则）：
- 原始字节按 UTF-8 严格解码；不是 UTF-8 文本时说明是「不是 JSON 对象」那一句。解码在这里做、不交给解释器的文本流：文本流的解码方式
  随区域设置变，换行的认法也与 Midscene 一侧不同。
- 文本预检（`precheck_text`）：解码之后、交给 JSON 解析器之前，按文本从前往后核嵌套层数与数字字面量的长度，先遇到哪一种超限就报
  哪一种，各是一句；范围是整行，含不认识的键与被后一个重复键盖掉的值。两个上限远低于 JSON 解析器自身的上限（本侧解释器的递归深度
  与整数位数、Midscene 一侧运行时的调用栈深度），解析器自身的上限因此碰不到：它们随版本、设置与调用栈的余量不同，碰得到时两个
  worker 对同一行的结论就可能不同。
- 按标准 JSON 解析（`NaN`、`Infinity`、`-Infinity` 不是 JSON），解不出或解出的不是对象，说明是「不是 JSON 对象」那一句。
- 先核 `schemaVersion`，与本 worker 的相同之后才核别的键：别的版本写出的 job 行连别的键的形态都不保证。
- 形态按固定的次序逐键核，报第一处不合并点名键的路径。必有键：`scope`、`engine`、`scenarios`、`timeoutS`、`target`、`deviceRequest`；
  可省键：`assertionVotes` 与 step 的 `argument`，缺省（键不在或为 null）时 `assertionVotes` 读作 1、`argument` 即没有多行参数。
  不认识的键忽略。事件照原样回写的两个标识 `scope.id`、`scenarios[i].id` 须是能按 UTF-8 编码的非空字符串：事件核对这样要求它们
  （ADR 0024「事件的读法」条第 2、3、13 项），JSON 的 `\\ud800` 一类转义解析得出、却写不进事件。
- 设备目标即 device 为 android 或 ios（ADR 0048 决策 1）：它的 `deviceRequest` 是对象、逐键核；desktop 的为 null；认不出的 device
  不是设备目标，设备请求只核在场，由目标核对按不受支持拒绝。
- 「整数」指不带小数点与指数的 JSON 数字字面量。本侧的 JSON 解析只把这种字面量解成 int（`2.0`、`2e0` 解成 float，`true` 解成
  bool），所以按解析得到的类型判断即合这个口径；Midscene 一侧解析之后分不出这几种写法，按原始行里的字面量判断。「数」（`timeoutS`、
  `acquireTimeoutS`）按双精度浮点取值，与 JavaScript 一侧解析得到的值相同。
- 数值的范围与事件核对同一条（ADR 0024「事件的读法」条核对清单第 1 项）：形态核对里按整数或数核的键（step 的 `index`、`timeoutS`、
  `acquireTimeoutS`）过了各自的类型与取值核对之后，绝对值超过 2 的 53 次方即不合约定。按解析得到的值核：整数字面量解成精确的 int，
  别的写法解成双精度浮点（`9007199254740993.0` 解成 2 的 53 次方，通过），与 core 读事件时相同；Midscene 一侧解析之后整数字面量已经
  失真，取字面量的精确值，结论与这里相同。`assertionVotes` 的取值本来就限在 1 到 5；`schemaVersion` 超过这个范围时与本 worker 的值
  不等，照「版本不同」那一句。
- 匹配查询的输入（`--match-steps` 的 stdin）与 job 行共用解码、文本预检与解析这三步（`decode_text`、`precheck_text`、`parse_json`）：
  不是 UTF-8 文本、超出文本预检的上限、不是标准 JSON 的输入在两个 worker 上同样整批拒绝。文本预检对两个入口是同一个判据，说明各入口
  各有一句：job 行把超出的那一项写进「读不出协议版本」那一句，匹配查询只有输入不合形态那一句。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

# 本 worker 的 worker 协议版本（ADR 0024「worker 协议版本与 job 行的键」）：一个数、两个方向各带——能力自述写进 schema_version、
# job 行核 schemaVersion；与 core 的 wire.WORKER_PROTOCOL_VERSION 同值，由 engines/fixtures/job-lines.json 的 golden 钉住。
WORKER_PROTOCOL_VERSION = 2

# 文本预检的两个上限（见模块头）：与 core 读事件行的文本预检同值，与 Midscene 一侧的同名常量由 engines/fixtures/worker-refusals.json
# 钉住。层数从顶层对象算起，顶层对象是第 1 层。
MAX_JOB_NESTING = 32
MAX_NUMBER_LITERAL_CHARS = 64

# 文本预检的分词，与 core 的 wire._TEXT_TOKEN、_JSON_NUMBER 同一写法：字符串记号（未闭合的一直算到行尾，其中的括号与数字不计）、
# 括号、数字类字符的一整段。字符串之外连续的数字、正负号、小数点与 e、E 取成一整段，每一段只取开头合 JSON 数字文法的那一部分作数字
# 字面量（可选的负号、整数部分为 0 或不以 0 开头的数字串、可选的小数部分与指数部分，取得最长，与 JSON 解析器认数字的写法相同），按它的
# 长度核；同一段里其后的字符不计入，也不从中重新起算，只可能让 JSON 解析失败、由解析给出「不是 JSON 对象」。JSON 解析器只在一段的开头
# 起读数字、读的也是这个最长的部分，所以它读的每一个数字都经过了这里的长度核对。Midscene 一侧读法相同、逐个字符扫：V8 的正则引擎留下的
# 回溯记录有总量上限，字符串里的转义多到几百万个时这个正则在那里抛出异常；本侧的正则引擎没有这个上限（夹具里八百万个转义的那一条两侧
# 都放行）。
_TEXT_TOKEN = re.compile(r'"[^"\\]*(?:\\[\s\S][^"\\]*)*(?:"|\\?\Z)|[\[{]|[\]}]|[-+.0-9eE]+')
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

_DEVICE_LABEL = {"desktop": "桌面", "android": "Android", "ios": "iOS"}
_UI_KIND_LABEL = {"web": "网页", "app": "应用"}

# 说明里点名的键带的中文名，按路径的最后一段取；没有列出的键只写路径。
_GLOSS = {"engine": "引擎", "scenarios": "场景", "assertionVotes": "AI 断言的投票次数", "timeoutS": "job 墙钟预算",
          "target": "测试目标", "deviceRequest": "设备请求", "device": "设备", "uiKind": "界面类型", "app": "应用条目",
          "acquireTimeoutS": "获取预算"}

_DEVICES = ("android", "ios")  # 设备目标的 device 取值（ADR 0048 决策 1）
_APP_KEYS = ("alias", "bucket", "key", "sha256", "appId")  # 应用条目的五项，都必有且非空（ADR 0048 决策 3）
_DEVICE_FARM = "aws-device-farm"  # 设备请求的服务商判别值（ADR 0048 决策 3）
_MAX_ASSERTION_VOTES = 5  # AI 断言投票次数取 1 到 5（ADR 0024 输入节、ADR 0014）
_MAX_MAGNITUDE = 2 ** 53  # 数值的绝对值上限（见模块头），与 core 的 wire 核事件的同值


@dataclass(frozen=True)
class Refusal:
    """自检拒绝了这个 job。`message` 是拒绝说明；`scope_id` 填进 scope_done 的 scopeId：job 是对象且读得出能按 UTF-8 编码的非空
    scope.id 时取它，否则是 unknown——事件核对要求它是能按 UTF-8 编码的非空字符串，事件的归属由通道决定、不读它（ADR 0024
    「worker 协议版本与 job 行的键」）。"""
    message: str
    scope_id: str


def target_label(device: str, ui_kind: str) -> str:
    """(device, ui_kind) → 「桌面网页」「iOS 应用」这类名称（产品语言，与命令行工具的呈现同一口径）。"""
    d = _DEVICE_LABEL.get(device, device)
    k = _UI_KIND_LABEL.get(ui_kind, ui_kind)
    return f"{d}{k}" if device == "desktop" else f"{d} {k}"


def supported_label(targets) -> str:
    names = [target_label(t["device"], k) for t in targets for k in t["ui_kinds"]]
    return "、".join(names) if names else "无"


def _spaced(label: str) -> str:
    """名称嵌进中文句子时，拉丁字母开头或结尾处补一个空格（「在 Android 网页上」），全中文的名称原样；与命令行工具同一规则。"""
    head = " " if label[:1].isascii() and label[:1].isalnum() else ""
    tail = " " if label[-1:].isascii() and label[-1:].isalnum() else ""
    return f"{head}{label}{tail}"


def _num(v) -> str:
    """秒数的写法：按双精度浮点取值，整数值写成不带小数点的十进制全写（1500 而不是 1500.0），其余按最短的往返写法；与 Midscene
    侧逐字相同（JavaScript 的数到 1e21 起改用指数写法，那一侧的整数值同样写全）。"""
    f = float(v)
    return str(int(f)) if f.is_integer() else repr(f)


class _NotJson(ValueError):
    """文本不是标准 JSON：解析器另外接受的三个非 JSON 字面量。"""


def _reject_constant(name: str):
    raise _NotJson(name)


NOT_JSON = object()  # 解不出 JSON 的文本：不是任何 JSON 值（job 行按「不是 JSON 对象」拒绝，匹配查询的输入整批拒绝）


def _unreadable_message(why: str) -> str:
    """读不出协议版本的那一组句子：「交给这个 worker 的 job <why>，读不出它的 worker 协议版本，…」。"""
    return f"交给这个 worker 的 job {why}，读不出它的 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"


def precheck_text(text: str) -> str | None:
    """文本预检（见模块头）：在字符串之外数括号的层数、量数字字面量的长度，从前往后先遇到哪一种超限就返回超出的那一项（「嵌套超过
    32 层」「里有超过 64 个字符的数字」，job 行把它写进拒绝说明）；None 表示都在上限之内。数字类字符的一整段只量开头合数字文法的部分
    （见 `_TEXT_TOKEN` 上方的说明）。job 行与匹配查询的输入共用这一步。"""
    depth = 0
    for m in _TEXT_TOKEN.finditer(text):
        head = text[m.start()]
        if head == '"':
            continue
        if head in "[{":
            depth += 1
            if depth > MAX_JOB_NESTING:
                return f"嵌套超过 {MAX_JOB_NESTING} 层"
        elif head in "]}":
            depth -= 1
        elif (number := _JSON_NUMBER.match(text, m.start(), m.end())) and number.end() - number.start() > MAX_NUMBER_LITERAL_CHARS:
            return f"里有超过 {MAX_NUMBER_LITERAL_CHARS} 个字符的数字"
    return None


def decode_text(raw: bytes) -> str | None:
    """原始字节按 UTF-8 严格解码（见模块头）；不是 UTF-8 文本时返回 None。job 行与匹配查询的输入共用这一步。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def parse_json(text: str):
    """按标准 JSON 解析 → JSON 值；不是标准 JSON（含 `NaN`、`Infinity`、`-Infinity` 出现在任何位置）时返回 NOT_JSON。job 行与匹配查询的
    输入共用这一步。

    ValueError 是语法错误与非 JSON 字面量。解释器的整数位数与嵌套层数两个上限（ValueError、RecursionError）在这里碰不到：job 行与
    匹配查询的输入都先过文本预检，那里的两个上限远低于它们。"""
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except ValueError:
        return NOT_JSON


def _encodable(s: str) -> bool:
    """能按 UTF-8 编码，即不含孤立的代理码元。"""
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _readable_scope_id(job) -> str:
    scope = job.get("scope") if isinstance(job, dict) else None
    sid = scope.get("id") if isinstance(scope, dict) else None
    return sid if isinstance(sid, str) and sid and _encodable(sid) else "unknown"


def precheck_job(line: bytes, targets) -> dict | Refusal:
    """建会话前的全部自检：job 行的原始字节（不含换行）→ 通过时返回 job，不通过时返回 Refusal。

    次序：解码 → 文本预检 → 读成 JSON 对象 → 协议版本 → 形态 → 目标与预算（precheck_target）。解析之前的拒绝读不出 scope.id，
    scopeId 记 unknown。"""
    text = decode_text(line)
    if text is None:
        return Refusal(_unreadable_message("不是 JSON 对象"), "unknown")
    over = precheck_text(text)
    if over is not None:
        return Refusal(_unreadable_message(over), "unknown")
    job = parse_json(text)
    scope_id = _readable_scope_id(job)
    if not isinstance(job, dict):
        return Refusal(_unreadable_message("不是 JSON 对象"), scope_id)
    message = _precheck_schema(job) or _precheck_shape(job) or precheck_target(job, targets)
    return Refusal(message, scope_id) if message is not None else job


def _precheck_schema(job: dict) -> str | None:
    """核 job 行的 worker 协议版本（schemaVersion）：没有记下、记下的不是整数或与本 worker 的不同 → 拒绝原因；None 表示相同。

    没有记下（缺键或 null）与记下的不是整数是 job 行的形态违约，各是一句、不说成版本不同；版本不同那一句只用于两边都有值的情形，
    只陈述两边的值、不说该升级哪一边（ADR 0024「worker 协议版本与 job 行的键」；ADR 0037 决策 7「说明的要点」表）。"""
    found = job.get("schemaVersion")
    if found is None:
        return f"交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    if _integer(found) is None:
        return f"交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    if found != WORKER_PROTOCOL_VERSION:
        return f"交给这个 worker 的 job 是 worker 协议版本 {found}，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    return None


class _Violation(Exception):
    """形态核对遇到的第一处不合；参数是说明里冒号之后的那一段。"""


def _name(path: str) -> str:
    gloss = _GLOSS.get(path.rsplit(".", 1)[-1])
    return f"{path}（{gloss}）" if gloss else path


def _lead(path: str) -> str:
    """作句子主语的键名：以路径结尾时后接一个空格，再接中文（「scope.id 不是…」「target（测试目标）不是…」）。"""
    name = _name(path)
    return name if name.endswith("）") else f"{name} "


def _require(holder: dict, key: str, path: str):
    if key not in holder:
        raise _Violation(f"缺 {_name(path)}")
    return holder[key]


def _object(v, path: str) -> dict:
    if not isinstance(v, dict):
        raise _Violation(f"{_lead(path)}不是对象")
    return v


def _array(v, path: str) -> list:
    if not isinstance(v, list):
        raise _Violation(f"{_lead(path)}不是数组")
    return v


def _string(v, path: str, *, non_empty: bool = False) -> str:
    if not isinstance(v, str) or (non_empty and not v):
        raise _Violation(f"{_lead(path)}不是{'非空字符串' if non_empty else '字符串'}")
    return v


def _identifier(v, path: str) -> str:
    """事件照原样回写的标识：能按 UTF-8 编码的非空字符串（见模块头）。"""
    _string(v, path, non_empty=True)
    if not _encodable(v):
        raise _Violation(f"{_lead(path)}含不能按 UTF-8 编码的字符")
    return v


def _integer(v) -> int | None:
    """job 行里的整数：只有整数字面量解成 int（见模块头），bool 是 int 的子类、按类型精确判断才排除它；其余返回 None。"""
    return v if type(v) is int else None


def _within_range(v, path: str) -> None:
    """过了类型与取值核对的数值键：绝对值超过 2 的 53 次方即不合约定（见模块头），点名这个键。"""
    if abs(v) > _MAX_MAGNITUDE:
        raise _Violation(f"{_lead(path)}超过 2 的 53 次方")


def _is_positive_number(v) -> bool:
    """有限的正数，按双精度浮点取值（见模块头）。超出双精度范围的字面量（如 `1e400`）解析成无穷，不算有限，与 JavaScript 一侧相同；
    整数字面量过了文本预检至多 64 个字符，换成浮点不会溢出。"""
    if type(v) not in (int, float):
        return False
    f = float(v)
    return math.isfinite(f) and f > 0


def _precheck_shape(job: dict) -> str | None:
    """协议版本相同之后核 job 行的形态（各键的约定见 ADR 0024「输入」节与 ADR 0048 决策 3）。返回拒绝原因；None 表示合约定。"""
    try:
        _check_shape(job)
    except _Violation as v:
        return f"交给这个 worker 的 job 不合 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的约定：{v.args[0]}。没有执行这个 job。"
    return None


def _check_shape(job: dict) -> None:
    scope = _object(_require(job, "scope", "scope"), "scope")
    _identifier(_require(scope, "id", "scope.id"), "scope.id")  # 事件的 scopeId 照它回写
    _string(_require(scope, "name", "scope.name"), "scope.name")
    _string(_require(job, "engine", "engine"), "engine")
    for i, scenario in enumerate(_array(_require(job, "scenarios", "scenarios"), "scenarios")):
        _check_scenario(scenario, f"scenarios[{i}]")
    votes = job.get("assertionVotes")  # 可省键：缺省读作 1，表示单次判定
    if votes is not None:
        n = _integer(votes)
        if n is None or not 1 <= n <= _MAX_ASSERTION_VOTES:
            raise _Violation(f"{_lead('assertionVotes')}不是 1 到 {_MAX_ASSERTION_VOTES} 的整数")
    timeout_s = _require(job, "timeoutS", "timeoutS")  # 协议允许 null，core 不再产出空值（ADR 0054 决策十）
    if timeout_s is not None:
        if not _is_positive_number(timeout_s):
            raise _Violation(f"{_lead('timeoutS')}不是正数或 null")
        _within_range(timeout_s, "timeoutS")
    target = _object(_require(job, "target", "target"), "target")  # 桌面也写 desktop/web，缺键不当作桌面
    device = _string(_require(target, "device", "target.device"), "target.device")
    ui_kind = _string(_require(target, "uiKind", "target.uiKind"), "target.uiKind")
    if ui_kind == "app":
        if "app" not in target:
            raise _Violation(f"应用目标缺 {_name('target.app')}")
        app = _object(target["app"], "target.app")
        for key in _APP_KEYS:
            _string(_require(app, key, f"target.app.{key}"), f"target.app.{key}", non_empty=True)
    request = _require(job, "deviceRequest", "deviceRequest")
    if device == "desktop":
        if request is not None:
            raise _Violation(f"桌面目标的 {_lead('deviceRequest')}不是 null")
        return
    if device not in _DEVICES:
        return  # 认不出的 device 不是设备目标（见模块头），由目标核对拒绝
    if not isinstance(request, dict):
        raise _Violation(f"设备目标的 {_lead('deviceRequest')}不是对象")
    if _string(_require(request, "provider", "deviceRequest.provider"), "deviceRequest.provider") != _DEVICE_FARM:
        raise _Violation(f"deviceRequest.provider 不是 {_DEVICE_FARM}")
    _string(_require(request, "billingMethod", "deviceRequest.billingMethod"), "deviceRequest.billingMethod", non_empty=True)
    _string(_require(request, "projectArn", "deviceRequest.projectArn"), "deviceRequest.projectArn", non_empty=True)
    acquire_timeout_s = _require(request, "acquireTimeoutS", "deviceRequest.acquireTimeoutS")
    if not _is_positive_number(acquire_timeout_s):
        raise _Violation(f"{_lead('deviceRequest.acquireTimeoutS')}不是正数")
    _within_range(acquire_timeout_s, "deviceRequest.acquireTimeoutS")
    # 设备选择两键恰有其一；缺省（键不在或为 null）即没有这一键（ADR 0048 决策 3）
    arn, os_version = request.get("deviceArn"), request.get("osVersion")
    if arn is None and os_version is None:
        raise _Violation("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion")
    if arn is not None and os_version is not None:
        raise _Violation("deviceRequest.deviceArn 与 deviceRequest.osVersion 只能给出其中一项")
    if arn is not None:
        _string(arn, "deviceRequest.deviceArn", non_empty=True)
    else:
        _string(os_version, "deviceRequest.osVersion", non_empty=True)


def _check_scenario(scenario, path: str) -> None:
    scenario = _object(scenario, path)
    _identifier(_require(scenario, "id", f"{path}.id"), f"{path}.id")  # 事件的 scenarioId 照它回写
    _string(_require(scenario, "name", f"{path}.name"), f"{path}.name")
    for j, step in enumerate(_array(_require(scenario, "steps", f"{path}.steps"), f"{path}.steps")):
        _check_step(step, f"{path}.steps[{j}]")


def _check_step(step, path: str) -> None:
    step = _object(step, path)
    index = _integer(_require(step, "index", f"{path}.index"))  # 事件的 stepIndex 照它回写，事件核对要求不超过 2 的 53 次方的非负整数
    if index is None or index < 0:
        raise _Violation(f"{path}.index 不是非负整数")
    _within_range(index, f"{path}.index")
    _string(_require(step, "keyword", f"{path}.keyword"), f"{path}.keyword")
    _string(_require(step, "text", f"{path}.text"), f"{path}.text")
    argument = step.get("argument")  # 可省键：缺省即没有多行参数（形态见 ADR 0025）
    if argument is None:
        return
    argument = _object(argument, f"{path}.argument")
    kind = argument.get("kind")
    if kind == "docString":
        _string(_require(argument, "content", f"{path}.argument.content"), f"{path}.argument.content")
    elif kind == "dataTable":
        for r, row in enumerate(_array(_require(argument, "rows", f"{path}.argument.rows"), f"{path}.argument.rows")):
            for c, cell in enumerate(_array(row, f"{path}.argument.rows[{r}]")):
                _string(cell, f"{path}.argument.rows[{r}][{c}]")
    else:
        raise _Violation(f"{path}.argument.kind 不是 docString 或 dataTable")


def precheck_target(job: dict, targets) -> str | None:
    """目标与预算：目标不在 targets 里、或墙钟预算超过该目标的 max_session_s → 拒绝原因（产品语言）；None 表示通过。

    入参是形态已核过的 job（target 带 device 与 uiKind 两个字符串，timeoutS 是 null 或正数）。"""
    device = job["target"]["device"]
    ui_kind = job["target"]["uiKind"]
    entry = next((t for t in targets if t.get("device") == device), None)
    if entry is None or ui_kind not in entry.get("ui_kinds", []):
        return (f"这个 worker 不支持在{_spaced(target_label(device, ui_kind))}上执行测试（它支持：{supported_label(targets)}）。"
                "请改用支持该目标的引擎。")
    limit = entry.get("max_session_s")
    timeout_s = job.get("timeoutS")
    if limit is not None and timeout_s is not None and float(timeout_s) > limit:
        return (f"这个 job 的墙钟预算 {_num(timeout_s)} 秒超过了{_spaced(target_label(device, ui_kind))}的会话上限 {_num(limit)} 秒。"
                f"请调低这个 scope 的 @timeout 或 --default-job-timeout。")
    return None

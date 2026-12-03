"""建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）：把 job 行的原始字节读成 job，依次核协议版本、
job 行的形态、测试目标与 job 墙钟预算。

任一项不合都返回 `Refusal`：说明是一句只陈述事实的产品语言，worker 据此发 `scope_done{status: error, errorType: precheck_failed,
message}`、不发 scope_started、零会话费用退出（ADR 0051 决策 4 的执行前失败）。各句与 Midscene worker 的 lib/precheck.mts 逐字相同，
同一行 job 在两个 worker 上得到同一个放行或拒绝，由 engines/fixtures/worker-refusals.json 对拍。纯函数、不读 env、不建会话。

读法与次序（ADR 0024 同一条）：
- 原始字节按 UTF-8 严格解码、按标准 JSON 解析（`NaN`、`Infinity`、`-Infinity` 不是 JSON），解不出或解出的不是对象，说明是「不是 JSON
  对象」那一句。解码在这里做、不交给解释器的文本流：文本流的解码方式随区域设置变，换行的认法也与 Midscene 一侧不同。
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
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

# 本 worker 的 worker 协议版本（ADR 0024「worker 协议版本与 job 行的键」）：一个数、两个方向各带——能力自述写进 schema_version、
# job 行核 schemaVersion；与 core 的 wire.WORKER_PROTOCOL_VERSION 同值，由 engines/fixtures/job-lines.json 的 golden 钉住。
WORKER_PROTOCOL_VERSION = 2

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
    """job 行的文本不是标准 JSON：解析器另外接受的三个非 JSON 字面量。"""


def _reject_constant(name: str):
    raise _NotJson(name)


_UNREADABLE = object()  # 解不出 JSON 的 job 行：不是任何 JSON 值，按「不是 JSON 对象」拒绝


def _parse(line: bytes):
    """job 行的原始字节 → JSON 值；不是 UTF-8 文本或不是标准 JSON 时返回 _UNREADABLE。

    ValueError 覆盖解码失败、语法错误、非 JSON 字面量与解释器的整数位数上限；RecursionError 是解释器的嵌套层数上限。"""
    try:
        return json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return _UNREADABLE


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

    次序：读成 JSON 对象 → 协议版本 → 形态 → 目标与预算（precheck_target）。"""
    job = _parse(line)
    scope_id = _readable_scope_id(job)
    if not isinstance(job, dict):
        return Refusal(f"交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，"
                       "没有执行这个 job。", scope_id)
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


def _is_positive_number(v) -> bool:
    """有限的正数，按双精度浮点取值（见模块头）。超出双精度范围的整数字面量在 JavaScript 一侧解析成无穷，这里同样不算有限。"""
    if type(v) not in (int, float):
        return False
    try:
        f = float(v)
    except OverflowError:
        return False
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
    if timeout_s is not None and not _is_positive_number(timeout_s):
        raise _Violation(f"{_lead('timeoutS')}不是正数或 null")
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
    if not _is_positive_number(_require(request, "acquireTimeoutS", "deviceRequest.acquireTimeoutS")):
        raise _Violation(f"{_lead('deviceRequest.acquireTimeoutS')}不是正数")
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
    index = _integer(_require(step, "index", f"{path}.index"))  # 事件的 stepIndex 照它回写，事件核对要求非负整数
    if index is None or index < 0:
        raise _Violation(f"{path}.index 不是非负整数")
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

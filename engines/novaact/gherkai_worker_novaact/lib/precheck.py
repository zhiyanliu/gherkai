"""建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）：先核 job 行的 schemaVersion，再用与能力自述同一份
`targets` 核对 Job 携带的测试目标与 job 墙钟预算。

job 行的协议版本没有记下、记下的不是整数或与本 worker 的不同，target 缺席或不是对象，目标不在 targets 里，job 墙钟预算超过该目标的
max_session_s，都返回一句只陈述事实的产品语言原因；worker 据此发 `scope_done{status: error, errorType: precheck_failed, message}`、
不发 scope_started、零会话费用退出（ADR 0051 决策 4 的执行前失败）。各句与 Midscene worker 的 lib/precheck.mts 逐字相同，由
engines/fixtures/worker-refusals.json 对拍。纯函数、不读 env、不建会话。target 是 job 行的必有键（恒为对象、桌面也写 desktop/web），
缺键不当作桌面。
"""
from __future__ import annotations

# 本 worker 的 worker 协议版本（ADR 0024「worker 协议版本与 job 行的键」）：一个数、两个方向各带——能力自述写进 schema_version、
# job 行核 schemaVersion；与 core 的 wire.WORKER_PROTOCOL_VERSION 同值，由 engines/fixtures/job-lines.json 的 golden 钉住。
WORKER_PROTOCOL_VERSION = 2

_DEVICE_LABEL = {"desktop": "桌面", "android": "Android", "ios": "iOS"}
_UI_KIND_LABEL = {"web": "网页", "app": "应用"}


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
    """秒数的写法：整数值不带小数点（1500 而不是 1500.0），其余按原值；与 Midscene 侧的插值结果一致。"""
    return str(int(v)) if float(v).is_integer() else str(v)


def _contract_violation(detail: str) -> str:
    """协议版本相同、job 行不合这个版本的约定时的那一句：点名不合哪一条，说明没有执行这个 job（ADR 0024「worker 协议版本与 job 行的键」）。"""
    return f"交给这个 worker 的 job 不合 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的约定：{detail}。没有执行这个 job。"


def precheck_schema(job: dict) -> str | None:
    """核 job 行的 worker 协议版本（schemaVersion）：没有记下、记下的不是整数或与本 worker 的不同 → 拒绝原因（产品语言）；None 表示相同。

    没有记下（缺键或 null）与记下的不是整数是 job 行的形态违约，各是一句、不说成版本不同；版本不同那一句只用于两边都有值的情形，
    只陈述两边的值、不说该升级哪一边（ADR 0024「worker 协议版本与 job 行的键」；ADR 0037 决策 7「说明的要点」表）。"""
    found = job.get("schemaVersion")
    if found is None:
        return f"交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    if isinstance(found, bool) or not isinstance(found, int):  # 布尔值是 int 的子类，不算整数（与 TS 侧的 Number.isInteger 对称）
        return f"交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    if found != WORKER_PROTOCOL_VERSION:
        return f"交给这个 worker 的 job 是 worker 协议版本 {found}，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
    return None


def precheck_job(job: dict, targets) -> str | None:
    """建会话前的全部自检：协议版本先于目标与预算。返回拒绝原因；None 表示通过。"""
    return precheck_schema(job) or precheck_target(job, targets)


def precheck_target(job: dict, targets) -> str | None:
    """返回拒绝原因（产品语言）；None 表示通过。target 须为对象（必有键、桌面也写 desktop/web）。"""
    if "target" not in job:
        return _contract_violation("缺 target（测试目标）")
    target = job["target"]
    if not isinstance(target, dict):
        return _contract_violation("target（测试目标）不是对象")
    device = target.get("device")
    ui_kind = target.get("uiKind")
    entry = next((t for t in targets if t.get("device") == device), None)
    if entry is None or ui_kind not in entry.get("ui_kinds", []):
        return (f"这个 worker 不支持在{_spaced(target_label(device, ui_kind))}上执行测试（它支持：{supported_label(targets)}）。"
                "请改用支持该目标的引擎。")
    limit = entry.get("max_session_s")
    timeout_s = job.get("timeoutS")
    if limit is not None and isinstance(timeout_s, (int, float)) and timeout_s > limit:
        return (f"这个 job 的墙钟预算 {_num(timeout_s)} 秒超过了{_spaced(target_label(device, ui_kind))}的会话上限 {_num(limit)} 秒。"
                f"请调低这个 scope 的 @timeout 或 --default-job-timeout。")
    return None

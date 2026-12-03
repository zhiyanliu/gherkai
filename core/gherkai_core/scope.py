"""scope seam（ADR 0025）：解析后的 scenario 按 tag 分组 + engine/target/timeout 校验 → Job[]。

对外入口 plan(features, config) -> list[Job]：core 的窄腰第一步（解析→分组），
产出的 Job 正是 worker↔core 协议（ADR 0024）的输入形状。

语义（ADR 0025）：
- @scope 全局命名空间：相同值同 scope，跨文件合并（合并时 warning log）；未标各自单元素 scope。
- engine：scope 内缺省用 config.default_engine；任一 scenario 标了则全 scope 继承；多个不同值报错。
- device / app（ADR 0048 决策 2）：@device:android|ios 与 @app:<别名> 按 engine 同样的三条规则归约到 scope；不标即桌面网页；
  @device 取值不在 android / ios 之内、@app 用在桌面、别名不在 config.apps 里或缺本平台条目 → 报错。
- timeout（ADR 0034「job timeout」节、0051 决策 2、0054 决策十）：任一 scenario 标了 @timeout:N 则全 scope 继承；否则用显式给出的
  config.default_job_timeout_s；都没有则按目标补缺省（桌面 default_desktop_job_timeout_s、设备 default_device_job_timeout_s）；
  显式非正值对任何目标都取产品上限 MAX_JOB_TIMEOUT_S；tag 或显式正值超过上限 → 报错，设备 scope 的 tag 或显式正值低于
  min_device_job_timeout_s → 报错；同 scope 多个不同值 / 非有限正数 → 报错（tag 语义权威在 ADR 0019）。产出的预算恒为有限正数。
- 一个 scenario 多个不同 @scope 值（feature 级传播 + scenario 级）→ 报错（与 engine 冲突对称）。
- id 派生：有 @scope 用其值；无标用 scenario 的 id/标题；两者共用一个 scope_id 命名空间（下游主键），
  @scope 的值撞上某条未标 scenario 的 id → 报错（撞 id 意味着静默丢结果，与裸 `@scope:` 同立场）。
- 一个 run 的规模上限（ADR 0025 同名节）：组装出 Job 列表之后，job 数超过 MAX_JOBS_PER_RUN、或某个产出的 Job 的 scope 标识或其中
  某个 scenario 的标识超过 MAX_ID_BYTES 字节（按 UTF-8 计）→ 报错；只查产出的，被筛掉的不查；超长的标识不截断、不改写。
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field

from gherkai_core.model import (
    DEFAULT_ACQUIRE_TIMEOUT_S,
    DEFAULT_DESKTOP_JOB_TIMEOUT_S,
    DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S,
    MAX_ID_BYTES,
    MAX_JOB_TIMEOUT_S,
    MAX_JOBS_PER_RUN,
    MIN_DEVICE_JOB_TIMEOUT_EXTRA_S,
    TARGET_DEVICES,
    AppRef,
    Job,
    Target,
)
from gherkai_core.errors import FeatureContractError  # re-export（既有 `from gherkai_core.scope import FeatureContractError` 不变）
from gherkai_core.parse import ParsedScenario, parse_feature

logger = logging.getLogger("gherkai_core.scope")

_SCOPE_PREFIX = "@scope:"
_ENGINE_PREFIX = "@engine:"
_TIMEOUT_PREFIX = "@timeout:"
_DEVICE_PREFIX = "@device:"
_APP_PREFIX = "@app:"
# @device 的合法取值：目标的 device 里除桌面之外的各项（桌面不标，ADR 0048 决策 2）。`_resolve_target` 里 @device 与 @app 的两句拒绝说明
# 照样列着这几个取值，给 device 加值时一起改（test_plan 核对两句说明列出了全部取值）
_DEVICES = tuple(d for d in TARGET_DEVICES if d != "desktop")


@dataclass(frozen=True)
class FeatureSource:
    """plan 的输入：feature 文件内容（非路径——core 不碰 FS，ADR 0025）。"""

    uri: str
    text: str


@dataclass(frozen=True)
class PlanConfig:
    default_engine: str
    # AI 断言投票次数（ADR 0014）：所有 job 都用它。默认 1（不抖动检测）。取值 1 到 5 由入口的参数校验保证，本模块只透传、
    # 不做范围检查（ADR 0014「现状与未决」）。
    default_assertion_votes: int = 1
    # 显式给出的 --default-job-timeout（ADR 0019 @timeout / ADR 0034「job timeout」节 / ADR 0054 决策十）：None 表示**未指定**
    # （按目标补缺省），非正值对任何目标都表示取产品上限 MAX_JOB_TIMEOUT_S，正值要过上限校验、对设备 scope 还要过下限校验。
    default_job_timeout_s: float | None = None
    # 按目标的缺省与下限（ADR 0034「job timeout」节、0051 决策 2）：CLI 按获取预算算出传入；这里的缺省按内建获取预算推出，
    # 让直接构造 PlanConfig 的调用方（测试、工具）不必都传，数值与 CLI 引用同一组 core 常量。目标缺省自身不过下限校验。
    default_desktop_job_timeout_s: float = DEFAULT_DESKTOP_JOB_TIMEOUT_S
    default_device_job_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S + DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S
    min_device_job_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S + MIN_DEVICE_JOB_TIMEOUT_EXTRA_S
    # 应用别名表（ADR 0048 决策 2 / 0053 [apps]）：别名到平台、再到包名或 bundle id 的两级映射，纯数据、不带文件路径；core 据此核对 @app。
    apps: dict[str, dict[str, str]] = field(default_factory=dict)


def _values_with_prefix(tags: tuple[str, ...], prefix: str, where: str) -> list[str]:
    """从 tags 取某前缀的去重值（保序）。如 prefix='@scope:' → ['login']。where 是出错时的定位（scenario id，即 uri:line）。"""
    seen: list[str] = []
    for t in tags:
        if t.startswith(prefix):
            v = t[len(prefix):]
            if not v:
                # 空值 fail-fast（ADR 0025，与 @timeout 立场一致：标了 tag 就得给有效值、想走缺省就删 tag）。否则裸 @scope:
                # 会跨文件静默合并成一个空名 scope、裸 @engine: 会把 engine 置成空串顶掉缺省。
                raise FeatureContractError(f"{where}：tag {t!r} 缺少值：标了 {prefix} 就得给值（想走缺省就删掉这个 tag）")
            if v not in seen:
                seen.append(v)
    return seen


def _scope_key(parsed: ParsedScenario) -> tuple[str | None, str]:
    """解析一个 scenario 的 scope 归属 → (scope_value 或 None, 用于派生的 scenario_id)。

    多个不同 @scope 值 → FeatureContractError（ADR 0025，与 engine 冲突对称）。
    """
    scope_values = _values_with_prefix(parsed.tags, _SCOPE_PREFIX, parsed.scenario.id)
    if len(scope_values) > 1:
        raise FeatureContractError(
            f"scenario {parsed.scenario.id!r} 解析出多个 @scope 值 {scope_values}："
            f"一个 scenario 只能属一个 scope（会话边界）。"
            f"检查 feature 级 @scope 传播是否与 scenario 级 @scope 冲突。"
        )
    return (scope_values[0] if scope_values else None), parsed.scenario.id


def _resolve_engine(scope_id: str, members: list[ParsedScenario], default_engine: str) -> str:
    """解析一个 scope 的 engine：缺省用 default；任一标了则继承；多个不同值报错（ADR 0019/0025）。"""
    engines: list[str] = []
    for m in members:
        for v in _values_with_prefix(m.tags, _ENGINE_PREFIX, m.scenario.id):
            if v not in engines:
                engines.append(v)
    if len(engines) > 1:
        raise FeatureContractError(
            f"scope {scope_id!r} 出现多个 @engine 值 {engines}："
            f"同一 scope 跨引擎在物理上自相矛盾（共享会话又是两个不共享的会话），拒绝运行。"
        )
    return engines[0] if engines else default_engine


def _resolve_target(scope_id: str, members: list[ParsedScenario], apps: dict[str, dict[str, str]]) -> Target:
    """解析一个 scope 的测试目标（ADR 0048 决策 2）：@device 与 @app 各按 engine 同样的三条规则归约（任一成员标了即整个 scope
    生效、feature 级由 scenario 继承、同一 scope 取值不一致即报错），两个维度分别判冲突。不标即桌面网页。

    另四种情形同样报 FeatureContractError：@device 取值不是 android / ios（显式写 @device:desktop 也不接受）；@app 出现在桌面
    scope；别名在 apps 里查不到；别名缺本平台的条目。apps 是组合根从项目配置读出的纯数据表（别名 → 平台 → 包名或 bundle id）。"""
    devices: list[str] = []
    aliases: list[str] = []
    for m in members:
        for v in _values_with_prefix(m.tags, _DEVICE_PREFIX, m.scenario.id):
            if v not in devices:
                devices.append(v)
        for v in _values_with_prefix(m.tags, _APP_PREFIX, m.scenario.id):
            if v not in aliases:
                aliases.append(v)
    if len(devices) > 1:
        raise FeatureContractError(
            f"scope {scope_id!r} 出现多个 @device 值 {devices}：同一 scope 共享一个会话，不能既在一种设备上又在另一种设备上执行，拒绝运行。"
        )
    if len(aliases) > 1:
        raise FeatureContractError(
            f"scope {scope_id!r} 出现多个 @app 值 {aliases}：同一 scope 共享一个会话，一个会话里只能是一个应用，拒绝运行。"
        )
    device = devices[0] if devices else "desktop"
    if devices and device not in _DEVICES:
        raise FeatureContractError(
            f"scope {scope_id!r} 的 @device:{device} 不是 android 或 ios：请改为这两个值之一；桌面网页不标 @device。"
        )
    if not aliases:
        return Target(device=device, ui_kind="web")
    alias = aliases[0]
    if device == "desktop":
        raise FeatureContractError(
            f"scope {scope_id!r} 标了 @app:{alias} 却没有标 @device：应用目标只在 Android 或 iOS 设备上，请加 @device:android 或 @device:ios。"
        )
    entry = apps.get(alias)
    if entry is None:
        raise FeatureContractError(
            f"scope {scope_id!r} 的 @app:{alias} 在项目配置的 [apps] 里查不到：请在 gherkai.toml 的 [apps.{alias}] 下给出该应用在各平台的安装包与包名。"
        )
    app_id = entry.get(device)
    if not isinstance(app_id, str) or not app_id:
        raise FeatureContractError(
            f"scope {scope_id!r} 的 @app:{alias} 在 [apps] 里没有 {device} 平台的条目：请在 gherkai.toml 的 [apps.{alias}.{device}] 下给出安装包与包名或 bundle id。"
        )
    return Target(device=device, ui_kind="app", app=AppRef(alias=alias, app_id=app_id))


def _resolve_timeout(scope_id: str, members: list[ParsedScenario], config: PlanConfig, target: Target) -> float:
    """解析一个 scope 的 job 墙钟预算（ADR 0019 @timeout；覆盖与校验顺序归 ADR 0034「job timeout」节、0051 决策 2、0054 决策十）。

    ① 按来源取值：任一成员标了 @timeout:N 则全 scope 继承；否则用显式给出的 config.default_job_timeout_s；都没有则按目标补缺省
    （桌面 default_desktop_job_timeout_s，设备 default_device_job_timeout_s）。② 显式非正值对任何目标都表示取产品上限
    MAX_JOB_TIMEOUT_S，不报错、不再校验。③ tag 与显式正值解析出的有效预算要过两道校验：设备 scope 低于 min_device_job_timeout_s
    报错，消息说明可能还没拿到设备就被判超时；任何目标超过 MAX_JOB_TIMEOUT_S 报错。目标缺省自身不校验；被 tag 盖住、没有生效的
    显式缺省也不校验。返回值恒为有限正数（没有「不超时」）。
    多个不同 tag 值 → FeatureContractError（同 scope 一个预算）。N 必须是**有限**正数（非数字 / <=0 / nan / inf →
    FeatureContractError——标了 tag 就得给出预算，想走缺省就删 tag）。nan/inf 须显式拒：`float()` 收它们
    （`float("nan")`/`"inf"`/`"1e400"` 都不抛），而下游推进器一律用 `>` 比较 deadline，nan/inf 会让超时保护静默失效。
    """
    cap = MAX_JOB_TIMEOUT_S
    raws: list[str] = []
    for m in members:
        for v in _values_with_prefix(m.tags, _TIMEOUT_PREFIX, m.scenario.id):
            if v not in raws:
                raws.append(v)
    if len(raws) > 1:
        raise FeatureContractError(
            f"scope {scope_id!r} 出现多个 @timeout 值 {raws}："
            f"同一 scope 只能有一个 job 墙钟预算，拒绝运行。"
        )
    is_device = not target.is_desktop
    explicit = config.default_job_timeout_s
    if raws:
        raw = raws[0]
        try:
            n = float(raw)
        except ValueError:
            raise FeatureContractError(f"scope {scope_id!r} 的 @timeout:{raw} 不是数字：须为正数秒。") from None
        if not math.isfinite(n) or n <= 0:
            raise FeatureContractError(
                f"scope {scope_id!r} 的 @timeout:{raw} 须为正数秒。要走缺省预算就删掉这个 tag：删掉后由 --default-job-timeout（给了的话）"
                f"或目标缺省接替（桌面 {config.default_desktop_job_timeout_s:g} 秒、设备 {config.default_device_job_timeout_s:g} 秒）；"
                f"要用最长的预算就标 @timeout:{cap:g}。"
            )
        source = f"@timeout:{raw}"
    else:
        if explicit is None:
            return config.default_device_job_timeout_s if is_device else config.default_desktop_job_timeout_s
        if not math.isfinite(explicit):
            raise FeatureContractError(f"--default-job-timeout 须为有限数，收到 {explicit!r}；要用最长的预算（{cap:g} 秒）给 0。")
        if explicit <= 0:
            return cap
        n = explicit
        source = f"--default-job-timeout {explicit:g}"
    if is_device and n < config.min_device_job_timeout_s:
        floor, fallback = config.min_device_job_timeout_s, config.default_device_job_timeout_s
        if raws:
            # 改法要看删掉 tag 后真正接替的是谁：显式 --default-job-timeout 也通不过校验时「删 tag」走不通，须一并调它
            alt = _fallback_after_tag_removed(explicit, floor=floor, fallback=fallback, cap=cap)
            fix = f"请把 @timeout 调到至少 {floor:g} 秒，{alt}。"
        else:
            fix = (f"请把 --default-job-timeout 调到至少 {floor:g} 秒或不给它（设备 scope 走缺省 {fallback:g} 秒）；"
                   f"只想改这个 scope 就在它的场景上标 @timeout:{floor:g} 或更大。")
        raise FeatureContractError(
            f"scope {scope_id!r} 的 job 墙钟预算 {n:g} 秒（来自 {source}）低于设备目标的下限 {floor:g} 秒："
            f"获取设备就可能用掉大部分预算，还没开始执行就会被判超时。{fix}"
        )
    if n > cap:
        if raws:
            floor = config.min_device_job_timeout_s if is_device else None
            fallback = config.default_device_job_timeout_s if is_device else config.default_desktop_job_timeout_s
            alt = _fallback_after_tag_removed(explicit, floor=floor, fallback=fallback, cap=cap)
            fix = f"请把 @timeout 调到不超过 {cap:g} 秒，{alt}。"
        else:
            fix = (f"请把 --default-job-timeout 调到不超过 {cap:g} 秒，给 0 即取这个上限；"
                   f"只想改这个 scope 就在它的场景上标 @timeout:N，N 不超过 {cap:g}。")
        raise FeatureContractError(
            f"scope {scope_id!r} 的 job 墙钟预算 {n:g} 秒（来自 {source}）超过了上限 {cap:g} 秒（一个 job 最长运行 {cap / 3600:g} 小时）。{fix}"
        )
    return n


def _fallback_after_tag_removed(explicit: float | None, *, floor: float | None, fallback: float, cap: float) -> str:
    """预算来自 @timeout 而通不过校验时，「去掉这个 tag」那半句改法：去掉之后由谁接替，取决于显式给出的 --default-job-timeout
    （没给走目标缺省；给的不是有限数时删了 tag 会被它拒；给 0 或负数取上限；正值要同样过下限与上限，过不了就得一并调它）。
    floor 为 None 表示桌面目标、没有下限。"""
    if explicit is None:
        return f"或去掉这个 tag、让这个 scope 走目标缺省（{fallback:g} 秒）"
    if not math.isfinite(explicit):
        return (f"或去掉这个 tag 并把 --default-job-timeout 改为有限数或不给它（走目标缺省 {fallback:g} 秒；"
                f"现在给的 {explicit!r} 不是有限数）")
    if explicit <= 0:
        return f"或去掉这个 tag、改由 --default-job-timeout {explicit:g} 取上限 {cap:g} 秒"
    if floor is not None and explicit < floor:
        return (f"或去掉这个 tag 并把 --default-job-timeout 调到至少 {floor:g} 秒或不给它（设备 scope 走缺省 {fallback:g} 秒；"
                f"现在给的 {explicit:g} 秒同样低于下限）")
    if explicit > cap:
        return (f"或去掉这个 tag 并把 --default-job-timeout 调到不超过 {cap:g} 秒或不给它（走目标缺省 {fallback:g} 秒；"
                f"现在给的 {explicit:g} 秒同样超过上限）")
    return f"或去掉这个 tag、改由 --default-job-timeout {explicit:g} 秒接替"


_UTF8_NOTE = "按 UTF-8 编码的字节数计，一个汉字通常占 3 字节"


def _utf8_bytes(value: str, *, invalid: Callable[[], str]) -> int:
    """标识按 UTF-8 编码的字节数。编码不出时（含孤立代理字符：Linux 上文件名含非 UTF-8 字节，Python 按 surrogateescape 解码命令行
    参数，uri 与由它派生的 scenario 标识随之带上这样的字符）这个标识没有 UTF-8 字节数，同样是超出契约的输入：转成以 invalid() 为说明的
    FeatureContractError，让组合根以退出码 2 拒绝，不以 UnicodeEncodeError 逃出计划阶段。invalid 只在编码失败时调用。"""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise FeatureContractError(invalid()) from None


def _check_run_size(jobs: list[Job], *, named_scope_uris: dict[str, set[str]]) -> None:
    """一个 run 的规模上限（ADR 0025「一个 run 的规模上限：job 数、scope 标识与 scenario 标识的长度」）：job 数至多
    MAX_JOBS_PER_RUN 个；每个 Job 的 scope 标识与其中每个 scenario 的标识各至多 MAX_ID_BYTES 字节（按 UTF-8 计）。超出即抛
    FeatureContractError，标识不截断、不改写（有损转换制造撞名，同「id 派生」）。

    jobs 是筛选之后组装出的，被筛掉的 scope 与 scenario 不在其中、不查。named_scope_uris 是产出了 Job 的 named scope 到其中要运行的
    成员所在 uri 的映射，键集即这个 run 的 named scope。说明按来源给出改法：job 数超出给出这次的数、上限与拆分办法；named scope 的
    scope 标识就是 @scope 的值，超出说换短名，并列出用到它的文件（@scope 可以标在 Feature 行上，也可以标在筛掉的成员上，所以不指某一行）；
    scenario 标识超出说在当前目录下用较短的相对路径给出 .feature 文件（uri 取命令行上给出的写法，见 gherkai_runtime.compose.load_feature；
    换目录执行会连带换掉按当前目录查找的项目配置与 steps 目录，所以不建议换目录）。未标 scope 的 Job 的 scope 标识就是它唯一那条
    scenario 的标识，由 scenario 标识那一项查出、按它的说法报，所以只对 named scope 单查 scope 标识。
    """
    if len(jobs) > MAX_JOBS_PER_RUN:
        parts = math.ceil(len(jobs) / MAX_JOBS_PER_RUN)
        raise FeatureContractError(
            f"这个 run 有 {len(jobs)} 个 job，超过了一个 run 的上限 {MAX_JOBS_PER_RUN} 个"
            f"（一个 scope 是一个 job，没有标 @scope 的 scenario 各自是一个 job）。"
            f"请拆成至少 {parts} 个 run 分别执行：用 --scope 或 --tags 每次选其中一部分，或把 .feature 文件分开给出。"
        )
    for job in jobs:
        uris = named_scope_uris.get(job.scope_id)
        if uris is not None:
            size = _utf8_bytes(job.scope_id, invalid=lambda: (
                f"@scope 的值 {job.scope_id!r} 不是有效的 UTF-8 文本：请给这个 scope 换一个名字"
                f"（用到它的文件：{'、'.join(sorted(uris))}）。"))
            if size > MAX_ID_BYTES:
                raise FeatureContractError(
                    f"@scope 的值 {job.scope_id!r} 有 {size} 字节，超过了上限 {MAX_ID_BYTES} 字节（{_UTF8_NOTE}）："
                    f"请给这个 scope 换一个较短的名字（用到它的文件：{'、'.join(sorted(uris))}）。"
                )
        for sc in job.scenarios:
            size = _utf8_bytes(sc.id, invalid=lambda: (
                f"scenario {sc.id!r} 的标识不是有效的 UTF-8 文本，多半是 .feature 文件的路径里有不是 UTF-8 编码的字节："
                f"请把这个文件或它所在的目录改用 UTF-8 编码的名字。"))
            if size > MAX_ID_BYTES:
                raise FeatureContractError(
                    f"scenario {sc.id!r} 的标识有 {size} 字节，超过了上限 {MAX_ID_BYTES} 字节（{_UTF8_NOTE}）。"
                    f"scenario 的标识由 .feature 文件的路径加行号组成，路径取命令行上给出的写法："
                    f"请在当前目录下用较短的相对路径给出这个文件，不要给绝对路径；已经是相对路径时，把目录名或文件名改短。"
                    f"@scope 不改变 scenario 的标识，不能用来缩短它。"
                )


def plan(features: list[FeatureSource], config: PlanConfig, *,
         select: Callable[[ParsedScenario, str], bool] | None = None) -> list[Job]:
    """core 窄腰第一步：一组 .feature → 可调度的 Job 列表（ADR 0025）。

    select（ADR 0041 决策一）：scenario 筛选谓词，在 **scope 分组与 engine/target/timeout 解析之后、Job 组装之前**施加。
    不变量：筛选只减少「运行哪几条」——scope 的引擎、测试目标、job 墙钟预算、会话身份一律按**全量**成员解析，与不筛时逐字一致（否则筛后
    执行的与全量执行的不是同一件事，迭代结论不可迁移）。整组被筛空的 scope 不进任何 job（且在解析 engine/target/timeout 之前跳过，
    它内部的 tag 冲突不拦本次迭代）；`_scope_key` 仍对全量成员校验（一个 scenario 多个 @scope 照样 fail-fast）。None 表示不筛。
    谓词由调用方按 `--scope/--tags/--scenario` 组装，core 只收 `(ParsedScenario, scope_id) → bool`、不认 flag 语义
    （scope_id 一并传入：业务概念「scope」的筛选按分组键判，不逼调用方从 tags 反推）。筛后为空返回 []。

    规模上限（ADR 0025「一个 run 的规模上限」）：返回的 Job 至多 MAX_JOBS_PER_RUN 个，按筛选之后的计；其中的 scope 标识与 scenario
    标识各至多 MAX_ID_BYTES 字节（按 UTF-8 计）。超出抛 FeatureContractError（判据与说明见 `_check_run_size`）。

    严格契约：`features` 的 uri 必须互异（uri 是 scenarioId 前缀，重复会撞 id）。重复 → FeatureContractError。
    这是**接口违约**校验，与「跨文件同 @scope 合并」（领域语义、warning、见下文 scope 分组）正交：
    前者防脏输入（同一文件喂两遍），后者是有意的跨文件会话共享。收集 feature 时的去重等便利逻辑
    由调用方（CLI/WebUI）负责，core 窄腰只接 uri 互异的列表（ADR 0025）。
    """
    # 0) 入口校验：uri 互异（接口违约则 fail-fast，不静默吞——ADR 0025）
    seen_uris: set[str] = set()
    for f in features:
        if f.uri in seen_uris:
            raise FeatureContractError(
                f"同一个 .feature 给了两次：{f.uri!r}（重复会让两份的 scenario 编号撞在一起、结果错乱）。"
                f"每个文件只给一次。"
            )
        seen_uris.add(f.uri)

    # 1) 解析所有 feature → ParsedScenario（带 tags）。select 不在此施加：分组与 engine/target/timeout 要看全量成员（ADR 0041 决策一）
    all_parsed: list[ParsedScenario] = []
    for f in features:
        all_parsed.extend(parse_feature(f.uri, f.text))

    # 2) 按 @scope 分组（全局命名空间）；未标的各自单元素 scope
    #    分组键是 (是否来自显式 @scope, 键值) 二元组：有 @scope → 其值；无标 → scenario_id（ADR 0025）。
    #    「是否 named」进键、由结构承载——曾用一张 key→bool 边表，两类键撞上时被后写的成员覆盖，
    #    scope_name 与跨文件 warning 都随遍历顺序摆动（顺序依赖的静默错）。
    groups: dict[tuple[bool, str], list[ParsedScenario]] = {}
    for parsed in all_parsed:
        scope_value, scenario_id = _scope_key(parsed)  # 对全量成员校验：一个 scenario 多个 @scope 不因被筛掉而放过
        group_key = (True, scope_value) if scope_value is not None else (False, scenario_id)
        groups.setdefault(group_key, []).append(parsed)

    # 2.1) 两类键共用 scope_id 命名空间（scope_id 就是键值，ADR 0025「id 派生」）：@scope 的值若等于某条未标
    #      scenario 的 id，两个组会派生出同一个 scope_id，而 scope_id 是下游主键（RunState.jobs 的 key、每 job
    #      一个结果文件、claim 的键）→ 状态只剩一个、结果互相覆盖。撞名就是静默灾难，故 fail-fast（与裸 `@scope:`
    #      同立场）。判据用集合交、与遍历顺序无关；且只比**当了分组键**的 id，不误伤「那条 scenario 自己也标了
    #      别的 @scope」的无害输入（它的 id 根本不当键）。
    collided = sorted({k for named, k in groups if named} & {k for named, k in groups if not named})
    if collided:
        joined = "、".join(collided)
        raise FeatureContractError(
            f"@scope 的值和某条 scenario 的编号相同：{joined}。"
            f"没标 @scope 的 scenario 用自己的编号（文件:行号）当会话名，撞上会把两条 scenario 并进同一个会话、"
            f"运行结果互相覆盖。给这个 @scope 换个名字。"
        )

    # 3) 每组：engine/target/timeout 按**全量**成员解析（不变量：筛选只减少运行哪几条，不改 scope 的引擎、目标、预算、会话身份），
    #    再施加 select 取本次要运行的成员；整组筛空则不进任何 job——且在解析之前跳过，被筛掉的 scope 里的 @engine/@device/@timeout
    #    冲突不拦本次迭代（ADR 0041 决策一）。timeout 依赖目标（缺省与下限按目标给），故先解析目标。
    jobs: list[Job] = []
    # 产出了 Job 的 named scope → 实际要运行的成员所在 uri。跨文件合并 warning 按它算（别报不会执行的文件）；规模上限按它分辨 named
    # scope（@scope 的值与 scenario 标识的改法不同）并在说明里列出用到这个 scope 的文件。
    picked_uris: dict[str, set[str]] = {}
    for (named, key), members in groups.items():
        picked = members if select is None else [m for m in members if select(m, key)]
        if not picked:
            continue
        engine = _resolve_engine(key, members, config.default_engine)
        target = _resolve_target(key, members, config.apps)
        timeout_s = _resolve_timeout(key, members, config, target)
        scope_id = key
        if named:
            scope_name = key  # @scope 原值（人写名）
        else:
            # 未标 scope：scope_id 取 scenario_id；scope_name 取 scenario 标题（人写名，不复用机器键，ADR 0025）
            scope_name = picked[0].scenario.name
        jobs.append(
            Job(
                scope_id=scope_id,
                scope_name=scope_name,
                engine=engine,
                scenarios=tuple(m.scenario for m in picked),  # 丢弃 tags，Scenario 保持纯净
                assertion_votes=config.default_assertion_votes,  # 全部 job 同一个票数，原样透传
                timeout_s=timeout_s,
                target=target,  # plan 形态：device_request 留空，由 run / submit 的组合根填（ADR 0048 决策 3）
            )
        )
        if named:
            picked_uris[key] = {m.uri for m in picked}  # 权威 uri（parse 时已知），不从 id 有损反解

    # 3.1) 一个 run 的规模上限（ADR 0025 同名节）：对组装出的 Job 列表检查，即这个 run 实际要执行的；排在跨文件合并 warning 之前，
    #      被拒的 run 不会执行，不再打那条「将串行共享同一会话」的 warning。
    _check_run_size(jobs, named_scope_uris=picked_uris)

    # 4) 跨文件合并 warning（ADR 0025）：一个 named scope **要运行的**成员跨多个 uri
    for key, uris in picked_uris.items():
        if len(uris) > 1:
            logger.warning(
                "scope %r 跨 %d 个 feature 文件合并（%s）：这些文件的 scenario 将串行共享同一会话。"
                "若非有意，检查是否 @scope 撞名。",
                key, len(uris), ", ".join(sorted(uris)),
            )
    return jobs

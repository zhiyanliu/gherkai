"""组合根：把抽象的 core 接线到具体的引擎子进程（ADR 0016）。

core 只认 `EngineResolver`（按 engine 名给一个 `Engine`）；这里 new 出每个引擎的
`SubprocessEngine`（cmd 指向各自语言的 worker），core 永不 import 引擎、不知 worker 是子进程。

WebUI 的 bootstrap 将来复用本模块——组合根逻辑（引擎注册表、读 feature）与命令行前端（argparse、
渲染）分开，故放在 compose.py 而非 __main__.py。
"""
from __future__ import annotations

import codecs
import errno
import importlib.util
import json
import math
import os
import re
import secrets
import shlex
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Final, Iterable, Mapping
from pathlib import Path

from gherkai_core.adapters.event_log.sqlite import DB_PATH_MAX_BYTES
from gherkai_core.adapters.subprocess_engine import SubprocessEngine
from gherkai_core.model import VALID_TARGETS
from gherkai_core.ports import (Engine, ReportStore, ReportStoreWithPreflight, ResultStore, ResultStoreWithPreflight, RunStore,
                                RunStoreWithPreflight)
from gherkai_core.scope import FeatureSource
from gherkai_core.serialize import instant_to_iso

if TYPE_CHECKING:
    from gherkai_core.adapters.run_store import run_dir


# Nova 单 act 时间上界（ADR 0024 act 有界返回）——**组合根持单一取值点** `nova_act_timeout_s()`，注入 worker 的
# NOVA_ACT_TIMEOUT_S env（worker run_scope.py 读它，缺省也是 120、此处显式注入使两端同源）：本机后端见 build_engines、
# 云端后端见 build_fargate_engines、能力自述查询见 query_capabilities——**三处都注**，否则那条路上的 worker 落回自带字面量。
# **grace 下限不在这里算**（ADR 0024「引擎自报下限」）：worker 按这同一个注入值 + 自己的 margin 自报下限
# （见 engine_min_grace），故「worker 的单 act 上界」与「grace 下限」仍同源于这一个取值点。env 可覆盖（实际运行标定/调优）。
# **惰性取值、不在 import 时求值**：CLI 顶层 import 本模块，import 期解析一个写错的值会让所有命令（含 `--version`、`plan`、
# 只用 Midscene 的 run）都以 traceback 结束——库模块在 import 期只能抛异常、拿不到退出码 2。
_NOVA_ACT_TIMEOUT_DEFAULT_S = 120
_nova_act_timeout_cached: int | None = None


def nova_act_timeout_s() -> int:
    """Nova 单 act 时间上界（秒）：取环境变量 `NOVA_ACT_TIMEOUT_S`，未设置时为 120。

    首次调用时解析并缓存：一个进程内注给 worker 的值与能力自述查询用的值是同一个（自述缓存据此不设失效，
    见 `_CAPABILITIES_CACHE`）。值须是正整数；SDK 允许的范围 [2,1800] 交给 SDK 校验、不在此复制。
    不合要求 → ValueError（消息是给使用方看的整句；坏值不进缓存，每次调用都抛），调用点按既有的
    `(ValueError, RuntimeError)` 分支以退出码 2 结束；两个 builder 把它收成 Nova 引擎项的「一用即抛」占位项。
    """
    global _nova_act_timeout_cached
    if _nova_act_timeout_cached is not None:
        return _nova_act_timeout_cached
    raw = os.environ.get("NOVA_ACT_TIMEOUT_S")
    if raw is None:
        value = _NOVA_ACT_TIMEOUT_DEFAULT_S
    else:
        try:
            value = int(raw)
        except ValueError:
            value = None
        if value is None or value <= 0:
            raise ValueError(
                f"环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），当前值：{raw!r}。"
                f"改成整数秒（如 120），或删掉它使用默认值 {_NOVA_ACT_TIMEOUT_DEFAULT_S}。"
            )
    _nova_act_timeout_cached = value
    return value


# ============================================================================
# 命名（ADR 0033「命名：资源名由一个前缀推出」一节）：`--prefix`（默认 gherkai-）决定所有名字类资源的名字，云端后端没有给单个资源
# 另起名字的入口。**单一事实源**：CDK 部署吃同一 prefix，CDK 建的名与命令行一侧推出的名一致，不漂移。prefix 自带分隔符、按原样拼接
# （分隔符由使用方负责，不带分隔符的 prefix 会与基名粘连）；这与 S3 key 前缀的做法相反——那里由组合根 `_normalize_prefix` 补 `/`
# （ADR 0016「单 S3 桶」条）。
# ============================================================================
# 资源命名真源在 gherkai_runtime.names（零依赖，iac 与 Lambda 直接 import）；本模块一律经 _names 访问、**不设
# re-export**：同一命名真源不该有两条 import 路径，包外消费者一律直接 import names。
from gherkai_runtime import names as _names  # noqa: E402


# 能力自述对象的进程内缓存（ADR 0024「引擎自报下限」/ ADR 0036「5.」：每「引擎 + steps 目录」最多 spawn 一次自述）。
# 键含 steps 目录是因为清单键随它变（下限不随，见 engine_min_grace）。**不设失效**：一个进程内 worker 二进制、
# 注入的 NOVA_ACT_TIMEOUT_S 与那个目录的内容都不会变，而调用点按 job / 按引擎逐个问（run 里 N 个 job 同一引擎）。
_CAPABILITIES_CACHE: dict[tuple[str, str | None], dict] = {}
from gherkai_core.wire import WORKER_PROTOCOL_VERSION  # worker 协议版本一个数、两个方向各带（ADR 0024）：能力自述的 schema_version 核它
# worker 的输出（只供显示）与对应关系记录（会被写回）的两种读法，与读不成时的几种异常（见 wire 的「标准 JSON 的读法」一节）
from gherkai_core.wire import NonStandardJsonConstant, UnreadableJsonValue, read_display_json, read_record_json
from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, gherkai_release  # 协议版本不同的那一句（ADR 0037 决策 7）


def engine_min_grace(engine_name: str, *, cli_version: str | None) -> float:
    """问该引擎 worker 自报的 grace 下限（ADR 0024「引擎自报下限」，自述契约见 ADR 0036「5.」）。

    **组合根不再持任何引擎特定的下限常量**：下限的真值是 worker 自己的收尾预算（Nova 是注入的
    `NOVA_ACT_TIMEOUT_S` + worker 侧 margin；Midscene 是 SIGTERM 收尾序列各段超时预算之和 + 余量），住在算它
    的那一侧才不需要人工同步——收尾里多一段（如证据截图队列的退出段排空）时下限自己跟着涨。组合根只做三件事：
    查询（`--capabilities`）、进程内缓存、把值作 `ScheduleOpts.min_grace_s` 传给 core（core 只 enforce
    「grace ≥ 此下限」的引擎无关关系）。混引擎 run 由调用方取各引擎下限的 max（grace 是 run 级单值）。
    **下限与使用方 step 无关**（它只是引擎自己的收尾预算）→ 该引擎**任一** steps 目录下的缓存对象都供得出这个
    值；一份都没有时才无 steps 地问一次。故 `run` 的运行前检查带着 steps 目录问过之后，本机 run 每引擎只 spawn 一次。
    cli_version：命令行工具自己的发行版本，只在缓存没命中、要真去问时用到（含义同 `query_capabilities`）。
    **查不到即抛、绝不回落常量**（异常与契约校验见 `query_capabilities`；不认能力自述入口的 worker 同样以异常结束，两种结束方式
    见 `_ask_worker`）：静默回落一个猜的下限意味着 grace 默默不够、收尾被 SIGKILL 截断，正是本机制要消除的漂移。
    """
    for (engine, _steps_dir), caps in _CAPABILITIES_CACHE.items():
        if engine == engine_name:
            return float(caps["min_grace_s"])
    return float(query_capabilities(engine_name, cli_version=cli_version)["min_grace_s"])


def new_run_id(at: datetime | None = None) -> str:
    """生成一个 run_id（组合根职责，ADR 0027）。

    at：创建时刻（带时区）；缺省时读一次 `now()`。建 run 的一方传它取的创建时刻那一次读数，不另读钟：本机后台推进进程里
    创建时刻与生成运行定义之间隔着起隧道，另读一次会让 run_id 的时间前缀与记录里的 created_at 不是同一刻。

    对调用方不透明，只保证四点（ADR 0027「run_id：归集索引的主键」节），改格式时须保持：
    - **字典序即创建时间序**（创建时间取 at 按 UTC 到秒，同一秒内创建的 run 之间先后不定）。`list-runs` 按 run_id 降序列出
      最近的 run、不另读时刻字段排序，依赖这一点（ADR 0041 决策七「排序」）：改格式时须保持定宽、按 UTC 由高位到低位排列的
      时间戳前缀。
    - 抗碰撞（随机尾）。
    - 不含 `#`：events 表的分区键是 `run_id#scope_id`，推进器 Lambda 的 `_written_scopes_from_stream` 从左切出 run_id 与 scope_id 依赖这一点
      （scope_id 是用户文本、可能含 `#`）。
    - 不以点开头：本机后端以点开头的名字留给建 run 的暂存目录，`LocalRunStore.create_run` 拒绝这样的标识（ADR 0030 决定四
      「run 标识即 run 目录的名字」条）。
    格式本身是 compose 实现细节、不入契约，形如 20260629T141207Z-a3f9c1（以数字开头）。
    """
    instant = now() if at is None else at
    if instant.tzinfo is None:
        raise ValueError(f"new_run_id 的创建时刻须带时区，收到 {instant!r}")
    ts = instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}-{secrets.token_hex(3)}"


def now() -> datetime:
    """**唯一的墙钟读取点**（组合根取时钟、core 不取，ADR 0027）：当前时刻，带时区的 UTC datetime。

    前台 `run` 把它作为调度循环的墙钟注入（`ScheduleOpts.wall_clock`，ADR 0054 决策二）：认领时刻、job 的截止时刻与停止启动的
    时刻都按它比较；记录里的时间戳由 `now_iso` 从它写出。两者是同一个读取点，调度循环比较用的时刻与落库的时刻不会出自两个时钟。
    """
    return datetime.now(timezone.utc)


def now_iso() -> str:
    """`now()` 的记录写法：RunState/RunMeta 的一切时间戳走它（写法本身是 `serialize.instant_to_iso`，落库服务写认领时刻也用它，
    同一份运行态里的时刻只有一种写法）。

    三个宿主（cli 前台 run / 本机后台推进进程 / 推进器 Lambda）全调本函数——曾各写一份 `_now_iso`、
    两种 ISO 格式（`isoformat()` 带微秒+`+00:00` vs `strftime` 的 `…Z`），同一份 RunState 内 started_at 与
    claimed_at/ended_at 格式不同，`status --json` 的机读消费者要兼容两种（ADR 0016「组合根取时钟」）。
    """
    return instant_to_iso(now())


# ============================================================================
# worker 定位链（ADR 0037 决策 3）：**安装与拉起正交**——四级顺序解析「用什么命令 spawn 某引擎 worker」。
# dev 与分发**同一条链、不设 dev 模式特判**：分发后没有 repo，任何靠 repo 结构的隐式行为都是漂移面
# （这条链取代了曾经上溯定位仓库根、把 cmd 写死在 `engines/*/` 上的 `repo_root()`——它已全部消费点退役）。
# 四级全 miss → WorkerNotFoundError，**退出码语义按调用点分叉、不在链里统一规定退出码**：`run`/`submit` 在 spawn 前
# 以退出码 2 结束（不进 job 级 engine_error）、`list-deterministic` 同样以退出码 2 结束、`plan` 保持 ADR 0036 决策 4 的 best-effort 降级。
# ============================================================================

# 各级的引擎特定供给方（引擎特定值住组合根，core 不认）：
_WORKER_PY_MODULE = {"novaact": "gherkai_worker_novaact"}   # ② 同 venv import 名（仅 Python 引擎有此级）
_WORKER_BIN = {  # ③ PATH 上的可执行名（Python 侧由 console script 提供、Node 侧由 npm i -g 提供）
    "novaact": "gherkai-worker-novaact",
    "midscene": "gherkai-worker-midscene",
}
# ④ 兜底拉起：(拉起器, 拼命令)——拉起器须在 PATH 且版本须是纯发行版，见 resolve_worker_cmd。
# **只有 novaact/uvx**：fd 预演实测 uvx 把 EVENTS_FD 原样传给子进程（同一 pipe inode、事件到达）且转发 SIGTERM；
# npx **不**穿透——node 子进程里 EVENTS_FD 号上是 npm 自己的另一条 FIFO、写即 EBADF，事件全丢——故 midscene 无第四级，
# 前三级全 miss 直接报安装指引（ADR 0037 决策 3「预演不过则降为报错 + 安装指引」）。
_WORKER_FALLBACK = {
    "novaact": ("uvx", lambda v: ["uvx", f"gherkai-worker-novaact=={v}"]),
}
# 全 miss 时给使用方的安装指引（每引擎一条，两种语言的地盘不同）。
_WORKER_INSTALL_HINT = {
    "novaact": "装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）",
    "midscene": "装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）",
}


@dataclass(frozen=True)
class WorkerCmd:
    """一个引擎 worker 的拉起方式即定位链的解析结果（ADR 0037 决策 3）。

    cmd/cwd 直接喂 `SubprocessEngine`；**cwd 恒可为 None，表示继承当前进程 CWD**——worker 不再有专属 cwd
    （故本机后端产物落点必须是绝对路径，见 build_engines）。source 是人读的命中级别描述，只供
    `list-engines` 自省/诊断，**不参与任何分支判断**（别按它做逻辑，否则级别措辞成了隐式契约）。
    """

    cmd: list[str]
    cwd: str | None
    source: str


# 非 job 入口的失败按成因分三类、各由一个异常类表达（ADR 0036「5.」末段），调用点据类分叉、不解析消息文本：
# WorkerSelfDescribeError（worker 起来了但非零退出）、WorkerIncompatibleError（取到了、与命令行工具不兼容，协议版本不同是它的
# 子类 WorkerProtocolMismatchError）、WorkerUnavailableError（取不到，WorkerNotFoundError 是它的子类）。前两类在任何调用点都不降级
# （`run` / `submit` / `list-deterministic` / `plan` 以退出码 2 结束，doctor 与 list-engines 记这个引擎不可用）；只有取不到可由调用点降级
# （`plan` 的标注与目标核对）。

# 能力自述不兼容时，停下的入口（执行前预检、plan、list-deterministic）在原因之后接的那一句：它说的是命令为什么停下，doctor 与
# list-engines 不执行 job、不接它（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）
NOT_RUN_WITH_IT = "没有用它执行。"
# worker 非零退出时接在原因之后的两种常见成因：该入口会加载使用方 steps，非零退出既可能是那些文件加载失败，也可能是这个 worker 不认
# 能力自述这个入口、读 job 行时又不先做自检（掉进 job 模式读到空 stdin、解析失败即退，如有这个入口之前的版本）；只转述 worker 的 stderr
# 时，后一种只剩一句与成因无关的 JSON 解析错。成因只陈述事实，不要求使用者对齐两边的发行版本、不说该升哪一边（ADR 0037 决策 7 总则 2、4）。
# 只接在 WorkerSelfDescribeError 之后：自述取到了而不兼容（WorkerIncompatibleError）与取不到时，消息本身就是诊断。在 job 模式先自检 job 行的
# worker（本仓库的两个 worker）不认这个入口时以 0 退出、stdout 是一条拒绝事件，归不兼容（读不出协议版本那一句，见 `_ask_worker`），不接这一句。
SELF_DESCRIBE_CAUSES = ("（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的"
                        "文件加载失败，或这个 worker 不认能力自述这个入口）")


class WorkerSelfDescribeError(RuntimeError):
    """worker **起来了但自述失败**（非零退出）——与「取不到」（WorkerUnavailableError）是两回事：最常见成因是使用方
    `steps/` 目录里的文件加载失败（ADR 0037 决策 4 的 fail-loud），属使用方代码错误，调用点一律以退出码 2 结束、不降级
    （`plan` 只对取不到降级，对本错误不降级：静默无标注等于把定制 step 悄悄换成 AI 判定）。"""

    def __init__(self, engine: str, returncode: int, stderr_tail: str, what: str):
        self.engine, self.returncode, self.stderr_tail = engine, returncode, stderr_tail
        super().__init__(f"引擎 {engine} 的{what}失败（退出码 {returncode}）：{stderr_tail}")


class WorkerIncompatibleError(RuntimeError):
    """能力自述**取到了、与命令行工具不兼容**：stdout 解析成 JSON 之后，读不出它的 worker 协议版本（不是 JSON 对象，或
    `schema_version` 缺席、不是整数）、协议版本与命令行工具的不同（子类 `WorkerProtocolMismatchError`），或协议版本相同而其余部分
    不合约定（ADR 0036「5.」、0037 决策 7「说明的要点」表「本机 worker 的自述不合约定」一行）。一律以退出码 2 结束、不降级——不兼容
    不是「环境没装」，降级成无标注会把它藏起来。

    reason：只陈述不合的是什么的那一句，doctor 的引擎行与 list-engines 写它（`EngineCheck.reason`）。消息（`str(e)`）是停下的入口原样
    输出的整句：缺省是原因之后接「没有用它执行。」；原因本身已是整句、不接这一句的（自称别的引擎）给 message 覆盖。
    reported_protocol_version：自述报出的 worker 协议版本；读不出时为 None。"""

    def __init__(self, engine: str, reason: str, *, reported_protocol_version: int | None, message: str | None = None) -> None:
        self.engine = engine
        self.reason = reason
        self.reported_protocol_version = reported_protocol_version
        super().__init__(f"{reason}。{NOT_RUN_WITH_IT}" if message is None else message)


class WorkerProtocolMismatchError(WorkerIncompatibleError):
    """本机 worker 的能力自述报出的 worker 协议版本与命令行工具的不同：数据版本不合（ADR 0037 决策 7「说明的要点」表「本机 worker 的
    协议版本不同」一行）。原因陈述引擎、worker 的拉起命令、两边的协议版本与命令行工具的发行版本；`run`、`submit`、`plan`、
    `list-deterministic` 原样输出的整句在原因之后接「没有用它执行。」与固定话，doctor 与 list-engines 只写原因、不加固定话（ADR 0037
    决策 7 总则 4 的例外：命令不因它停下）。

    worker_cmd：拉起这个 worker 的命令（定位链的结果）；cli_protocol_version：命令行工具的 worker 协议版本；cli_version：命令行工具的
    发行版本，取不到时为 None（说明里写「未知」）。"""

    def __init__(self, engine: str, *, worker_cmd: list[str], reported_protocol_version: int, cli_protocol_version: int,
                 cli_version: str | None) -> None:
        self.worker_cmd = list(worker_cmd)
        self.cli_protocol_version = cli_protocol_version
        self.cli_version = cli_version
        reason = (f"引擎 {engine} 的 worker（{' '.join(worker_cmd)}）报出的 worker 协议版本是 {reported_protocol_version}，"
                  f"本机 {gherkai_release(cli_version, '是')} {cli_protocol_version}")
        super().__init__(engine, reason, reported_protocol_version=reported_protocol_version,
                         message=f"{reason}，{NOT_RUN_WITH_IT}{DATA_VERSIONS_MUST_MATCH}")


class WorkerAnswerError(RuntimeError):
    """匹配查询的回答**取到了、不合约定**：stdout 解析成 JSON 之后，不是与查询的 step 逐条对应的数组，或其中一条既不是 null、也不是
    三种命中结果之一（见 `match_deterministic`）。与能力自述取到了而不合约定同一类（ADR 0036「4.」「回答的读法」、「5.」）：不是环境
    问题，`plan` 不降级、以退出码 2 结束。"""

    def __init__(self, engine: str, message: str) -> None:
        self.engine = engine
        super().__init__(message)


class WorkerUnavailableError(RuntimeError):
    """非 job 入口**取不到结果**：worker 起不来（命令不可执行、工作目录不可用）、超时、stdout 读不成（不是 UTF-8 编码的文本；按标准
    JSON 读不成：不是合法 JSON，含 NaN、Infinity、-Infinity；有读成无穷的数字或超出可读范围的整数），以及定位不到 worker（子类
    WorkerNotFoundError）。属环境问题：`plan` 只对这一类降级（ADR 0036 决策 4），其余调用点以退出码 2 结束。"""

    def __init__(self, engine: str, message: str) -> None:
        self.engine = engine
        super().__init__(message)


class WorkerNotFoundError(WorkerUnavailableError):
    """定位链四级全 miss（ADR 0037 决策 3）：带引擎名 + 该引擎的安装指引，退出码交调用点。

    **归入取不到（WorkerUnavailableError）是有意的**：「worker 取不到结果」的调用点语义
    （`list-deterministic` 退出码为 2、`plan` best-effort 降级）自动涵盖它；`run`/`submit` 另在 spawn 前
    显式 catch 本类型做 preflight（退出码 2，不进 job 级 engine_error）。
    """

    def __init__(self, engine: str, hint: str) -> None:
        self.hint = hint
        super().__init__(engine, hint)


class WorkerOverrideUnparsableError(WorkerNotFoundError):
    """定位链第 1 级显式覆写的值解析不了（如引号不配对）：不落到下一级，指引是修正这个环境变量或取消它（ADR 0037 决策 3「miss 语义」条
    的第二种）。与四级全 miss 分开成一个子类，调用方据类区分两种情形、不解析指引的文字：使用方明确指了一个 worker 而它没有生效，doctor
    的尾行点名这个引擎；没装是寻常的状态，不点名（ADR 0041 决策四 `engines` 一条）。"""


class _UnavailableEngine:
    """某引擎这次装配不出来时的「一用即抛」空占位项——两个后端共用（local: ADR 0037 决策 3；cloud: ADR 0038）。

    存在的理由：两个 builder 都恒建两个引擎项，而一次 run 往往只用一个引擎——某引擎装配不出**不该影响另一个**
    （本机后端 dev 下 midscene 无已安装 npm 包即常态，须走定位链第一级 env 覆写；云端后端则是「本 run 没用到
    该引擎、故 definition 里也没解析它的 worker revision」，是正常态）。装一个空占位项保住「引擎名恒在册」
    （resolver 语义不变），把 miss 的报错推迟到实际要起它那一刻，且抛出的是带修复指引的
    结构化异常——而非 resolver 的「未知引擎」（那会把「没装/未解析」误导成「名字拼错」）。
    正门仍是调用点 preflight：`run` 与本机 `submit` 先对本次 plan 用到的引擎 `check_engine`（定位并问能力自述）、云端 `submit`
    先解析 worker variant，miss 即以退出码 2 结束。

    **`run_scope` 与 `start_scope` 都抛**：两个后端的宿主入口不同（本机后端的前台 run 与后台推进进程走 `run_scope`，
    云端推进器的 CloudLauncher 走 `start_scope`），只堵一个会让另一个后端退化成 `AttributeError`（丢掉带指引的异常）。
    """

    def __init__(self, miss: Exception) -> None:
        self._miss = miss

    def run_scope(self, job, raw_sink=None):
        raise self._miss

    def start_scope(self, job):
        raise self._miss


def is_pure_release(v: str) -> bool:
    """版本是否「纯发行版」（PEP 440：无 .dev / .post / 本地段）——定位链第四级的门槛之一。

    dev/post/本地段版本**不可能存在于 PyPI/npm**（它们由 uv-dynamic-versioning 从 tag 之后的 commit 派生，
    ADR 0037 决策 2b），拿它 uvx/npx 只会解析失败——把「worker 没装」的清晰指引换成难懂的网络/解析错误。
    """
    from packaging.version import InvalidVersion, Version

    try:
        pv = Version(v)
    except InvalidVersion:
        return False
    return not (pv.is_devrelease or pv.is_postrelease or pv.local)


def resolve_worker_cmd(engine: str, *, version: str | None) -> WorkerCmd:
    """按四级定位链解析某引擎 worker 的拉起命令（ADR 0037 决策 3）。

    1. env `GHERKAI_WORKER_<ENGINE>_CMD`（`shlex` 拆分）+ 可选配套 `GHERKAI_WORKER_<ENGINE>_CWD`——显式覆写：
       contributor 指向 repo 内源码、调试、自建 worker 都走这里。两个变量的值为空或只含空白时都按没有给。**cwd 配套存在的理由**：
       `node --import tsx` 的裸 specifier `tsx` 按 cwd 上溯 `node_modules` 解析，实测在无关目录下直接 `Cannot find package 'tsx'`。
    2. 同 venv 入口（**仅 Python 引擎**）：`find_spec` 命中 → `[sys.executable, "-m", <import 名>]`。
       **无包装层是硬要求**——EVENTS_FD 经 `pass_fds` 只到**被直接 spawn 的那个进程**（ADR 0024 三通道），
       包装进程会吞 fd3（midscene 换 `--import tsx` 那次实际遇到过：tsx 二进制再 spawn 子-node → fd3 EBADF）。
    3. PATH 上的可执行 `gherkai-worker-<engine>`（Python 侧 console script / Node 侧 `npm i -g`）。
    4. 兜底拉起 `uvx <发行名>==<版本>`（**仅 novaact**），**双条件**：①版本是纯发行版（见 `is_pure_release`）；
       ②`uvx` 在 PATH。任一不成立即跳过本级（直接判 miss，报安装指引更有用）。
       uvx 是包装进程但**实测不吞 fd3**：子进程里 EVENTS_FD 与父侧同一 pipe inode、事件到达，SIGTERM 也转发。
       midscene **没有本级**：`npx -y <包>@<版本>` 实测把 fd 换掉（node 里该号上是 npm 自己的 FIFO、写即 EBADF），
       事件全丢，按「预演不过则降为报错 + 安装指引」处置（ADR 0037 决策 3）。
    version：第四级 pin 的版本，即命令行工具自己的发行版本，由调用点传入、不缺省成本包（gherkai-runtime）的版本
    （editable 树里各包版本各自漂，ADR 0037 决策 7 开头一段；这里是取哪一份 worker 包的缺省，不是兼容判断，同决策「发行版本作为
    取哪一份的缺省」）。取不到（None，如从源码直接运行）按非纯发行版处理，第四级跳过。
    没有定位到时抛 WorkerNotFoundError，带安装指引；第 1 级的值解析不了时抛它的子类 WorkerOverrideUnparsableError，带修正指引。
    """
    if engine not in _names.ENGINES:
        raise ValueError(f"未知引擎：{engine!r}（可用：{sorted(_names.ENGINES)}）")
    env_key = f"GHERKAI_WORKER_{engine.upper()}_CMD"
    raw = os.environ.get(env_key)
    if raw and raw.strip():
        try:
            argv = shlex.split(raw)
        except ValueError as e:
            # 引号不配对之类：**不静默落到下一级**——使用方明确指了一个 worker，悄悄换成别的（或报「没装」）
            # 是最难查的那种错。点名 env 让他修（miss 语义走同一条分叉：调用点退出码为 2 / plan 降级）。括号里的原因是这里写的
            # 一句，覆盖分词失败的两种成因，不带分词器的原话（ADR 0039）。
            raise WorkerOverrideUnparsableError(
                engine, f"env {env_key} 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：{raw!r}——修正它的写法，"
                        f"或 unset 它改用已安装的 worker") from e
        # 工作目录的覆写与拉起命令的覆写同一种读法：空或只含空白按没有给（继承当前进程 CWD），不把空串当作工作目录交给 worker
        raw_cwd = os.environ.get(f"GHERKAI_WORKER_{engine.upper()}_CWD")
        return WorkerCmd(cmd=argv, cwd=raw_cwd if raw_cwd and raw_cwd.strip() else None, source=f"env {env_key}")
    module = _WORKER_PY_MODULE.get(engine)
    if module is not None and _find_worker_spec(module):
        # cwd=None：同 venv 的 `-m` 入口不依赖任何相对路径，继承调用者 CWD 即可（也让相对 `steps/` 等
        # 使用方视角的路径不被 worker 侧的隐式 cwd 扭曲——落点/steps 一律绝对路径注入）。
        return WorkerCmd(cmd=[sys.executable, "-m", module], cwd=None, source=f"同 venv 模块 {module}")
    bin_name = _WORKER_BIN[engine]
    found = shutil.which(bin_name)
    if found:
        return WorkerCmd(cmd=[found], cwd=None, source=f"PATH 可执行 {bin_name}")
    fallback = _WORKER_FALLBACK.get(engine)  # midscene 无第四级（见 _WORKER_FALLBACK 注）
    if fallback is not None and version is not None and is_pure_release(version) and shutil.which(fallback[0]):
        launcher, build = fallback
        return WorkerCmd(cmd=build(version), cwd=None, source=f"{launcher} 兜底拉起（版本 {version}）")
    raise WorkerNotFoundError(
        engine,
        f"引擎 {engine} 的 worker 运行时未找到。"
        f"{_WORKER_INSTALL_HINT[engine]}；或用 env {env_key}（+ 可选 "
        f"GHERKAI_WORKER_{engine.upper()}_CWD）显式指向自建/仓库内 worker",
    )


def _find_worker_spec(module: str) -> bool:
    """`find_spec` 的容错壳：模块不在即 False，import 系统自身报错（坏 .pth / 半装）也当 miss、不击穿定位链。"""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


# 组合根拥有的 worker env（`GHERKAI_STEPS_DIR`、`GHERKAI_NO_ARTIFACTS`——ADR 0037 决策 4/3；
# `GHERKAI_EXTRA_HTTP_HEADERS`——ADR 0035 决策 4；`GHERKAI_SESSION_WARMUP_URL`——ADR 0051 决策 13；`RUN_ID`——ADR 0024
# 「run_id + scope_id 注入 worker」条）：**先清后注**，前四个有值显式注、无值显式清，`RUN_ID` 是 `build_engines` 的必给参数、恒注入
# ——它们是组合根 → worker 的内部接线，只认本模块的入参、不认宿主 shell 的同名值。`GHERKAI_STEPS_DIR` / `GHERKAI_EXTRA_HTTP_HEADERS` /
# `GHERKAI_SESSION_WARMUP_URL` 的值随 definition 持久化（`RunMeta.steps_dir` / `extra_http_headers` / `session_warmup_url`），宿主继承值
# 越过它，worker 用到的确定性 step 集/请求头/预热地址就与 definition 记下的不同，判定不可复现；
# `GHERKAI_NO_ARTIFACTS` 不进 definition（`--no-report` 只挂在同步 `run`、该方式什么都不落），清它挡的是另一件事：
# 使用方没给 `--no-report`、却因宿主导出过该值而收不到产物。`RUN_ID` 是本 run 的 id（起 worker 的各宿主都持有，与云端 RunTask overrides
# 同名）：worker 用它编码会话名的 run 段（ADR 0051 决策 3、4），宿主 shell 里残留的值越过组合根会把会话记到别的 run 名下。
# 本机只注它、不注 `SCOPE_ID` 与 `EVENTS_DDB_TABLE`，worker 的事件出口仍是 fd 态（ADR 0024）。
# **只列 gherkai 自有键**：`NOVA_LOGS_DIR` / `MIDSCENE_RUN_DIR` 是 SDK 侧配置项，本模块的 None 取值按 `build_engines`
# docstring 的契约回落「SDK 默认」（SDK 默认本身就含读自己那个 env），清掉即改契约，故不在此列。
_COMPOSE_OWNED_WORKER_ENV = ("GHERKAI_STEPS_DIR", "GHERKAI_NO_ARTIFACTS", "GHERKAI_EXTRA_HTTP_HEADERS", "GHERKAI_SESSION_WARMUP_URL",
                             "RUN_ID")


def scrubbed_environ() -> dict[str, str]:
    """继承一份 os.environ、抹掉组合根拥有的那些键（见 `_COMPOSE_OWNED_WORKER_ENV`）——所有注入 env 的起手式。

    只做加法的注入会让宿主 shell 的 `GHERKAI_STEPS_DIR` 直达 worker（definition 说「无使用方 step」也拦不住）。
    `build_fargate_engines` 侧不需要对称处理：RunTask overrides 是逐条显式枚举、容器不继承宿主 env，没有继承面。
    **公开接缝**：`tools/e2e_harness` 复用它，保证 harness 的 spawn 环境与 adapter 同一起手式；清掉之后要用的键（如 `RUN_ID`）
    由调用方按自己的参数显式注回，与 `build_engines` 的两步写法相同。
    """
    return {k: v for k, v in os.environ.items() if k not in _COMPOSE_OWNED_WORKER_ENV}


def build_engines(
    *,
    run_id: str,
    cli_version: str | None,
    nova_logs_dir: str | Path | None = None,
    midscene_run_dir: str | Path | None = None,
    region: str | None = None,
    profile: str | None = None,
    extra_http_headers: dict[str, str] | None = None,
    session_warmup_url: str | None = None,
    steps_dir: str | Path | None = None,
    no_artifacts: bool = False,
    worker_log=None,
    event_log=None,
) -> dict[str, Engine]:
    """每个引擎一个 SubprocessEngine（cmd 不同，core 引擎无关，ADR 0026）；给了 event_log 时真引擎项包成 EventRecordingEngine。

    event_log（ADR 0042 决策七）：本机同步 run 的 SqliteEventLog；给了就把每个解析成功的引擎项包成 EventRecordingEngine，
    原始事件行与退出记录旁路落它（定位失败的占位项不包，安装指引照常在 run_scope 时抛出）；None 表示不落事件流（--no-report）。
    只有本机后端用它，云端 run 的事件由 worker 直接写 events 表。

    worker_log（ADR 0041 决策二）：worker stdout/stderr 透传的落点文件句柄；None 表示本进程 stderr（默认）。组合根只转发。

    no_artifacts（`--no-report`，ADR 0037 决策 3）：经 env `GHERKAI_NO_ARTIFACTS=1` 告知 worker **不生成、不上报**引擎
    原生产物（Midscene 关 generateReport；Nova SDK 无关闭开关、不传 logs_directory 让它写进自己 mkdtemp 的临时目录），
    此时两个落点参数应为 None——「真不生成」而非「落临时目录」。

    两个引擎"spawn 子进程 + 讲同一套 ADR 0024 协议"形状一致，故都是同一个 SubprocessEngine 类、
    只是 cmd/cwd 不同——无需两个具名 adapter 类。

    **cmd/cwd 来自 `resolve_worker_cmd` 的四级定位链**（ADR 0037 决策 3），不再由仓库结构推导；
    某引擎 miss 只让那个引擎项变成「一用即报错」（见 `_UnavailableEngine`），不影响另一个引擎项。
    cli_version：命令行工具自己的发行版本（取不到为 None），交给定位链第四级（见 `resolve_worker_cmd`）。

    产物持久落点（两引擎对称，经环境变量传给 SDK，ADR 0027）——**归集方式下调用方须给绝对路径**；
    `--no-report` 方式恒给 None（真不生成，见上 no_artifacts 条）。绝对路径是硬要求：worker 已无专属 cwd
    （定位链后 cwd 多为 None，即继承调用者 CWD，ADR 0037 决策 3），落 SDK 默认相对目录会写进使用方的 CWD。
    两个都给 None 且 no_artifacts=False 时不注入落点 env（其余 worker env 照常注入），仅为兼容「真不关心产物落哪」的
    库层调用者（回落 SDK 默认，行为随 CWD 漂）：
    - nova_logs_dir → `NOVA_LOGS_DIR` → Nova SDK `logs_directory`，trajectory 落这里。
    - midscene_run_dir → `MIDSCENE_RUN_DIR` → Midscene SDK 的 run 根目录（report/dump/log 全在其下），
      report.html 落这里。**必须传绝对路径**：SDK 用 `path.resolve(process.cwd(), MIDSCENE_RUN_DIR)`
      相对 worker cwd 解析，相对路径会落错地方（与 Nova trajectory 早期遇到的 cwd 歧义同源）。

    steps_dir（ADR 0037 决策 4）：使用方确定性 step 目录的**绝对路径**，经 env `GHERKAI_STEPS_DIR` 注给
    **两个** worker（worker 启动时排序递归加载、注册进自己那张注册表）。约定解析在提交侧（取值顺序见该决策，
    配置文件那一层见 ADR 0053 决策 2）、值随 definition（`RunMeta.steps_dir`）走——本函数只搬运 definition 里的值，**不自己解析
    `./steps`**（各宿主的 CWD 不必相同，重解析会分叉）。None 表示无使用方 step（worker 只有内建脚手架）——
    此时宿主 shell 里继承来的同名 env 会被**清掉**、不得越过 definition（见 `_COMPOSE_OWNED_WORKER_ENV`）。

    run_id（ADR 0024「run_id + scope_id 注入 worker」条）：本 run 的 id，经 env `RUN_ID` 注给**两个** worker（与云端 RunTask overrides
    同名），worker 用它编码会话名的 run 段（ADR 0051 决策 3、4）。起 worker 的两个本机宿主（同步 `run` 的进程、本机后台推进进程）都
    持有它；本机 worker 缺 `RUN_ID` 会在建会话前以 1 退出，故它是必给参数：漏传在装配点即报 TypeError，空值抛 ValueError，
    不留到运行期。传入的须是 `RunMeta.run_id` 的同一个值，本函数不自动生成（另造一个会让会话名里的 run 段与 run 记录对不上）。
    宿主 shell 里继承来的同名值恒被这个值覆盖。本机不注 `SCOPE_ID`，事件出口仍是 fd 态。

    **不注入产物 S3 上传落点**（`ARTIFACT_S3_BUCKET`/`PREFIX`）：本函数是本机后端，worker 恒报 `file://`。
    上传落点由 `build_fargate_engines` 注入（云端后端，ADR 0029）；`subprocess worker + 注入 S3 落点` 的
    内部预演由 `tools/e2e_harness.py` 自拼 env 承载（ADR 0016 决策 B），不经本函数。

    region/profile（ADR 0016 决策 C）——组合根解析后的 AWS region 与 profile（解析链见 `resolve_aws_identity`；region 已由
    `resolve_region` 落实成具体字符串）：非 None 时经 `_inject_aws`
    显式写进注入 env（`AWS_REGION`/`AWS_PROFILE`）覆盖继承值——使 `--region`/`--profile` 真贯通到 subprocess worker
    （EventSink/JobSource/ArtifactUploader/Nova Workflow/Midscene fromNodeProviderChain 建 client 都读它们）、与 core store
    同源、消除分叉。None 表示不写（真无值、fail-loud，对齐 store 宽容）。**subprocess 两个引擎都注入**（Midscene 同样要，见 `_env` 注释）。
    注意：本函数**只建 subprocess 两个引擎**（本机执行），命令行一侧的组合根只装配它；云端后端的 `FargateEngine` 由
    `build_fargate_engines` 装配，调用方是推进器 Lambda 一侧的组合根（ADR 0016 决策 A、决策 C）。
    **FargateEngine 侧只注入 region、不注入 profile**（容器用 task role，profile 是本机 `~/.aws` 概念、注入会
    ProfileNotFound 盖过 task role——正确的非对称，ADR 0016 决策 C）。
    """
    # 空值与缺省一样会让 worker 在建会话前退出，所以在装配点就拒绝（开发者契约型异常：只在调用方没传 run 身份时抛，不因使用方输入触发）
    if not isinstance(run_id, str) or not run_id:
        raise ValueError(f"build_engines 的 run_id 须为非空字符串（与 RunMeta.run_id 同一个值），收到 {run_id!r}")
    # 继承当前环境（AWS 凭证等）再叠加产物落点——SubprocessEngine 的 env 非 None 时整体替换，故须带 os.environ；
    # 唯独组合根拥有的那些键先抹掉（`scrubbed_environ`），它们只认本函数的入参、不认宿主继承值。
    # 两引擎共注的附加 env（前四项「有值就注、无值就清宿主继承值」，`RUN_ID` 恒注）：
    # - 浏览器 context 级额外请求头（ADR 0035 决策 4，如 ngrok-skip-browser-warning）：JSON 经 env 注给
    #   两个 worker，worker 在 browser context 上 setExtraHTTPHeaders（纯 CDP 命令，无回调）。
    # - 使用方确定性 step 目录（ADR 0037 决策 4）：worker 只认这个 env，绝对路径、约定逻辑不进 worker。
    # - 会话预热地址（ADR 0051 决策 13）：隧道模式下随 definition 下发（`RunMeta.session_warmup_url`），worker 在第一个 scenario 之前
    #   导航一次换会话 cookie；与额外请求头成对（有请求头必有预热地址，worker 据此判 definition 完整性）。
    # - 本 run 的 id（ADR 0024）：与云端同名的 `RUN_ID`，worker 编码会话名的 run 段用；必给参数，所以两个引擎的 env 恒要新建一份。
    common_env: dict[str, str] = {"RUN_ID": run_id}
    if extra_http_headers:
        common_env["GHERKAI_EXTRA_HTTP_HEADERS"] = json.dumps(extra_http_headers, ensure_ascii=False)
    if session_warmup_url:
        common_env["GHERKAI_SESSION_WARMUP_URL"] = session_warmup_url
    if steps_dir is not None:
        common_env["GHERKAI_STEPS_DIR"] = str(steps_dir)
    if no_artifacts:
        common_env["GHERKAI_NO_ARTIFACTS"] = "1"

    def _inject_aws(env: dict) -> None:
        # --region/--profile 解析值覆盖继承的 AWS_REGION/AWS_PROFILE（None 表示不写，留 boto 默认链/profile config
        # 兜底，ADR 0016 决策 C）。subprocess worker 的 EventSink/JobSource/ArtifactUploader/Nova Workflow 都读
        # 这两个 env 建 client——显式写入使 `--region`/`--profile` 真生效、与 core store 侧同源、消除分叉。
        if region is not None:
            env["AWS_REGION"] = region
        if profile is not None:
            env["AWS_PROFILE"] = profile

    def _env(local_dir: str | Path | None, local_key: str) -> dict:
        # 每个引擎一份：scrub 后的继承 env + local 落点 env（给了才注）+ 共注附加 env + region/profile 覆盖。
        # region/profile 两个引擎都要（ADR 0016 决策 C）：Nova Workflow 的 nova-act client 读 AWS_REGION 与凭证，
        # Midscene worker 经 fromNodeProviderChain() 消费凭证做 AgentCore/Bedrock 鉴权（真消费、非无害），
        # 少注一边，该引擎就拿不到 `--profile` 覆盖。
        env = scrubbed_environ()
        if local_dir is not None:
            env[local_key] = str(local_dir)
        env.update(common_env)
        _inject_aws(env)
        return env

    nova_env = _env(nova_logs_dir, "NOVA_LOGS_DIR")
    midscene_env = _env(midscene_run_dir, "MIDSCENE_RUN_DIR")
    # Nova 的 act timeout **双端同源**（ADR 0024 grace 硬约束）：组合根经 `nova_act_timeout_s()` 单点取值，
    # 显式注入给 worker（消除「worker 私有默认 120」与组合根默认值两处独立 120 的漂移——worker 自报的 grace 下限
    # 也是按注入值算的，见 engine_min_grace / query_capabilities）。
    # 环境变量写错只让 Nova 引擎项变成一用即抛的占位项（同下面 _leg 的 per-engine 容错）：只用 Midscene 的 run 不受影响；
    # 用到 Nova 的本机 run 在运行前检查的能力自述查询里就以退出码 2 结束（query_capabilities 同样取这个值）。
    nova_bad_timeout: ValueError | None = None
    try:
        nova_env["NOVA_ACT_TIMEOUT_S"] = str(nova_act_timeout_s())
    except ValueError as bad:
        nova_bad_timeout = bad

    def _leg(engine: str, env: dict) -> Engine:
        # 定位链解析（ADR 0037 决策 3）。**per-engine 容错**：本函数恒建两个引擎项、一次 run 却可能只用一个
        # 引擎，故某个引擎 miss 不影响另一个——装成一用即报错的空占位项（报错推迟到实际 spawn 时，带安装指引）。
        # 「worker 必须是被直接 spawn 的那个进程」（fd3 经 pass_fds 继承，ADR 0024）是定位链的不变量，
        # 由各级供给方保证（见 resolve_worker_cmd 第 2 级注释）——本处只转发 cmd/cwd。
        if engine == "novaact" and nova_bad_timeout is not None:
            return _UnavailableEngine(nova_bad_timeout)
        try:
            wc = resolve_worker_cmd(engine, version=cli_version)
        except WorkerNotFoundError as miss:
            return _UnavailableEngine(miss)
        engine_impl = SubprocessEngine(cmd=wc.cmd, cwd=wc.cwd, env=env, log_sink=worker_log)
        if event_log is None:
            return engine_impl
        # 同步 run 也把原始事件行落 events.db（ADR 0042 决策七）：包一层记录器，Engine port 形状不变；占位引擎不包
        from gherkai_core.adapters.event_log import EventRecordingEngine
        return EventRecordingEngine(engine_impl, event_log)

    return {"novaact": _leg("novaact", nova_env), "midscene": _leg("midscene", midscene_env)}


def _ask_worker(engine: str, wc: WorkerCmd, flag: str, *, what: str, steps_dir: str | Path | None = None,
                timeout_s: float = 60.0, payload: bytes | None = None,
                extra_env: Mapping[str, str] | None = None) -> list | dict:
    """spawn 一次某引擎 worker 的**非 job 入口**、收一行 JSON（ADR 0036「4.」/「5.」两个入口的共同机制）。

    非 job 入口不建会话、不读 job、零 AWS，秒级返回。worker **只有两个**：`--capabilities`（自述，ADR 0036「5.」）
    与 `--match-steps`（查询，同 ADR「4.」）——只差 flag、stdin、注入 env 与错误措辞，故共用本体（曾各抄一份
    spawn+诊断，会漂移）。
    返回值形状随入口：match 查询是数组、能力自述是对象（契约校验在各自的调用方，见 `query_capabilities`）。
    - wc 是调用方经定位链（ADR 0037 决策 3）解析出的拉起方式：定位链要命令行工具自己的发行版本，由调用方传入；能力自述
      的协议版本说明还要点名这条命令，所以解析放在调用方，这里只拉起。
    - steps_dir（ADR 0037 决策 4）经 env 注入：两个入口同样加载 steps 目录，故 `list-deterministic` 的清单
      与 `plan` 标注反映使用方定制 step（注册表即内建脚手架 + 加载的使用方模块）。
    - extra_env：该入口特有的注入（能力自述给 Nova 注 `NOVA_ACT_TIMEOUT_S`，见 `query_capabilities`）——
      叠在 scrub 后的继承 env 上，与 steps_dir 同一份 env。
    worker 非 0 退出 → WorkerSelfDescribeError（如 steps 加载失败，调用点以退出码 2 结束、不降级）；
    起不来/超时/输出读不成 → WorkerUnavailableError 带诊断（取不到，只有 `plan` 据此降级）。输出先按 UTF-8 严格解码，再按只供显示的
    内容的标准 JSON 读法读（`wire.read_display_json`，ADR 0036「4.」「回答的读法」条），读不成的几种都归取不到，说明照实写是哪一种
    （ADR 0037 决策 7「标准 JSON」条）：不是 UTF-8 的说输出不是 UTF-8 编码的文本，不说成非 JSON；文法不对的与带 NaN、Infinity、
    -Infinity 的说输出非 JSON（后者点名是哪一个字面量）；按双精度读成无穷的数字与超出可读范围的整数字面量各说各的。字符串里不成对的
    代理项照常读出：它是使用方 step 的模式可以带的，写到终端时由命令行工具的入口转义（ADR 0041 决策三「写不出的字符」条）。
    """
    import subprocess

    cmd = list(wc.cmd) + [flag]
    # env 恒自建：steps 目录同样「有值显式注、无值显式清」（见 `_COMPOSE_OWNED_WORKER_ENV`）——自述/标注要反映
    # 调用方解析出的那份 step 集，不受宿主 shell 里同名 env 影响。
    env = scrubbed_environ()
    if steps_dir is not None:
        env["GHERKAI_STEPS_DIR"] = str(steps_dir)
    if extra_env:
        env.update(extra_env)
    try:
        # payload 为 None 的入口（`--capabilities`）显式给 DEVNULL、**不继承调用者 stdin**：不认该 flag 的 worker 会掉进
        # job 模式读 stdin——继承来的 stdin 是 TTY 时它挂到 timeout_s 才被判超时（诊断成「自述超时」）、还会吞掉使用方在终端敲的
        # 内容（实测：不认该 flag 的 Nova worker 接常开的 stdin 管子阻塞 >20s 不退）。DEVNULL 让它立刻读到空行、当场结束，结束方式
        # 随 worker 而不同，两种都不降级：
        # - 在 job 模式先自检 job 行的 worker（本仓库的两个 worker）把空行按「不是 JSON 对象」拒绝：stdout 是一条
        #   scope_done{precheck_failed}、以 0 退出，这里解析成对象交回，query_capabilities 按 schema_version 缺席、读不出协议版本
        #   抛 WorkerIncompatibleError；
        # - 读 job 行时不做这一道自检的 worker（如有这个入口之前的版本）解析空行失败、非零退出 → WorkerSelfDescribeError，
        #   调用点另点到「不认这个入口」这一成因（`SELF_DESCRIBE_CAUSES`）。
        # 与旗标无关、在分派入口之前就失败的 worker（使用方 steps 加载失败；Midscene 遇到解析 JSON 时不提供数字原始写法的
        # Node.js）同样非零退出，归 WorkerSelfDescribeError；命令本身起不来（OSError）与超时归取不到，见下面两支。
        proc = subprocess.run(cmd, cwd=wc.cwd, env=env, capture_output=True, timeout=timeout_s,
                              input=payload, stdin=subprocess.DEVNULL if payload is None else None)
    except OSError as e:
        # 不止 FileNotFoundError：命令不可执行（PermissionError）、工作目录不是目录（NotADirectoryError）、脚本缺 shebang
        # （Exec format error）同属 OSError。定位链第一级的 env 覆写可以指向任意路径，这几种都可达，一律收成取不到
        # （WorkerUnavailableError），调用点据类分叉、不冒 traceback。TimeoutExpired 不是 OSError，走下一支。
        raise WorkerUnavailableError(
            engine, f"引擎 {engine} 的 worker 起不来（{e}）——用的是「{wc.source}」，该命令不可执行或工作目录不可用？"
        ) from e
    except subprocess.TimeoutExpired as e:
        raise WorkerUnavailableError(engine, f"引擎 {engine} 的{what}超时（{timeout_s:.0f}s）") from e
    if proc.returncode != 0:
        # 报错的尾部不带末尾的换行：worker 的报错多以换行结尾，转述它的各处或在它之后另起一行写成因（能力自述这一步的 run、submit、
        # plan 与 list-deterministic；doctor 与 list-engines 把成因接在同一句里），或以它结束那一行（plan 的匹配查询），留着它就多出
        # 一个空行；报错有好几行时中间的换行原样保留
        tail = proc.stderr.decode("utf-8", errors="replace").rstrip("\r\n")[-400:]
        raise WorkerSelfDescribeError(engine, proc.returncode, tail, what)
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        # 解码与解析分开：不是 UTF-8 的输出谈不上是不是 JSON，照实说是编码不对；附带的开头里解不了的字节换成替换符（`_output_head`）
        raise WorkerUnavailableError(
            engine, f"引擎 {engine} 的{what}输出不是 UTF-8 编码的文本：{_output_head(proc.stdout)}") from e
    try:
        return read_display_json(text)
    except NonStandardJsonConstant as e:
        # 说明点名是哪一个字面量：它多在不认识的键里、排在输出的末尾，截取的开头那一段看上去是合法的 JSON
        raise WorkerUnavailableError(
            engine, f"引擎 {engine} 的{what}输出非 JSON（其中的 {e.literal} 不属标准 JSON）：{_output_head(proc.stdout)}") from e
    except UnreadableJsonValue as e:
        # 文本合 JSON 的文法，照实说是哪一种（「有超出双精度浮点数范围的数字」「有位数超出可读范围的整数」），不说成非 JSON
        raise WorkerUnavailableError(engine, f"引擎 {engine} 的{what}输出里{e}：{_output_head(proc.stdout)}") from e
    except ValueError as e:  # 文法不对：解码之后的文本不是合法的 JSON
        raise WorkerUnavailableError(engine, f"引擎 {engine} 的{what}输出非 JSON：{_output_head(proc.stdout)}") from e


def _output_head(stdout: bytes) -> str:
    """输出读不成时（不是 UTF-8、不是合法 JSON、有读不成的数）说明里附带的 worker 输出开头：截取前 200 个字节、截在字符边界上，按 UTF-8
    解码，前后用「」括起。这一句会到使用方终端，不用解释器的字节串写法。worker 输出里解不了的字节换成替换符；截断处切开的那个字符整个
    不显示、不换成替换符，免得读来像 worker 输出了不是 UTF-8 的字节（说明里截取原值的别处同样截在字符边界上，如
    `data_versions._excerpt`）。末尾的换行不进括号，与转述 worker 报错的尾部同一种处理（见 `_ask_worker` 非零退出那一支）。括号里的
    文字始终是一行：中间的换行、制表符、别的控制字符与不显示的格式字符写成看得见的转义（`_visible`）。这段开头是放进一句说明里的旁证，
    折成几行会让按行读这一句的人只拿到半句；回车与终端控制序列原样给出会改写终端上已有的文字；开头的 U+FEFF 这类零宽字符原样给出时
    括号里看上去是合法的 JSON，看不出成因。"""
    # 输出超过 200 个字节时截下的不是最后一段（final 为假）：末尾不完整的那个字符留在解码器里、不输出。输出本身到此为止时，末尾不完整
    # 的字节确实解不了，同样换成替换符
    head = codecs.getincrementaldecoder("utf-8")("replace").decode(stdout[:200], final=len(stdout) <= 200).rstrip("\r\n")
    return f"「{_visible(head)}」"


_VISIBLE_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _visible(text: str) -> str:
    """把一段文字里的控制字符、不显示的格式字符与 Unicode 的行分隔符、段落分隔符（类别 Cc、Cf、Zl、Zp）写成看得见的转义，其余照
    原样：换行、回车、制表符写成 `\\n`、`\\r`、`\\t`，别的写成 `\\xNN` 或 `\\uNNNN`。按行读的一方把 U+2028、U+2029 也当作换行，
    留着它们一句说明就被读成两行。"""
    out: list[str] = []
    for ch in text:
        if ch in _VISIBLE_ESCAPES:
            out.append(_VISIBLE_ESCAPES[ch])
        elif unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


def query_capabilities(engine: str, *, cli_version: str | None, steps_dir: str | Path | None = None,
                       timeout_s: float = 60.0) -> dict:
    """查某引擎 worker 的能力自述（ADR 0036「5.」）：spawn `worker --capabilities` 收一个 JSON 对象。

    **唯一的自述入口、一次 spawn 拿全**（ADR 0036 被拒方案末条「每个自述项一个独立 flag」）：steps 加载是否成功
    （`run`/`submit` 的运行前检查）、确定性 step 清单（`list-deterministic`、doctor 的加载计数）、grace 下限
    （`engine_min_grace`）、该 worker 实际会用的模型 id（doctor 的模型行，ADR 0004「模型版本选择策略」）都取这
    同一份对象——本机 run 每引擎因此只 spawn 一次（进程内按「引擎 + steps 目录」缓存；Nova 每次 spawn 都要
    import SDK，自述项各占一个 flag 时 spawn 次数随项数增长）。
    **契约核对全在这里**（不散到各消费者：每个取键的人都该受同一道），次序是先协议版本、后其余各键：
    1. 输出不是 JSON 对象，或其中的 `schema_version` 缺席、不是整数：读不出它的 worker 协议版本（不读作 0，ADR 0037 决策 7 总则 1）；
    2. `schema_version` 与 `WORKER_PROTOCOL_VERSION` 不同：数据版本不合（`WorkerProtocolMismatchError`）。`schema_version` 在自述里的
       位置与含义是跨版本不变的约定，所以它排在最前：协议版本不同的 worker，其余各键不按本版本的约定解读；
    3. 协议版本相同之后按能力对象的契约核其余各键（`capability_violations` 加上只属于自述的三个键，见 `_self_description_violations`）。
    **不合契约不写缓存**（一次坏自述不该被记成「这引擎就这样」）。
    **Nova 查询也注入 `NOVA_ACT_TIMEOUT_S`**：它自报的下限是这个注入值 + worker 侧 margin，不注入则 worker 按
    自带缺省算——operator 调大单 act 上界后下限静默偏低，正是「两端同源」要挡的漂移（见 `nova_act_timeout_s` 上方注释；
    两个实际运行路径 build_engines / build_fargate_engines 注的是同一个值）。
    cli_version：命令行工具自己的发行版本（取不到为 None），由调用点传入：定位链第四级按它取 worker 包，协议版本不同的说明写出它
    （ADR 0037 决策 7 开头一段）。它不进缓存键：一个进程里只有一个值。
    steps_dir（ADR 0037 决策 4）：该入口同样加载 steps 目录，故 `deterministic_steps` 是内建脚手架 + 使用方定制、
    且使用方 steps 加载失败在这里就 fail-loud；不给时组合根拥有的键被显式清（见 `_ask_worker`），即「无使用方
    step」的情形（grace 下限与 step 无关，故 `engine_min_grace` 走这一种）。
    异常按三类（见 WorkerSelfDescribeError 上方注释）：`_ask_worker` 给出非零退出与取不到两类；解析成 JSON 之后的不兼容在这里抛
    WorkerIncompatibleError（协议版本不同是子类 WorkerProtocolMismatchError），消息是给使用方的整句、调用点原样输出。调用方各自分叉：
    `list-deterministic`/`plan` 都以退出码 2 结束（`plan` 只对取不到降级，ADR 0036 决策 4）；`run`/`submit` 的执行前预检、doctor 与
    list-engines 经 `check_engine` 用这一道检查判引擎可用与否；`NOVA_ACT_TIMEOUT_S` 取值不合法或引擎名非法 → ValueError，不 spawn。
    `NOVA_ACT_TIMEOUT_S` 排在定位之前：`plan` 对定位不到降级，先定位会让两项都出错时 plan 降级之后以 0 结束。
    """
    key = (engine, None if steps_dir is None else str(steps_dir))
    cached = _CAPABILITIES_CACHE.get(key)
    if cached is not None:
        return cached
    extra_env = {"NOVA_ACT_TIMEOUT_S": str(nova_act_timeout_s())} if engine == "novaact" else None  # 值不合要求 → ValueError
    wc = resolve_worker_cmd(engine, version=cli_version)  # 引擎名非法 → ValueError；定位不到 → WorkerNotFoundError
    caps = _ask_worker(engine, wc, "--capabilities", what="能力自述", steps_dir=steps_dir,
                       timeout_s=timeout_s, extra_env=extra_env)
    if not isinstance(caps, dict):
        raise WorkerIncompatibleError(
            engine, f"引擎 {engine} 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本", reported_protocol_version=None)
    reported = caps.get("schema_version")
    # 整数的口径与 worker 核 job 行的 schemaVersion 相同：布尔值、浮点数（含 2.0）、字符串都不是整数（ADR 0024「事件的读法」）
    if isinstance(reported, bool) or not isinstance(reported, int):
        why = "缺席" if "schema_version" not in caps else "不是整数"
        raise WorkerIncompatibleError(
            engine, f"引擎 {engine} 的 worker 的能力自述里的 schema_version {why}，读不出它的 worker 协议版本",
            reported_protocol_version=None)
    if reported != WORKER_PROTOCOL_VERSION:
        raise WorkerProtocolMismatchError(engine, worker_cmd=wc.cmd, reported_protocol_version=reported,
                                          cli_protocol_version=WORKER_PROTOCOL_VERSION, cli_version=cli_version)
    violations = _self_description_violations(caps, engine=engine)
    wrong_engine = next((v for v in violations if v.rule is CapabilityRule.WRONG_ENGINE), None)
    if wrong_engine is not None:
        # 身份位当场核（**不是**将来才用的预留位）：定位链第一级是 env 覆写（GHERKAI_WORKER_*_CMD），指错引擎时不核
        # 就静默拿另一引擎的自述（Nova 拿到 midscene 自报的下限（按当前常量 63.5s）→ grace < 单 act 上界 120s → SIGTERM 落 act 中途
        # 必被硬杀、会话泄漏），正是本机制要消除的「grace 默默不够」。它的改法是改正 worker 路径，所以单独一句，其余不合项不再列出。
        reason = (f"要问的是引擎 {engine} 的 worker，回答的却自称 {wrong_engine.found!r}"
                  "——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）")
        raise WorkerIncompatibleError(engine, reason, reported_protocol_version=reported, message=reason)
    if violations:
        raise WorkerIncompatibleError(
            engine,
            f"引擎 {engine} 的 worker 的能力自述不合 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的约定："
            f"{'；'.join(v.describe() for v in violations)}",
            reported_protocol_version=reported)
    _CAPABILITIES_CACHE[key] = caps
    return caps


@dataclass(frozen=True)
class EngineCheck:
    """一个引擎在本机能否使用的那一次判断的结果（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）。

    三种状态按先后判，定位在先：没有定位到（`not_found` 有值）即不再判别的；定位到了（`worker` 有值）才问能力自述，得到可用
    （`capabilities` 是判定它可用的那一次自述）或不可用（`failure` 是那一次失败）。`locate_engine` 只定位、不问自述，定位到时
    两者都为空，即可用与否没有判断。
    worker：定位链的结果，定位到即有，与可用与否无关（list-engines 的 `cmd` / `cwd` / `source` 取它）。
    not_found：没有定位到时定位链抛出的异常；它的类区分四级全 miss（WorkerNotFoundError）与第 1 级的值解析不了
    （WorkerOverrideUnparsableError），`str()` 是定位链给的处置指引。
    failure：停下的入口（执行前预检）按自己既定的写法转述它；doctor 与 list-engines 写 `reason`。
    """

    engine: str
    worker: WorkerCmd | None = None
    not_found: WorkerNotFoundError | None = None
    capabilities: dict | None = None
    failure: Exception | None = None

    @property
    def available(self) -> bool:
        return self.capabilities is not None

    @property
    def judged(self) -> bool:
        """可用与否判断过没有：没有定位到时已经得出（不可用）；定位到而没有问自述时没有判断。"""
        return self.worker is None or self.capabilities is not None or self.failure is not None

    @property
    def reason(self) -> str | None:
        """定位到而不可用时的原因：只陈述事实，不带停下的入口另说的命令为什么停下的那一部分（「没有用它执行。」与固定话）。
        不兼容时是契约核对给的那一句（协议版本不同时写两边的值）；以非零退出时是退出码与 worker 报错的尾部，另接两种常见成因
        （`SELF_DESCRIBE_CAUSES`）；取不到与命令行一侧的配置不合法时是那一次失败的消息。其余情形为 None。"""
        e = self.failure
        if e is None:
            return None
        if isinstance(e, WorkerIncompatibleError):
            return e.reason
        if isinstance(e, WorkerSelfDescribeError):
            return f"{e}{SELF_DESCRIBE_CAUSES}"
        return str(e)


def locate_engine(engine: str, *, cli_version: str | None) -> EngineCheck:
    """只走定位链、不问能力自述（ADR 0037 决策 3）：没有定位到时结果带定位链的异常，定位到时带拉起方式、可用与否没有判断。
    doctor 在 steps 目录有误时用它：那时不问自述，定位到的引擎行记未查（ADR 0041 决策四「哪些行算未查」）。"""
    try:
        return EngineCheck(engine, worker=resolve_worker_cmd(engine, version=cli_version))
    except WorkerNotFoundError as miss:
        return EngineCheck(engine, not_found=miss)


def check_engine(engine: str, *, cli_version: str | None, steps_dir: str | Path | None) -> EngineCheck:
    """判一个引擎在本机能否使用：定位到了，带着这次解析到的 steps 目录（没有时为 None）问到的能力自述取得到并且合约定（ADR 0037 决策 7
    「各入口比什么」的 doctor 一段本机一条）。doctor 的引擎行、list-engines、`run` 与本机 `submit` 的执行前预检都经这一处判断、用它给的原因，
    各入口不各判一遍；执行前预检另拿这次的 job 与命令行选项对照能力（测试目标、会话预热），不在这里。

    定位在先：没有定位到即返回、不问自述（包括第 1 级的值解析不了而 `NOVA_ACT_TIMEOUT_S` 同时不合法的情形，执行前预检因此先报定位）。
    定位到之后经 `query_capabilities` 那一道契约核对问一次自述；它抛的一切失败（非零退出、不兼容、取不到、`NOVA_ACT_TIMEOUT_S` 取值
    不合法）都是不可用，记进 `failure`、不再抛出。"""
    located = locate_engine(engine, cli_version=cli_version)
    if located.worker is None:
        return located
    try:
        caps = query_capabilities(engine, cli_version=cli_version, steps_dir=steps_dir)
    except (ValueError, RuntimeError) as e:
        return EngineCheck(engine, worker=located.worker, failure=e)
    return EngineCheck(engine, worker=located.worker, capabilities=caps)


# ---- 能力对象的契约（ADR 0036 决策 5、0049 决策 1、0038「概念模型」节下「镜像标注」段）----
# 本机读 worker 的能力自述，与解读镜像的能力标注、对应关系记录里的能力对象，用的是同一份契约：`capability_violations` 核三种形态
# 共有的键，自述另有三个必有键（`_self_description_violations`）。校验只给结构化的不合项，说明由各调用方按自己的情形拼；
# 测试目标的交集与缺键语义也只在本模块实现，plan / list-deterministic / doctor 只消费。

# 会话预热支持键（ADR 0049 决策 1、0051 决策 13）：顶层布尔，缺键即不支持。给了 --expose-local 时对不声明的拒绝在命令行一侧
# （`gherkai_cli.submission.session_warmup_rejection`），本机按 worker 的能力自述、云端按所选变体的对应关系记录，是同一个判断；
# 这里只定键名与形态。
SESSION_WARMUP_KEY = "session_warmup"


class CapabilityRule(Enum):
    """能力对象里一个键不合的那一条约定。"""

    MISSING = "missing"                                # 必有键缺席
    WRONG_ENGINE = "wrong_engine"                      # 身份位 engine 不是所期望的引擎
    NOT_BOOLEAN = "not_boolean"
    NOT_STRING = "not_string"
    NOT_NONEMPTY_STRING = "not_nonempty_string"
    NOT_NONNEGATIVE_FINITE = "not_nonnegative_finite"
    NOT_ARRAY = "not_array"
    NOT_OBJECT = "not_object"
    KEYWORDS = "keywords"                              # 不是 Given / When / Then 里不重复的非空子集
    TARGETS = "targets"                                # 不合测试目标的约定（取值、组合、唯一性与各条目可带的键）


# 说明里每个键后面括号里的一句（ADR 0037 决策 7「说明的要点」表的样例「缺 targets（支持的测试目标）」）。顶层键与确定性 step 条目里的
# 键分两张表：同名的 targets 在两处含义不同。
_TOP_KEY_LABELS: Final = {
    "engine": "所属的引擎", "targets": "支持的测试目标", SESSION_WARMUP_KEY: "是否支持会话预热",
    "min_grace_s": "最短停止宽限", "deterministic_steps": "确定性 step 清单", "model_id": "所用的模型",
}
_STEP_KEY_LABELS: Final = {"pattern": "模式", "description": "说明", "example": "示例", "keywords": "接受的关键字",
                           "targets": "有实现的测试目标"}
_RULE_TEXT: Final = {
    CapabilityRule.NOT_BOOLEAN: "不是布尔值",
    CapabilityRule.NOT_STRING: "不是字符串",
    CapabilityRule.NOT_NONEMPTY_STRING: "不是非空字符串",
    CapabilityRule.NOT_NONNEGATIVE_FINITE: "不是非负的有限数",
    CapabilityRule.NOT_ARRAY: "不是数组",
    CapabilityRule.NOT_OBJECT: "不是对象",
    CapabilityRule.KEYWORDS: "不是 Given、When、Then 里不重复的非空子集",
    CapabilityRule.TARGETS: "不合测试目标的约定",
}


@dataclass(frozen=True)
class CapabilityViolation:
    """能力对象里的一个不合项：哪个键、不合哪一条。

    key：从对象顶层起的路径——顶层键是 `("targets",)`；确定性 step 清单的第 i 项（从 0 起）是 `("deterministic_steps", i)`，
    其中的键是 `("deterministic_steps", i, "keywords")`。found：`WRONG_ENGINE` 时对象里写的引擎，其余为 None。"""

    key: tuple[str | int, ...]
    rule: CapabilityRule
    found: object = None

    def describe(self) -> str:
        """说明里「哪一项不合」的那一段，如「缺 targets（支持的测试目标）」「session_warmup（是否支持会话预热）不是布尔值」。
        整句（主语、协议版本与结局）由调用方拼。"""
        if len(self.key) == 1:
            name = f"{self.key[0]}（{_TOP_KEY_LABELS[self.key[0]]}）"
        else:
            entry = f"{self.key[0]} 第 {self.key[1] + 1} 项"
            name = entry if len(self.key) == 2 else f"{entry}的 {self.key[2]}（{_STEP_KEY_LABELS[self.key[2]]}）"
        if self.rule is CapabilityRule.MISSING:
            return f"缺 {name}"
        if self.rule is CapabilityRule.WRONG_ENGINE:
            shown = self.found if isinstance(self.found, str) else json.dumps(self.found, ensure_ascii=False)
            return f"{name}写的是 {shown}"
        return f"{name}{_RULE_TEXT[self.rule]}"


def capability_violations(caps: Mapping, *, engine: str) -> list[CapabilityViolation]:
    """能力对象的契约校验（纯函数），返回全部不合项（空表即合约定），按 engine、targets、session_warmup 的次序。

    caps：已是 JSON 对象的能力对象——本机 worker 的能力自述、镜像的能力标注或对应关系记录里的能力对象。不是对象的情形由调用方先判：
    各处的处置不同（自述读不出协议版本，记录算读不懂）。engine：期望的引擎（自述是所问的引擎，标注是推送给的引擎，记录是记录所在的
    引擎）。各形态另有的身份位——自述里的 `schema_version`、标注与记录里的协议版本——由调用方先核：协议版本不同时不解读能力对象
    （0038「镜像标注」段「读出」）。

    只核三种形态共有的已知键，不认识的键忽略（ADR 0049 决策 1：同一协议版本下再新增可省的能力键不影响已有的读方）；只属于自述的
    键出现在标注或记录里同样按不认识的键忽略：
    - `engine` 必有，须等于 engine（`WRONG_ENGINE` 带上对象里写的值）；
    - `targets` 必有，形态见 `_targets_conform`（顶层条目）；缺键不兜缺省（ADR 0049 决策 2）；
    - 会话预热支持键可省，有则须是布尔值。"""
    out: list[CapabilityViolation] = []
    if "engine" not in caps:
        out.append(CapabilityViolation(("engine",), CapabilityRule.MISSING))
    elif caps["engine"] != engine:
        out.append(CapabilityViolation(("engine",), CapabilityRule.WRONG_ENGINE, found=caps["engine"]))
    if "targets" not in caps:
        out.append(CapabilityViolation(("targets",), CapabilityRule.MISSING))
    elif not _targets_conform(caps["targets"], top_level=True):
        out.append(CapabilityViolation(("targets",), CapabilityRule.TARGETS))
    if SESSION_WARMUP_KEY in caps and not isinstance(caps[SESSION_WARMUP_KEY], bool):
        out.append(CapabilityViolation((SESSION_WARMUP_KEY,), CapabilityRule.NOT_BOOLEAN))
    return out


def _self_description_violations(caps: Mapping, *, engine: str) -> list[CapabilityViolation]:
    """能力自述的契约校验（纯函数）：`capability_violations` 加上只属于自述的三个必有键（ADR 0036「5.」）。

    - `min_grace_s`：非负有限数（bool 是 int 子类、单独挡）。把不合契约的值当 0 会让 core 的 grace 护栏形同废除。
    - `deterministic_steps`：数组，每项是对象；条目的 `pattern` 必有、是字符串，`description` 与 `example` 可缺、有则是字符串（ADR 0036
      「5.」：读的一方拿 `pattern` 作映射的键、把这几项拼进输出，不合时不留到用它的地方以解释器的报错结束）；条目的 `keywords` 可缺
      （未声明即接受 Given / When / Then 全部，ADR 0050 决策 1），有则须是封闭集合里不重复的非空字符串数组（显式 null 也不合）；条目的
      `targets` 可缺（只在桌面网页上有实现，见 `step_targets`），有则形态见 `_targets_conform`（step 级条目）。不是数组时消费者
      （list-deterministic / doctor 计数）会拿 len() 崩在无关处。
    - `model_id`：非空字符串。doctor 据它显示这台机器实际会用的模型（ADR 0004「模型版本选择策略」的 env 覆盖因此可见），
      缺键或空串会把「不知道」伪装成「知道了」。"""
    out = capability_violations(caps, engine=engine)
    if "min_grace_s" not in caps:
        out.append(CapabilityViolation(("min_grace_s",), CapabilityRule.MISSING))
    elif not _is_finite_number(caps["min_grace_s"]) or caps["min_grace_s"] < 0:
        out.append(CapabilityViolation(("min_grace_s",), CapabilityRule.NOT_NONNEGATIVE_FINITE))
    steps = caps.get("deterministic_steps")
    if "deterministic_steps" not in caps:
        out.append(CapabilityViolation(("deterministic_steps",), CapabilityRule.MISSING))
    elif not isinstance(steps, list):
        out.append(CapabilityViolation(("deterministic_steps",), CapabilityRule.NOT_ARRAY))
    else:
        for i, entry in enumerate(steps):
            if not isinstance(entry, dict):
                out.append(CapabilityViolation(("deterministic_steps", i), CapabilityRule.NOT_OBJECT))
                continue
            if "pattern" not in entry:
                out.append(CapabilityViolation(("deterministic_steps", i, "pattern"), CapabilityRule.MISSING))
            for key in ("pattern", "description", "example"):
                if key in entry and not isinstance(entry[key], str):
                    out.append(CapabilityViolation(("deterministic_steps", i, key), CapabilityRule.NOT_STRING))
            # 先核元素类型再去重：非字符串元素进 set() 会抛 TypeError
            kws = entry.get("keywords")
            if "keywords" in entry and (not isinstance(kws, list) or not kws or not all(isinstance(k, str) for k in kws)
                                        or len(set(kws)) != len(kws) or any(k not in ("Given", "When", "Then") for k in kws)):
                out.append(CapabilityViolation(("deterministic_steps", i, "keywords"), CapabilityRule.KEYWORDS))
            if "targets" in entry and not _targets_conform(entry["targets"], top_level=False):
                out.append(CapabilityViolation(("deterministic_steps", i, "targets"), CapabilityRule.TARGETS))
    if "model_id" not in caps:
        out.append(CapabilityViolation(("model_id",), CapabilityRule.MISSING))
    elif not isinstance(caps["model_id"], str) or not caps["model_id"]:
        out.append(CapabilityViolation(("model_id",), CapabilityRule.NOT_NONEMPTY_STRING))
    return out


def _is_finite_number(x) -> bool:
    """有限的 int / float（bool 单独挡；超出 float 范围的大整数按「不是有限数」处理，不让 math.isfinite 的 OverflowError 漏出）。"""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _targets_conform(targets, *, top_level: bool) -> bool:
    """targets 数组合不合约定（ADR 0049 决策 1，纯函数）：显式 null 不合；每项 device 是字符串、ui_kinds 非空不重复，且每个
    (device, ui_kind) 都在 core 的 VALID_TARGETS 里（两个维度的取值与合法组合只在 model 定义一处，desktop 只有 web）。
    顶层条目（top_level）device 不重复、可带 max_session_s（正有限数、排除 bool）、不带 requires；step 级条目可带 requires（字符串数组、
    不重复，取值不核——取值集合归 worker 注册期校验，CLI 不另立第二事实源）、不带 max_session_s，且不出现 device / ui_kinds /
    requires 三项完全相同（只是元素顺序不同也算）的重复条目。"""
    if not isinstance(targets, list):
        return False
    seen: list[tuple] = []
    for t in targets:
        if not isinstance(t, dict) or not isinstance(t.get("device"), str):
            return False
        kinds = t.get("ui_kinds")
        if (not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) for k in kinds)
                or len(set(kinds)) != len(kinds) or any((t["device"], k) not in VALID_TARGETS for k in kinds)):
            return False
        if top_level:
            if "requires" in t:
                return False
            if "max_session_s" in t:
                ms = t["max_session_s"]
                if not _is_finite_number(ms) or ms <= 0:
                    return False
            fingerprint: tuple = (t["device"],)
        else:
            if "max_session_s" in t:
                return False
            req = t.get("requires")
            if "requires" in t and (not isinstance(req, list) or not all(isinstance(r, str) for r in req)
                                    or len(set(req)) != len(req)):
                return False  # 显式 null 与非字符串元素都不合契约（step_targets 会原样复制它）
            fingerprint = (t["device"], frozenset(kinds), frozenset(req or ()))
        if fingerprint in seen:
            return False
        seen.append(fingerprint)
    return True


def _default_targets() -> list[dict]:
    return [{"device": "desktop", "ui_kinds": ["web"]}]


def worker_targets(caps: dict) -> list[dict]:
    """worker 支持的测试目标（ADR 0049 决策 2），返回副本。caps 须已过契约校验（`capability_violations`）：顶层 targets 必有、
    不兜缺省，没有它的对象在那里就被拒绝了。"""
    return [dict(t, ui_kinds=list(t["ui_kinds"])) for t in caps["targets"]]


def step_targets(entry: dict) -> list[dict]:
    """某条确定性 step 声明的目标（worker 原样报出）；缺键即只在桌面网页上有实现（ADR 0049 决策 2：使用方 step 未声明目标的缺省）。返回副本。"""
    raw = entry.get("targets")
    if raw is None:
        return _default_targets()
    return [dict(t, ui_kinds=list(t["ui_kinds"]), **({"requires": list(t["requires"])} if "requires" in t else {}))
            for t in raw]


def available_targets(declared: list[dict], supported: list[dict]) -> list[dict]:
    """step 实际可用的目标是声明目标与 worker 支持目标的交集（ADR 0049 决策 3）：按 device 匹配、ui_kinds 取交
    （保持声明顺序），交出来为空的条目丢弃；每个条目原样保留 requires，同一 device 与 ui_kind 只是 requires 不同的条目
    各自成条、不合并。纯函数。"""
    by_device = {t["device"]: t for t in supported}
    out: list[dict] = []
    for t in declared:
        w = by_device.get(t["device"])
        if w is None:
            continue
        kinds = [k for k in t["ui_kinds"] if k in w["ui_kinds"]]
        if not kinds:
            continue
        item = {"device": t["device"], "ui_kinds": kinds}
        if "requires" in t:
            item["requires"] = list(t["requires"])
        out.append(item)
    return out


def target_supported(targets: list[dict], device: str, ui_kind: str) -> bool:
    """worker 自述的 targets 是否含某个 (device, ui_kind)（ADR 0048 决策 4 的拒绝判据：core 不内置引擎名到目标的对照，只看自述）。"""
    return any(t["device"] == device and ui_kind in t["ui_kinds"] for t in targets)


def target_session_limit(targets: list[dict], device: str) -> float | None:
    """某 device 条目声明的会话上限 max_session_s（ADR 0049 决策 2）；桌面条目不带此键即不施加会话级上限，返回 None。"""
    for t in targets:
        if t["device"] == device:
            return t.get("max_session_s")
    return None


def unsupported_targets(declared: list[dict], supported: list[dict]) -> list[dict]:
    """声明了但 worker 不支持的部分（ADR 0049 决策 3 要让测试开发看见「这条句柄永远不会被调用」）：按 device 匹配后
    ui_kinds 取差，整个 device 不支持则整条保留；条目保留 requires。纯函数。"""
    by_device = {t["device"]: t for t in supported}
    out: list[dict] = []
    for t in declared:
        w = by_device.get(t["device"])
        kinds = [k for k in t["ui_kinds"] if w is None or k not in w["ui_kinds"]]
        if not kinds:
            continue
        item = {"device": t["device"], "ui_kinds": kinds}
        if "requires" in t:
            item["requires"] = list(t["requires"])
        out.append(item)
    return out


# 测试目标的产品语言名称（ADR 0049 决策 6；ADR 0039：用户可见文本不带内部指代）——list-deterministic、doctor、plan 的目标核对提示与
# 确定性标注、run / submit 的目标拒绝消息，以及 list-workers 的能力各列共用这一份。放在 runtime，部署包也取得到。
_DEVICE_LABEL: Final = {"desktop": "桌面", "android": "Android", "ios": "iOS"}
_UI_KIND_LABEL: Final = {"web": "网页", "app": "应用"}
_REQUIRES_LABEL: Final = {"web_context": "需要网页上下文"}


def target_label(device: str, ui_kind: str) -> str:
    """(device, ui_kind) → 「桌面网页」「Android 应用」这类名称；未知取值原样拼出（形态由契约校验把关，这里只呈现）。"""
    d = _DEVICE_LABEL.get(device, device)
    k = _UI_KIND_LABEL.get(ui_kind, ui_kind)
    return f"{d}{k}" if device == "desktop" else f"{d} {k}"


def requires_label(requires: list[str]) -> str:
    """前提清单 → 「需要网页上下文」；未知取值按「需要 <取值>」原样显示（ADR 0049 决策 1：命令行工具不另立取值集合）。"""
    return "、".join(_REQUIRES_LABEL.get(r, f"需要 {r}") for r in requires)


def targets_label(targets: list[dict], *, with_requires: bool = True, with_session_limit: bool = False) -> str:
    """一组目标条目 → 「桌面网页、Android 网页（需要网页上下文）」；带 max_session_s 的条目按分钟附会话上限（doctor 与 list-workers
    用）；空清单显示「无」（声明不支持任何目标）。"""
    if not targets:
        return "无"
    parts: list[str] = []
    for t in targets:
        names = "、".join(target_label(t["device"], k) for k in t["ui_kinds"])
        notes: list[str] = []
        if with_requires and t.get("requires"):
            notes.append(requires_label(t["requires"]))
        if with_session_limit and t.get("max_session_s") is not None:
            minutes = t["max_session_s"] / 60
            notes.append(f"会话上限 {minutes:.0f} 分钟" if float(minutes).is_integer() else f"会话上限 {minutes:.1f} 分钟")
        parts.append(names + (f"（{'；'.join(notes)}）" if notes else ""))
    return "、".join(parts)


def match_deterministic(engine: str, items: list[dict], *, cli_version: str | None, steps_dir: str | Path | None = None,
                        timeout_s: float = 60.0) -> list[dict | None]:
    """批量问某引擎 worker「这些 step 各命中哪条确定性模式」（ADR 0036 决策 4，plan 标注用）。

    items 每项 `{"keyword", "text"}`；spawn `worker --match-steps`、stdin 喂 JSON 数组、收逐条结果（None 表示走 AI /
    {"pattern","description"} 表示命中 / {"conflict":[...]} 表示命中多条 / {"keyword_mismatch", "keywords"} 表示命中的
    条目不接受这个关键字——后两种实际运行时将 error，用例预检提前暴露）。
    匹配语义 100% 在 worker（同一注册表同一 search 实现），CLI 零复刻（ADR 0022「匹配放 worker」红线）；关键字只用于
    核对条目的 keywords 声明，不进模式匹配（ADR 0050 决策 1）。
    异常语义见 `_ask_worker`（非零退出 / 取不到两类）；调用方 plan 在此之前已核过能力自述的协议版本（ADR 0036 决策 4
    「匹配查询的前置」条：输入不带版本号，旧 worker 的回答形状可能完全合法），只对取不到降级。
    回答解析得出之后按约定核（ADR 0036「4.」「回答的读法」）：是与 items 逐条对应的数组，每条是 null 或三种命中结果之一、各键的类型
    如上，不认识的键忽略。不合即 `WorkerAnswerError`，说明写明是哪一条的哪一处：回答取到了而不合约定，不属取不到，调用方不降级。
    cli_version：命令行工具自己的发行版本，交给定位链（同 `query_capabilities`）。
    """
    what = "确定性 step 查询"  # 进用户可见的失败文案（ADR 0039：不带协议名）
    wc = resolve_worker_cmd(engine, version=cli_version)
    probes = _ask_worker(engine, wc, "--match-steps", what=what, steps_dir=steps_dir,
                         timeout_s=timeout_s, payload=json.dumps(items, ensure_ascii=False).encode("utf-8"))
    if not isinstance(probes, list):
        raise WorkerAnswerError(engine, f"引擎 {engine} 的{what}输出不是 JSON 数组")
    if len(probes) != len(items):
        raise WorkerAnswerError(engine, f"引擎 {engine} 的{what}给出 {len(probes)} 条回答，查询的 step 有 {len(items)} 条")
    for i, probe in enumerate(probes, start=1):
        problem = _match_answer_problem(probe)
        if problem:
            raise WorkerAnswerError(engine, f"引擎 {engine} 的{what}的第 {i} 条回答{problem}")
    return [_match_answer_known_part(probe) for probe in probes]


def _is_string_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _match_answer_problem(probe) -> str | None:
    """匹配查询的一条回答哪一处不合约定（接在「第 N 条回答」之后的半句）；是 null 或三种命中结果之一时为 None。先核出现了的每个
    已知键的类型（`pattern`、`description`、`keyword_mismatch` 是字符串，`conflict`、`keywords` 是字符串数组），不看这条回答属哪一种
    结果：读的一方拿这些键作映射的键、拼进说明，哪一个类型不对都会以解释器的报错结束。再按读的一方分辨三种结果的次序核该有的键：
    命中多条（`conflict`）、命中而关键字不符（`keyword_mismatch` 加 `keywords`）、命中（`pattern` 加 `description`）。"""
    if probe is None:
        return None
    if not isinstance(probe, dict):
        return "不是 JSON 对象或 null"
    for key in _MATCH_ANSWER_STRING_KEYS:
        if key in probe and not isinstance(probe[key], str):
            return f"的 {key} 不是字符串"
    for key in _MATCH_ANSWER_STRING_LIST_KEYS:
        if key in probe and not _is_string_list(probe[key]):
            return f"的 {key} 不是字符串数组"
    if "conflict" in probe:
        return None
    if "keyword_mismatch" in probe:
        return None if "keywords" in probe else "的 keywords 不是字符串数组"
    if "pattern" in probe:
        return None if "description" in probe else "的 description 不是字符串"
    return "不带 pattern、conflict、keyword_mismatch 中的任何一个键"


_MATCH_ANSWER_STRING_KEYS = ("pattern", "description", "keyword_mismatch")
_MATCH_ANSWER_STRING_LIST_KEYS = ("conflict", "keywords")
# 三种命中结果各自的键，次序是读的一方分辨它们的次序
_MATCH_ANSWER_KINDS = (("conflict",), ("keyword_mismatch", "keywords"), ("pattern", "description"))


def _match_answer_known_part(probe: dict | None) -> dict | None:
    """一条已核过的回答里属于它那一种结果的键，别的键不带出去（不认识的键忽略，ADR 0036「4.」「回答的读法」）。worker 多给的键
    留在结果里，会被读的一方当成自己的键：`requires` 是命令行工具按 scope 的目标补上的，不取自 worker 的回答；带着 `conflict` 的
    回答里另有 `pattern` 时，读的一方会把它当成一次命中去查目标。"""
    if probe is None:
        return None
    for keys in _MATCH_ANSWER_KINDS:
        if keys[0] in probe:
            return {key: probe[key] for key in keys}
    raise AssertionError("先经 _match_answer_problem 核过的回答必属三种结果之一")


def make_resolver(engines: dict[str, Engine]):
    """dict → core 要的 EngineResolver（按 job.engine 取 Engine；未知引擎报错）。"""

    def resolver(engine_name: str) -> Engine:
        try:
            return engines[engine_name]
        except KeyError:
            raise ValueError(
                f"未知引擎 {engine_name!r}（支持 {'/'.join(sorted(engines))}）"
            ) from None

    return resolver


# ============================================================================
# 产物落点单点（ADR 0041 决策三「status --json 附加 artifacts」）：`artifacts` 四键的落点算式按后端各一份，
# run 结束打印 / status 终态打印 / --json 都从这里拼（下方 build_local_stores 的 make_artifacts 复用本机那一份）；
# 键义与「约定落点不等于已写成」的细节见两个函数的 docstring。
# ============================================================================


def local_artifact_locations(report_dir: str, run_id: str) -> dict:
    """本机后端一个 run 的产物落点（全 file:// URI）：run_meta / run_state / jobs_dir / report_index。**单点**：
    `run` 结束打印、`status` 终态打印、`--json` 的 artifacts 都从这里拼（曾只在 run 路径的闭包里拼，status 到终态
    只打 ended_at、使用方得自己找报告）。report_index 是**约定落点**（LocalReportStore 的 index.html），不代表已写成——
    run 路径拿 finalize 返回值覆盖/省略它（ADR 0030 决定三写失败隔离），status 路径按约定给。"""
    run_dir = (Path(report_dir) / run_id).resolve()
    return {
        "run_meta": run_dir.joinpath("run_meta.json").as_uri(),
        "run_state": run_dir.joinpath("run_state.json").as_uri(),
        "jobs_dir": run_dir.joinpath("jobs").as_uri(),
        "report_index": run_dir.joinpath("index.html").as_uri(),
    }


def cloud_artifact_locations(*, bucket: str, report_prefix: str, table: str, run_id: str) -> dict:
    """云端后端一个 run 的产物落点：jobs_dir / report_index 为 s3://（对拍 S3ResultStore / S3ReportStore 的 key 布局
    `<report_prefix>/<run_id>/…`），run_meta / run_state 为 ddb:// 诊断指针（纯展示、不被解析）。单点理由同 local。
    report_prefix：该 run 的产物前缀，**由调用方给、本函数只拼不校验**：`status --backend cloud` 原样取提交者给的
    `--report-dir`（该 flag 的 help 已写明须与 submit 一致）。与推进侧 Lambda `REPORT_DIR` env 的一致性比对（`report_prefix_mismatch`，
    ADR 0033「产物前缀一致性」条）由 `submit`、`doctor` 与云端的两个处置入口对未结束的 run 做，只读的查询不做——故这里给的 s3://
    与本机后端一样是**约定落点**，不代表 key 已写成。"""
    pfx = _normalize_prefix(report_prefix)
    return {
        "run_meta": f"ddb://{table}/{run_id}#META",
        "run_state": f"ddb://{table}/{run_id}#STATE",
        "jobs_dir": f"s3://{bucket}/{pfx}{run_id}/jobs/",
        "report_index": f"s3://{bucket}/{pfx}{run_id}/index.html",
    }


# ============================================================================
# 清单落点单点（ADR 0041 决策七「机读形态」）：`list-runs` 所查的是哪一处，按后端各一份。`--json` 的顶层键与人读的
# 空清单提示都从这里取，CLI 不另拼：空清单时读者凭它们分清「这里没有 run」与「查错了地方」。
# 不带 profile（它是执行这条命令的环境里 AWS 配置中的名字，不是所查后端的位置），不带云端报告前缀（清单不读报告）。
# ============================================================================


def local_run_list_location(report_dir: str | Path) -> dict:
    """本机后端的清单落点：`backend` 加各层解析后的报告落点绝对路径（目录不存在时同样给出，提示里点名它）。"""
    return {"backend": "local", "report_dir": str(Path(report_dir).resolve())}


def cloud_run_list_location(*, prefix: str, region: str | None, table: str) -> dict:
    """云端后端的清单落点：`backend` 加部署前缀、解析后的 region 与由前缀推出的 runs 表名。"""
    return {"backend": "cloud", "prefix": prefix, "region": region, "ddb_table": table}


def cloud_settle_location(*, prefix: str, region: str | None, table: str, bucket: str, report_prefix: str) -> dict:
    """云端 `settle-runs --json` 的落点（ADR 0054 决策八「机读输出」）：`list-runs` 的四键之外另带 `report_dir`，值是这条命令写报告所用的
    报告前缀，写成完整的 `s3://<产物桶>/<规范化之后的报告前缀>`（与本机给解析之后的绝对路径同一取法）：处置会生成报告，机读读者要知道
    报告写到了哪里。"""
    return {**cloud_run_list_location(prefix=prefix, region=region, table=table),
            "report_dir": f"s3://{bucket}/{_normalize_prefix(report_prefix)}"}


# ============================================================================
# Store 装配（ADR 0016「cli backend 选择」/ 0030 决定六·七）：两个后端的装配都在 compose 可复用
# （cli 是第一个调用者，WebUI 直接复用 build_local_stores / build_cloud_stores、不经 cli）。
#   build_local_stores  -> (run_store, result_store, report_store, make_artifacts)
#   build_cloud_stores  -> (run_store, result_store, report_store)
#   local_result_store  -> 本机推进器用的判定存储（带保存重试），build_local_stores 与 detached.assemble_local_run 共用
#   process_lock_holder -> 生命期锁的持有者，推进 run 的进程把它交给 build_local_stores，持锁到进程退出
# make_artifacts(run_id, report_index) -> dict：前台 run 结束时把 --json 的 artifacts 落点指针组装成 file:// URI；
#   report_index=None（report 写失败被隔离）则省略该键、不放裸 'None'。前台 run 只有本机后端（ADR 0016 决策 A），
#   云端没有它的使用方；云端 run 的落点由 `cloud_artifact_locations` 给出（status 终态打印用）。
# ============================================================================


def _normalize_prefix(prefix: str) -> str:
    """S3 key 前缀分隔符规范化：非空且不以 / 结尾则补 /（否则 S3*Store 拼 f'{prefix}{run_id}' 生成粘连 key）。"""
    return prefix + "/" if prefix and not prefix.endswith("/") else prefix


def reserved_prefix_of(report_prefix: str) -> str | None:
    """云端的报告前缀落进的保留前缀（ADR 0033「资源清单」3.「报告前缀不与这两个保留前缀重叠」）：规范化之后（与报告前缀一致性比对、
    S3 键拼接同一处 `_normalize_prefix`）等于某个保留前缀或落在它之下，返回那个保留前缀（不带末尾的 `/`，如 `definitions`）；不重叠
    返回 None。只看字符串、不读 AWS：S3 的键不做路径解析，`definitionsX`、`/definitions`、`reports/../definitions` 都不在其内。
    保留前缀取命名真源 `names.RESERVED_BUCKET_PREFIXES`。"""
    normalized = _normalize_prefix(report_prefix)
    for reserved in _names.RESERVED_BUCKET_PREFIXES:
        if normalized.startswith(reserved):
            return reserved.rstrip("/")
    return None


def events_db_path(report_dir: str | Path, run_id: str) -> Path:
    """本机后端一个 run 的事件流落点：`<report_dir>/<run_id>/events.db`（ADR 0034；同步 `run` 自 ADR 0042 决策七起也写它）。
    本机后台推进进程、同步 run 的记录器与 explain 的补取都从这一个函数取路径。"""
    return Path(report_dir) / run_id / EVENTS_DB_NAME


# ============================================================================
# 本机后端报告目录的路径长度（ADR 0030 决定四「报告目录的路径长度」条）：入口在第一次访问报告目录之前检查两项，任一不过即以一句说明、
# 退出码 2 结束，什么都不建。①总长：解析之后的绝对路径按文件系统编码不超过 `REPORT_DIR_MAX_BYTES` 字节，只看字符串。②每一层名字
# 不另定字节数，由文件系统回答（`report_dir_too_long`）。会起 worker 的入口另查路径能否按 UTF-8 编码（`report_dir_not_utf8`，同一决定
# 的「报告目录的路径能按 UTF-8 编码」条）。
# ============================================================================

# 一个 run 的事件库文件名（`events_db_path`）
EVENTS_DB_NAME: Final = "events.db"
# 产品生成的 run 标识按文件系统编码的字节数：`new_run_id` 的形态定宽，取任一时刻生成的一个即可（现值 23）
RUN_ID_BYTES: Final = len(os.fsencode(new_run_id(datetime(2000, 1, 1, tzinfo=timezone.utc))))
# 报告目录（解析之后）的字节数上限。推导：报告目录 R 之下产品构造的路径里最紧的一项是事件库，它的路径是 R、「/」、run 标识、「/」与事件库
# 文件名依次相接，SQLite 按缺省构建时库文件路径至多 `DB_PATH_MAX_BYTES`（504）字节，所以 R 至多 504 − (1 + 23 + 1 + 9) = 470 字节；
# `-journal`、`-wal`、`-shm` 文件由 SQLite 在它自己的上限里核。内核的整条路径上限更宽：R 之下最长的是判定明细的临时文件
# `/<run_id>/jobs/<16 位标识>.json.<8 位随机串>.tmp`（64 字节），macOS 的 1023 字节要求 R 至多 959，Linux 的 4095 字节要求至多 4031。
# run 标识的形态或事件库的文件名变了，这个数随之变；测试守住它与 SQLite、内核两项上限的关系。前提：所用 Python 链接的 SQLite 按缺省构建、
# 库文件路径上限不小于 `DB_PATH_MAX_BYTES`
REPORT_DIR_MAX_BYTES: Final = DB_PATH_MAX_BYTES - len(os.fsencode(f"/{'0' * RUN_ID_BYTES}/{EVENTS_DB_NAME}"))


@dataclass(frozen=True)
class ReportDirPathTooLong:
    """报告目录的路径太长：`total_bytes` 是解析之后按文件系统编码的字节数，`limit_bytes` 是 `REPORT_DIR_MAX_BYTES`。"""

    path: str
    total_bytes: int
    limit_bytes: int


@dataclass(frozen=True)
class ReportDirNameTooLong:
    """报告目录的路径里有一层名字太长：`name` 是文件系统答「名字太长」的那一层（从最近一层已存在的上级往下，第一层这样的名字）。"""

    path: str
    name: str


def report_dir_too_long(report_root: str | Path) -> ReportDirPathTooLong | ReportDirNameTooLong | None:
    """本机后端报告目录的路径长度检查（ADR 0030 决定四「报告目录的路径长度」条），通过返回 None，不打印、什么都不建。report_root 是入口
    解析之后的绝对路径（解析其中的符号链接），随后各步用的就是这同一个路径。

    先核总长：按文件系统编码超过 `REPORT_DIR_MAX_BYTES` 字节即 `ReportDirPathTooLong`，只看字符串。再核每一层名字（`_name_too_long`）：
    答「名字太长」的即 `ReportDirNameTooLong`。"""
    path = Path(report_root)
    total = len(os.fsencode(str(path)))
    if total > REPORT_DIR_MAX_BYTES:
        return ReportDirPathTooLong(str(path), total, REPORT_DIR_MAX_BYTES)
    name = _name_too_long(path)
    return None if name is None else ReportDirNameTooLong(str(path), name)


def _name_too_long(path: Path) -> str | None:
    """path 里文件系统答「名字太长」（`ENAMETOOLONG`）的第一层名字；没有即 None。

    先找最近一层已存在的上级：从 path 起逐层向上以只读方式打开目录（取法同 `run_dir.check_report_dir`），打开得到「不存在」或「名字太长」
    的取上一层，打开成功即是它。Linux 上已存在的上级之下紧接着超长的一层时，打开整条路径得到的是「名字太长」而不是「不存在」，所以两者都向上
    越过；已存在的目录本身不会得到「名字太长」。再对它之下每一层还不存在的名字各问一次：把这一层名字直接接在那个上级之下查这个名字本身
    （`lstat`，不跟随符号链接），答「名字太长」即是它，别的回答（「不存在」、恰好已有同名的条目）都说明这一层的名字可用。这些名字建出来时
    与那个上级在同一个文件系统上，问到的就是它们将来的回答；只打开整条路径不够，内核遇到第一层不存在的名字即答「不存在」，看不到它后面
    更长的那一层。不跟随符号链接，是因为那个上级之下恰好同名的条目与报告目录无关：它是指向超长名字的符号链接时，跟随之后得到的「名字
    太长」说的是链接的目标，不是这一层名字。

    向上找的途中遇到别的打开失败（路径上有文件、没有权限、符号链接成环）即返回 None：长度之外的问题不在这一项里判断，由随后的各步按各自
    的说法报出。打开都带 `O_DIRECTORY`，路径上的命名管道得到 ENOTDIR、不会阻塞。"""
    missing: list[str] = []
    current = path
    while True:
        try:
            fd = os.open(current, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENAMETOOLONG):
                return None
            parent = current.parent
            if parent == current:
                return None
            missing.append(current.name)
            current = parent
            continue
        os.close(fd)
        break
    for name in reversed(missing):
        try:
            os.lstat(current / name)
        except OSError as e:
            if e.errno == errno.ENAMETOOLONG:
                return name
    return None


@dataclass(frozen=True)
class ReportDirNotUtf8:
    """报告目录的路径不能按 UTF-8 编码：`path` 是解析之后的绝对路径，其中带着解释器解码非 UTF-8 字节时留下的孤立代理码元。"""

    path: str


def report_dir_not_utf8(report_root: str | Path) -> ReportDirNotUtf8 | None:
    """本机后端报告目录的路径能否按 UTF-8 编码（ADR 0030 决定四「报告目录的路径能按 UTF-8 编码」条），能即返回 None；只看字符串，
    不碰文件系统、不打印。report_root 是入口解析之后的绝对路径。

    路径里有不是 UTF-8 的字节时，解释器读进来的字符串带孤立的代理码元，按 UTF-8 编码即失败；由这个路径拼成的产物引用会带着它们，
    过不了协议核对里字符串那一项（ADR 0024「事件的读法」条第 13 项）。只由会起 worker 的入口调用（`run` 与本机 `submit` 的前置检查），
    查看类命令不调。与 `report_dir_too_long` 互不依赖：那一项按文件系统编码计长度，遇到代理码元不抛错。"""
    path = str(report_root)
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return ReportDirNotUtf8(path)
    return None


def build_local_event_log(report_dir: str | Path, run_id: str):
    """本机后端读一个 run 的事件流（explain 补取用，ADR 0042 决策七）：库文件在返回只读的读方 `SqliteEventReader`，不在返回 None。
    读方打开时不建目录、不设 WAL、不建表（ADR 0037 决策 7「读的一方」末条），建表与库的设置只由建 run 的进程在写入时做；打开本身
    不碰库文件，读不了（库文件损坏、没有读权限）在 `records()` 时抛出。"""
    from gherkai_core.adapters.event_log import SqliteEventReader
    path = events_db_path(report_dir, run_id)
    return SqliteEventReader(path) if path.exists() else None


def build_cloud_event_log(*, events_table: str, run_id: str, scope_ids: list[str],
                          region: str | None = None, profile: str | None = None, ddb_client=None):
    """云端后端读一个 run 的事件流：按 run 与 scope 列表点查 events 表（ADR 0042 决策七的 explain 补取用；只需 dynamodb:Query）。
    读端要的是低层 DynamoDB client（`DdbEventLog` 按原始类型标记逐条解码条目，ADR 0024「条目形态」条）：boto3 惰性 import 在
    `_make_ddb_client` 钩子里，未给 `ddb_client` 时走它；句柄可注入（测试用）。"""
    from gherkai_core.adapters.event_log import DdbEventLog
    client = ddb_client if ddb_client is not None else _make_ddb_client(region=region, profile=profile)
    return DdbEventLog(client, events_table, run_id, list(scope_ids))


def local_result_store(root: str | Path) -> ResultStoreWithPreflight:
    """本机推进器用的判定存储：本机文件存储外面套保存失败的退避重试（ADR 0030 决定三「保存明细失败」条）。

    本机的装配入口只有这一个：前台 run、本机查询命令与处置方经 `build_local_stores`，后台推进进程经
    `detached.assemble_local_run`，都调这里，推进器用的判定存储因此都带同一种重试。查询命令只读，读与探活原样转交给本机文件存储；
    探活不在端口上（`ports.Preflight`），返回值标的是端口加探活，前台 run 的落库服务要的就是它。
    云端的组合根（`build_cloud_stores`）不套：云端保存失败让这次调用失败，由流的重试或之后的触发再做。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore

    return RetryingResultStore(LocalResultStore(root))


def process_lock_holder() -> run_dir.LockHolder:
    """建 run 的进程用的生命期锁持有者（ADR 0054 决策三「持锁的描述符」）：收下的描述符不再关闭、也不交出，锁随进程退出释放。

    「建 run 的进程从建 run 起持锁到进程退出」是组合根对进程的装配决定，所以由这里给出，core 只认注入的持有者（ADR 0030
    决定四「持锁的描述符交给注入的持有者」条）。只有推进这个 run 的进程（前台 `run`、本机后台推进进程）把它交给
    `build_local_stores`。每次调用新建一个；调用方不依赖各次返回的是不是同一个实例。测试替换这个函数，换上在用例结束时关闭
    描述符的持有者。"""
    from gherkai_core.adapters.run_store import run_dir

    return run_dir.HoldUntilExit()


def build_local_stores(*, report_dir: str | Path, detached: bool = False,
                       lock_holder: run_dir.LockHolder | None = None):
    """本地文件三层 store + local artifacts descriptor（file:// 完整路径）。

    落 <report_dir>/<run_id>/：RunStore(run_meta+run_state) + ResultStore(jobs/，每次保存一个以标识命名的文件，用哪一份由运行态
    点名) + ReportStore(index/manifest)。判定存储经 `local_result_store` 装配，带保存失败的退避重试。三个都另实现探活
    （`ports.Preflight`，no-op），前台 run 交给 `RunPersistence`，它在建 run 之前调一次；云端的三个 adapter 不实现它（`build_cloud_stores`）。

    lock_holder 原样交给 `LocalRunStore`（ADR 0030 决定四「持锁的描述符交给注入的持有者」条）：建 run 之后持生命期锁的描述符交给
    它。推进这个 run 的进程传 `process_lock_holder()`；查询命令不传，它们拿到的 RunStore 调 `create_run` 即 RuntimeError，不能建 run。
    """
    from gherkai_core.adapters.report_store.local import LocalReportStore
    from gherkai_core.adapters.run_store.local import LocalRunStore

    root = Path(report_dir)
    # detached：submit 的组合根传 True，run_state.json 带标记（ADR 0034）
    run_store: RunStoreWithPreflight = LocalRunStore(root, detached=detached, lock_holder=lock_holder)
    result_store: ResultStoreWithPreflight = local_result_store(root)
    report_store: ReportStoreWithPreflight = LocalReportStore(root)

    def make_artifacts(run_id: str, report_index) -> dict:
        # 落点走 local_artifact_locations 单点（status 终态打印同一份）；report_index 以 finalize 返回值为准：
        # None 表示 report 写失败被隔离（ADR 0030 决定三）→ 省略键、不放裸 'None'
        d = local_artifact_locations(str(root), run_id)
        if report_index is not None:
            d["report_index"] = str(report_index)
        else:
            d.pop("report_index", None)
        return d

    return run_store, result_store, report_store, make_artifacts


class RegionSource(Enum):
    """region 取自解析链的哪一层（层次与顺序见 ADR 0053 决策 2）：doctor 的 `aws.region` 一行据它写出来源（ADR 0041 决策四 `aws` 一条）。"""

    OPTION = "option"                          # 命令行选项 --region
    AWS_REGION = "aws_region"                  # 环境变量 AWS_REGION
    AWS_DEFAULT_REGION = "aws_default_region"  # 环境变量 AWS_DEFAULT_REGION
    CONFIG_FILE = "config_file"                # 项目配置文件的 [common] region
    PROFILE_CONFIG = "profile_config"          # 所用 profile 在 AWS 配置里的 region（没有解析出 profile 时是 SDK 缺省的 profile）


class ProfileSource(Enum):
    """profile 取自解析链的哪一层（层次与顺序见 ADR 0053 决策 2）：doctor 的 `aws.region` 一行在 profile 不存在时据它点名这个名字取自
    哪里（ADR 0041 决策四 `aws` 一条）。照抄的命令带不带 `--profile` 不看它，只看解析出了没有（ADR 0041 决策六「照抄的云端命令」一条）。"""

    OPTION = "option"            # 命令行选项 --profile
    ENVIRONMENT = "environment"  # 环境变量 AWS_PROFILE
    CONFIG_FILE = "config_file"  # 项目配置文件的 [common] profile


def _region_from_layers(explicit_region: str | None, *, config_region: str | None) -> "tuple[str, RegionSource] | None":
    """解析链前四层（选项、两个环境变量、项目配置文件）里第一个给出的 region 与它的来源层；四层都没有给时为 None。顺序只写在这里，
    `resolve_region` 与 `check_aws_region` 都经它。空字符串与没有给同样处理。"""
    for value, source in ((explicit_region, RegionSource.OPTION),
                          (os.environ.get("AWS_REGION"), RegionSource.AWS_REGION),
                          (os.environ.get("AWS_DEFAULT_REGION"), RegionSource.AWS_DEFAULT_REGION),
                          (config_region, RegionSource.CONFIG_FILE)):
        if value:
            return value, source
    return None


def resolve_region(explicit_region: str | None, profile: str | None, *, config_region: str | None = None) -> str | None:
    """把 region 解析成**具体字符串**（ADR 0016 决策 C）：--region > AWS_REGION > AWS_DEFAULT_REGION > 配置文件 region > profile config。

    配置文件层（ADR 0053 决策 2）排在环境变量之后、profile config 之前：环境变量是本次调用的临时覆盖，文件是项目基线。

    **profile config 回落是关键**：Nova worker 的 AgentCore `validate_region` 要求显式合法 region 字符串、不查 boto
    默认链/profile config——若不在此把 profile 里的 region 落实成字符串，只在 profile 里配了 region 的使用方下 worker region=None 会
    `InvalidRegionError` 崩。用 `boto3.Session(profile).region_name` 读 profile config 的 region（探针证实：有则返回、
    无则 None）。boto3 惰性 import（仅前四级都 miss 时才触发）：local 路径不硬依赖 boto3、靠惰性导入（ADR 0037 决策 2c），
    缺 boto3 时 catch ImportError → 返回 None（等价于「无 region」，与真无 region 同走 fail-loud；不然没有 boto3、也没有 region 环境变量的
    本机执行会撞未捕获的 ImportError，而非优雅 fail-loud）。
    真无 region（全 miss / 或缺 boto3 读不到 profile config）→ 返回 None，即 fail-loud（worker 报错、不硬编码 east，对齐 store 宽容边界）。
    profile 名不存在时 boto3 在构造 Session 时就抛 `ProfileNotFound`（`BotoCoreError` 子类）：本函数原样上抛、不翻译，
    由入口前端按 `is_botocore_error` 归口诊断并以退出码 2 结束（deploy 有同样的处理；doctor 不经本函数，见 `check_aws_region`）。
    """
    found = _region_from_layers(explicit_region, config_region=config_region)
    if found is not None:
        return found[0]
    # 前四级 miss：回落 profile config（--profile 或 AWS_PROFILE 指向的 profile 的 region 字段）。
    # 缺 boto3 → 当作读不到 → None fail-loud（local 路径不硬依赖 boto3）。
    try:
        import boto3
    except ImportError:
        return None
    return boto3.session.Session(profile_name=profile).region_name


def copyable_option(name: str, value: object) -> str:
    """给使用者照抄执行的命令里的一个「选项加值」（ADR 0041 决策六「照抄的云端命令」一条）：值经 shell 转义；值以连字符开头时写成
    `选项=值`，否则命令行解析器（gherkai 的与 aws 的同样）把它当作下一个选项、报这个选项缺少值，其余的值写成「选项 值」。照抄的
    gherkai 命令里定位后端的三项与报告目录（报告前缀）、部署命令的 `--provider`，以及说明里在运行时给出的 aws 命令（doctor 的停止
    会话命令、部署命令的查项目与删除项目命令）里的 `--profile`，都经这里拼出。"""
    text = str(value)
    quoted = shlex.quote(text)
    return f"{name}={quoted}" if text.startswith("-") else f"{name} {quoted}"


def backend_locator(*, prefix: str | None, region: str | None, profile: str | None) -> list[str]:
    """照抄的命令里定位一套云端后端的一段：`--prefix P --region R --profile NAME`（ADR 0041 决策六「照抄的云端命令」与「照抄的部署
    命令」两条）。三项都是给出这句说明的那条命令解析之后的值（`CloudTarget` 的 prefix、region 与 profile），解析出了就带、不论
    取自哪一层；region 解析不出、profile 交给 SDK 自己的缺省（两者为 None）时没有可带的值，不带。每个值经 `copyable_option` 拼出。
    prefix 为 None 是给出说明的那条命令不解析前缀（查本机的 doctor 请人查云端的那条命令，ADR 0041 决策四 `engines` 一条）：前缀不能
    不带（不带就落到环境变量或内建缺省所指的那套后端），写占位 `<前缀>` 由读者填；占位不是值，不转义。
    云端 gherkai 命令的定位段（命令行入口的 `_cloud_locator`）与照抄的部署命令（`deploy_command`）都经这里，拼法与带不带的判断只有
    这一处。"""
    parts = ["--prefix <前缀>" if prefix is None else copyable_option("--prefix", prefix)]
    if region is not None:
        parts.append(copyable_option("--region", region))
    if profile is not None:
        parts.append(copyable_option("--profile", profile))
    return parts


def deploy_command(verb: str | None = None, rest: str | None = None, *, provider: str, prefix: str, region: str | None,
                   profile: str | None) -> str:
    """说明里给出的 `gherkai deploy` 一族命令（ADR 0041 决策六「照抄的部署命令」一条）：`gherkai deploy --provider NAME [verb]
    --prefix P [--region R] [--profile NAME] [rest]`。`--provider` 写在子命令之前，因为它是 `deploy` 自己的选项；定位的一段紧跟在
    子命令之后、经 `backend_locator` 拼出。`provider` 是 `--provider` 接受的取值，即选中部署 provider 的 entry point 名：部署侧传前端
    交给 provider 的 `args.provider`，运行侧传 `names.CLOUD_DEPLOY_PROVIDER`（ADR 0037 决策 6 的 provider 契约）。`verb` 是
    `push-worker` / `list-workers`，给 None 即 `deploy` 本身；`rest` 是其余部分的原文，要由读者填的部分写占位（`<镜像>`、`<名>`），
    `deploy` 本身的其余选项写省略号，这里不再转义（占位与省略号不是值）。部署命令不读项目配置文件，命令里不带前缀时落到环境变量或
    内建缺省所指的另一套后端，所以运行侧请部署方去做的与部署命令自己给出的都经这里。"""
    parts = ["gherkai", "deploy", copyable_option("--provider", provider), *([verb] if verb else []),
             *backend_locator(prefix=prefix, region=region, profile=profile)]
    if rest:
        parts.append(rest)
    return " ".join(parts)


def local_locator(report_dir) -> list[str]:
    """照抄的本机 gherkai 命令里定位后端的一段：`--backend local --report-dir DIR`，DIR 是调用方传的解析之后的绝对路径（ADR 0041
    决策六「照抄的本机命令」一条）。命令里不带后端时，后端由执行照抄命令时读到的
    项目配置文件决定，它把后端设为 cloud 时照抄的命令就落到云端；带上之后照样落在本机。与命令行入口拼云端那一段的 `_cloud_locator`
    对称；本机的 `status`、`list-runs`、`settle-runs` 都经这里拼出这一段，拼法只有一处。"""
    return ["--backend", "local", copyable_option("--report-dir", report_dir)]


def settle_runs_command(run_id: "str | None" = None, *, report_dir) -> str:
    """打给使用者照抄执行的本机 `gherkai settle-runs` 整条命令：给出 run 标识时只处理那一个，不给时处理全部未结束的 run 并清理暂存
    目录。run 标识经 shell 转义，后端与报告目录经 `local_locator` 拼出（调用方传解析之后的绝对路径，ADR 0041 决策六）。命令行一侧的
    各条说明与本机后台推进进程的日志都经这里拼出，拼法只有一处。"""
    parts = ["gherkai", "settle-runs"]
    if run_id is not None:
        parts.append(shlex.quote(run_id))
    parts += local_locator(report_dir)
    return " ".join(parts)


def _resolve_profile(profile: str | None, config_profile: str | None) -> "tuple[str | None, ProfileSource | None]":
    """profile 一层的解析：取 flag，缺则取 `AWS_PROFILE`，再缺取配置文件的 profile（ADR 0053 决策 2），连同取自哪一层；三层都没有给时为
    (None, None)，交给 SDK 自己的缺省。顺序只写在这里，`resolve_aws_identity` 与 `check_aws_region` 都经它。空字符串与没有给同样处理。"""
    if profile:
        return profile, ProfileSource.OPTION
    if os.environ.get("AWS_PROFILE"):
        return os.environ["AWS_PROFILE"], ProfileSource.ENVIRONMENT
    if config_profile:
        return config_profile, ProfileSource.CONFIG_FILE
    return None, None


def resolve_aws_identity(region: str | None, profile: str | None, *, config_region: str | None = None,
                         config_profile: str | None = None) -> tuple[str | None, str | None]:
    """AWS 身份解析链的唯一实现，返回 (region, profile)：profile 经 `_resolve_profile`，三层都没有给时为 None（交给 SDK 自己的缺省）；
    region 经 `resolve_region` 落实成具体字符串（配置文件层同样排在环境变量之后）。

    `resolve_cloud_target` 与 `detached.assemble_local_run` 都经此、不各写一份——两份就会漂移，而漂移的后果是同一个 run 在提交进程与
    后台宿主下拿到不同的 region/profile。解析顺序有依赖：profile 先定，region 的末级回落（profile config）要用它。
    region 可为 None（全 miss 即真无 region，按 `resolve_region` 的 fail-loud 口径原样透出、不在此兜）。
    空字符串与没有给同样处理（各层都按「有值才算给了」取）。
    """
    profile, _source = _resolve_profile(profile, config_profile)
    return resolve_region(region, profile, config_region=config_region), profile


class ProfileCheck(Enum):
    """在本机核所用 profile 的结果（`check_aws_region`）。没有解析出 profile 时核的是 SDK 缺省所用的那一个：SDK 依次取环境变量
    `AWS_DEFAULT_PROFILE`、`AWS_PROFILE`，变量在环境里即取用、设为空值的也取（gherkai 把空值当作没有给），两者都不在环境里时是 default。"""

    FOUND = "found"              # 本机的 AWS 配置（配置文件与凭证文件）里有这个 profile
    NOT_FOUND = "not_found"      # 没有这个 profile
    UNREADABLE = "unreadable"    # 读本机的 AWS 配置出错（如配置文件读不懂），错误在 `RegionCheck.error`
    NOT_CHECKED = "not_checked"  # 机器上没有装 AWS SDK，读不了 profile 的配置


@dataclass(frozen=True)
class RegionCheck:
    """doctor 的 `aws.region` 一行要的事实（ADR 0041 决策四 `aws` 一条）：核过 profile 之后解析出的 region、profile 与各自的来源层。

    region：解析不出时为 None；profile 不存在或读不了配置时只取前四层（选项、两个环境变量、项目配置文件）给出的 region，profile 配置里
    的那一层读不到，前四层都没有给时为 None。profile：三层都没有给时为 None（交给 SDK 自己的缺省）。查本机的 doctor 请人查云端的那条
    命令带上这里的 region 与 profile（ADR 0041 决策四 `engines` 一条：解析出了就带），`aws.region` 一行的判断与说明只看 profile_check。
    region_source、profile_source：各自取自哪一层，值为 None 时为 None。"""

    region: str | None
    region_source: RegionSource | None
    profile: str | None
    profile_source: ProfileSource | None
    profile_check: ProfileCheck
    error: Exception | None = None


def check_aws_region(region: str | None, profile: str | None, *, config_region: str | None = None,
                     config_profile: str | None = None) -> RegionCheck:
    """doctor 的 `aws.region` 一行，查本机与查云端同一条规则（ADR 0041 决策四 `aws` 一条）：先在本机核所用的 profile 存在，再按本机执行
    与云端命令共用的那条解析链（`_resolve_profile` 与 `_region_from_layers`，末级是 profile 配置里的 region）解析 region。

    核 profile 是构造一次 boto3 Session：它当场读本机的 AWS 配置文件与凭证文件，profile 不存在时抛 `ProfileNotFound`（gherkai 没有解析出
    profile 时 SDK 取它自己的缺省，`ProfileCheck` 写了它怎样取，取到不存在的名字时同样抛出），配置文件读不懂时抛别的 `BotoCoreError`；不取凭证、
    不发服务请求。region 取自前四层时同样核（否则同一个写错的 profile 名，随 region 的来源不同有时在这一行报出、有时要到执行时才报出）；
    前四层都没有给时 region 取这一次 Session 读到的 profile 配置，不另建会话。机器上没有 boto3 时不核 profile，region 只按前四层判。
    不是 botocore 的异常照常上抛。这一行的结果只约束 doctor，本机执行照旧经 `resolve_region`。"""
    profile, source = _resolve_profile(profile, config_profile)

    def result(check: ProfileCheck, resolved: "tuple[str, RegionSource] | None", error: Exception | None = None) -> RegionCheck:
        return RegionCheck(region=resolved[0] if resolved else None, region_source=resolved[1] if resolved else None,
                           profile=profile, profile_source=source, profile_check=check, error=error)

    found = _region_from_layers(region, config_region=config_region)
    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ProfileNotFound
    except ImportError:
        return result(ProfileCheck.NOT_CHECKED, found)
    try:
        session = boto3.session.Session(profile_name=profile)
        from_profile = session.region_name if found is None else None
    except ProfileNotFound:
        return result(ProfileCheck.NOT_FOUND, found)
    except BotoCoreError as e:
        return result(ProfileCheck.UNREADABLE, found, e)
    return result(ProfileCheck.FOUND, found or ((from_profile, RegionSource.PROFILE_CONFIG) if from_profile else None))


@dataclass(frozen=True)
class CloudTarget:
    """一次 cloud 调用打到哪儿：prefix + 由它推出的各资源名 + region/profile（ADR 0033「命名：资源名由一个前缀推出」一节 /
    0016 决策 C）。

    产品本体知识（`gherkai` 知道云资源，ADR 0016「演进」节）：入口前端只把已解析的 flag 值交进来，
    「prefix 怎样推出各资源名、region 怎么落实成字符串」全在 `resolve_cloud_target`。
    名字类字段一律是完整的名字（已叠 prefix），消费者直接用、不再拼。`profile` 是解析出的 profile 名，三层都没有给时为 None；给使用者
    照抄的命令里带不带 `--profile` 只看它是否为 None（ADR 0041 决策六「照抄的云端命令」一条）。
    """

    prefix: str
    region: str | None
    profile: str | None
    runs_table: str
    events_table: str
    bucket: str
    cluster: str
    kicker_lambda: str
    reconciler_lambda: str
    exit_observer_lambda: str

    @property
    def detached_chain_lambdas(self) -> list[str]:
        """无状态批量运行事件驱动链的三 Lambda（ADR 0034）——detached submit 的 preflight 名单，顺序即链上顺序。"""
        return [self.kicker_lambda, self.reconciler_lambda, self.exit_observer_lambda]


class PrefixSource(Enum):
    """部署前缀取自解析链的哪一层（层次与顺序见 ADR 0053 决策 2）：运行侧的云端命令在入口核前缀时据它点名这个值取自哪里（ADR 0033
    「命名」节「prefix 的取值规则」条）。"""

    OPTION = "option"            # 命令行选项 --prefix
    ENVIRONMENT = "environment"  # 环境变量 AWS_RESOURCE_PREFIX
    CONFIG_FILE = "config_file"  # 项目配置文件的 [cloud] prefix
    DEFAULT = "default"          # 三层都没有给，取 `names.DEFAULT_PREFIX`


def resolve_prefix(prefix: str | None, *, config_prefix: str | None = None) -> "tuple[str, PrefixSource]":
    """部署前缀的解析，连同取自哪一层：flag > `AWS_RESOURCE_PREFIX` > 配置文件 > `DEFAULT_PREFIX`（配置文件层排在环境变量之后，ADR 0053
    决策 2）。顺序只写在这里：`resolve_cloud_target` 与运行侧云端命令在入口对前缀的检查都经它，两处判的是同一个解析值。空字符串与没有给
    同样处理，落到下一层。只解析、不核取值规则（规则在 `names.validate_prefix`）。"""
    for value, source in ((prefix, PrefixSource.OPTION),
                          (os.environ.get("AWS_RESOURCE_PREFIX"), PrefixSource.ENVIRONMENT),
                          (config_prefix, PrefixSource.CONFIG_FILE)):
        if value:
            return value, source
    return _names.DEFAULT_PREFIX, PrefixSource.DEFAULT


def resolve_cloud_target(
    *, prefix: str | None = None, region: str | None = None, profile: str | None = None,
    config_prefix: str | None = None, config_region: str | None = None, config_profile: str | None = None,
) -> CloudTarget:
    """把入口前端已解析的 flag 值解析成 `CloudTarget`（纯字符串推导 + region 落实，不连 AWS）。

    配置文件层（ADR 0053 决策 2）排在环境变量之后、默认值之前，由入口前端经 config_* 形参传入：
    - prefix：经 `resolve_prefix`（取值顺序见其 docstring）。这里只做推导、不核前缀的取值规则：运行侧的云端命令在入口的入参校验一层
      核过（ADR 0033「命名」节「prefix 的取值规则」条）；
    - 各资源名（runs 表、events 表、产物桶、cluster、三个 Lambda）：只由 prefix 推出。没有给单个资源另起名字的参数、环境变量或配置键
      （ADR 0033「命名」一节；被拒方案是同一节末的「给表与桶单独起名的覆盖层」）：后端由 `deploy` 按一个前缀建全套，另指一张表或一个桶，
      指到的不是这个前缀对应的后端。推进器用的值由 IaC 注入它的环境变量（ADR 0016 决策 C）；
    - profile / region：经 `resolve_aws_identity`（取值顺序见其 docstring；region 落实成具体字符串）。
    """
    region, profile = resolve_aws_identity(region, profile, config_region=config_region, config_profile=config_profile)
    prefix, _source = resolve_prefix(prefix, config_prefix=config_prefix)
    # 两个推进 Lambda 的名字与处置方比对报告前缀所读的是同一份（`advancer_lambdas`），名字只由一处推出
    kicker_lambda, reconciler_lambda = advancer_lambdas(prefix)
    return CloudTarget(
        prefix=prefix,
        region=region,
        profile=profile,
        runs_table=_names.default_name(prefix, _names.BASE_RUNS_TABLE),
        events_table=_names.default_name(prefix, _names.BASE_EVENTS_TABLE),
        bucket=_names.default_name(prefix, _names.BASE_BUCKET),
        cluster=_names.default_name(prefix, _names.BASE_CLUSTER),
        kicker_lambda=kicker_lambda,
        reconciler_lambda=reconciler_lambda,
        exit_observer_lambda=_names.default_name(prefix, _names.BASE_EXIT_OBSERVER_LAMBDA),
    )


# —— 造 boto3 句柄的钩子：compose 内各装配函数与入口侧的直接消费者（status 的 runs 表句柄、explain 的 s3 client、
# 隧道守护的 runs 表句柄）共用，同时是测试 monkeypatch 的锚点——验接线而不连真 AWS ——
def _make_ddb_table(table: str, *, region, profile):
    """boto3 dynamodb.Table 资源（runs 表的 DynamoDBRunStore 收的是 Table 资源，依赖它的类型转换）。region/profile 走 Session。"""
    import boto3
    session = boto3.session.Session(profile_name=profile, region_name=region)
    return session.resource("dynamodb").Table(table)


def _make_ddb_client(*, region, profile):
    """boto3 低层 DynamoDB client（events 表的 `DdbEventLog` 收的是它，取查询返回的原始形态；不借 runs 表 Table 资源的 `meta.client`，
    那一个带着资源的类型转换，ADR 0024「条目形态」条）。region/profile 走 Session。"""
    import boto3
    session = boto3.session.Session(profile_name=profile, region_name=region)
    return session.client("dynamodb")


def _make_s3_client(*, region, profile):
    """boto3 s3 client（jobs 对象存取与 ResultStore/ReportStore 三个 S3 件套共享同一个）。"""
    import boto3
    session = boto3.session.Session(profile_name=profile, region_name=region)
    return session.client("s3")


def build_cloud_stores(*, table: str, bucket: str, prefix: str = "",
                       region: str | None = None, profile: str | None = None,
                       detached: bool = False, ddb_table=None, s3=None, listing: bool = False):
    """云端三层 store：RunStore→DDB（提交记录的 jobs 部分在产物桶里）、Result/ReportStore→S3，返回 (run_store, result_store, report_store)。

    DDB 吃 `resource.Table`、三个 S3 件套（jobs 对象存取、ResultStore、ReportStore）**共享一个 client**（喂错句柄
    类型运行时才 AttributeError，ADR 0016）。返回的 RunStore 带 jobs 对象的存取（ADR 0030 决定六「云端提交记录」条的「装配」
    一项）：本函数的调用方（`submit`、`explain`、两个推进 Lambda、命令行一侧的云端处置）都要建 run 或读整份运行定义；它用同一个产物桶、键在定义前缀
    `names.DEFINITIONS_PREFIX` 之下，不用报告前缀。只读头的命令（不带 `--wait` 的 `status`、`list-runs`）不经本函数，自己装配不带
    这项存取的 `DynamoDBRunStore`。
    `import boto3` 惰性在 _make_* 钩子里（local 路径不硬依赖 boto3、靠惰性导入，ADR 0037 决策 2c；「cli 主依赖不含 boto3，走
    cli[aws]→core[aws] extra」已被 ADR 0037 决策 2c 反转：CLI 发行包 gherkai 硬依赖 `gherkai-runtime[aws]`、
    自带 boto3，库层 `gherkai-core[aws]`/`gherkai-runtime[aws]` extra 保留给库消费者；缺 boto3 抛 ImportError
    由 cli 归到退出码 2）。报告前缀的分隔符规范化避粘连 key。

    **句柄可注入**（`ddb_table` / `s3`；未给则走 `_make_*` 钩子）：推进器 Lambda 的组合根要把同一个 s3 client
    分给 engine、同一个 ddb resource 分给 events 表，注入让它复用这批句柄而不必手工重造本函数的装配——重造的那份里
    报告前缀的规范化与 jobs 对象存取的装配会各自漂。

    `listing` 为假（默认）时返回的 RunStore 不能列举 run（没有注入列举索引名，调 `list_runs` 即报装配缺失）；为真时（不给 run 标识的
    云端 `settle-runs`）先过索引就绪检查（`check_run_list_index`，与 `list-runs` 相同，ADR 0041 决策七「索引就绪判据」），再注入列举
    索引名。列举只经这两条装配路径（本函数带 `listing`、`build_cloud_run_list_store`），两条都先过检查，不会绕过它直接 Query。

    判定存储是裸的 `S3ResultStore`，不套本机推进器的保存重试（`local_result_store`）：云端保存失败让这次调用失败，由流的重试或
    之后的触发再做，进程内不等待（ADR 0030 决定三「保存明细失败」条）。
    """
    from gherkai_core.adapters.report_store.s3 import S3ReportStore
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects

    pfx = _normalize_prefix(prefix)
    if ddb_table is None:
        ddb_table = _make_ddb_table(table, region=region, profile=profile)
    if s3 is None:
        s3 = _make_s3_client(region=region, profile=profile)  # 一个 client 注入三个 S3 件套

    jobs_objects = S3JobsObjects(s3, bucket, _names.DEFINITIONS_PREFIX)
    # detached：无状态批量运行 submit 传 True → create_run 的 STATE 带 detached 标记（只作描述，`list-runs --json` 的 `detached` 键；
    # kicker 由 STATE 的新建触发，不看这个标记）；其余调用方（查询命令、推进器 Lambda、处置方）只读已存在的 run、不传
    if listing:
        check_run_list_index(ddb_table)
    # 三个云端 adapter 只实现端口本身、不实现探活（`ports.Preflight`）：云端的资源检查是 submit 在建 run 之前另做的那一次
    # （`preflight_cloud_resources`），不经 Store（ADR 0030 决定七、ADR 0033 preflight 节）
    run_store: RunStore = DynamoDBRunStore(ddb_table, jobs_objects=jobs_objects, detached=detached,
                                           list_index_name=_names.RUNS_STATUS_GROUP_GSI if listing else None)
    result_store: ResultStore = S3ResultStore(s3, bucket, pfx)
    report_store: ReportStore = S3ReportStore(s3, bucket, pfx)
    return run_store, result_store, report_store


class RunListIndexUnavailable(RuntimeError):
    """runs 表上列举 run 用的索引缺失或还不能查询（ADR 0041 决策七「索引就绪判据」）。带的是事实：索引的状态（缺失为 None）、表名与
    索引名。给使用方的整句由 `message` 按给出说明的那条命令解析出的前缀、region 与 profile 拼出，调用方打印它并以退出码 2 结束；句里
    请部署方执行的部署命令带与这套云端后端对应的部署 provider 名与定位的一段（ADR 0041 决策六「照抄的部署命令」），所以整句不在抛出的
    地方拼：就绪检查手里没有前缀。异常自身的文本只陈述事实，供日志与断言用。"""

    def __init__(self, *, status: str | None, table: str, index: str) -> None:
        self.status = status
        self.table = table
        self.index = index
        super().__init__(f"runs 表 {table} 的索引 {index} 不能查询（{'不存在' if status is None else f'状态 {status}'}）")

    def message(self, *, prefix: str, region: str | None, profile: str | None) -> str:
        """给使用方的整句（产品语言）：发生了什么、怎么办。`prefix`、`region` 与 `profile` 是给出说明的那条命令解析出的值，请部署方执行
        的部署命令带上它们与这套云端后端对应的部署 provider 名（`names.CLOUD_DEPLOY_PROVIDER`）。"""
        template = _RUN_LIST_INDEX_NOT_READY.get(self.status, _RUN_LIST_INDEX_OTHER)
        return template.format(table=self.table, index=self.index, status=self.status,
                               deploy=deploy_command(rest="…", provider=_names.CLOUD_DEPLOY_PROVIDER, prefix=prefix,
                                                     region=region, profile=profile))


# 索引状态 → 给使用方的整句的模板（`RunListIndexUnavailable.message` 填入表名、索引名与请部署方执行的部署命令）。放行的状态
# （`_RUN_LIST_INDEX_QUERYABLE`）不在表里。这几句是写给列举 run 的人的；`deploy` 数未结束的 run 遇到同样的索引状态时另有自己的句子。
_RUN_LIST_INDEX_NOT_READY = {
    None: ("云端后端还没有 run 清单索引，不能列出 run。请部署方重新执行 {deploy}。"
           "（表 {table}，索引 {index}）"),
    "CREATING": ("云端后端的 run 清单索引还在建立，暂时不能列出 run。请稍后重试；长时间仍是这样时，"
                 "请部署方检查索引的建立进度。（表 {table}，索引 {index}）"),
    "DELETING": ("云端后端的 run 清单索引正在被删除，不能列出 run。请部署方重新执行 {deploy}。"
                 "（表 {table}，索引 {index}）"),
}
_RUN_LIST_INDEX_OTHER = ("云端后端的 run 清单索引当前不能查询（状态 {status}）。请稍后重试；若重试后仍无法查询，"
                         "请部署方重新执行 {deploy}。（表 {table}，索引 {index}）")

# 放行的索引状态（ADR 0041 决策七「索引就绪判据」）：UPDATING 只表示索引设置在变更，拦下它会让一次与读索引无关的变更挡住读索引的
# 命令；那期间查询若失败，按各命令读不到这个后端的那一支处理
_RUN_LIST_INDEX_QUERYABLE = frozenset({"ACTIVE", "UPDATING"})


@dataclass(frozen=True)
class RunListIndexState:
    """一次 DescribeTable 里状态分组索引（`names.RUNS_STATUS_GROUP_GSI`）的样子：`present` 为假即表上没有这个索引；`status` 是它的
    `IndexStatus`，索引在而没有给出状态时为 None。"""

    present: bool
    status: str | None

    @property
    def queryable(self) -> bool:
        """读这个索引的命令能不能读它：判据只有这一处，`list-runs`、不给 run 标识的 `settle-runs` 与 `deploy` 数未结束的 run 共用
        （ADR 0041 决策七「索引就绪判据」，ADR 0037 决策 7「`deploy` 入口的检查」）。"""
        return self.present and self.status in _RUN_LIST_INDEX_QUERYABLE


def describe_run_list_index(client, table: str) -> RunListIndexState:
    """取 runs 表 `table` 的 DescribeTable 结果，给出状态分组索引的样子；不解析 Query 的报错文本。表上其它索引的状态不影响结果。
    `client` 是能发 `describe_table` 的 DynamoDB 低层 client（Table 资源的 `meta.client` 也是）。DescribeTable 的 AWS 异常（表不存在、
    无权限、凭证）原样抛出，由调用方归类：列举的两条装配路径按读不到这个后端处理，`deploy` 把表不存在归为数不出、其余归为计数失败。"""
    desc = client.describe_table(TableName=table)["Table"]
    for gsi in desc.get("GlobalSecondaryIndexes") or ():
        if gsi.get("IndexName") == _names.RUNS_STATUS_GROUP_GSI:
            return RunListIndexState(present=True, status=gsi.get("IndexStatus"))
    return RunListIndexState(present=False, status=None)


def check_run_list_index(ddb_table) -> None:
    """列举 run 之前的索引就绪检查（ADR 0041 决策七「索引就绪判据」）：经 `describe_run_list_index` 取状态分组索引的样子，不能查询
    （缺失、`CREATING`、`DELETING`、其它状态或没有给出状态）即抛 `RunListIndexUnavailable`，`ACTIVE` 与 `UPDATING` 放行。

    worker revision 清理对同一索引另做检查、只放行 `ACTIVE`，比这里严（理由见 ADR 0038「不变量」清理 pass 条），不是两处不一致。
    列举一侧只由两条装配路径调用（`build_cloud_run_list_store` 与带 `listing` 的 `build_cloud_stores`），不并入 run / submit 共用的
    `preflight_cloud_resources`：那些命令不用这个索引，不能因它缺失或尚未建立完成而被拦。`deploy` 数未结束的 run 用同一个判据
    （`RunListIndexState.queryable`），拦下之后怎样归类、给哪一句由它自己定，不经这里。DescribeTable 的 AWS 异常原样抛出，由调用方按
    读不到这个后端归到退出码 2。`ddb_table` 是 boto3 的 `dynamodb.Table` 资源，经它的 client 发请求、与读数据同一份会话。
    """
    state = describe_run_list_index(ddb_table.meta.client, ddb_table.name)
    if not state.queryable:
        raise RunListIndexUnavailable(status=state.status, table=ddb_table.name, index=_names.RUNS_STATUS_GROUP_GSI)


# ---- 探测一项后端资源失败时给使用方的说法（ADR 0033 preflight 节「探测得到别的错误」与「不存在」两条）：资源不存在与读不到（拒绝
# 访问、限流、网络）分开说。提交前检查的各项（两张表、cluster、task definition、三个 Lambda）、云端处置方读两个推进 Lambda、列举之前
# 核对 runs 表上的索引，都经下面两个函数出句，说法只有这一套。资源名只由前缀推出（ADR 0033「命名」一节），所以每一句都点名前缀。----


def resource_named_from_prefix(kind: str, name: str, prefix: str) -> str:
    """「用 --prefix='…' 拼出的<资源种类> <名字>」：说明里点名一项资源与它的名字怎样拼出的那半句。资源种类以拉丁字母开头时与前面的
    汉字隔一个空格。"""
    sep = " " if kind[:1].isascii() else ""
    return f"用 --prefix={prefix!r} 拼出的{sep}{kind} {name}"


def missing_resource(kind: str, name: str, prefix: str, *, note: str | None = None) -> str:
    """资源不存在时的一句：只陈述缺的是哪一项、名字怎样拼出，不断定原因（这个前缀下有没有部署后端，由云端命令开头的数据版本比对
    报出，ADR 0033 preflight 节「先于本节的探测」条）。`note` 是这项资源的用途，括注在名字之后。"""
    noted = f"（{note}）" if note else " "
    return f"--backend cloud 的后端缺少一项资源：{resource_named_from_prefix(kind, name, prefix)}{noted}不存在。"


def unreadable_resource(kind: str, name: str, prefix: str, error: BaseException, *, note: str | None = None) -> str:
    """探测得到不存在之外的错误（拒绝访问、限流、网络）时的一句：带上原错误、说明读不到这项资源，不说成不存在。"""
    sep = " " if kind[:1].isascii() else ""
    noted = f"，{note}" if note else ""
    return (f"--backend cloud 读不到{sep}{kind} {name}（用 --prefix={prefix!r} 拼出{noted}）：{error}。"
            "请检查凭证、权限与 region 后重新执行。")


def table_probe_failure(kind: str, table: str, prefix: str, error: BaseException) -> str:
    """DescribeTable 得到 AWS 错误时的一句：`ResourceNotFoundException` 即表不存在，其余错误说读不到。"""
    if _aws_error_code(error) == "ResourceNotFoundException":
        return missing_resource(kind, table, prefix)
    return unreadable_resource(kind, table, prefix, error)


# 两张表在说明里的称呼
RUNS_TABLE_KIND = "运行状态表"
EVENTS_TABLE_KIND = "events 表"


def runs_table_probe_failure(table: str, prefix: str, error: BaseException) -> str:
    """列举之前核对 runs 表上的状态分组索引（`check_run_list_index` 的 DescribeTable）得到 AWS 错误时给使用方的一句（`list-runs` 与
    不给 run 标识的 `settle-runs` 同一句），与提交前检查探这张表时同一句。"""
    return table_probe_failure(RUNS_TABLE_KIND, table, prefix, error)


def build_cloud_run_list_store(*, table: str, region: str | None = None, profile: str | None = None,
                               ddb_table=None) -> RunStore:
    """`list-runs` 用的云端 RunStore：先过索引就绪检查，再装配只读的 DynamoDBRunStore（注入列举索引名）。

    只读命令，不注入 jobs 对象的存取、不起 S3 client（清单只读提交记录的头，不读整份运行定义与报告）；就绪检查在装配路径上、只在这里执行
    （ADR 0041 决策七）。调用次序约定：入口前端先比云端后端接口版本（`data_versions.compare_with_backend`）再调本函数。句柄可注入（测试用），
    未给则走 `_make_ddb_table` 钩子。异常：`RunListIndexUnavailable` 与 DescribeTable 的 AWS 异常原样上抛。
    """
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    if ddb_table is None:
        ddb_table = _make_ddb_table(table, region=region, profile=profile)
    check_run_list_index(ddb_table)
    return DynamoDBRunStore(ddb_table, list_index_name=_names.RUNS_STATUS_GROUP_GSI)


def read_resource(uri: str, *, s3=None, region: str | None = None, profile: str | None = None) -> bytes:
    """读一个 `ResourceUri` 的字节（`file://`、裸路径、`s3://`）——**前端层解引用产物 ref 的唯一入口**（ADR 0042 决策四）。

    许可边界（ADR 0027 的消费端规则按层收窄、见 0042 决策五）：本函数只提供「按 URI 取字节」这一能力，
    **该不该解引用由调用方按 ref 的 kind 判**——前端层只对 gherkai 自有 schema 的 ref（`kind == "evidence"`）
    解引用，引擎原生产物（report / trajectory / summary）仍只当链接；`model / wire / schedule / ReportStore`
    永不调本函数。

    两种引用都按 worker 的写法取回，不按 URI 拆分与解码（ADR 0024「事件的读法」条第 8 项）：按 URI 拆分时路径与对象键里 `#`、`?` 之后
    的部分被截掉、`%41` 被还原成 `A`，报告前缀为 `build#4` 或 `build?4` 时读的都是 `build` 下的键。`s3://` 去掉这个开头，第一个 `/`
    之前是桶名、之后原样是对象键（取法同 `jobs_object._parse_ref`），走 boto `get_object`；client 经与 `build_cloud_stores` 同一个
    `_make_s3_client` 钩子拿（测试可 monkeypatch）。**`s3` 参数优先**：调用方读多个对象时建一次复用，别逐次建 session。其余的交给
    report_store 的 `local_path_from_uri`（与报告链接的相对化共用一处，不写第三份），它认出本机文件即读那个路径。boto3 仍只惰性
    import（本机文件不用 boto3：local 路径不硬依赖 boto3、靠惰性导入，ADR 0037 决策 2c）。
    读不到/解不开一律抛（缺桶名或对象键、不是本机文件也不是 s3 引用时 ValueError，否则是底层 OSError/botocore 异常），best-effort
    由调用方裹 try 决定（0042 决策二）。
    """
    if uri.startswith("s3://"):
        bucket, _, key = uri[len("s3://"):].partition("/")
        if not bucket or not key:
            raise ValueError(f"s3 引用缺桶名或对象键：{uri}")
        if s3 is None:
            s3 = _make_s3_client(region=region, profile=profile)
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    from gherkai_core.adapters.report_store.local import local_path_from_uri

    path = local_path_from_uri(uri)
    if path is None:
        raise ValueError(f"既不是本机文件的绝对路径，也不是 s3 引用：{uri}")
    return path.read_bytes()


# ============================================================================
# Fargate 执行接线：云端后端的执行 adapter `FargateEngine` 只由推进器 Lambda 一侧的组合根经 `build_fargate_engines`
# 装配，命令行一侧只装配 SubprocessEngine（ADR 0033「组合根接线（非 IaC）」节「执行 adapter 按组合根分」条；ADR 0016
# 决策 A、决策 C）。下面几个 boto3 句柄钩子供命令行一侧的云端入口用（提交前检查、doctor、状态查询），抽出供测试
# monkeypatch（同 store 侧 _make_* 惯例）；import boto3 惰性收在钩子内。
# ============================================================================
def _make_ecs_client(*, region, profile):
    """boto3 ecs client（提交侧解析 worker variant、doctor 读 task-def 的 stopTimeout，都只读）。"""
    import boto3
    return boto3.session.Session(profile_name=profile, region_name=region).client("ecs")


def _make_ssm_client(*, region, profile):
    """boto3 ssm client（读后端 SSM 参数：数据版本参数、版本戳、worker variant 映射与默认指针、Device Farm 项目 ARN）。"""
    import boto3
    return boto3.session.Session(profile_name=profile, region_name=region).client("ssm")


def probe_aws_identity(*, region, profile) -> dict:
    """凭证可用性探针（查云端的 `gherkai doctor` 的 `aws.identity` 一行，ADR 0041 决策四；region 与 profile 已由 `check_aws_region` 核过）：
    STS GetCallerIdentity，返 {account, arn, region}。只读、零资源；异常原样抛给调用方翻成一句诊断。"""
    import boto3
    sts = boto3.session.Session(profile_name=profile, region_name=region).client("sts")
    ident = sts.get_caller_identity()
    return {"account": ident.get("Account"), "arn": ident.get("Arn"), "region": region}


def _make_lambda_client(*, region, profile):
    """boto3 lambda client（云端的两个处置入口读两个推进 Lambda 的配置、比对报告前缀，`check_advancer_report_prefix`；只读）。"""
    import boto3
    return boto3.session.Session(profile_name=profile, region_name=region).client("lambda")


def build_fargate_engines(
    *, run_id: str, cluster: str, events_table: str, bucket: str, report_dir: str,
    network_config: dict, worker_task_defs: Mapping[str, str], ecs, s3,
    region: str | None = None,
    extra_http_headers: dict[str, str] | None = None,
    session_warmup_url: str | None = None,
) -> dict[str, Engine]:
    """每引擎一个 FargateEngine（对称 build_engines 的 SubprocessEngine dict；core 引擎无关，ADR 0026）。

    调用方只有推进器 Lambda 一侧的组合根：云端后端只有 `submit`，起 worker task 的只有推进器，命令行一侧只装配
    `build_engines`（ADR 0016 决策 A、决策 C；ADR 0033「组合根接线（非 IaC）」节）。cluster、events 表名、桶、子网、
    安全组与 region 由调用方从 IaC 注入推进器的环境变量里读出（子网、安全组连同 assignPublicIp 组成 `network_config`）
    后交进来，本函数不读环境变量。
    boto3 句柄（`ecs` / `s3`）必给：由调用方建好注入、本函数不建（adapter 也不自建，ADR 0016），推进器据此把同一批
    句柄分给 store 与 engine。

    **`worker_task_defs`（引擎 → task-def **revision** ARN）必给、无缺省**（ADR 0038 不变量「运行时只用
    definition 里的显式 revision，永不用 family 取最新」）：传 family 名会让 ECS 取该 family 最新 ACTIVE
    revision——多 variant 下任何一次 `push-worker` 都会劫持正在运行的 run（中途换 step 集）。**故意不给缺省值**：
    缺省成 family 名就是把这条不变量做成「忘了传就静默破」，改成必给关键字 → 漏传即 `TypeError`，在装配点
    就报错。真值只有一条（在调用方，本函数只认 ARN）：definition 的 `RunMeta.worker_task_defs`（提交侧 preflight 解析后写入；
    云端推进器读到缺值按定义违约标 error、不回落默认指针，ADR 0037 决策 7）。
    映射里**没有的引擎装一个 `_UnavailableEngine` 空占位项**（一用即抛、点名该引擎）——本 run 没用到的引擎不该
    让装配失败，而真去起它时抛出的是带指引的异常、不是 `KeyError`。
    - run_id：拼 events PK（推进器按被推进的 run 注入，对称 store）。
    - region：推进器取部署所在区域（IaC 注入的 `REGION`），经 RunTask overrides 注入 worker；**profile 不传给
      FargateEngine**（正确的非对称，ADR 0016 决策 C）：容器用 task role。
    - job-in 落点为 (bucket, `<前缀><run_id>/jobs-in/`)，前缀是 report_dir 规范化后的值（`_normalize_prefix(report_dir)`）
      ——**jobs-in/ 非 jobs/**：jobs/ 是判定明细的存放处，job-in 的键与判定明细的键分开（理由见函数体里 job_s3 上方的注释）。
      artifact 上传落点为 (bucket, `<前缀><run_id>/`)——与 report 同前缀镜像 run 树。**artifact_s3 必注入**
      （云端后端唯一的上传落点注入点——local 的 `build_engines` 恒不注入）：否则 Fargate 容器盘停即销毁、引擎产物（trajectory/report）必丢（ADR 0029「cloud 注入不是可选」/0032）。
    """
    from gherkai_core.adapters.fargate_engine import FargateEngine

    pfx = _normalize_prefix(report_dir)
    # job-in 落点用独立前缀 **jobs-in/**，不放进 jobs/：jobs/ 是判定明细的存放处，键是 <run_id>/jobs/<保存的标识>.json；
    # job-in 是喂 worker 的输入，键按 scope_id 编码（FargateEngine 拼出 <run_id>/jobs-in/<quote(scope_id)>.json）。共用一个前缀时，
    # 恰好由 16 个小写十六进制字符组成的 @scope 值会与某次保存的标识落成同一个键、互相覆盖，翻看 jobs/ 的人也分不出输入与明细；
    # 分开前缀，两类键互不相交。桶的生命周期规则按对象 tag 只清理 job-in（ADR 0033「job-in S3 对象生命周期」条），不依赖前缀。
    job_s3 = (bucket, f"{pfx}{run_id}/jobs-in/")
    # 产物上传落点（ADR 0029）：prefix 为 <report_dir>/<run_id>/（run 树根，worker 拼产物相对路径；与 report 同前缀镜像
    # run 树）。**cloud 必注入**——否则容器盘停即销毁、产物必丢（ADR 0029「cloud 注入不是可选」）。
    artifact_s3 = (bucket, f"{pfx}{run_id}/")
    # SDK 产物落点 env（容器内路径）——**uploader 靠它算 run_dir/相对 key，缺它 no-op 报 file://、产物丢**（实际运行暴露）。
    # 容器内固定 run 根 /tmp/gherkai-run/<run_id>/，按引擎子目录（names.ARTIFACT_SUBDIR，对称 subprocess 侧）：
    # uploader 的 run_dir 取父级（即 <run 根>），S3 key 为 ARTIFACT_S3_PREFIX(<report_dir>/<run_id>/) + 相对路径 → 与 subprocess 镜像一致。
    container_run_root = f"/tmp/gherkai-run/{run_id}"
    sdk_env_by_engine = {  # 子目录名走 names.ARTIFACT_SUBDIR 单点（与 subprocess 侧同名，S3 key 才能镜像 run 树）
        "novaact": {"NOVA_LOGS_DIR": f"{container_run_root}/{_names.ARTIFACT_SUBDIR['novaact']}"},
        "midscene": {"MIDSCENE_RUN_DIR": f"{container_run_root}/{_names.ARTIFACT_SUBDIR['midscene']}"},
    }
    # 额外请求头（ADR 0035）：对称 build_engines 的 headers_env，经 FargateEngine extra_env 注 RunTask overrides。
    headers_env = (
        {"GHERKAI_EXTRA_HTTP_HEADERS": json.dumps(extra_http_headers, ensure_ascii=False)}
        if extra_http_headers else {}
    )
    if session_warmup_url:  # 会话预热地址随 definition 读回、经 RunTask overrides 进容器 env（ADR 0051 决策 13；0035 决策 5 明确不脱敏的一处）
        headers_env = {**headers_env, "GHERKAI_SESSION_WARMUP_URL": session_warmup_url}
    # 引擎特定 env（同 headers 走 extra_env 注 RunTask overrides）：Nova 的 act timeout **双端同源**
    # （ADR 0024 grace 硬约束）——容器不继承本地 env、RunTask overrides 逐条枚举，故云端后端必须显式注，
    # 否则 worker 落回自带字面量：operator 调 NOVA_ACT_TIMEOUT_S 改不动容器内的单 act 上界，
    # ADR 0032 明写的手动覆盖项（「要更长 act 就调这个 env」）在云端静默失效、local/cloud 行为分叉。
    # 值写错只让 Nova 引擎项变成一用即抛的占位项（同 build_engines）：不影响 Midscene，也不让装配本身抛异常。
    engine_env: dict[str, dict[str, str]] = {}
    nova_bad_timeout: ValueError | None = None
    try:
        engine_env["novaact"] = {"NOVA_ACT_TIMEOUT_S": str(nova_act_timeout_s())}
    except ValueError as bad:
        nova_bad_timeout = bad

    def _engine(engine: str) -> Engine:
        if engine == "novaact" and nova_bad_timeout is not None:
            return _UnavailableEngine(nova_bad_timeout)
        revision_arn = worker_task_defs.get(engine)
        if revision_arn is None:
            # 本 run 没解析该引擎的 worker revision（正常态：没用到它）——空占位项，真去起才抛（见 _UnavailableEngine）。
            return _UnavailableEngine(WorkerVariantError(
                f"引擎 {engine!r} 的 worker task-def revision 未随本 run 解析——提交时定死的任务定义里只解析了 "
                f"{sorted(worker_task_defs) or '（空）'} 这些引擎。若本 run 确实要运行该引擎，重新提交"
                f"（提交时会按本 run 用到的引擎逐个解析 variant）。",
                engine=engine))
        return FargateEngine(
            ecs_client=ecs, s3_client=s3,
            # 显式 revision ARN（ADR 0038 不变量）——**绝不传 family 名**。
            run_id=run_id, cluster=cluster, task_definition=revision_arn,
            network_config=network_config, job_s3=job_s3, events_table_name=events_table,
            container_name=_names.container_name(engine), artifact_s3=artifact_s3,
            sdk_artifact_dir_env=sdk_env_by_engine.get(engine, {}),
            extra_env={**headers_env, **engine_env.get(engine, {})},
            region=region,  # profile 不传（决策 C 非对称）
        )

    return {engine: _engine(engine) for engine in _names.ENGINES}


# ============================================================================
# 云端 Device Farm 项目参数（ADR 0051 决策 10）：提交侧与 doctor 读同一个函数
# ============================================================================

def read_device_farm_project(*, prefix: str, region=None, profile=None, ssm=None) -> str | None:
    """读云端 Device Farm 项目 ARN 的 SSM 参数（`ssm_path(prefix, DEVICE_FARM_PROJECT_KEY)`，deploy 找回或建立项目后写，ADR 0051 决策 10）。

    `ParameterNotFound` → None：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此，ADR 0051 决策 10），调用方
    翻成「部署未启用设备支持」以退出码 2 结束（ADR 0048 决策 3）；其余 botocore 异常照抛、由入口前端归到自己的退出码层。读到的值原样返回、不去空白（`_ssm_get`），
    用它之前经 `check_device_farm_project` 核。ssm client 可注入（测试）。
    """
    if ssm is None:
        ssm = _make_ssm_client(region=region, profile=profile)
    return _ssm_get(ssm, _names.ssm_path(prefix, _names.DEVICE_FARM_PROJECT_KEY))


class DeviceFarmProjectInvalid(ValueError):
    """后端的 Device Farm 项目参数读到的值不是合法的项目 ARN（`check_device_farm_project` 抛出）。

    stack 只写校验过的值，这种值只会因手工改动出现。消息是给使用方看的一句事实：点名参数路径、写明读到的值与应有的形态；怎么办由
    调用方接在后面：部署命令给出查回项目 ARN 的命令，提交与 doctor 请部署方重新运行部署命令、照它给出的办法处理。
    """

    def __init__(self, path: str, error: ValueError) -> None:
        super().__init__(f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 {path}）：{error}")
        self.path = path


def check_device_farm_project(prefix: str, value: str) -> str:
    """`read_device_farm_project` 读到的原值在使用之前的校验：整串经 `names.validate_device_farm_project_arn` 核（带首尾空白或只含
    空白的值都不合格），合格原样返回，否则抛 `DeviceFarmProjectInvalid`。

    云端提交填设备请求、doctor 列举会话与部署命令沿用记录之前都经这里，同一个值在这几处判定相同、说明的事实部分也是同一句。
    """
    try:
        return _names.validate_device_farm_project_arn(value)
    except ValueError as e:
        raise DeviceFarmProjectInvalid(_names.ssm_path(prefix, _names.DEVICE_FARM_PROJECT_KEY), e) from e


# ============================================================================
# worker variant 解析（ADR 0038）：variant 名 → 各引擎的 task-def **revision** ARN。
# **住产品本体、不住入口前端**：提交侧 preflight（严格拦下、退出码 2 并打印）与 doctor 的默认 variant 标注读的是同一批 SSM
# 参数、同一套 miss 判据——各写一遍必漂，判据与说明只在这一处维护（同 names 抽包的理由）。推进器不读 SSM：definition 缺
# worker_task_defs 按定义违约标 error、不解析默认指针（ADR 0038「读侧不留兼容路径」）。
# ============================================================================


@dataclass(frozen=True)
class WorkerResolution:
    """一个引擎的 worker variant 解析结果（ADR 0038「运行时与 preflight」）。

    `revision_arn` 是**唯一进 RunTask 的字段**（不变量：显式 revision、永不 family）；`digest` 是解析途中顺带取回的事实，
    不进 RunTask，供 preflight 打印「这次运行的到底是哪份镜像」——「用的是哪份可见、可查」是本 ADR 要解的
    问题之一，故一起带回来、不让调用方二次读 SSM。`worker_protocol_version`、`capabilities` 与 `pushed_at` 取自同一次读到的
    对应关系记录（`WorkerVariantRecord`），供提交与 doctor 比镜像的协议版本、核对能力，并在说明里写这个镜像推送于何时：
    `capabilities` 是记录里的原样，解读之前由解读方按自己的契约再校验（`capability_violations`）。（SSM 记录里的 `template_arn`
    不带回：解析侧无消费者，「从哪个模板派生」由 `gherkai deploy list-workers` 从 SSM/血缘 tags 直读展示。）
    """

    engine: str
    variant: str
    revision_arn: str
    digest: str
    worker_protocol_version: int
    capabilities: Mapping
    pushed_at: str | None


@dataclass(frozen=True)
class WorkerVariantRecord:
    """一条读得懂的对应关系记录 `worker-variant/<engine>/<variant>`（判据见 `parse_worker_variant_record`）。

    `data` 是读到的整个 JSON 对象，含不认识的键：重派生在它上面只换 `template_arn` 与 `revision_arn` 再写回（ADR 0038「SSM 参数与
    命名真源」节「对应关系记录的读写」段：写的一方先读、再改、再写）。其余字段取自它：`template_arn` 照原样（只与当前模板比较、不进
    任何请求，不是字符串的非空值也照原样带着）；`capabilities` 照原样，解读之前由解读方按自己的契约再校验；`pushed_at` 是字符串时
    照原样，否则为 None（它只用于显示，不使记录读不懂）。"""

    data: Mapping
    template_arn: object
    revision_arn: str
    digest: str
    pushed_at: str | None
    worker_protocol_version: int
    capabilities: Mapping


@dataclass(frozen=True)
class PushedAt:
    """对应关系记录里记下的推送时刻在人读输出里的样子（`read_pushed_at` 给出）。`local` 为真时 `text` 是换算到本机时区的时刻
    （`textui.local_time_text` 的写法，如 `2026-09-29 15:09:14`）；为假时 `text` 是记录里的原串，没有换算，其中的控制字符与不显示的
    格式字符（Unicode 类别 Cc、Cf）写成转义（`_visible`）。"""

    text: str
    local: bool


def read_pushed_at(recorded: str | None) -> PushedAt | None:
    """对应关系记录里的推送时刻 → 人读的样子；没有记下时为 None。

    list-workers 的推送时间一列（`pushed_at_label`）与云端提交、doctor 说明里推送时刻的那一段（`data_versions.variant_image_mismatch`）
    都按这里分成三种，同一条记录在各出口落在同一种（ADR 0037 决策 7「说明的要点」表「提交：镜像的协议版本不同」一行：时刻的写法与
    list-workers 的推送时间一列相同）：
    - 没有记下：记录里没有这个键、为 null 或不是字符串（解析给 None，见 `parse_worker_variant_record`），空串或只含空白；
    - 带时区的时刻：换算到本机时区（`textui.local_time_text`，人读输出里的时刻都是这一种写法），同一台机器上的读者拿说明里的时刻
      在表里对得上是哪一次推送；
    - 别的串（不带时区、不是时刻，或换算到本机时区之后越出可表示的范围）：原样给出、不换算，不抛。推送写下的时刻出自带时区的时钟，
      这样的串不是推送写的，读的一方只陈述记录里写的是什么。"""
    if recorded is None or not recorded.strip():
        return None
    from gherkai_core.serialize import instant_from_iso
    from gherkai_runtime.textui import local_time_text

    try:
        text = local_time_text(instant_from_iso(recorded))
    except ValueError:
        text = None
    return PushedAt(text=_visible(recorded), local=False) if text is None else PushedAt(text=text, local=True)


def pushed_at_label(recorded: str | None) -> str:
    """list-workers 推送时间一列的一格：没有记下写 `-`，其余是 `read_pushed_at` 给出的写法。机读形态（`--json`）不经这里，它的
    `pushed_at` 取自 `gherkai_deploy_aws.workers.ImageMapping`。"""
    pushed = read_pushed_at(recorded)
    return "-" if pushed is None else pushed.text


def parse_worker_variant_record(raw: str, *, prefix: str, engine: str) -> WorkerVariantRecord | None:
    """对应关系记录的原值 → `WorkerVariantRecord`；读不懂时为 None（不抛：一条坏参数不该让列出或清理整个失败）。

    读得懂的判据只在这一处，提交时的解析、doctor、推送时的查重、重派生与 list-workers 都经这里（ADR 0038「SSM 参数与命名真源」节
    「对应关系记录的读写」段）。读不懂的情形：不是 JSON 对象（文本与能力标注同一种读法，经 `wire.read_record_json`：有 NaN 一类字面量、
    超出双精度浮点数范围的数字、不成对的代理项或超出可读范围的整数的，同样读不懂）；`revision_arn` 不是这个引擎 family
    （`names.task_def_name(prefix, engine)`）的完整任务定义 revision ARN（形态判断与描述 revision 时同一处，`_task_def_family_of`；只写 `<family>:<编号>` 或裸的
    family 名的，交给 ECS 时会被解析成那个编号或这个 family 最新的 ACTIVE revision，不是这条记录登记的那一个）；`digest` 不是非空
    字符串（它拼进镜像引用与血缘 tag）；`template_arn` 缺席或为空（空串、空数组、空对象、false、0、null）；`worker_protocol_version`
    缺席或不是正整数（布尔值不算）；`capabilities` 缺席或不是 JSON 对象。不认识的键忽略。读数之外的核对（revision 是否仍为 ACTIVE、
    镜像是否还在、协议版本与谁比、能力对象合不合约定）由各调用方各自做。清理对账不经这里：它只看取不取得到 `revision_arn` 这个非空
    字符串，读不懂的记录也算引用（宁滞留不早删）。"""
    try:
        data = read_record_json(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    revision_arn, digest = data.get("revision_arn"), data.get("digest")
    if not isinstance(revision_arn, str) or _task_def_family_of(revision_arn) != _names.task_def_name(prefix, engine):
        return None
    if not isinstance(digest, str) or not digest:
        return None
    if not data.get("template_arn"):
        return None
    version = data.get("worker_protocol_version")
    if type(version) is not int or version < 1:
        return None
    capabilities = data.get("capabilities")
    if not isinstance(capabilities, dict):
        return None
    pushed_at = data.get("pushed_at")
    return WorkerVariantRecord(data=data, template_arn=data["template_arn"], revision_arn=revision_arn, digest=digest,
                               pushed_at=pushed_at if isinstance(pushed_at, str) else None,
                               worker_protocol_version=version, capabilities=capabilities)


@dataclass(frozen=True)
class RecordCapabilityLabels:
    """对应关系记录里能力对象的人读呈现（`gherkai deploy list-workers` 的能力各列）：支持的测试目标、是否支持会话预热。"""

    targets: str
    session_warmup: str


def record_capability_labels(worker_protocol_version: int, capabilities: Mapping, *,
                             engine: str) -> RecordCapabilityLabels | None:
    """一条读得懂的对应关系记录里的协议版本与能力对象 → 人读呈现；不解读时为 None，调用方在能力各列显示 `-`。

    解读的前提（ADR 0038「概念模型」节下「镜像标注」段「读出」）：记录里的协议版本与本命令行工具的相同，能力对象的格式归它；相同时
    再按本方的契约校验（`capability_violations`，与本机读能力自述同一处，engine 是记录所在的引擎），有不合项同样不解读。协议版本不同
    的不校验：本方的契约不适用于别的协议版本的能力对象。会话预热支持键缺席即不支持（ADR 0049 决策 1）。"""
    if worker_protocol_version != WORKER_PROTOCOL_VERSION or capability_violations(capabilities, engine=engine):
        return None
    warmup = "支持" if capabilities.get(SESSION_WARMUP_KEY, False) else "不支持"
    return RecordCapabilityLabels(
        targets=targets_label(worker_targets(capabilities), with_requires=False, with_session_limit=True),
        session_warmup=warmup)


class WorkerVariantError(Exception):
    """worker variant 解析失败（ADR 0038）——**消息本身即给使用方看的整句**（含修复动作），调用点直接打印后以退出码 2 结束。

    `engine` / `variant` 供调用点做分组/结构化展示（如「哪个引擎缺」）；两者都可能是 None——默认指针本身缺失
    时还没轮到任何引擎、也没有 variant 名可言。
    **绝不在任何 miss 分支回落**（默认指针 / family 最新 ACTIVE / 模板 revision 都不回落，见 ADR 0038 被拒方案）：
    回落是静默换 step 集，与「不判 steps 内容、用哪份由使用方声明」这条直接矛盾。
    """

    def __init__(self, message: str, *, engine: str | None = None, variant: str | None = None) -> None:
        super().__init__(message)
        self.engine = engine
        self.variant = variant


def _make_ecr_client(*, region, profile):
    """boto3 ecr client（按 digest `describe_images` 核镜像还在，ADR 0038 preflight「存在性」一项）。"""
    import boto3
    return boto3.session.Session(profile_name=profile, region_name=region).client("ecr")


def _aws_error_code(e: BaseException) -> str | None:
    """botocore `ClientError` 的错误码（`e.response["Error"]["Code"]`）；不是 ClientError（含 `BotoCoreError`）或取不到 → None。

    各读侧据它给读失败分流：表明资源不在的错误（ECS 的 revision 改按本次未确认可用判定，见
    `describe_revision_or_none_if_unlisted`）翻成带指引的 miss，凭证 / 权限 / 网络等其余错误原样冒泡给入口前端。
    """
    err = getattr(e, "response", None)
    return (err or {}).get("Error", {}).get("Code") if isinstance(err, dict) else None


def describe_revision_or_none_if_unlisted(ecs, revision_arn: str, **kwargs) -> dict | None:
    """`DescribeTaskDefinition` 的完整响应；描述返回 `ClientException` 且本次 ACTIVE 列举未发现该 ARN 时返回 None
    （ADR 0038「缺失的判定口径」）。

    描述失败时按错误码分流，不解析报错文本。本实现仅在描述返回 `ClientException` 时列举核对：这个错误码泛指请求本身
    有问题（ECS 的说明里也包括调用方对动作或资源没有权限），单凭它分不出「资源不在」与其它客户端错误。从未注册过
    的 revision 在真实 ECS 上返回这个错误码；真实账户的一次观察中，发起删除后仍能描述该 revision，
    返回状态为 `DELETE_IN_PROGRESS`，由调用方按状态判为不可用，不经过这里的列举（ADR 0038 实测项 11）；它最终消失之后
    描述返回这个错误码，与从未注册过的相同。
    若返回其他错误，则原样抛出，该次调用不会修复这条映射（推送与重派生不会注册新的 revision 替换它）。核对时列出它所在 family 的 ACTIVE revision：列举
    成功且其中没有这个 ARN 即返回 None，调用方按本次未确认可用处理。返回 None 不证明 revision 已被注销或删除：刚注册的 revision 可能尚未出现在列举结果里，这时推送与
    重派生可能额外注册一个 revision，提交侧可能暂时拒绝提交。列举成功且其中有它，说明描述失败另有原因，原错误原样
    抛出；列举本身失败，抛出列举的错误。其余错误（访问被拒、限流、服务端错误、网络错误，以及不是 botocore 的异常）
    含义明确，原样抛出、不发列举请求：列举只在确有歧义时发生，描述被拒时调用方看到的是缺描述权限，不会被随后一次
    列举的结果盖住。`revision_arn` 不是完整的任务定义 revision ARN 时同样原样抛出原错误、不列举。描述成功时不判状态，
    由调用方读 `status`。
    提交侧的 variant 解析与 push-worker、重派生的跳过判据和注册之后的再读共用这一个判据（`kwargs` 原样转给描述请求，
    如 `include=["TAGS"]`）。列举需要 `ecs:ListTaskDefinitions`，只在描述报 `ClientException` 时才发出。这个动作与
    `ecs:DescribeTaskDefinition` 都不支持资源级权限，`Resource` 必须为 `"*"`；仍可使用适用的 IAM 全局条件键，例如
    `aws:RequestedRegion`。IAM 条件无法表达「描述报这个错误码之后才列举」，这一限定因此由这里的代码控制。
    """
    try:
        return ecs.describe_task_definition(taskDefinition=revision_arn, **kwargs)
    except Exception as exc:
        if _aws_error_code(exc) != "ClientException":
            raise
        family = _task_def_family_of(revision_arn)
        if family is None or _listed_as_active(ecs, family, revision_arn):
            raise
        return None


# 完整的任务定义 revision ARN：`arn:<分区>:ecs:<区域>:<账号>:task-definition/<family>:<编号>`。family 的字符集按 ECS 的
# 命名规则（字母、数字、连字符、下划线）。
_TASK_DEF_REVISION_ARN = re.compile(
    r"arn:[a-z][a-z0-9-]*:ecs:[a-z0-9-]+:\d+:task-definition/(?P<family>[A-Za-z0-9_-]+):\d+")


def _task_def_family_of(revision_arn: str) -> str | None:
    """完整的任务定义 revision ARN → family；整串不符合这一形态（只有后缀像、前面残缺的也算）→ None。"""
    m = _TASK_DEF_REVISION_ARN.fullmatch(revision_arn)
    return m.group("family") if m else None


def _listed_as_active(ecs, family: str, revision_arn: str) -> bool:
    """`ListTaskDefinitions(familyPrefix=family, status=ACTIVE)` 翻页读完，`revision_arn` 在其中吗？

    `familyPrefix` 是前缀匹配，按完整 ARN 逐字比较即可排除同前缀的其它 family。列举失败原样抛出。
    """
    return revision_arn in _active_revision_arns(ecs, family)


def _active_revision_arns(ecs, family: str):
    """`ListTaskDefinitions(familyPrefix=family, status=ACTIVE)` 逐页给出的 revision ARN（`familyPrefix` 是前缀匹配，同前缀的其它
    family 的 revision 也在其中，由调用方按 ARN 排除）。按需翻页：调用方找到要的那一个即停止迭代，后面的页不再请求。列举失败原样抛出。"""
    token = None
    while True:
        kwargs = {"familyPrefix": family, "status": "ACTIVE"}
        if token:
            kwargs["nextToken"] = token
        resp = ecs.list_task_definitions(**kwargs)
        yield from resp.get("taskDefinitionArns") or []
        token = resp.get("nextToken")
        if not token:
            return


def _ssm_get(ssm, path: str) -> str | None:
    """读一个 SSM String 参数 → 读到的原值；**`ParameterNotFound` → None，其余异常照抛**。

    把「参数不在」与「凭证/权限/网络坏了」分开：前者是 ADR 0038 各 miss 分支要翻成带指引提示的正常态（Device Farm 项目参数的
    缺失同样，`read_device_farm_project`），后者该原样冒泡给入口前端归到自己的退出码层。
    值不去空白，也不把任何读到的值当作参数不存在：只有 `ParameterNotFound` 是不存在，读到什么由调用方按什么判（同数据版本参数的
    读法，ADR 0037 决策 7「后端的三个值怎样读」）。
    """
    try:
        resp = ssm.get_parameter(Name=path)
    except Exception as e:
        if _aws_error_code(e) == "ParameterNotFound":
            return None
        raise
    return resp["Parameter"]["Value"]


def read_worker_default(*, prefix: str, region=None, profile=None, ssm=None) -> str | None:
    """读部署级默认 variant 指针（SSM `worker-default`，ADR 0038）。缺失 → None（调用方决定怎么报）；读到的值原样返回、不去空白，
    当作 variant 名之前整串经 `check_worker_default` 核。

    单独公开是因为有两个消费者：`resolve_worker_variant` 的 variant 缺省取值与 doctor 的默认 variant 标注。
    """
    if ssm is None:
        ssm = _make_ssm_client(region=region, profile=profile)
    return _ssm_get(ssm, _names.ssm_path(prefix, _names.WORKER_DEFAULT_KEY))


class WorkerDefaultInvalid(ValueError):
    """后端的默认指针读到的值不能用作 variant 名（`check_worker_default` 抛出）。

    消息是给使用方看的事实：点名参数路径、读到的值与应有的形态（variant 名校验的原句），以及这个参数由谁写入（写者照 ADR 0038「SSM
    参数与命名真源」节的参数表）；怎么办由调用方接在后面。写者只写校验过的值，这种值只会因手工改动出现，所以不给「重新部署」一类照做
    未必成立的出路（同节「各参数的读法」段）。
    """

    def __init__(self, path: str, error: ValueError) -> None:
        super().__init__(f"后端的默认 worker variant 指针（SSM {path}）读到的值不能用作 variant 名。{error}"
                         "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。")
        self.path = path


def check_worker_default(prefix: str, value: str) -> str:
    """默认指针读到的原值在当作 variant 名之前的校验：整串经 `names.validate_variant` 核（不去空白），合格原样返回，否则抛
    `WorkerDefaultInvalid`。

    提交时的解析（`resolve_worker_variant`）、doctor 的默认 variant 一行、部署第 3 步与 `list-workers` 的表头都经这里（ADR 0038「各参数的
    读法」段：这四处各核一次）：同一个值在这几处判定相同，说明的事实部分也是同一句。
    """
    try:
        return _names.validate_variant(value)
    except ValueError as e:
        raise WorkerDefaultInvalid(_names.ssm_path(prefix, _names.WORKER_DEFAULT_KEY), e) from e


def _no_default_pointer_error(prefix: str, region: str | None, profile: str | None) -> WorkerVariantError:
    """默认指针缺失时的说明。请部署方执行的 `gherkai deploy` 带这次解析出的前缀、region 与 profile，以及与这套云端后端对应的部署
    provider 名（`deploy_command`，ADR 0041 决策六「照抄的部署命令」一条）。"""
    deploy = deploy_command(rest="…", provider=_names.CLOUD_DEPLOY_PROVIDER, prefix=prefix, region=region, profile=profile)
    return WorkerVariantError(
        f"后端没有 worker 默认 variant 指针（SSM {_names.ssm_path(prefix, _names.WORKER_DEFAULT_KEY)}）——"
        f"这个部署还没走过 worker 镜像交付的初始化。请部署方运行一次 `{deploy}`"
        f"（会把基础镜像同步成 `base` 并把默认指针初始化为它），或提交时用 `--worker-variant <名>` 显式指定。"
    )


def _read_worker_variant_record(ssm, *, prefix: str, engine: str, variant: str) -> WorkerVariantRecord | None:
    """点读对应关系记录 `worker-variant/<engine>/<variant>`：参数不在或读不懂（`parse_worker_variant_record`）都是 None，提交时两者
    同样按这个引擎没有可用的镜像处理、给同一句说明（ADR 0038「运行时与 preflight」节存在性一项）。读不懂的值不交给 ECS 与 ECR 的请求：
    不是字符串时请求在发出之前的参数校验处失败，那条错误不点名这条记录，入口前端还会把它当作凭证或权限问题报出。"""
    raw = _ssm_get(ssm, _names.ssm_path(prefix, _names.worker_variant_key(engine, variant)))
    if raw is None:
        return None
    return parse_worker_variant_record(raw, prefix=prefix, engine=engine)


def _variant_miss_message(*, prefix: str, region: str | None, profile: str | None, engine: str, variant: str) -> str:
    """存在性一项任一环缺失时的整句说明（ADR 0038「运行时与 preflight」节存在性一项；写法见 ADR 0037 决策 7「说明的要点」表
    「提交：变体缺失」一行）：几种缺失是同一句，点名这条记录的参数路径，给出推送与改用另一个已推送的变体两条出路。推送的命令带与这套
    云端后端对应的部署 provider 名与这次解析出的前缀、region 与 profile（`deploy_command`，ADR 0041 决策六「照抄的部署命令」一条），
    前缀与参数路径里的同一个；引擎与变体填这次的值，镜像留作占位，照抄之后只差镜像一项。

    不点名 `base`（没有读它的记录），不按发行版本分叉，不是数据版本不合、末尾不加固定话。"""
    path = _names.ssm_path(prefix, _names.worker_variant_key(engine, variant))
    push = deploy_command("push-worker", f"<镜像> --engine {engine} --variant {variant}", provider=_names.CLOUD_DEPLOY_PROVIDER,
                          prefix=prefix, region=region, profile=profile)
    return (f"没有读到变体 {variant} 在 {engine} 上的有效登记（{path}）。"
            f"请部署方用 {push} 推送这个变体，或改用另一个已推送的变体提交。")


def resolve_worker_variant(
    *, prefix: str, variant: str | None, engines: Iterable[str],
    region=None, profile=None, ssm=None, ecs=None, ecr=None,
) -> dict[str, WorkerResolution]:
    """把 variant 名解析成**本 run 用到的每个引擎**的 revision ARN（ADR 0038「运行时与 preflight」）。

    提交侧 preflight 的正门：解析成功 → 调用方把结果写进 definition（`RunMeta.worker_variant` /
    `worker_task_defs`）；任一环 miss → 抛 `WorkerVariantError`（调用点退出码为 2）、**绝不回落默认/family/模板**。

    三环校验，全是存在性与一致性、**不判 steps 内容**（越权替使用方判断，见 ADR 0038 被拒方案）：
    ① SSM `worker-variant/<engine>/<variant>` 有对应关系记录、且读得懂（`parse_worker_variant_record`）；② 其 `revision_arn` 经 `DescribeTaskDefinition` 仍
    `ACTIVE`（退休清理可能已把它注销）；③ 其 `digest` 经 ECR `describe_images` 仍在（有人手工删过镜像 → RunTask 会拖到
    Fargate 启动期才报 `manifest unknown`）。任一环缺都是同一句说明（`_variant_miss_message`）。

    **只按 `engines` 判**（即本 run 实际用到的引擎），对齐既有 task-def preflight 的判据「不探全注册表——
    没用到的引擎不该拦」：单引擎团队不必为另一个引擎凭空推镜像。
    `variant=None` → 取部署级默认指针（缺失即抛，提示运行 `gherkai deploy`）。variant 名经 `names.validate_variant`
    核过（不合即抛 `ValueError`，与推送方同一处）：显式给的名字在建任何 AWS client 之前核，它是不读 AWS 的入参校验；默认指针
    读到的原值整串经 `check_worker_default` 交给它核，不去空白，不合即抛它的子类 `WorkerDefaultInvalid`。记录键由
    `names.worker_variant_key` 拼；两者都不带发行版本，从源码直接执行、取不到本机发行版本时照常解析（ADR 0038「概念模型」节）。
    **AWS 读失败按以下规则分流；其中 ECS 的「本次未确认可用」不等于确认资源不存在**。算 miss 的：SSM
    `ParameterNotFound`（见 `_ssm_get`）、ECS 描述报 `ClientException` 且本次列举该 family 的 ACTIVE revision 未发现它
    （见 `describe_revision_or_none_if_unlisted`；这个错误码分不出资源不在与其它客户端错误，故只在它出现时列举核对，
    描述的其余错误不列举、原样抛出；未列出按本次未确认可用处理，不证明已被注销或
    删除，刚注册、尚未出现在列举结果里的 revision 也会在这里暂时被拒）、ECR `ImageNotFoundException` /
    `RepositoryNotFoundException`。权限不足、限流、网络等其余 botocore 异常原样抛，由入口前端按「凭证 / region / 权限」
    诊断——翻成 miss 会把缺只读权限（ADR 0038 提交者的 `ecr:DescribeImages` / `ecs:DescribeTaskDefinition` /
    `ecs:ListTaskDefinitions`）的提交者引去重推镜像、原地绕圈。
    句柄可注入（测试/复用同一 session）；未注入则惰性建。`prefix`、`region` 与 `profile` 是调用方解析之后的值，缺失时说明里请部署方
    执行的部署命令带的也是它们。
    """
    if variant is None:
        if ssm is None:
            ssm = _make_ssm_client(region=region, profile=profile)
        variant = read_worker_default(prefix=prefix, ssm=ssm)
        if variant is None:
            raise _no_default_pointer_error(prefix, region, profile)
        check_worker_default(prefix, variant)  # 不合即抛 WorkerDefaultInvalid（点名参数与写者）
    else:
        _names.validate_variant(variant)  # 非法 variant 名在此抛 ValueError（与推送方同一处校验）
    if ssm is None:
        ssm = _make_ssm_client(region=region, profile=profile)
    if ecs is None:
        ecs = _make_ecs_client(region=region, profile=profile)
    if ecr is None:
        ecr = _make_ecr_client(region=region, profile=profile)

    def _miss(engine: str) -> WorkerVariantError:
        return WorkerVariantError(_variant_miss_message(prefix=prefix, region=region, profile=profile, engine=engine,
                                                        variant=variant),
                                  engine=engine, variant=variant)

    out: dict[str, WorkerResolution] = {}
    for engine in sorted(set(engines)):
        rec = _read_worker_variant_record(ssm, prefix=prefix, engine=engine, variant=variant)
        if rec is None:
            raise _miss(engine)
        revision_arn, digest = rec.revision_arn, rec.digest
        # 描述返回 ClientException 且本次 ACTIVE 列举未发现它才返回 None（未确认可用），其余读失败原样抛
        td = describe_revision_or_none_if_unlisted(ecs, revision_arn)
        if td is None:
            raise _miss(engine)
        if (td.get("taskDefinition", {}).get("status") or "").upper() != "ACTIVE":
            raise _miss(engine)
        repo = _names.ecr_repo_name(prefix, engine)
        try:
            resp = ecr.describe_images(repositoryName=repo, imageIds=[{"imageDigest": digest}])
        except Exception as e:
            if _aws_error_code(e) in ("ImageNotFoundException", "RepositoryNotFoundException"):  # 只有镜像 / 仓库不在算 miss
                raise _miss(engine) from e
            raise
        if not resp.get("imageDetails"):
            raise _miss(engine)
        out[engine] = WorkerResolution(engine=engine, variant=variant, revision_arn=revision_arn, digest=digest,
                                       worker_protocol_version=rec.worker_protocol_version,
                                       capabilities=rec.capabilities, pushed_at=rec.pushed_at)
    return out


@dataclass(frozen=True)
class VariantImageCheck:
    """所选变体在一个引擎上的镜像能不能用的那一次判断（ADR 0038「运行时与 preflight」协议版本与能力两项）。云端提交与 doctor 的默认
    变体逐引擎行用同一个判断（ADR 0037 决策 7「各入口比什么」的 doctor 一段云端一条），由 `check_variant_image` 给出。

    先比记录里的 worker 协议版本与后端的（`backend_protocol_version`，取自命令开头那一次读到的数据版本参数）：不同时不解读能力对象，
    `violations` 为空（能力对象的格式归协议版本，0038「概念模型」节下「镜像标注」段「读出」）。相同之后按命令行工具自己的契约校验记录里的
    能力对象，与本机读能力自述是同一处校验（`capability_violations`，身份位 `engine` 须是这条记录所在的引擎），`violations` 是全部不合项。
    两项都过才可用。拿这次的 job 与命令行选项对照能力（测试目标、会话上限、会话预热）是提交一侧另做的一步，不在这里：doctor 没有这次的
    job 与选项。"""

    resolution: WorkerResolution
    backend_protocol_version: int
    violations: tuple[CapabilityViolation, ...] = ()

    @property
    def protocol_matches(self) -> bool:
        return self.resolution.worker_protocol_version == self.backend_protocol_version

    @property
    def usable(self) -> bool:
        return self.protocol_matches and not self.violations

    def capability_reason(self, *, prefix: str, cli_version: str | None) -> str:
        """能力对象不合约定时的原因（ADR 0037 决策 7「说明的要点」表「提交：记录里的能力对象不合约定」一行，不含句号与之后说命令怎样
        结束的部分）：点名这个变体在这个引擎上的对应关系记录与它的参数路径，写出命令行工具的发行版本与它的 worker 协议版本，列出全部
        不合项。不是数据版本不合，调用方不加固定话。`cli_version` 是命令行工具自己的发行版本，取不到为 None（写「未知」）。"""
        r = self.resolution
        path = _names.ssm_path(prefix, _names.worker_variant_key(r.engine, r.variant))
        return (f"变体 {r.variant} 在 {r.engine} 上的对应关系记录（{path}）里的能力不合本机 "
                f"{gherkai_release(cli_version, '的 worker 协议版本')} {WORKER_PROTOCOL_VERSION} 的约定："
                f"{'；'.join(v.describe() for v in self.violations)}")


def check_variant_image(resolution: WorkerResolution, *, backend_protocol_version: int) -> VariantImageCheck:
    """判所选变体在 `resolution.engine` 上的镜像能不能用（见 `VariantImageCheck`）。纯函数，不读 AWS：记录是变体解析那一次读到的，
    后端的协议版本是命令开头那一次读到的。"""
    if resolution.worker_protocol_version != backend_protocol_version:
        return VariantImageCheck(resolution, backend_protocol_version)
    return VariantImageCheck(resolution, backend_protocol_version,
                             tuple(capability_violations(resolution.capabilities, engine=resolution.engine)))


def _worker_container_stop_timeout(task_def: Mapping, engine: str) -> int | None:
    """从 DescribeTaskDefinition 响应的 `taskDefinition` 里取该引擎 worker container 的 `stopTimeout`（秒）。

    container 按 `names.container_name(engine)` 认（与 IaC 同源，不取碰巧第一个 container 的值）；该 container 没设
    stopTimeout（ECS 允许不设、语义回落平台默认）、值不是数值，或 task-def 里找不到它 → None，不猜值。
    调用方是 doctor 的比对（`read_task_def_stop_timeout`）。
    """
    want = _names.container_name(engine)
    for c in task_def.get("containerDefinitions") or []:
        if c.get("name") == want:
            raw = c.get("stopTimeout")
            return int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
    return None


def read_task_def_stop_timeout(revision_arn: str, *, engine: str, region=None, profile=None, ecs=None) -> int | None:
    """读某 task-def revision 上 worker container 的 `stopTimeout`（秒），它就是**云端后端真实的停止宽限**。

    只读、单次 `DescribeTaskDefinition`。调用方是 `doctor --backend cloud`：拿它跟本机 worker 自报的
    grace 下限比对——云端停止 worker 只经推进器发的 `StopTask`，没有运行期 grace 参数，宽限由这个 task-def 期常量决定
    （部署方经 `gherkai deploy --stop-timeout` 设置、Fargate 硬上限 120s，ADR 0032 真容器校准结论 3/4）。
    故它是「下限满足不满足」这问题在 cloud 侧的对照值，与 subprocess 侧的运行期 grace 不是同一个量。
    container 的认法与「没设或找不到即 None（调用方按「比不了」处置，不猜值）」见 `_worker_container_stop_timeout`。
    botocore 异常原样抛给调用方翻成一句诊断（doctor 的既有惯例）。
    """
    if ecs is None:
        ecs = _make_ecs_client(region=region, profile=profile)
    td = ecs.describe_task_definition(taskDefinition=revision_arn).get("taskDefinition", {})
    return _worker_container_stop_timeout(td, engine)


# Fargate 平台对 stopTimeout 的上限（秒）。与 deploy_aws 里的同名常量同值，但 runtime 不依赖 deploy_aws、不跨包 import。
# 用途：`deadline.CLOUD_PER_JOB_TAIL_S` 的停止宽限一段。
FARGATE_STOP_TIMEOUT_MAX_S = 120


def preflight_cloud_resources(
    *, prefix: str, runs_table: str, events_table: str, cluster: str,
    task_defs: list[str] | None = None, lambda_fns: list[str] | None = None,
    report_dir: str | None = None, declared_max_concurrency: int | None = None, on_warn=None,
    region=None, profile=None, ecs=None, ddb=None, lam=None,
) -> str | None:
    """fail-fast 探 cloud 资源存在性（ADR 0033 preflight 节）——用已解析 prefix 拼出的名去探，探测不过返回一句**点名 prefix** 的说明
    （调用方据此以退出码 2 结束），全在返回 None。别运行到一半才因资源缺失而失败。调用方先比云端后端接口版本（`data_versions`）：
    这个前缀下没有部署后端在那一步报出，这里不再断定原因。

    云端后端只有 `submit`，它建 run、交后端推进，故 runs 表 + events 表 + cluster + `task_defs`（本 run 用到引擎的 task-def）恒探，
    `runs_table` 必给（ADR 0033「preflight fail-fast」节「preflight 探哪些资源」条）；`lambda_fns` 是事件驱动链三 Lambda
    （kicker/reconciler/exit-observer），任一缺则提交成功而 run 不按正常的链推进，挡在提交前。调用方是 `submit` 与 `doctor`，两者都传
    `lambda_fns`。句柄可注入（测试）；未注入惰性建。探法全只读：DDB DescribeTable、ECS DescribeClusters/DescribeTaskDefinition（描述
    报 `ClientException` 时另有一次 ListTaskDefinitions，见 `_task_def_probe_failure`）、Lambda GetFunction。
    **不探测产物桶**（同一条）：普通桶的 HeadBucket 要的授权动作是 `s3:ListBucket`，按最小权限授予的提交者不带这一项，会在探测这一步被
    拒；表与桶的名字由同一个前缀推出，前缀对时桶名就是这个后端的桶，桶这一侧的问题由第一次读写对象的那一步报出、点名桶。
    每一项都把「不存在」与「读不到」（拒绝访问、限流、网络）分开说（`missing_resource`、`unreadable_resource`，与云端处置方读两个推进
    Lambda、列举之前核对索引同一套说法）。

    **`report_dir` 非 None 时另比对「推进器的产物前缀」一致性**（存在性之外的唯一语义探针，ADR 0033 preflight 条）：
    detached 云端后端的产物前缀有**两个独立来源**——提交侧 `--report-dir`（提交一侧不在它之下写对象，使用者与查询命令按它找这个
    run 的产物；提交记录的 jobs 对象在桶根下的定义前缀里，不随它变化）与推进侧
    Lambda 的 `REPORT_DIR` env（判定真值 jobs/ 与 RunReport 落它，IaC 有意不注入、由 Lambda 内缺省 `reports` 供给）。
    不一致时提交照样成功、run 照样运行完成，但结果落在提交者没指定的前缀下（提交者在自己给的前缀里找不到报告），
    是典型「静默分裂」，故挡在提交前。只比 `lambda_fns` 里的**两个推进器**
    （kicker/reconciler——名按 prefix 从 `names` 真源推出；exit-observer 不读 REPORT_DIR、不比），比法与说明在
    `report_prefix_mismatch`（与云端处置方同一个函数），这里复用存在性探测的返回体、不另发调用。

    **`declared_max_concurrency` + `on_warn` 非 None 时另提示「声明超部署侧 cap」**（ADR 0034 机制四）：读同一批
    推进器的 `MAX_CONCURRENCY` env（缺键视作推进器侧缺省 1），声明 > cap 则经 `on_warn` 警一条（最多一条）、
    **不构成 preflight 失败**。与上面 REPORT_DIR 退出码为 2 的判据分野在于**分岔的后果**：超 cap 只是被钳制，run 照常运行、
    结果照落提交者给的前缀，分岔对产物是 no-op（只是慢），提示即够；REPORT_DIR 分岔会把产物写去别处（提交者在自己
    给的前缀下找不到结果），必须挡在提交前。
    """
    import boto3
    from botocore.exceptions import ClientError, BotoCoreError

    sess = boto3.session.Session(profile_name=profile, region_name=region)
    ddb = ddb or sess.client("dynamodb")
    ecs = ecs or sess.client("ecs")

    for kind, table in ((RUNS_TABLE_KIND, runs_table), (EVENTS_TABLE_KIND, events_table)):
        try:
            ddb.describe_table(TableName=table)
        except (ClientError, BotoCoreError) as e:
            return table_probe_failure(kind, table, prefix, e)
    try:
        resp = ecs.describe_clusters(clusters=[cluster])
    except (ClientError, BotoCoreError) as e:
        return unreadable_resource(_CLUSTER_KIND, cluster, prefix, e)
    found = resp.get("clusters") or []
    # 不存在的 cluster 不抛错：DescribeClusters 把它放进 failures（原因 MISSING）、clusters 为空；已删除的 cluster 仍描述得出、状态为
    # INACTIVE，同样按不存在说
    status = found[0].get("status") if found else None
    if status in (None, "INACTIVE"):
        return missing_resource(_CLUSTER_KIND, cluster, prefix)
    if status != "ACTIVE":
        return (f"--backend cloud 的后端有一项资源不能使用：{resource_named_from_prefix(_CLUSTER_KIND, cluster, prefix)}"
                f" 的状态是 {status}，不是 ACTIVE。请部署方核对这个 cluster。")
    for td in task_defs or []:  # 按本 run 实际用到的引擎探（不探全注册表——没用到的引擎缺 task-def 不该拦）
        try:
            ecs.describe_task_definition(taskDefinition=td)
        except (ClientError, BotoCoreError) as e:
            return _task_def_probe_failure(ecs, td, prefix, e)
    if lambda_fns:
        lam = lam or sess.client("lambda")
        # 读 REPORT_DIR / MAX_CONCURRENCY 的只有两个推进器（前者拼 Result/Report/artifact/job-in 前缀，
        # 后者是部署侧 per-run 并发 cap）——exit-observer 两个都不读，不参与比对/提示。
        advancers = set(advancer_lambdas(prefix))
        warned_cap = False
        for fn in lambda_fns:
            try:
                resp = lam.get_function(FunctionName=fn)  # 返回体已含 Configuration.Environment，无需二次调用
            except (ClientError, BotoCoreError) as e:
                return lambda_probe_failure(fn, prefix, e)
            if fn not in advancers:
                continue
            configuration = resp.get("Configuration", {})
            env = (configuration.get("Environment") or {}).get("Variables") or {}
            if declared_max_concurrency is not None and on_warn is not None and not warned_cap:
                # 声明超 cap → 钳制（推进器取 min）。只提示不失败（判据见 docstring：钳制对产物是 no-op）。
                # 两推进器须同值，故只警一条（都警是重复噪声）；env 值畸形时无从比对，静默跳过——
                # 提示是锦上添花，不该为它让 preflight 崩（cap 数值真源在 IaC）。
                try:
                    cap = int(env.get("MAX_CONCURRENCY", "1"))  # 缺键表示推进器侧保守缺省
                except ValueError:
                    cap = None
                if cap is not None and declared_max_concurrency > cap:
                    on_warn(f"提示：--max-concurrency={declared_max_concurrency} 超过后端为单个 run 设的"
                            f"并发上限 {cap}，本 run 将按 {cap} 并行"
                            f"——要更高并发由部署方调高后端 stack（gherkai-deploy-aws）的 MAX_CONCURRENCY 后重新部署。")
                    warned_cap = True
            if report_dir is None:
                continue
            problem = report_prefix_mismatch(report_dir=report_dir, function=fn, configuration=configuration)
            if problem is not None:
                return problem
    return None


# 两个推进 Lambda 的 REPORT_DIR 缺键时 Lambda 内的缺省（reconciler 模块读环境变量时的同一个值）：IaC 有意不注入，后端的报告前缀没有
# 部署入参（ADR 0033「资源清单」12.）
ADVANCER_DEFAULT_REPORT_DIR = "reports"


def advancer_lambdas(prefix: str) -> list[str]:
    """读 `REPORT_DIR` 的两个推进 Lambda（kicker、reconciler）的名字，按 prefix 从命名真源推出；退出观察者不读它、不在其内。"""
    return [_names.default_name(prefix, _names.BASE_KICKER_LAMBDA),
            _names.default_name(prefix, _names.BASE_RECONCILER_LAMBDA)]


_CLUSTER_KIND = "ECS cluster"
_TASK_DEF_KIND = "ECS task definition"
_LAMBDA_KIND = "Lambda 函数"
_LAMBDA_NOTE = "云端后台运行依赖它"


def _task_def_probe_failure(ecs, family: str, prefix: str, error: BaseException) -> str:
    """按 family 描述 task definition 失败时的一句。`ClientException` 泛指请求本身有问题（ECS 的说明里也包括调用方对动作或资源没有
    权限），单凭错误码分不出 family 没有 ACTIVE revision 与其它客户端错误，所以与 ADR 0038「运行时与 preflight」节「缺失的判定口径」
    同一判据：这时列举这个 family 的 ACTIVE revision，列举成功而一个都没有即按不存在说；列举得到 revision 时按原错误说读不到；列举本身
    失败时带上列举的错误说读不到。其余错误（访问被拒、限流、网络）含义明确，不发列举、说读不到。"""
    from botocore.exceptions import BotoCoreError, ClientError

    if _aws_error_code(error) != "ClientException":
        return unreadable_resource(_TASK_DEF_KIND, family, prefix, error)
    try:
        listed = _family_listed_as_active(ecs, family)
    except (ClientError, BotoCoreError) as e:
        return unreadable_resource(_TASK_DEF_KIND, family, prefix, e)
    if listed:
        return unreadable_resource(_TASK_DEF_KIND, family, prefix, error)
    return missing_resource(_TASK_DEF_KIND, family, prefix)


def _family_listed_as_active(ecs, family: str) -> bool:
    """这个 family 有没有列得出的 ACTIVE revision：按 ARN 里的 family 逐字比较，排除前缀匹配带进来的同前缀的其它 family。列举失败
    原样抛出。"""
    return any(_task_def_family_of(arn) == family for arn in _active_revision_arns(ecs, family))


def lambda_probe_failure(function: str, prefix: str, error: BaseException) -> str:
    """读一个后端 Lambda 函数（`lambda:GetFunction`）失败时给使用方的一句：`ResourceNotFoundException` 即函数不存在，其余错误说读不到。
    `submit` 的提交前检查与云端两个处置入口的报告前缀比对共用这一句。"""
    if _aws_error_code(error) == "ResourceNotFoundException":
        return missing_resource(_LAMBDA_KIND, function, prefix, note=_LAMBDA_NOTE)
    return unreadable_resource(_LAMBDA_KIND, function, prefix, error, note=_LAMBDA_NOTE)


def report_prefix_mismatch(*, report_dir: str, function: str, configuration: Mapping) -> str | None:
    """命令行一侧的报告前缀与一个推进 Lambda 所用的是否一致（ADR 0033 preflight 节「产物前缀一致性」条）：一致返回 None，不一致返回给
    使用方的一句。`configuration` 是这个函数 GetFunction 返回体里的 `Configuration`；环境变量缺 `REPORT_DIR` 即 Lambda 内的缺省，两侧
    过同一分隔符规范化再比（`reports` 与 `reports/` 不算冲突）。

    `submit`（经 `preflight_cloud_resources`，复用存在性探测的返回体）与云端两个处置入口（经 `check_advancer_report_prefix`）三处调这
    一个函数、给同一句说明。说明点名两侧的值，给使用者的修法只有改 `--report-dir`：后端的报告前缀没有部署入参，改 IaC 属部署方自行改动
    后端，不作为产品给出的修法（同一条）。"""
    env = (configuration.get("Environment") or {}).get("Variables") or {}
    remote = env.get("REPORT_DIR", ADVANCER_DEFAULT_REPORT_DIR)
    if _normalize_prefix(remote) == _normalize_prefix(report_dir):
        return None
    return (f"--report-dir 与云端后端所用的报告前缀不一致：--report-dir 是 {report_dir!r}，后端 {function} 的 REPORT_DIR 是 "
            f"{remote!r}。云端的判定明细与报告都放在后端的 REPORT_DIR 之下，用这个 --report-dir 找不到它们。"
            f"请改用 --report-dir={remote!r} 后重新执行。")


def check_advancer_report_prefix(*, prefix: str, report_dir: str, region=None, profile=None, lam=None) -> str | None:
    """云端处置方（等待中的 `status --wait`、`settle-runs`）在写下处置或开始等待之前比对报告前缀（ADR 0054 决策八「云端处置方的报告
    前缀」）：对两个推进 Lambda 各发一次 `lambda:GetFunction`、读它们的 `REPORT_DIR`，与 `report_dir` 比。都一致返回 None；不一致、
    函数不存在或读它时得到别的 AWS 错误，返回给使用方的一句（`report_prefix_mismatch`、`lambda_probe_failure`），调用方以退出码 2
    结束、不处置。比对的时机与「一条命令至多一次」由调用方守。句柄可注入（测试），未给经 `_make_lambda_client` 钩子，与其它云端客户端
    同一个会话（profile、region）。AWS 之外的异常原样抛出。"""
    lam = lam or _make_lambda_client(region=region, profile=profile)
    for function in advancer_lambdas(prefix):
        try:
            resp = lam.get_function(FunctionName=function)
        except Exception as e:
            if not is_botocore_error(e):
                raise
            return lambda_probe_failure(function, prefix, e)
        problem = report_prefix_mismatch(report_dir=report_dir, function=function,
                                         configuration=resp.get("Configuration") or {})
        if problem is not None:
            return problem
    return None


def is_botocore_error(exc: BaseException) -> bool:
    """是否 botocore 异常（云端不可达/权限/凭证/region 等）——入口前端据此把云端故障归到自己的退出码层。

    惰性 import botocore（boto3 只在 gherkai-runtime 的 `[aws]` extra 里：CLI 发行包硬依赖 `gherkai-runtime[aws]`，
    但库消费者可以不带该 extra 安装，顶层 import 会让这类环境 import 失败；local 路径不硬依赖 boto3、靠惰性导入，ADR 0037
    决策 2c）。缺 botocore 时它抛不出 botocore 的异常，保守返回 False。

    读整份运行定义时取 jobs 对象失败抛的 `JobsObjectUnreadable` 不是 botocore 的异常，本函数认不出它：调 `load_run_meta` 的入口另行
    接住它（理由见它的 docstring）。
    """
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (BotoCoreError, ClientError))


def load_feature(path: Path) -> FeatureSource:
    """读 .feature 文件 → core 要的 FeatureSource（uri+text）。

    core 不碰文件系统（ADR 0025）：读文件、推导 uri 是组合根的事。uri 是 `scenario_id`/`scope_id` 的前缀
    （`<uri>:<line>`，会进报告目录名与 DDB 键），**取使用方给出的路径经规范化后原样**——相对给相对、绝对给绝对，
    不相对任何「根」（ADR 0037 决策 3：分发后没有 repo 根，任何根都随安装位置/CWD 漂移；曾相对仓库根算、
    仓库外退用绝对路径，wheel 装法下会让 scope_id 形状随安装形态变）。
    """
    uri = os.path.normpath(str(path))
    return FeatureSource(uri=uri, text=Path(path).read_text(encoding="utf-8"))

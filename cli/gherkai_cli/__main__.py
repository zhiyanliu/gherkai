"""gherkai：执行核心库的命令行前端（ADR 0016）。

前端做四件事：解析参数 → 读 feature（compose）→ 注入引擎 resolver 执行 schedule → 渲染结果。
逻辑全在 core；这里只接线 + 表层 IO。WebUI 是另一个前端，复用 compose、不经本文件。

运行（开发期，仓库根）：uv run gherkai run <feature> [--default-engine novaact] [...]；装后直接 `gherkai run …`
实际运行会产生 AWS 费用（模型调用 + AgentCore 会话）。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import signal
import sqlite3
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from gherkai_runtime.textui import DIM, local_time_text, render_table, styled
from gherkai_core.model import (
    DEFAULT_DESKTOP_JOB_TIMEOUT_S,
    DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S,
    EVIDENCE_REF_KIND,
    MAX_JOB_TIMEOUT_S,
    MIN_DEVICE_JOB_TIMEOUT_EXTRA_S,
    TERMINAL_STATUSES,
    DefinitionHeader,
    Event,
    Job,
    JobResult,
    JobState,
    RunMeta,
    Status,
)
from gherkai_core.parse import FeatureParseError
from gherkai_core.persist import RunPersistence, initial_run_state, result_without_record
from gherkai_core.scope import PlanConfig, FeatureContractError, plan
from gherkai_core.data_versions import gherkai_release, release_text
from gherkai_core.errors import (
    DefinitionContractError,
    NamedDetailMissing,
    RunAlreadyEnded,
    RunAlreadyExists,
    RunCreationUncertain,
)
from gherkai_core.named_details import load_named_details
from gherkai_core.project import claimed_without_detail
from gherkai_core.run_status import format_mismatch_view_message, protocol_mismatch_explain_reason
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, UNREADABLE_RECORD_ERRORS
from gherkai_core.schedule import ScheduleOpts, schedule
from gherkai_core.wire import WORKER_PROTOCOL_VERSION, read_display_json

from gherkai_runtime import compose
from gherkai_runtime import data_versions as _data_versions
from gherkai_runtime import handoff
from gherkai_runtime import names as _names

from gherkai_cli import config as _config
from gherkai_cli import device_selection as _devsel
from gherkai_cli import deploy as _deploy
from gherkai_cli import render
from gherkai_cli import skill_install as _skill_install
from gherkai_cli.console import escape_unencodable_output, write_json_output_as_ascii_unless_utf8
from gherkai_cli.console import progress as _progress
from gherkai_cli.settings import (
    BUILTIN_DEFAULTS,
    DEFAULT_MAX_CONCURRENCY,
    apply_project_config as _apply_project_config,
    config_layers as _config_layers,
    identity_layers as _identity_layers,
    option_origin as _option_origin,
    uses_cloud_backend as _uses_cloud_backend,
)
from gherkai_cli.submission import (
    Prepared,
    app_entries as _app_entries,
    complete_cloud_definition as _complete_cloud_definition,
    complete_local_definition as _complete_local_definition,
    device_selections as _device_selections,
    local_app_bucket as _local_app_bucket,
    local_project_arn_value as _local_project_arn_value,
    require_device_selections as _require_device_selections,
    session_warmup_rejection as _session_warmup_rejection,
    target_rejections as _target_rejections,
)


def _add_device_flags(p: argparse.ArgumentParser, *, project: bool) -> None:
    """设备目标的选项（ADR 0053 决策 4）：按平台分开的设备 ARN（一个 run 可同时含 Android 与 iOS 的 scope）；run / submit 另收本机后端用的
    Device Farm 项目 ARN 与应用桶。plan 只收两个设备 ARN——它们改变 plan 的标注；项目与应用桶对 plan 的输出没有作用、不收
    （与 `--expose-local` 在 plan 上「仅作标注」同一先例）。按系统版本挑选只能在配置文件里给，命令行与环境变量只接受 ARN。"""
    for platform in ("android", "ios"):
        p.add_argument(
            _devsel.PLATFORM_FLAG[platform], default=None, metavar="ARN",
            help=f"{_devsel.platform_label(platform)} 的设备 scope 用哪台设备（Device Farm 设备 ARN）；优先于环境变量 "
                 f"{_devsel.PLATFORM_ENV[platform]} 与配置文件 [devices.{platform}]。按系统版本挑选只能在配置文件里给",
        )
    if project:
        p.add_argument(
            _devsel.PROJECT_ARN_FLAG, default=None, metavar="ARN",
            help=f"[本机后端] 远程访问会话所属的 Device Farm 项目 ARN；优先于环境变量 {_devsel.PROJECT_ARN_ENV} 与配置文件 [devices] "
                 "project-arn。云端后端用部署时建立的项目，本项不生效",
        )
        p.add_argument(
            _devsel.APP_BUCKET_FLAG, default=None, metavar="NAME",
            help=f"[本机后端] 放安装包的 S3 桶；优先于环境变量 {_devsel.APP_BUCKET_ENV} 与配置文件 [devices] app-bucket。"
                 "云端后端用产物桶，本项不生效",
        )


def _add_config_flag(p: argparse.ArgumentParser) -> None:
    """十个读项目配置文件的子命令共用（名单是 `settings.CONFIG_COMMANDS`）。"""
    p.add_argument("--config", default=None, metavar="FILE",
                   help="项目配置文件 gherkai.toml 的路径（不给时依次找环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml；"
                        "都没有就不用配置文件）。取值顺序：命令行选项 > 环境变量 > 配置文件 > 内建默认")


def _installed_version() -> "str | None":
    """本 CLI 自己的发行版本（唯一真源是 git tag，经 uv-dynamic-versioning 写进包元数据，ADR 0037 决策 2b；ADR 0037 决策 7 开头一段：
    由调用点传入，不缺省成 runtime 包的版本）：`--version` 与 doctor 的 `cli.version` 显示它，放进数据版本比不上时的说明、记进提交
    记录的写出版本、交 provider 写版本戳。未装成包（如直接以源码路径运行）→ None：显示与说明里写「未知」，版本戳写取不到时的字面量；
    不给占位串——占位串是合法的 PEP 440 版本，写出去会被当成一个真实的发行版本。worker variant 的校验与解析不用它（variant 名不带
    发行版本，ADR 0038「概念模型」节）。"""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("gherkai")
    except PackageNotFoundError:
        return None


# `--steps-dir` 的公共 help：凡带 `--steps-dir` 的子命令共用这一段措辞，单点维护、不抄多份
# （使用点 grep `_STEPS_DIR_HELP` 即得；此处不枚举子命令，免得增删后注释漂）。部分使用点会在
# 其后追加本命令特有的补充说明。
# 文案是产品面（不带 ADR/内部机制名）；定制 step 的解析与 fail-loud 判据见 ADR 0037 决策 4。
_STEPS_DIR_HELP = (
    "你自己的确定性 step 目录（不给时依次取环境变量 GHERKAI_STEPS_DIR、配置文件的 steps-dir，都没有则 ./steps 存在即用）："
    "worker 启动时按路径排序递归加载其中的 step 定义文件，注册进它的确定性 step 注册表"
)
# `run` / `submit`（实际运行与提交那一侧）另加一句：值随提交记录走；`submit` 再加本机后台推进进程照它执行、云端后端不生效两句
# （`run` 只有本机后端，ADR 0016 决策 A）。`submit` 的一段在 `run` 的一段之后追加，共有的那句只写一处。判据不是「带 --backend」——
# `doctor` 也带 --backend，但它只查环境、不产提交记录，故用不加补充的公共段。
_STEPS_DIR_HELP_RUN = _STEPS_DIR_HELP + "。值随提交记录走"
_STEPS_DIR_HELP_SUBMIT = (
    _STEPS_DIR_HELP_RUN
    + "，本机后台推进进程照它执行；"
      "[--backend cloud] 不生效（云端 worker 的 steps 构建在定制镜像里，警告不拦）"
)

# `--default-job-timeout` 的公共 help：run / plan / submit 三处共用这一段措辞，单点维护；plan 在其后追加它自己的半句。
# 各个数引用 core 的常量，与 _load_and_plan 传给 plan 层的缺省、下限以及 plan 层的上限同源（数值与覆盖顺序见 ADR 0034「job timeout」节、
# 0051 决策 2、0054 决策十）。
_DEFAULT_JOB_TIMEOUT_HELP = (
    "未标 @timeout 的 scope 用的 job 墙钟预算秒（不给时按测试目标取缺省："
    f"桌面 {DEFAULT_DESKTOP_JOB_TIMEOUT_S:g} 秒，设备为获取预算加 {DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S:g} 秒；"
    f"给 <=0 对任何目标都取上限 {MAX_JOB_TIMEOUT_S:g} 秒；"
    f"给正值时不得超过 {MAX_JOB_TIMEOUT_S:g} 秒，设备 scope 还不得低于获取预算加 {MIN_DEVICE_JOB_TIMEOUT_EXTRA_S:g} 秒）；"
    "标了 @timeout:N 的按 tag 走"
)

# AI 断言投票次数的取值范围（ADR 0014「现状与未决」）：命令行与配置文件的取值都由 _load_and_plan 的入口校验核对，plan 层只透传、
# 不核范围。run / plan / submit 三处的 help 引用同一段取值说明。
MIN_ASSERTION_VOTES = 1
MAX_ASSERTION_VOTES = 5
_ASSERTION_VOTES_RANGE_HELP = f"取 {MIN_ASSERTION_VOTES} 到 {MAX_ASSERTION_VOTES} 之间的整数"


# deploy/destroy 两个子命令要先解析 provider 才能贴它的 flag（见 _peek_deploy_provider / _build_parser）。
_DEPLOY_COMMANDS = ("deploy", "destroy")


def _peek_deploy_provider(argv: list[str] | None) -> "tuple[object | None, str | None, str | None]":
    """从 argv 窥出「是不是 deploy/destroy、有没有 --provider」，据此解析部署 provider（ADR 0037 决策 6），返回
    `_deploy.resolve_provider` 的三项（provider、选中的 entry point 名、人读的错误）。

    用一个极小的预解析器（不带 help、不认缩写、`parse_known_args`）——它只认「子命令 + --provider」两件事，
    其余全落 unknown 交给真 parser。**故意不在此报任何错**：argv 不成形（子命令拼错、`--provider` 缺值等）
    一律返回 `(None, None, None)`，让真 parser 出它自己那套完整帮助/诊断，不在预解析层复刻一遍 argparse 的报错。
    """
    if not argv:
        return None, None, None
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("command", nargs="?")
    pre.add_argument("--provider", default=None)
    try:
        ns, _rest = pre.parse_known_args(argv)
    except SystemExit:  # 预解析器自己的 error（如 --provider 缺值）：留给真 parser 报
        return None, None, None
    if ns.command not in _DEPLOY_COMMANDS:
        return None, None, None
    return _deploy.resolve_provider(ns.provider, accepts_provider_option=True)


def _add_selection_flags(p: argparse.ArgumentParser) -> None:
    """run / plan / submit 共用的筛选 flag（ADR 0041 决策一）。语义写在 help 里，解析在 `_build_selector`。"""
    p.add_argument(
        "--scope", action="append", default=None, metavar="ID",
        help="只运行这些 scope（可重复，任一命中）：值为报告/JSON 里的 scope_id——@scope 的名字，或未标 scope 时的 <文件>:<行号>。"
             "重新运行某个失败的 job 用它最直接；与 --tags/--scenario 同给时都要满足",
    )
    p.add_argument(
        "--tags", action="append", default=None, metavar="TAG[,TAG...]",
        help="只运行带这些 tag 的 scenario：一个值内逗号分隔为「任一命中」，重复给本 flag 为「都要命中」；@ 可省。"
             "feature 行的 tag 已传给其下每个 scenario",
    )
    p.add_argument(
        "--scenario", action="append", default=None, metavar="SEL",
        help="只运行这些 scenario（可重复，任一命中）：SEL 形如 <文件>:<行号>，或 行号 / :行号，或标题的一段文字（区分大小写）。"
             "与 --tags 同给时两者都要满足",
    )


def _build_selector(args):
    """把 `--scope` / `--tags` / `--scenario` 组装成 `plan(select=…)` 的谓词；都没给 → None（不筛）。

    scope：等于分组键 scope_id（@scope 的值 / 未标时的 uri:line），多个之间「或」。tag：每个 --tags 值拆逗号、去 @ 归一后
    取「任一命中」，多个 --tags 之间取「且」。scenario：等于 id / 行号 / 标题子串，多个之间取「或」。三组之间取「且」。
    core 不认这些 flag，只收谓词（ADR 0041 决策一）。
    """
    scopes = {s for s in (getattr(args, "scope", None) or []) if s}
    tag_groups = [
        {t.strip().lstrip("@") for t in raw.split(",") if t.strip()}
        for raw in (getattr(args, "tags", None) or [])
    ]
    tag_groups = [g for g in tag_groups if g]
    sels = [s for s in (getattr(args, "scenario", None) or []) if s]
    if not scopes and not tag_groups and not sels:
        return None

    def _scenario_hit(p) -> bool:
        sid, name = p.scenario.id, p.scenario.name
        # id 形如 <uri>:<声明行>[:<Examples 数据行>]（Scenario Outline 展开，ADR 0025）。用权威 p.uri 切尾、不按冒号反解
        # （uri 可含冒号）；行号命中声明行即选中该 outline 的全部 example，命中数据行则只选那一条。
        tail = sid[len(p.uri) + 1:] if sid.startswith(p.uri + ":") else sid.rsplit(":", 1)[-1]
        lines = set(tail.split(":"))
        for s in sels:
            if s == sid:  # ① id 匹配：完整 scenario id
                return True
            bare = s.lstrip(":")
            if bare.isascii() and bare.isdecimal():  # ② 行号匹配：纯数字只当行号，不回落标题子串（否则「重试3次」被 --scenario 3 连带选中）
                if bare in lines:
                    return True
                continue
            if s in name:  # ③ 标题匹配：标题子串
                return True
        return False

    def select(p, scope_id: str) -> bool:
        if scopes and scope_id not in scopes:
            return False
        tags = {t.lstrip("@") for t in p.tags}
        if any(not (g & tags) for g in tag_groups):
            return False
        return _scenario_hit(p) if sels else True

    return select


def _selection_label(args) -> str:
    bits = [f"--scope {v}" for v in (getattr(args, "scope", None) or [])]
    bits += [f"--tags {v}" for v in (getattr(args, "tags", None) or [])]
    bits += [f"--scenario {v}" for v in (getattr(args, "scenario", None) or [])]
    return " ".join(bits)


def _build_parser(*, provider: object | None = None, provider_name: str | None = None,
                  provider_error: str | None = None) -> argparse.ArgumentParser:
    """建主 parser。`provider`（部署 provider，由 `main` 先窥 argv 解析出来）给了就让它贴自己的 flag；`provider_name` 是选中它的
    entry point 名，分派时放进交给 provider 的 Namespace（`_deploy_provider`）。

    **为何 provider 由 `main` 先解析、而不是在这里按需解析**：贴 flag 必须先加载 provider，而加载即 import 一个
    带 CDK 的包（jsii，import 即起 node 子进程）——不能让 `gherkai run` 也付这个代价，故只在实际运行 deploy/destroy
    时解析（见 `_peek_deploy_provider`）。两者都不给时 deploy/destroy 只有前端自己的命令面 flag。
    """
    from gherkai_runtime import settle  # status --wait 与 settle-runs 的帮助取可以按期限记为已结束的时刻的说法

    p = argparse.ArgumentParser(
        prog="gherkai",
        description="解析 .feature → 分组 scope → 调度两个 AI 引擎 → 汇总运行结果（会产生真实 AWS 费用）。",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {release_text(_installed_version())}")
    sub = p.add_subparsers(dest="command")

    run = sub.add_parser("run", help="运行一个或多个 .feature")
    # features 在解析这一步不设必填：缺少时由 main 在看过后端之后报出（见 main）。这样「run 给出云端后端即指向 submit」只按参数解析
    # 得到的后端判断，选项的写法、缩写、重复给出时取哪一次都由参数解析一处解释。
    run.add_argument("features", nargs="*", type=Path, help="一个或多个 .feature 路径（至少一个）")
    p.run_parser = run
    _add_config_flag(run)
    run.add_argument(
        "--default-engine", choices=sorted(_names.ENGINES), default=None,
        help=f"未标 @engine 的 scope 用的默认引擎（默认 {BUILTIN_DEFAULTS['default_engine']}）；标了 @engine: 的 scope 按 tag 走、不受此影响",
    )
    run.add_argument(
        "--assertion-votes", type=int, default=None, metavar="N",
        help=f"AI 断言（Then）投票次数，{_ASSERTION_VOTES_RANGE_HELP}（默认 1 即单次判定）；调高（如 3 或 5）启用抖动检测：执行 N 次取多数票",
    )
    run.add_argument(
        "--max-concurrency", type=int, default=None,
        help=f"同时运行的 worker 上限（默认 {DEFAULT_MAX_CONCURRENCY}；并发只改同时开几个会话（桌面目标是浏览器会话，设备目标是远程访问会话）、不改 job 数与总费用，"
             "配额紧可调低）",
    )
    run.add_argument(
        "--default-job-timeout", type=_finite_float, default=None, metavar="S",
        help=_DEFAULT_JOB_TIMEOUT_HELP,
    )
    # 下限判据（为何不得小于引擎最坏情形下的收尾时长、以及为何改由 worker 自报）见 ADR 0024 与 ADR 0049 决策 5；help 只讲怎么用。
    run.add_argument(
        "--grace", type=float, default=None,
        help="停止后等 worker 优雅退出的宽限秒（默认按本 run 用到的引擎自己报的最短收尾宽限推导，通常是分钟量级）；"
             "更短的宽限可能让 worker 在释放会话（浏览器会话或远程访问会话）或保存产物之前被强制终止，"
             "给出小于该宽限的值直接以退出码 2 结束",
    )
    # 隧道暴露本机应用的整套机制（令牌换 cookie 的鉴权、隧道建在哪个进程里、随什么消失）见 ADR 0035 与 ADR 0051 决策 13。
    run.add_argument(
        "--expose-local", default=None, metavar="ORIGIN",
        help="把「本机可达」的被测应用经隧道暴露给云端浏览器与真机上的浏览器：值为 feature 中书写的原始 origin"
             "（如 http://localhost:3000，也可是局域网地址），gherkai 会起隧道并把 job 文本中作为地址出现的该值替换成隧道的公网地址；"
             "访问受本次运行专用的会话保护（引擎的浏览器在第一个场景之前凭令牌换到会话 cookie）；"
             "隧道由执行这条命令的 gherkai 进程持有，随它退出而关闭。"
             "需要安装 gherkai 的 tunnel 组件（gherkai[tunnel]）并设置环境变量 NGROK_AUTHTOKEN",
    )
    run.add_argument(
        "--tunnel", choices=sorted(_tunnel_providers()), default=None,
        help="--expose-local 用的隧道 provider（默认 ngrok，当前唯一实现）",
    )
    _add_selection_flags(run)
    run.add_argument("--fail-fast", action="store_true", help="任一 job 出错即中止这个 run 的其余 job")
    run.add_argument("--json", action="store_true",
                     help="标准输出只打机器可读 JSON（不打文本汇总；进度与诊断照常走标准错误，"
                          "逐事件进度可用 --quiet 静音）")
    run.add_argument("--quiet", action="store_true",
                     help="少进屏幕/上下文：不打逐事件进度；worker 日志改落 <report-dir>/<run_id>/worker.log（--no-report 时落系统临时目录），"
                          "只打一行位置；仍打文本汇总")
    # RunReport 是 run 的应得产物：默认总归集（manifest.json + index.html）到 <report-dir>/<run_id>/。
    run.add_argument(
        "--report-dir", default=None, metavar="DIR",
        help="归集报告落点（默认 reports/；每次 run 落 DIR/<run_id>/）",
    )
    run.add_argument(
        "--no-report", action="store_true",
        help="跳过报告归集（CI 只看退出码/JSON、或调试时不想落盘）",
    )
    run.add_argument("--steps-dir", default=None, metavar="DIR", help=_STEPS_DIR_HELP_RUN)
    _add_device_flags(run, project=True)
    # 执行后端：run 只有本机后端（ADR 0016 决策 A）。给出 cloud（命令行或配置文件 [common] backend）由 _cmd_run 入口
    # 以退出码 2 结束并指向 submit（ADR 0053 决策 3）。choices 仍收 cloud：backend 键由 run / submit / status 共用，
    # choices 只留 local 会让配置文件里的 cloud 在 run 上报成取值不合法，那句报错指不到 submit。
    # 只用于云端后端的资源名、网络与 variant 参数都不在 run 上（submit 有其中的资源名与 variant）。plan 纯本地、不连 AWS，不收此 flag。
    run.add_argument(
        "--backend", choices=["local", "cloud"], default=None,
        help="执行后端：run 只在本机执行（local，默认：在本机起 worker、文件落 --report-dir）；"
             "给出 cloud 时以退出码 2 结束，云端后端的执行用 gherkai submit --backend cloud 提交",
    )
    run.add_argument(
        "--region", default=None, metavar="R",
        help="AWS region（依次取本参数、环境变量 AWS_REGION、AWS_DEFAULT_REGION、配置文件 [common] region、所选 profile 配置的 region）；"
             "本机发起的 AWS 调用与 worker 都用它",
    )
    run.add_argument(
        "--profile", default=None, metavar="P",
        help="AWS profile（依次取本参数、环境变量 AWS_PROFILE、配置文件 [common] profile）；用于本机发起的 AWS 调用与 worker；"
             "该 profile 配置的 region 也作为 --region 的最后一级回落",
    )

    # 用例预检（plan）：纯本地解析 + 分组；**零 AWS、零花费、零副作用**（ADR 0036——派发标注会起本地
    # 瞬时 worker 自述子进程做 match，不执行 job）。
    pl = sub.add_parser("plan", help="对 .feature 做用例预检：看 scope/job 分组 + 校验配置，不实际运行（零费用）")
    pl.add_argument("features", nargs="+", type=Path, help="一个或多个 .feature 路径")
    _add_config_flag(pl)
    pl.add_argument(
        "--default-job-timeout", type=_finite_float, default=None, metavar="S",
        help=_DEFAULT_JOB_TIMEOUT_HELP + "——与 run/submit 同源，让 plan 算出的 Job 与实际运行一致",
    )
    pl.add_argument(
        "--default-engine", choices=sorted(_names.ENGINES), default=None,
        help=f"未标 @engine 的 scope 用的默认引擎（默认 {BUILTIN_DEFAULTS['default_engine']}）——影响分组结果，故用例预检也可设",
    )
    pl.add_argument(
        "--assertion-votes", type=int, default=None, metavar="N",
        help=f"AI 断言投票次数，{_ASSERTION_VOTES_RANGE_HELP}（默认 1）——影响分组产出的投票次数，故用例预检也可设",
    )
    _add_selection_flags(pl)
    pl.add_argument("--json", action="store_true", help="输出机器可读 JSON（scope/job 分组）")
    pl.add_argument(
        "--steps-dir", default=None, metavar="DIR",
        help=_STEPS_DIR_HELP + "——用例预检的派发标注据此反映你自己的 step",
    )
    _add_device_flags(pl, project=False)
    pl.add_argument(
        "--expose-local", default=None, metavar="ORIGIN",
        help="仅作标注：plan 显示替换前的原始地址（plan 不起隧道、零副作用；公网 URL 只在实际运行时才有）",
    )

    # ---- 无状态批量运行（ADR 0034）：submit 提交完就走 / status 轮询收集 ----
    # 本机后端：submit 以新会话启动后台推进进程，由它建 run 并推进到 run 结束（无需常驻）；submit 收到它的回报即退出。
    sm = sub.add_parser("submit", help="[后台运行] 提交 .feature 到后台运行、立即返回 run_id（提交完就走）")
    sm.add_argument("features", nargs="+", type=Path, help="一个或多个 .feature 路径")
    _add_config_flag(sm)
    sm.add_argument("--default-engine", choices=sorted(_names.ENGINES), default=None,
                    help="未标 @engine 的 scope 用的默认引擎")
    _add_selection_flags(sm)
    sm.add_argument("--assertion-votes", type=int, default=None, metavar="N",
                    help=f"AI 断言投票次数，{_ASSERTION_VOTES_RANGE_HELP}（默认 1）")
    sm.add_argument("--max-concurrency", type=int, default=None,
                    help=f"同时运行的 worker 上限（默认 {DEFAULT_MAX_CONCURRENCY}）；随提交记录生效，云端后端受部署侧上限"
                         "（后端 stack 的 MAX_CONCURRENCY）钳制")
    sm.add_argument(
        "--default-job-timeout", type=_finite_float, default=None, metavar="S",
        help=_DEFAULT_JOB_TIMEOUT_HELP,
    )
    sm.add_argument(
        "--expose-local", default=None, metavar="ORIGIN",
        help="经隧道暴露本机可达的被测应用（语义同 run）。隧道由本机的后台进程持有，随它退出而关闭："
             "本机后端是后台推进进程，云端后端是隧道守护进程；本机需保持开机联网直到 run 结束",
    )
    sm.add_argument(
        "--tunnel", choices=sorted(_tunnel_providers()), default=None,
        help="--expose-local 用的隧道 provider（默认 ngrok）",
    )
    sm.add_argument("--report-dir", default=None, metavar="DIR",
                    help="归集报告落点（默认 reports/）；云端后端须与后端部署的 REPORT_DIR 一致"
                         "（提交前会比对，不一致即以退出码 2 结束）")
    sm.add_argument("--steps-dir", default=None, metavar="DIR", help=_STEPS_DIR_HELP_SUBMIT)
    _add_device_flags(sm, project=True)
    sm.add_argument("--region", default=None, metavar="R",
                    help="AWS region（取值顺序同 run 的 --region）；本机发起的 AWS 调用与 worker 都用它")
    sm.add_argument("--profile", default=None, metavar="P",
                    help="AWS profile（取值顺序同 run 的 --profile）；用于本机发起的 AWS 调用与本机后端的 worker")
    # backend：local（默认，本机后台推进进程推进）/ cloud（Fargate + 云端 Lambda 事件驱动链推进，ADR 0034）。
    sm.add_argument("--backend", choices=["local", "cloud"], default=None,
                    help="local 由本机后台进程推进（默认）；cloud 由已部署的云端后端推进，提交后即使本机关机也会执行到结束")
    sm.add_argument("--prefix", default=None, metavar="P",
                    help=f"[cloud] 资源名前缀（默认 {_names.DEFAULT_PREFIX!r}；须与 `gherkai deploy --prefix` 一致）")
    sm.add_argument(
        "--worker-variant", default=None, metavar="NAME",
        help="[cloud] 云端 worker 镜像 variant（即一套具名的确定性 step 集构建成的定制镜像）："
             "缺省用部署的默认指针（`gherkai deploy` 初始化为 base）。提交时把它解析成本 run 各引擎的"
             "精确 task-def revision 写进提交记录（云端照它起 task；一个 run 内镜像固定，别人重推同名 variant 不影响正在运行的 run）；"
             "某引擎缺该 variant 即以退出码 2 结束、不回落默认。variant 用 `gherkai deploy push-worker` 推（要装 deploy extra 并有 ECR 写权限，不改 IAM）。"
             "local 后端忽略（那边的确定性 step 直接从 --steps-dir 读、不经镜像）",
    )
    # 注：云端的各资源名只由 --prefix 推出，CLI 的子命令都不收给单个资源另起名字的选项（表、桶、事件表、cluster），也不收网络参数
    # （ADR 0033「命名：资源名由一个前缀推出」一节）。后端由 deploy 按一个前缀建全套，另指一张表或一个桶，指到的不是这个前缀对应的后端。
    # 起 worker task 的是推进器 Lambda，事件表、cluster 与网络取自 IaC 注给它的环境变量（ADR 0016 决策 C；ADR 0033「组合根接线（非 IaC）」节
    # 「Fargate 配置参数」条）；cloud submit 不起任何 task、不读网络参数（完整权限面见 _submit_cloud 里 create_run 前的注释）。

    st = sub.add_parser("status", help="[后台运行] 查一个 run 的进度/结果（--wait 轮询到完成）")
    st.add_argument("run_id", help="run 或 submit 打印的 run_id")
    _add_config_flag(st)
    st.add_argument("--backend", choices=["local", "cloud"], default=None, help="须与产生这个 run 的 run 或 submit 一致")
    st.add_argument("--report-dir", default=None, metavar="DIR",
                    help="run 落点（local）/ 后端报告前缀（cloud）——须与产生这个 run 的 run 或 submit 一致；终态时据此打印报告与判定明细位置")
    # 两个后端在等待期间做同一件事（ADR 0054 决策八「等待中的 status --wait」）：每次轮询做一次 run 处置，条件成立即把 run 记为
    # 已结束，不认领、不推进，云端也不调用 kicker。help 里只讲使用者看得见的差别（云端没有锁，只按时间），可以记为已结束的时刻与
    # settle-runs 的 help 同一种说法、出自同一处（settle.overdue_phrase）。
    st.add_argument("--wait", action="store_true",
                    help="轮询到 run 结束再返回，并按判定给退出码。run 还没结束而执行它的 gherkai 进程已不在（本机后端），或到了"
                         f"{settle.overdue_phrase()}仍未结束时，本命令把它记为已结束；它不推进 run")
    st.add_argument("--json", action="store_true", help="输出机器可读 JSON（这个 run 的运行态、允许运行到的时刻与产物落点）")
    st.add_argument("--prefix", default=None, metavar="P",
                    help="[cloud] 资源名前缀（据此定位这个 run 所在的云端后端）")
    st.add_argument("--region", default=None, metavar="R")
    st.add_argument("--profile", default=None, metavar="P")

    # explain：读判定明细 + step 级机读证据，合成「哪步、问什么、看见什么、为什么」（ADR 0042 决策四）。
    # 定位 flag 与 status 的全集相同（同一批 run 用同一套定位参数），另有筛选/展开/机读四个自己的选项。
    ex = sub.add_parser("explain", help="看一个 run 的每步证据：问了 AI 什么、AI 看见了什么、为什么这么判"
                                       "（只读；不表判定，退出码只有 0/2）")
    ex.add_argument("run_id", help="run/submit 打印的 run_id")
    _add_config_flag(ex)
    ex.add_argument("scope_id", nargs="?", default=None,
                    help="只看这一个 scope（缺省为该 run 的全部 job）；值为报告/JSON 里的 scope_id")
    ex.add_argument("--scenario", action="append", default=None, metavar="SEL",
                    help="只看这些 scenario（可重复，任一命中）：SEL 为 scenario id（与 explain 输出里的写法相同）、行号（纯数字或 :行号，只当行号、不按标题匹配），"
                         "或标题的一段文字（区分大小写）")
    ex.add_argument("--step", type=int, default=None, metavar="N",
                    help="只看第 N 步（scenario 内 0 起的书写序号，与文本里的 step 号、JSON 的 index 同一口径），"
                         "点名的这一步连通过的也展开证据；须与 --scenario 同给")
    ex.add_argument("--all", action="store_true",
                    help="通过的 step 也展开证据（默认只展开 failed/error/skipped；无记录的 step 没有证据可展开，只在状态位说明）")
    ex.add_argument("--full", action="store_true",
                    help="逐 frame 全文展开（默认每次 AI 调用只显示最后一段推理与它的截图）")
    ex.add_argument("--json", action="store_true", help="输出机器可读 JSON（内嵌证据全文）")
    ex.add_argument("--backend", choices=["local", "cloud"], default=None, help="须与产生这个 run 的 run 或 submit 一致")
    ex.add_argument("--report-dir", default=None, metavar="DIR",
                    help="run 落点（local）/ 后端报告与判定明细前缀（cloud）——须与产生这个 run 的 run 或 submit 一致")
    ex.add_argument("--prefix", default=None, metavar="P", help="[cloud] 资源名前缀（须与部署一致）")
    ex.add_argument("--region", default=None, metavar="R")
    ex.add_argument("--profile", default=None, metavar="P")

    # list-runs：列出一个后端里的 run，找回 run_id（ADR 0041 决策七）。定位 flag 与 status 同名同义、同样读配置文件；
    # 云端下 --report-dir 与清单无关，给了也忽略（使用者常把 status / explain 的整组定位参数原样复制过来）。
    lr = sub.add_parser("list-runs", help="列出一个后端里的 run（全部未结束的，加最近几条已结束的），用来找回 run_id；只读")
    _add_config_flag(lr)
    lr.add_argument("--backend", choices=["local", "cloud"], default=None,
                    help="列哪个后端里的 run；须与产生这些 run 的 run 或 submit 一致")
    lr.add_argument("--report-dir", default=None, metavar="DIR",
                    help="[local] run 落点，须与产生这些 run 的 run 或 submit 一致；云端后端的清单不用它，给了也忽略")
    lr.add_argument("--status", action="append", default=None, choices=[s.value for s in Status], metavar="S",
                    help="只列这些状态的 run（可重复）：" + "、".join(s.value for s in Status)
                         + "；不给时列全部状态。已结束的状态同样受 --limit 约束")
    lr.add_argument("--limit", type=_positive_int, default=_LIST_RUNS_DEFAULT_LIMIT, metavar="N",
                    help=f"已结束的 run 最多列几条，取最近创建的（默认 {_LIST_RUNS_DEFAULT_LIMIT}）；未结束的 run 不受限、全部列出")
    lr.add_argument("--json", action="store_true", help="输出机器可读 JSON（所查的落点 + 每个 run 的状态摘要）")
    lr.add_argument("--prefix", default=None, metavar="P", help="[cloud] 资源名前缀（据此定位要列的云端后端）")
    lr.add_argument("--region", default=None, metavar="R")
    lr.add_argument("--profile", default=None, metavar="P")

    # settle-runs：run 处置（ADR 0054 决策八「settle-runs」一条），两个后端都接。定位参数与 status 同名同义、同样读配置文件（ADR 0041
    # 决策六）。
    se = sub.add_parser(
        "settle-runs",
        help=f"把执行它的 gherkai 进程已不在（本机后端）、或到了{settle.overdue_phrase()}仍未结束的 run 记为已结束；"
             "不给 run_id 时处理这个后端里全部未结束的 run，本机后端另清理建立 run 时中断留下的暂存目录（--dry-run 只判断、不改动）")
    se.add_argument("run_id", nargs="?", default=None, help="只处理这一个 run（run 或 submit 打印的 run_id）；不给时处理全部未结束的 run")
    _add_config_flag(se)
    se.add_argument("--backend", choices=["local", "cloud"], default=None,
                    help="处理哪个后端里的 run；须与产生这些 run 的 run 或 submit 一致")
    se.add_argument("--report-dir", default=None, metavar="DIR",
                    help="run 落点（local）/ 后端报告前缀（cloud，记为已结束之后的报告写在这里）——须与产生这些 run 的 run 或 submit 一致")
    se.add_argument("--dry-run", action="store_true",
                    help="只判断、不改动：列出会记为已结束的 run 与会删除的暂存目录，不写任何记录、不删任何目录")
    se.add_argument("--json", action="store_true", help="输出机器可读 JSON（所查的落点 + 每个 run 与暂存目录的处理结果）")
    se.add_argument("--prefix", default=None, metavar="P", help="[cloud] 资源名前缀（据此定位要处理的云端后端）")
    se.add_argument("--region", default=None, metavar="R")
    se.add_argument("--profile", default=None, metavar="P")

    # _reconcile：本机后台推进进程的入口（本机 submit 以新会话启动它，非使用方直接调，ADR 0035 决策 3「本机 `submit`」）：
    # 建 run 所需的输入经标准输入交来（handoff.AdvancerInput），结果经 --report-fd 指定的回报管道交回。
    # 内部入口**不传 help**：argparse 只为带 help 的子命令登记帮助条目，不传即不出现在 --help 的命令说明里；
    # 传 help=argparse.SUPPRESS 反而会以「==SUPPRESS==」漏出（Python 3.13 仍如此）。命令集的花括号列表另由末尾的 metavar 收窄。
    rc = sub.add_parser("_reconcile")
    rc.add_argument("--report-fd", type=int, required=True)

    # _tunnel_watch：云端 submit 的隧道守护进程入口（submit 以新会话启动它，非使用方直接调，ADR 0035 决策 3「云端 `submit`」）：
    # 到点时刻、origin、runs 表等经标准输入交来（handoff.WatchInput），公网地址经 --report-fd 的回报管道交回，run 的标识随后
    # 再经标准输入交来；主体在 tunnel_host.hold_tunnel_for_cloud_run。
    tw = sub.add_parser("_tunnel_watch")  # 同 _reconcile：不传 help（见上）
    tw.add_argument("--report-fd", type=int, required=True)

    le = sub.add_parser("list-engines", help="列出两个引擎在本机能否使用：可用、不可用（附原因）或未定位到 worker（附处置指引），"
                                             "以及 worker 的拉起命令与来源；要拉起每个找到的 worker 问一次能力自述")
    le.add_argument("--steps-dir", default=None, metavar="DIR", help=_STEPS_DIR_HELP)
    le.add_argument("--json", action="store_true",
                    help="输出机器可读 JSON（每个引擎 engine/available/cmd/cwd/source/hint/reason）")
    _add_config_flag(le)

    dr = sub.add_parser("doctor", help="自检环境（只读），按参数只查一边：查本机列引擎 worker、steps 目录与 region，查云端列 region、"
                                        "凭证、后端资源与数据版本、部署工具链；必修项全过则退出码为 0，任一必修项失败则退出码为 2"
                                        "（可选能力缺失只标 -）")
    dr.add_argument("--backend", choices=["local", "cloud"], default=None,
                    help="查哪一边：local 查本机（引擎 worker、steps 目录，也核 region），cloud 查云端（region、凭证、后端与部署工具链）；"
                         "给了 --prefix 也查云端；两者都没有给时取配置文件的 backend，再没有时查本机。选 local 时不能同时给 --prefix")
    dr.add_argument("--prefix", default=None, metavar="P", help="[cloud] 资源名前缀（须与部署一致）")
    dr.add_argument("--region", default=None, metavar="R")
    dr.add_argument("--profile", default=None, metavar="NAME")
    dr.add_argument("--report-dir", default=None, metavar="DIR", help="[cloud] 与后端报告前缀比对（须与 submit 用的一致）")
    dr.add_argument("--steps-dir", default=None, metavar="DIR", help=_STEPS_DIR_HELP)
    dr.add_argument("--json", action="store_true", help="输出机器可读 JSON（{ok, checks[]}）")
    _add_config_flag(dr)

    # list-deterministic：按引擎查询确定性 step 能力清单（ADR 0036：worker 自述，feature 作者可发现）
    ld = sub.add_parser("list-deterministic", help="列出指定引擎支持的确定性 step（供 feature 作者复用；零费用）")
    # 缺省取 --default-engine 的内建缺省、不跟随配置文件（ADR 0036 决策 3）
    ld.add_argument("--engine", choices=sorted(_names.ENGINES), default=BUILTIN_DEFAULTS["default_engine"],
                    help=f"查哪个引擎的注册表（默认 {BUILTIN_DEFAULTS['default_engine']}，对齐 run 的 --default-engine 缺省）")
    ld.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    _add_config_flag(ld)
    ld.add_argument(
        "--steps-dir", default=None, metavar="DIR",
        help=_STEPS_DIR_HELP + "——清单据此含使用方定制 step（自述入口同样加载该目录）",
    )

    # skill：把随 wheel 带的 agent skill 装到使用方项目/用户级 agent 目录（ADR 0043 决策三）。
    # 形态是**普通嵌套 subparser + 子动词必填**（裸 `gherkai skill` 由 argparse 自己报错并以退出码 2 结束）；
    # 不套 deploy 的 `set_defaults` 间接层——那层是为 provider 中立设的，skill 无 provider。
    sk = sub.add_parser("skill", help="装给 AI agent 用的 gherkai agent skill（教它怎么驾驭本工具）")
    sk_sub = sk.add_subparsers(dest="skill_command", required=True)
    si = sk_sub.add_parser("install", help="把 agent skill 装进项目（或用户级）的 agent 目录")
    si.add_argument(
        "--agent", choices=list(_skill_install.AGENT_CHOICES), default="claude-code",
        help="装给哪个 agent（默认 claude-code）：claude-code 装到 .claude/skills/、codex 装到 .agents/skills/、all 两处都装",
    )
    where = si.add_mutually_exclusive_group()
    where.add_argument("--dir", default=None, metavar="DIR", help="装进哪个项目根（默认当前目录）")
    where.add_argument(
        "--global", dest="global_", action="store_true",
        help="装到用户级目录（~ 下，对你所有项目生效），与 --dir 互斥",
    )
    si.add_argument(
        "--print", dest="print_only", action="store_true",
        help="只把 agent skill 正文打到 stdout（供管道/贴给别处），什么都不装",
    )
    si.add_argument(
        "--pointer", choices=["yes", "no"], default=None,
        help="非交互回答「要不要把那行提示追加进项目的 CLAUDE.md / AGENTS.md」（不给且在交互终端时会问一次，默认否）",
    )

    # [部署方] 云端后端的供给面（ADR 0037 决策 6）：命令面在前端、IaC 在 provider 包（`gherkai[deploy-aws]`）。
    # 前端绝不 import aws_cdk——只发现 provider、贴它的 flag、分派动作（契约见 gherkai_cli/deploy.py 顶部）。
    _deploy.add_parsers(sub, provider=provider, provider_name=provider_name, provider_error=provider_error,
                        cli_version=_installed_version())
    # --help 的命令集只列公开命令：以 _ 开头的是 submit 在后台启动的子进程入口，不供直接使用（帮助条目已靠不传 help 隐藏，
    # 这里再把 usage 与列表首行的花括号收窄；错误提示「invalid choice … choose from」仍会列全，那是 argparse 的形态、可接受）。
    sub.metavar = "{" + ",".join(name for name in sub.choices if not name.startswith("_")) + "}"
    return p


def _tunnel_providers() -> list[str]:
    from gherkai_runtime.tunnel import PROVIDERS

    return list(PROVIDERS)


def _steps_dir_or_error(args) -> "tuple[str | None, str | None]":
    """`_resolve_steps_dir` 的**不打印**内核：返回 (绝对路径 | None, 错误串 | None)。doctor 把错误串放进机读 detail；
    其余调用点经 `_resolve_steps_dir` 打印并以退出码 2 结束。取值顺序与判据见 `_resolve_steps_dir` docstring。"""
    # 配置文件层的值在读配置时已按配置文件所在目录绝对化（ADR 0053 决策 2），下面的 resolve 对它不改变结果。
    cfg_path = getattr(getattr(args, "project_config", None), "path", None)
    for value, origin in ((getattr(args, "steps_dir", None), "--steps-dir"),
                          (os.environ.get("GHERKAI_STEPS_DIR"), "env GHERKAI_STEPS_DIR"),
                          (getattr(args, "config_values", {}).get("steps_dir"), f"配置文件 {cfg_path} 的 steps-dir")):
        if value:
            if not Path(value).is_dir():
                return None, (f"{origin}={value!r} 不是目录：其中的确定性 step 一条都加载不了。"
                              "静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行")
            return str(Path(value).resolve()), None
    default = Path("steps")
    return (str(default.resolve()) if default.is_dir() else None), None


def _resolve_steps_dir(args) -> "str | int | None":
    """解析使用方确定性 step 目录（ADR 0037 决策 4）：`--steps-dir` > env `GHERKAI_STEPS_DIR` > 配置文件 `steps-dir`
    （ADR 0053 决策 2）> 默认 `./steps`（相对**本进程** CWD、存在才用）→ 绝对路径，或 None（无使用方 step，
    worker 只有内建脚手架）。

    解析只在提交侧做一次（值随 definition 走给起 worker 的宿主，见 `RunMeta.steps_dir`）；**绝对化是硬要求**
    ——worker 是 cwd 与 CLI 不同的子进程（定位链后多为继承调用者 CWD，ADR 0037 决策 3），相对路径两侧解析不同。

    **显式给的（flag / env / 配置文件）不是目录 → 以退出码 2 结束**：静默忽略等于把该目录里的确定性 step 悄悄换成 AI catch-all、
    run 还可能「通过」——本项目最忌的静默降级（与 ADR 0037 决策 4「加载失败 fail-loud」同源立场）。默认
    `./steps` 不同：「没这个目录」是多数项目的常态、不是错，故只在存在时才用。
    返回 int（2）时调用方原样返回（同 `_load_and_plan`/`_setup_tunnel` 的失败即退出码惯例）。
    """
    steps_dir, err = _steps_dir_or_error(args)
    if err:
        _progress(err)
        return 2
    return steps_dir


def _resolve_steps_dir_for_backend(args) -> str | int | None:
    """`_resolve_steps_dir` + 云端后端清零（ADR 0037 决策 4）：云端后端 steps 构建在定制镜像里（0038），definition
    里的本机路径对云端 worker 无意义 → 该字段写 null；提交者显式给了则警告不拦（no-op，不改产物落点）。run/submit 共用，
    清零分支只有云端 submit 走到（run 给出云端后端已在入口以退出码 2 结束）。"""
    steps_dir = _resolve_steps_dir(args)
    if isinstance(steps_dir, int) or args.backend != "cloud":
        return steps_dir
    if args.steps_dir or getattr(args, "config_values", {}).get("steps_dir"):
        # 配置文件给的 steps-dir 同样提示（ADR 0053 决策 3 对本机后端专用项采用同一形态）
        _progress("注：--backend cloud 下 --steps-dir 不生效（配置文件里的 steps-dir 同样）——云端 worker 的确定性 step 构建在定制镜像里"
                  "（构建镜像时 COPY steps/），本机目录进不了容器")
    return None


# worker 自述（--capabilities）非零退出时接在诊断之后的两种成因，各消费点（run/submit 运行前检查、list-deterministic、plan，以及 doctor
# 与 list-engines 的不可用原因）同一句；写法与只接在 WorkerSelfDescribeError 之后的理由见 compose.SELF_DESCRIBE_CAUSES。
_SELF_DESCRIBE_CAUSES = compose.SELF_DESCRIBE_CAUSES


def _self_describe_failure(engine: str, error: Exception, *, outcome: str) -> str:
    """问能力自述失败时给使用方的那一句，本机执行之前的各调用点（`run` / `submit` 的运行前检查与停止宽限、`plan`）同一种写法：
    自述取到了而不兼容（WorkerIncompatibleError，含协议版本不同）时原样输出 compose 给的整句（ADR 0036 决策 4：各命令转述同一句），
    不加前缀；其余失败前面点明是哪个引擎的自述失败、命令怎样结束（outcome，如「拒绝运行」），worker 非零退出时另接两种成因。"""
    if isinstance(error, compose.WorkerIncompatibleError):
        return str(error)
    line = f"引擎 {engine} 的 worker 自述失败，{outcome}：{error}"
    return f"{line}\n{_SELF_DESCRIBE_CAUSES}" if isinstance(error, compose.WorkerSelfDescribeError) else line


def _preflight_worker_runtimes(jobs, steps_dir: str | None, *, require_session_warmup: bool = False) -> int | None:
    """本次 plan 用到的各引擎：worker 运行时能否定位 + 能力自述能否完成（ADR 0037 决策 3/4）。

    **用到的每个引擎都核一遍**（按引擎名的次序，ADR 0037 决策 4「加载失败 fail-loud」的「对本 run 用到的每个引擎以自述入口恒探一次」）：
    一个引擎被拒绝不跳过其余引擎，被拒绝的引擎各给出自己的说明（逐引擎的判断与写法见 `_preflight_engine_refusals`）；有任一个被拒绝即
    **以退出码 2 结束**，调用方不调度 job、不起后台推进进程。否则 `submit` 会「提交成功」后逐 job error、诊断只落 reconcile.log——那是
    静默降级（ADR 0037 决策 4「提交侧同样前置」）。
    定位到的每个引擎恰好问一次能力自述（没有定位到的不问），带的是这次解析到的 steps 目录：这一份自述同时给出「steps 加载成功 + 清单 +
    grace 下限」（ADR 0036「5.」），全部通过之后 `_cmd_run` 的 grace 下限（`compose.engine_min_grace`）命中同一份进程内缓存——本机 run
    每引擎只 spawn 一次自述。
    **只查本次用到的引擎**——另一个引擎没装不影响本次检查（dev 下 midscene 常态未装）。返回 2 或 None。
    云端后端不调用本函数：那个后端的 worker 在 Fargate 容器里运行，本机定位链无关。
    """
    cli_version = _installed_version()
    refused = False
    for engine in sorted({j.engine for j in jobs}):
        messages = _preflight_engine_refusals(engine, [j for j in jobs if j.engine == engine], steps_dir, cli_version=cli_version,
                                              require_session_warmup=require_session_warmup)
        for msg in messages:
            _progress(msg)
        refused = refused or bool(messages)
    return 2 if refused else None


def _preflight_engine_refusals(engine: str, engine_jobs, steps_dir: str | None, *, cli_version: str | None,
                               require_session_warmup: bool) -> list[str]:
    """执行前预检里一个引擎的判断：返回它被拒绝的说明（空表即通过）。按先后判，前一项不过即不判后一项：

    - 「一个引擎可用」由 `compose.check_engine` 判，与 doctor 的引擎行、list-engines 是同一处判断（ADR 0037 决策 7「各入口比什么」的
      doctor 一段本机一条）；这里只按本命令既定的写法转述它的结果。没有定位到 → 定位链给的指引：「运行时没装」是环境/配置问题，属
      「没开始执行就被拒」层，不该变成一批 job 级 `engine_error`（更不该运行到一半才发现）。定位到而问不成能力自述（`--capabilities`，
      ADR 0036「5.」：worker 非零退出、自述不兼容、取不到、`NOVA_ACT_TIMEOUT_S` 取值不合法）→ 转述其诊断（写法见 `_self_describe_failure`）。
    - `require_session_warmup`（本机后端给了 `--expose-local`，ADR 0051 决策 13「能力与拒绝点」）：worker 自述不声明会话预热支持
      （键缺失或为 false）即拒绝，在起隧道之前。
    - 两项目标检查（ADR 0048 决策 3、4）：这个引擎的 job 的测试目标不在它声明的 targets 里、或 job 墙钟预算超过该目标的会话上限，每个不合的
      job 一句。
    """
    check = compose.check_engine(engine, cli_version=cli_version, steps_dir=steps_dir)
    if check.not_found is not None:
        return [f"引擎运行时缺失，拒绝运行：{check.not_found}"]
    if not check.available:
        return [_self_describe_failure(engine, check.failure, outcome="拒绝运行")]
    caps = check.capabilities
    # 会话预热与云端提交按所选变体的记录核对是同一个判断（ADR 0051 决策 13「能力与拒绝点」）；它不满足即不再核这个引擎的目标，
    # 云端在一个引擎之内是同一次序（`_cloud_worker_image_refusals`）
    refused = _session_warmup_rejection(engine, caps) if require_session_warmup else None
    if refused is not None:
        return [refused]
    # 都在建立任何会话之前拒绝，不产生费用；归类为用例契约违约（改法在用例或命令行上）
    return _target_rejections(engine_jobs, caps)


def _cmd_list_deterministic(args) -> int:
    """按引擎列出确定性 step 清单（ADR 0036）：spawn worker 自述、CLI 只转述——core/CLI 不持有 pattern
    语义（ADR 0022「匹配放 worker」红线）。纯本地、零 AWS。"""
    steps_dir = _resolve_steps_dir(args)  # 自述入口同样加载 steps 目录 → 清单含定制 step（ADR 0037 决策 4）
    if isinstance(steps_dir, int):
        return steps_dir
    try:
        # 清单即能力自述对象的 deterministic_steps 键（ADR 0036「5.」「加键不加入口」：worker 只有两个非 job 入口）
        caps = compose.query_capabilities(args.engine, cli_version=_installed_version(), steps_dir=steps_dir)
    except compose.WorkerIncompatibleError as e:  # 自述不兼容（含协议版本不同）：与运行前检查同一句、原样输出（ADR 0036 决策 4）
        _progress(str(e))
        return 2
    except compose.WorkerSelfDescribeError as e:  # 与运行前检查同一口径（两种成因）
        _progress(f"list-deterministic 失败：{e}\n{_SELF_DESCRIBE_CAUSES}")
        return 2
    except (ValueError, RuntimeError) as e:  # 定位链 miss（消息自带安装指引）、其余取不到：消息本身即诊断
        _progress(f"list-deterministic 失败：{e}")
        return 2
    entries = caps["deterministic_steps"]
    # 每条 step 的实际可用目标是声明目标与该引擎支持目标的交集（ADR 0049 决策 3；交集与 step 级缺键语义都在 compose 一处实现，
    # 这里只消费）；声明了但该引擎不支持的部分单独注明——那条句柄永远不会被这个引擎调用，测试开发要看见。
    supported = compose.worker_targets(caps)
    rows = [(e, compose.step_targets(e)) for e in entries]
    if args.json:
        out = [dict(e, available_targets=compose.available_targets(declared, supported)) for e, declared in rows]
        print(json.dumps({"engine": args.engine, "deterministic_steps": out}, ensure_ascii=False, indent=2))
        return 0
    print(f"引擎 {args.engine} 的确定性 step（{len(entries)} 条；由该引擎 worker 的注册表维护）：")
    if not entries:
        print("  （空——该引擎当前没有注册任何确定性 step，全部 step 走 AI）")
        return 0

    def target_cell(declared: list[dict]) -> str:
        avail = compose.available_targets(declared, supported)
        missing = compose.unsupported_targets(declared, supported)
        text = compose.targets_label(avail) if avail else "（此引擎上无可用目标）"
        if missing:
            text += f"；声明了「{compose.targets_label(missing)}」，此引擎不支持"
        return text

    # 表格渲染（ADR 0047）：示例列是 feature 作者的复制源，放最前；关键字列只在条目有声明时有内容（缺省接受全部）；
    # 目标列列交集目标，带前提的条目附前提，不按目标过滤（ADR 0049 决策 6）
    print(render_table(["示例", "说明", "模式", "关键字", "目标"],
                       [[e.get("example", ""), e.get("description", "（无描述）"), e["pattern"],
                         " / ".join(e["keywords"]) if e.get("keywords") and len(e["keywords"]) < 3 else "任意",
                         target_cell(declared)]
                        for e, declared in rows],
                       wrap=[1, 4]))  # 示例与模式是复制源、不折断（ADR 0047 标识列）；说明与目标列可折
    return 0


def _engine_checks(steps_dir: str | None, *, ask: bool = True) -> "list[compose.EngineCheck]":
    """两个引擎各判一次能否在本机使用（`compose.check_engine`，与执行前预检同一处判断，ADR 0037 决策 7「各入口比什么」的 doctor 一段
    本机一条）。list-engines 与 doctor 共用；ask=False 只定位、不问能力自述（doctor 在 steps 目录有误时，ADR 0041 决策四）。"""
    cli_version = _installed_version()
    return [compose.check_engine(name, cli_version=cli_version, steps_dir=steps_dir) if ask
            else compose.locate_engine(name, cli_version=cli_version) for name in sorted(_names.ENGINES)]


def _located_text(worker: "compose.WorkerCmd") -> str:
    """定位链的结果写成一句：拉起命令，括注来源与工作目录（定位链给了工作目录时）。doctor 的引擎行与 list-engines 的表给同一组事实。"""
    return " ".join(worker.cmd) + f"（{worker.source}" + (f"；工作目录 {worker.cwd}" if worker.cwd else "") + "）"


def _engine_row(check: "compose.EngineCheck") -> dict:
    """list-engines --json 的一行（ADR 0041 决策三）：`available` 是可用与否；`cmd` / `cwd` / `source` 是定位链的结果，定位到即有、与可用
    与否无关（`cwd` 只在定位链给了工作目录时有值），没有定位到时为 null；`hint` 在没有定位到时是定位链给的处置指引，`reason` 在定位到而
    不可用时是原因，不适用时两者为 null。"""
    worker = check.worker
    return {"engine": check.engine, "available": check.available,
            "cmd": list(worker.cmd) if worker is not None else None,
            "cwd": worker.cwd if worker is not None else None,
            "source": worker.source if worker is not None else None,
            "hint": str(check.not_found) if check.not_found is not None else None,
            "reason": check.reason}


def _cmd_list_engines(args) -> int:
    """列出两个引擎在本机能否使用（ADR 0041 决策三）：每个引擎是可用、不可用（写原因，与 doctor 的引擎行同一句）、未定位到（写定位链的
    处置指引）三种之一，另给定位链的结果（拉起命令、工作目录、来源）。判断与执行前预检同一处（`_engine_checks`），所以要拉起每个定位到的
    worker 问一次能力自述，steps 目录与 doctor 由同一处解析（读项目配置文件那一层，ADR 0053 决策 1）。

    steps 目录有误时在入口以退出码 2 结束（标准输出不出表、--json 下不给文档）；配置文件没有通过入口校验时同样以退出码 2 结束（在分派
    之前）。其余情形**恒以退出码 0 结束**：引擎不可用或没有定位到是要展示的信息，不是命令失败。
    """
    steps_dir = _resolve_steps_dir(args)
    if isinstance(steps_dir, int):
        return steps_dir
    checks = _engine_checks(steps_dir)
    if args.json:
        print(json.dumps([_engine_row(c) for c in checks], ensure_ascii=False, indent=2))
        return 0

    def row(c: "compose.EngineCheck") -> list[str]:
        if c.worker is None:
            return [c.engine, "未定位到", "-", "-", str(c.not_found)]
        launch = " ".join(c.worker.cmd) + (f"（工作目录 {c.worker.cwd}）" if c.worker.cwd else "")
        return [c.engine, "可用" if c.available else "不可用", launch, c.worker.source, "-" if c.available else c.reason]

    print("本机各引擎能否使用（找到 worker 之后各问一次能力自述）：")
    # 表格渲染（ADR 0047）：拉起命令与说明（不可用的原因、没有定位到时的处置指引）是长文本，可折
    print(render_table(["引擎", "状态", "拉起命令", "来源", "说明"], [row(c) for c in checks], wrap=[2, 4]))
    return 0


def _cmd_doctor(args) -> int:
    """只读自检（ADR 0041 决策四）：一个入口、按组件分组；每项 {section, name, ok, required, skipped, detail}。

    **查哪一边由参数定**：命令行与项目配置文件合成之后给出云端后端（`--backend cloud`，或配置文件 `[common] backend = "cloud"`），或给了
    `--prefix`，即查云端（判据 `settings.uses_cloud_backend`），否则查本机。查本机列 cli、config、engines、steps 与只有 `aws.region` 一行的
    aws；查云端列 cli、config、aws（`aws.region`、`aws.identity`）、backend 与 provider。另一边的各组不出现，也没有它们的未查占位行；查云端
    时不解析 steps 目录（给了也不核目录在不在）。命令行上同时显式给了 `--backend local` 与 `--prefix` 的，入口已以退出码 2 结束
    （`_doctor_sides_gate`）。`aws.region` 两边同一条规则、必修（`_doctor_aws_region`）。
    **退出码只看 required 项**：全过则退出码为 0，任一 required 项 fail 则退出码为 2；required=False 的项失败只作能力展示（查本机时另一个
    引擎没定位到或不可用，查云端时容器引擎 daemon 没起、部署 provider 加载失败）。
    一行检查没有执行时记未查（skipped=True，恒 ok=True、required=False，原因在 detail）；哪些行算未查见 ADR 0041 决策四
    「未查是单独一种结果」条，各调用点只在那些情形下传 skipped=True。
    provider 段（查云端）经 deploy 接缝调 provider 可选的 `doctor(args) -> list[dict]`（部署方工具链归 provider 自查，入口只编排）。"""
    checks: list[dict] = []

    def add(section: str, name: str, ok: bool, detail: str, *, required: bool = True, skipped: bool = False,
            **fields) -> None:
        # 未查的行不报告问题、也不是必修：ok 与 required 在这里定死，调用点给的值不参与（ADR 0041 决策四）。fields 是这一行另带的
        # 结构化字段（如 backend.data_versions 的 data_versions），排在六个公共键之后
        checks.append({"section": section, "name": name, "ok": True if skipped else bool(ok),
                       "required": False if skipped else required, "skipped": bool(skipped), "detail": detail, **fields})

    add("cli", "version", True, f"{gherkai_release(_installed_version())}，Python {sys.version.split()[0]}", required=False)
    # 本次加载的配置文件（ADR 0053 决策 1）：排查「我改的配置为什么没生效」的第一眼
    cfg = getattr(args, "project_config", _config.NO_CONFIG)
    add("config", "file", True,
        str(cfg.path) if cfg.path is not None
        else "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）", required=False)

    # aws.region 先判：查本机时 engines.any 失败的说明要带这次解析出的 region 与 profile；这一行在查本机时排在 engines 与 steps 两组之后
    region_check = compose.check_aws_region(args.region, args.profile, **_identity_layers(args))
    region_ok, region_detail = _doctor_aws_region(region_check, args)
    engine_checks: "list[compose.EngineCheck]" = []
    if _uses_cloud_backend(args):
        add("aws", "region", region_ok, region_detail)
        if region_ok:
            # 云端目标交的是这一行解析出的 region：不再读一次 profile 配置；profile 照原样交给同一条解析链
            target = compose.resolve_cloud_target(prefix=args.prefix, region=region_check.region, profile=args.profile,
                                                  **_config_layers(args))
            _doctor_cloud(args, target, add)
        else:
            add("backend", "reachability", True, "未查：region 检查未通过", skipped=True)  # 失败本身由上一行必修项报
        _doctor_provider(args, add)
    else:
        engine_checks = _doctor_local(args, add, region_check)
        add("aws", "region", region_ok, region_detail)

    ok_all = all(c["ok"] or not c["required"] for c in checks)
    if args.json:
        print(json.dumps({"ok": ok_all, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        # 表格渲染（ADR 0047）：结果列 ✓ 查过且通过、✗ 必修项没过、- 查过而可选能力缺失、· 未查（淡显）；说明列由表格折行
        rows = []
        for c in checks:
            if c["skipped"]:
                mark, style = "·", DIM
            elif c["ok"]:
                mark, style = "✓", "green"
            elif c["required"]:
                mark, style = "✗", "red"
            else:
                mark, style = "-", "yellow"
            rows.append([styled(mark, style), f"{c['section']}.{c['name']}", c["detail"]])
        print(render_table(["结果", "检查项", "说明"], rows, wrap=[2]))  # 说明列可折，结果与检查项不折
        # provider 段只在查云端时出，这一句随之只在查云端时出
        if any(c["section"] == "provider" and not c["ok"] for c in checks):
            print("\n部署工具链有缺口（provider 段）：只影响 gherkai deploy / push-worker，不影响提交与本机运行")
        # 退出码 0 不说明每个引擎都可用：点名定位到却不可用的引擎与显式覆写的拉起命令解析不了的引擎，指向它们的引擎行；四级全 miss 的
        # 不点名（没装是寻常的状态，引擎行已给出处置指引）。--json 不为此另加键（ADR 0041 决策四 `engines` 一条）。engines 组只在查本机
        # 时出，这一句随之只在查本机时出；后半句只说本机执行：本机 worker 只由本机后端的执行前预检查
        named = [c.engine for c in engine_checks if (c.worker is not None and c.judged and not c.available)
                 or isinstance(c.not_found, compose.WorkerOverrideUnparsableError)]
        if ok_all and named:
            print(f"\n不可用的引擎：{'、'.join(named)}（原因见 {'、'.join(f'engines.{n}' for n in named)} 一行），"
                  f"用到{'它' if len(named) == 1 else '它们'}的 run 与本机后端的 submit 会在执行之前被拒绝")
        # 尾行括注符号的含义：有失败时注 ✗ 与 -，有未查行时注 ·（ADR 0041 决策四）
        legend = [] if ok_all else ["✗ 为必修", "- 为可选能力缺失"]
        if any(c["skipped"] for c in checks):
            legend.append("· 为未查，原因见说明列")
        print(("\n自检通过" if ok_all else "\n自检有失败项") + (f"（{'；'.join(legend)}）" if legend else ""))
    return 0 if ok_all else 2


def _doctor_sides_gate(args) -> int | None:
    """doctor 的命令行上同时显式给了 `--backend local` 与 `--prefix`：两者相抵，在入口以退出码 2 结束、不出检查项，与入参校验同一处理
    （ADR 0041 决策四「参数与所查那一边对不上时」）。按其中哪一个查都是替使用者选了一边。

    `main` 在合成项目配置文件之前调用：这时 `args.backend` 只是命令行上的值（argparse 的缺省为 None），配置文件里的 `backend = "local"`
    与命令行的 `--prefix` 不算相抵（命令行优先，查云端，ADR 0053 决策 2）。通过返回 None。"""
    if getattr(args, "command", None) == "doctor" and args.backend == "local" and args.prefix is not None:
        # 两个参数各指定了一边：只说发生了什么与两种改法
        _progress("--backend local 与 --prefix 不能同时给：--backend local 指定查本机，--prefix 指定查云端。"
                  "要查云端，去掉 --backend local；要查本机，去掉 --prefix。")
        return 2
    return None


# aws.region 一行里各层的说法（层次与顺序见 ADR 0053 决策 2）：region 取自哪一层、profile 取自哪一层
_REGION_ORIGINS = {compose.RegionSource.OPTION: "--region",
                   compose.RegionSource.AWS_REGION: "环境变量 AWS_REGION",
                   compose.RegionSource.AWS_DEFAULT_REGION: "环境变量 AWS_DEFAULT_REGION"}
_PROFILE_ORIGINS = {compose.ProfileSource.OPTION: "--profile", compose.ProfileSource.ENVIRONMENT: "环境变量 AWS_PROFILE"}
_NO_REGION = ("没解析出 region：给 --region，或设 AWS_REGION / AWS_DEFAULT_REGION，或在配置文件 [common] 里给 region，"
              "或让 --profile 指的 profile 配置里带 region")
_PROFILE_NOT_CHECKED = "；没有核 profile：本机没有装 AWS 的依赖，读不了 profile 的配置"


def _doctor_aws_region(check: "compose.RegionCheck", args) -> "tuple[bool, str]":
    """doctor 的必修行 `aws.region`，查本机与查云端同一条规则（ADR 0041 决策四 `aws` 一条）：(是否通过, 说明)。判断在
    `compose.check_aws_region`（先在本机核所用的 profile 存在，再解析 region；不取凭证、不发服务请求），这里只写说明：通过时写解析出的
    region 与它取自哪一层；profile 不存在、读本机的 AWS 配置出错、region 解析不出各一句。gherkai 没有解析出 profile 而 SDK 缺省所用的
    profile 不存在时（SDK 取到的名字来自环境变量 AWS_DEFAULT_PROFILE 或 AWS_PROFILE，含设为空值的情形，取法见 `compose.ProfileCheck`），
    说明点名这两个变量、不写那个名字：它不是 gherkai 解析出的值。"""
    cfg_path = getattr(getattr(args, "project_config", None), "path", None)
    if check.profile_check is compose.ProfileCheck.NOT_FOUND:
        if check.profile is None:
            return False, ("本机的 AWS 配置文件与凭证文件里都没有 AWS SDK 缺省所用的 profile（取自环境变量 AWS_DEFAULT_PROFILE 或 "
                           "AWS_PROFILE，设为空值的也算）：请改正或取消其中设了的那一个，或用 --profile 指定一个存在的 profile")
        origin = _PROFILE_ORIGINS.get(check.profile_source, f"配置文件 {cfg_path} 的 [common] profile")
        return False, (f"本机的 AWS 配置文件与凭证文件里都没有 profile {check.profile}（{_taken_from(origin)}）："
                       "请改正这个名字，或在 AWS 配置里加上这个 profile")
    if check.profile_check is compose.ProfileCheck.UNREADABLE:
        return False, f"读本机的 AWS 配置出错：{check.error}。请修正这份配置之后重新运行 doctor"
    note = _PROFILE_NOT_CHECKED if check.profile_check is compose.ProfileCheck.NOT_CHECKED else ""
    if check.region is None:
        return False, _NO_REGION + note
    source = check.region_source
    if source in _REGION_ORIGINS:
        origin = _REGION_ORIGINS[source]
    elif source is compose.RegionSource.CONFIG_FILE:
        origin = f"配置文件 {cfg_path} 的 [common] region"
    elif check.profile is not None:
        origin = f"AWS 配置里 profile {check.profile} 的 region"
    else:
        origin = "AWS 配置里缺省 profile 的 region"
    return True, f"{check.region}（{_taken_from(origin)}）{note}"


def _taken_from(origin: str) -> str:
    """「取自某一层」：中文与紧接的选项名之间留一个空格（「取自 --region」「取自环境变量 AWS_REGION」）。"""
    return f"取自 {origin}" if origin[:1].isascii() else f"取自{origin}"


def _cloud_doctor_cmd(check: "compose.RegionCheck") -> str:
    """查本机的 doctor 在 `engines.any` 失败时请人查云端的那条命令（ADR 0041 决策四 `engines` 一条）：`gherkai doctor --backend cloud
    --prefix <前缀> [--region R] [--profile NAME]`。查本机不解析前缀，前缀写占位；region 与 profile 是 `aws.region` 一行解析出的值，
    按照抄的云端命令的同一条规则带上（解析出了就带）。定位的一段由 `_cloud_locator` 拼出，与别的照抄命令同一处拼法。"""
    return " ".join(["gherkai", "doctor", *_cloud_locator(prefix=None, region=check.region, profile=check.profile)])


def _doctor_local(args, add, region_check: "compose.RegionCheck") -> "list[compose.EngineCheck]":
    """doctor 查本机的 engines 与 steps 两组（拆出来只为 `_cmd_doctor` 读得下去），返回各引擎的判断（人读尾行据它点名不可用的引擎）。

    每个引擎可用与否与 list-engines、执行前预检同一处判断（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）；判定它可用的那一次
    自述同时给出模型、目标与 step 加载三行。steps 目录有误时两组都不问自述：只定位，定位到的引擎行与聚合项记未查（ADR 0041 决策四）。
    先完成全部判断、再按段 add：文本视图的表格行按 add 的插入顺序排列，模型行若紧邻自身的加载行插入，engines / steps 两段会交错。"""
    steps_dir, steps_err = _steps_dir_or_error(args)
    engine_checks = _engine_checks(steps_dir, ask=not steps_err)
    unchecked = "未查：steps 目录有误（见 steps.dir 一行），没有问能力自述"
    for c in engine_checks:
        if c.worker is None:
            add("engines", c.engine, False, str(c.not_found), required=False)  # 没有定位到：可用与否已经得出，这一行查过
        elif not c.judged:
            add("engines", c.engine, True, f"{_located_text(c.worker)}；{unchecked}", skipped=True)
        elif c.available:
            add("engines", c.engine, True, _located_text(c.worker), required=False)
        else:
            add("engines", c.engine, False, f"{_located_text(c.worker)}；{c.reason}", required=False)
    usable = [c for c in engine_checks if c.available]
    # 聚合项由各引擎行推出：有一行可用即通过；没有可用的而有未查的即未查；都不可用即失败。恒必修：两个都不可用时本机后端一个 job 也起
    # 不来（ADR 0041 决策四）；只用云端后端的提交者由说明末尾那一句知道该查哪一边
    if usable:
        add("engines", "any", True, "至少一个引擎可用")
    elif not all(c.judged for c in engine_checks):
        add("engines", "any", True, unchecked, skipped=True)
    else:
        add("engines", "any", False,
            "两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝：本机后端一个 job 也起不来；"
            f"只用云端后端时，用 {_cloud_doctor_cmd(region_check)} 查云端")
    # 模型行：worker 自报「它起 job 时实际会用哪个模型」，让 env 覆盖过的机器一眼可见（ADR 0004「模型版本选择策略」）。目标行（ADR 0049
    # 决策 6）：该引擎 worker 支持的测试目标，带会话上限的目标附分钟数；不展示 requires、不支持设备不算失败。两行与下面的加载行都是纯展示，
    # 只对可用的引擎出、取自判定它可用的那一次自述；不可用的引擎不出，原因在它的引擎行（模型未知就别拿占位符冒充事实）。
    for c in usable:
        add("engines", f"model.{c.engine}", True, f"模型 {c.capabilities['model_id']}（本机 worker 自报）", required=False)
    for c in usable:
        add("engines", f"targets.{c.engine}", True,
            f"支持的测试目标：{compose.targets_label(compose.worker_targets(c.capabilities), with_requires=False, with_session_limit=True)}"
            "（本机 worker 自报）", required=False)

    if steps_err:
        add("steps", "dir", False, steps_err)
    elif steps_dir is None:
        add("steps", "dir", True, "无 steps/ 目录：只有内建确定性 step", required=False)
    else:
        add("steps", "dir", True, steps_dir, required=False)
    # 加载条数：可选的展示项。使用方 step 加载失败不单独成为必修项失败：它让这个引擎带着 steps 目录以非零退出，即不可用，原因在引擎行
    # （ADR 0041 决策四 `steps` 一条）
    for c in usable:
        add("steps", f"load.{c.engine}", True,
            f"{len(c.capabilities['deterministic_steps'])} 条确定性 step（含内建）" + ("" if steps_dir else "；无 steps/ 目录，仅内建"),
            required=False)
    return engine_checks


# aws.identity 失败时的一句：region 已由上一行核过，这一行只报取凭证与身份探针的失败（ADR 0041 决策四 `aws` 一条）；说明发生了什么、
# 凭证取自哪里与怎么办（ADR 0039）
_AWS_CREDENTIALS_UNAVAILABLE = ("AWS 凭证不可用：{e}（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 [common] profile 指定的 profile，"
                                "都没有给时取 AWS SDK 缺省的凭证来源）。请在这一来源配置可用的凭证（已过期的先刷新），再重新运行 doctor")


def _doctor_cloud(args, target, add) -> None:
    """doctor 查云端时 `aws.region` 通过之后的各行（拆出来只为 `_cmd_doctor` 读得下去）：身份 → 数据版本 → 资源 → 默认 worker variant →
    设备支持。

    身份是后面各项的前提，失败即结束（`backend.reachability` 记未查）。数据版本一行没有通过（未通过或失败）时，其后的云端各行不读、记为
    未查（ADR 0037 决策 7「各入口比什么」的 doctor 一段，ADR 0041 决策四「哪些行算未查」）：只出资源、默认 variant 与设备支持三组的头一行，
    三组之下各行的出现条件不变（默认 variant 指针与项目 ARN 都没有读，它们之下的行不出现）。数据版本通过之后，三组之间前一组失败不拦后一组。
    """
    try:
        ident = compose.probe_aws_identity(region=target.region, profile=target.profile)
    except Exception as e:
        add("aws", "identity", False, _AWS_CREDENTIALS_UNAVAILABLE.format(e=e))
        add("backend", "reachability", True, "未查：AWS 身份检查未通过", skipped=True)  # 失败本身由上一行必修项报
        return
    add("aws", "identity", True, f"身份 {ident['arn']}")
    compared = _doctor_data_versions(target, add)
    if compared is None:
        for name in ("resources", "worker.default", "devices.project"):
            add("backend", name, True, "未查：后端的数据版本检查未通过", skipped=True)  # 问题本身由上一行报
        return
    try:
        # 与 submit 的提交前检查同一个函数；不探测产物桶（ADR 0033 preflight 节「preflight 探哪些资源」条，ADR 0041 决策四）
        err = compose.preflight_cloud_resources(
            prefix=target.prefix, events_table=target.events_table,
            cluster=target.cluster, runs_table=target.runs_table,
            task_defs=[_names.task_def_name(target.prefix, e) for e in sorted(_names.ENGINES)],
            lambda_fns=target.detached_chain_lambdas, report_dir=args.report_dir,
            region=target.region, profile=target.profile)
        add("backend", "resources", err is None,
            err or "运行状态表、events 表、cluster、两引擎 task-def、三个 Lambda 都在；报告前缀与 --report-dir 一致")
    except Exception as e:
        add("backend", "resources", False, f"探资源失败：{e}")
    # 默认变体的逐引擎行拿镜像的协议版本与这一次读到的后端值比，不另读一次数据版本参数
    _doctor_worker_variants(target, add, backend_protocol_version=compared.backend.values[_names.WORKER_PROTOCOL_FIELD])
    _doctor_devices(target, add)


def _doctor_data_versions(target, add) -> "_data_versions.DataVersionsComparison | None":
    """doctor 的必修行 `backend.data_versions`（ADR 0041 决策四，比对规则在 ADR 0037 决策 7「各入口比什么」的 doctor 一段）。这一行通过时
    返回这一次的比较结果（读到的三个值在其中），没有通过（未通过或失败）时返回 None。

    按云端提交要的条件比：接口版本、记录格式版本与本 CLI 的 worker 协议版本三对都与后端相同才通过；参数不存在或读不懂是查过、未通过；
    读参数本身失败时这一行失败，说明点名参数与原错误。读与比经云端各命令开头的同一个函数（`data_versions.compare_with_backend`），说明是
    doctor 自己的（`data_versions.doctor_detail`：列三对值与两边的发行版本，不加固定话）；要显示后端的发行版本，所以读得到参数时总是另读
    一次版本戳。结构化字段 `data_versions` 的 `cli` 与 `backend` 各是三个值的对象，键同数据版本参数，后端无值或读取失败时 `backend` 为
    null。"""
    local = _data_versions.local_data_versions()
    try:
        compared = _data_versions.compare_with_backend(prefix=target.prefix, region=target.region, profile=target.profile)
    except _data_versions.DataVersionsReadError as e:
        add("backend", "data_versions", False, str(e), data_versions={"cli": local, "backend": None})
        return None
    except Exception as e:  # 读函数之外的意外（如缺 boto3）：同样是这一行的检查失败，不让 doctor 以回溯结束
        path = _names.ssm_path(target.prefix, _names.DATA_VERSIONS_KEY)
        add("backend", "data_versions", False, f"读取 {path}（这个后端记下的数据版本）出错：{e}",
            data_versions={"cli": local, "backend": None})
        return None
    passed = not compared.mismatches
    backend = compared.backend.values
    add("backend", "data_versions", passed,
        _data_versions.doctor_detail(compared, cli_version=_installed_version(), release=_backend_release(target)),
        data_versions={"cli": dict(compared.local), "backend": dict(backend) if backend is not None else None})
    return compared if passed else None


def _deploy_cmd(target: "compose.CloudTarget", rest: str = "…") -> str:
    """doctor 请部署方执行的 `gherkai deploy`：带与这套云端后端对应的部署 provider 名（`names.CLOUD_DEPLOY_PROVIDER`）与这条命令解析
    出的前缀、region 与 profile（ADR 0041 决策六「照抄的部署命令」一条）。`rest` 是 deploy 其余的选项，缺省写省略号。"""
    return compose.deploy_command(rest=rest, provider=_names.CLOUD_DEPLOY_PROVIDER, prefix=target.prefix, region=target.region,
                                  profile=target.profile)


def _doctor_worker_variants(target, add, *, backend_protocol_version: int) -> None:
    """doctor 的 `backend.worker.*` 各行：默认 variant 指针 → 逐引擎解析并判镜像能不能用 → 聚合项 → 停止宽限比对。指针缺失、读不到或
    读到的值不是合法的 variant 名即止于本组。

    逐引擎行（可选项）与云端提交是同一个判断（ADR 0037 决策 7「各入口比什么」的 doctor 一段云端一条、ADR 0041 决策四 `backend` 一条）：
    存在性之后经 `compose.check_variant_image` 拿镜像记下的 worker 协议版本与后端的比（`backend_protocol_version` 取自 `backend.data_versions`
    那一次读数），相同之后按本 CLI 的契约校验记录里的能力对象；协议版本不同或能力对象不合约定时这个引擎不可用，说明只陈述事实、不加
    固定话（doctor 照常往下查）。可用时说明带上镜像的 worker 协议版本。聚合项 `worker.any` 只计可用的引擎，必修。停止宽限比对的是
    task-def 的停止宽限，与镜像能不能用无关，照旧对解析到 revision 的引擎都比。"""
    # 默认 worker variant：先读指针，再**逐引擎**解析（单引擎团队不必为另一个引擎推镜像，同 submit 只按用到的引擎判）
    try:
        default_variant = compose.read_worker_default(prefix=target.prefix, region=target.region, profile=target.profile)
    except Exception as e:
        add("backend", "worker.default", False, f"读不到默认 worker variant 指针：{e}")
        return
    if default_variant is None:
        add("backend", "worker.default", False,
            f"后端没有默认 worker variant 指针——请部署方运行一次 {_deploy_cmd(target)} 初始化；"
            "或提交时用 --worker-variant 显式指定")
        return
    # 读到的原值整串核，与提交时解析默认指针同一处校验（`compose.check_worker_default`）：提交不接受的值，这里也不标为可用
    try:
        compose.check_worker_default(target.prefix, default_variant)
    except compose.WorkerDefaultInvalid as e:
        add("backend", "worker.default", False, f"{e}提交时用 --worker-variant 显式指定，或请部署方重设默认指针")
        return
    add("backend", "worker.default", True, f"默认 variant {default_variant}", required=False)
    usable_any = False
    revisions: dict[str, str] = {}  # 引擎 → 已解析的 revision ARN（供下面的停止宽限比对，只比解析得开的）
    for eng in sorted(_names.ENGINES):
        try:
            res = compose.resolve_worker_variant(
                prefix=target.prefix, variant=default_variant, engines=[eng],
                region=target.region, profile=target.profile)[eng]
        except Exception as e:
            add("backend", f"worker.{eng}", False, str(e), required=False)
            continue
        revisions[eng] = res.revision_arn
        check = compose.check_variant_image(res, backend_protocol_version=backend_protocol_version)
        if not check.protocol_matches:
            add("backend", f"worker.{eng}", False,
                _data_versions.variant_image_mismatch(res, backend=backend_protocol_version), required=False)
        elif check.violations:
            add("backend", f"worker.{eng}", False,
                check.capability_reason(prefix=target.prefix, cli_version=_installed_version()), required=False)
        else:
            usable_any = True
            add("backend", f"worker.{eng}", True,
                f"variant {res.variant} → {res.revision_arn}（镜像的 worker 协议版本 {res.worker_protocol_version}）", required=False)
    add("backend", "worker.any", usable_any,
        "至少一个引擎的默认 variant 镜像可用" if usable_any
        else "两个引擎的默认 variant 镜像都不可用：云端后端一个 job 也起不来（见上各引擎那行）")
    _doctor_worker_grace(target, add, revisions)


def _doctor_devices(target, add) -> None:
    """doctor 的 `backend.devices.project` / `backend.devices.sessions` 两行：设备支持是否已部署，以及项目里未结束的远程访问会话。

    项目 ARN 读部署写下的 SSM 参数（后端区域、doctor 的凭证与 profile，与提交侧同一个读函数，ADR 0051 决策 10）；没有即「部署未启用
    设备支持」，读到的值不是合法的项目 ARN 即项目一行失败（与提交侧同一处校验），两种都只出项目一行。有合法的项目 ARN 就列举其中未到
    COMPLETED 的会话（含排队中），逐条给控制台链接与手动停止命令——这是 ADR 0051
    决策 6 的泄漏护栏：SIGKILL 一类补发不到 Stop 的退出由 Device Farm 的 150 分钟上限封顶，doctor 让它看得见。doctor 只列举、
    不停止（会话归 worker 独自持有，列举结果判断不了会话是否仍在被某个 run 使用；CLI 也不持有 Stop 权限）。
    两行全是可选项：设备支持本身可选，未启用、无权限、有残留、读失败都只标 `-`，与停止宽限一行同一口径；读失败原样转述，
    不回落成「未启用」或「没有会话」。控制台链接与 explain 同源（`gherkai_core.device_session.console_url`）。
    Device Farm 模块在函数内导入：它属 `gherkai-runtime[aws]` 的部署与诊断面，`--help` 不为它加载。
    """
    from gherkai_core.device_session import console_url
    from gherkai_runtime import devicefarm

    path = _names.ssm_path(target.prefix, _names.DEVICE_FARM_PROJECT_KEY)
    try:
        project_arn = compose.read_device_farm_project(prefix=target.prefix, region=target.region, profile=target.profile)
    except Exception as e:
        # 无权限才列权限，其余（凭证、region、限流、网络）不说成权限问题；判定与 deploy 读同一记录共用一份错误码集合（ADR 0051 决策 10）
        hint = ("当前凭证没有读取这个参数的权限，需要该参数的 ssm:GetParameter 权限；补上后重新运行 doctor"
                if devicefarm.is_access_denied(e) and getattr(e, "operation_name", None) == "GetParameter"
                else "请排除凭证、region 与网络问题后重新运行 doctor")
        add("backend", "devices.project", False,
            f"读不到 Device Farm 项目参数（SSM 参数 {path}），设备支持是否启用未知：{e}。{hint}", required=False)
        return
    if project_arn is None:
        add("backend", "devices.project", False,
            "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此），"
            f"带设备目标的云端 run 会在提交前被拒。需要时请部署方用有 Device Farm 权限的凭证重新执行 {_deploy_cmd(target)}",
            required=False)
        return
    # 读到的原值整串核，与提交侧、部署命令同一处校验（`compose.check_device_farm_project`）：提交不接受的值，这里也不标为可用、不拿它列举
    try:
        compose.check_device_farm_project(target.prefix, project_arn)
    except compose.DeviceFarmProjectInvalid as e:
        add("backend", "devices.project", False,
            f"{e}。带设备目标的云端 run 会在提交前被拒；这个参数由 gherkai deploy 写入，通常是被手工改过，请部署方重新运行 "
            f"{_deploy_cmd(target)}，照它给出的办法把参数改回", required=False)
        return
    add("backend", "devices.project", True, f"Device Farm 项目 {project_arn}（{_names.DEVICE_FARM_REGION}）", required=False)
    try:
        sessions = devicefarm.list_open_sessions(project_arn, profile=target.profile)
    except devicefarm.DeviceFarmAccessDenied as e:
        add("backend", "devices.sessions", False,
            f"当前凭证没有列举远程访问会话的权限（{_names.DEVICE_FARM_REGION} 上对这个项目的 devicefarm:{e.operation}，{e.code}），"
            "无法检查是否有未结束的会话；补上这项权限后重新运行 doctor", required=False)
        return
    except Exception as e:
        add("backend", "devices.sessions", False,
            f"列举远程访问会话失败，无法检查是否有未结束的会话：{e}。请排除凭证与网络问题后重新运行 doctor；错误为项目不存在时，"
            f"部署记录的 Device Farm 项目已被删除，请部署方重新执行 {_deploy_cmd(target)}", required=False)
        return
    if not sessions:
        add("backend", "devices.sessions", True, "没有未结束的远程访问会话", required=False)
        return
    items = []
    for s in sessions:
        facts = [f"状态 {s.status or '未知'}"]
        if s.name:
            facts.append(f"名称 {s.name}")
        if s.created is not None:  # 服务返回的时刻换算到本机时区；换算不了时原样给出
            facts.append(f"创建于 {local_time_text(s.created) or s.created.isoformat(timespec='seconds')}")
        url = console_url(s.arn)
        items.append(f"{s.arn}（{'，'.join(facts)}）"
                     + (f"，控制台 {url}" if url else "")
                     + f"，停止命令 aws devicefarm stop-remote-access-session --region {_names.DEVICE_FARM_REGION} --arn {s.arn}"
                     # profile 与云端 gherkai 命令同一条规则（ADR 0041 决策六「照抄的云端命令」一条）：doctor 解析出了 profile 就带上
                     # 同一个名字，交给 SDK 缺省时不带。选项与值经 `compose.copyable_option` 拼出，值以连字符开头时 aws 同样要
                     # `--profile=值` 的写法
                     + (f" {compose.copyable_option('--profile', target.profile)}" if target.profile is not None else ""))
    add("backend", "devices.sessions", False,
        f"{len(sessions)} 个远程访问会话未结束（排队中的也计在内）。正在执行的 run 也有会话，停止前请确认没有 run 在使用它；没有 run 使用的会话"
        "会继续计费并占用设备，最长到 Device Farm 的 150 分钟上限。可在控制台查看，或用各条的停止命令停止（需要 "
        "devicefarm:StopRemoteAccessSession 权限）：" + "；".join(items), required=False)


def _doctor_worker_grace(target, add, revisions: dict) -> None:
    """doctor 的 `backend.worker.grace` 行：引擎 worker 自报的最短收尾宽限 vs 云端 task-def 的停止宽限。

    为何值得一行：云端后端的真实宽限是 task-def 期 `stopTimeout`（推进器停止 task 时由 ECS 按它等到强制终止，
    没有运行期的宽限参数）、且受 Fargate 平台上限约束，而引擎自报的下限可能更大（Nova 报的是单 act 上界 + 收尾余量）——这个
    结构性不满足是 ADR 0032 真容器校准结论 4 的**既定接受**（最坏情形：SIGTERM 落在一次会耗尽上界的 act 早期
    → 收尾被 SIGKILL 截断、会话靠 AgentCore 会话 TTL 兜底），故按**可选能力缺失**口径报（`-`、required=False），
    不是必修失败：它不挡任何一次正常的批量运行，只是把「这台后端的宽限够不够最坏情形」变成看得见的一行。
    比对面两侧各有前置：**只比已解析到 revision 的引擎**（没解析到的，上面 `backend.worker.<引擎>` 行已报）；
    **本机取不到这个引擎的最短收尾宽限就不比**：`compose.engine_min_grace` 的一切失败——显式覆写的拉起命令解析不了、没有定位到 worker、
    协议版本不同（它自报的值不按本版本解读）、其余的不可用——都按取不到处理，说明里写是哪一种原因（`_grace_skip_reason`，与
    `engines.<引擎>` 行同一句原因，协议版本不同时不加固定话）。
    查云端不列 engines 组，所以原因写在这一行；只用云端后端的提交者不必为这一行装运行时。一个引擎都没比到时整行记未查（没有解析到
    镜像的引擎，或解析到的引擎本机都取不到）；只要有一个引擎完成了比对、或读 task-def 本身出错，就按已做的部分给结果，没有比的引擎写进
    说明（ADR 0041 决策四）。
    文案不能只给「抬高」一条路：`stopTimeout` 的部署缺省就是 Fargate 平台硬顶（deploy_aws 的 DEFAULT_STOP_TIMEOUT_S
    取的就是 FARGATE_STOP_TIMEOUT_MAX_S），Nova 自报下限恒大于它 → 部署正常的后端上这一行对 Nova **恒为 `-`**；cli 不依赖
    deploy_aws，这一行也不按平台上限挑出其中一支，故文案分「未顶满可抬 / 顶满即接受」两支，别让部署方追一个 ADR 0032 已记录接受的残余。
    比对左侧用的是**本机** worker 自报的值：Nova 的 margin 可经宿主 env 覆盖、但 Fargate 容器 env 是显式枚举、
    容器内恒按缺省算——宿主覆盖过 margin 时这行偏保守（不会漏报）。
    """
    if not revisions:
        add("backend", "worker.grace", True, "未查：没有解析到镜像的引擎（见上 backend.worker.<引擎> 各行）", skipped=True)
        return
    details: list[str] = []
    not_compared: list[str] = []
    ok_all = True
    for eng, revision_arn in sorted(revisions.items()):
        try:
            need = compose.engine_min_grace(eng, cli_version=_installed_version())
        except Exception as e:
            # 取不到它需要的收尾宽限：这个引擎不比（不是这一行的检查失败），原因写进说明
            not_compared.append(f"{eng}: 没有比，本机取不到它的最短收尾宽限：{_grace_skip_reason(eng, e)}")
            continue
        try:
            stop_timeout = compose.read_task_def_stop_timeout(
                revision_arn, engine=eng, region=target.region, profile=target.profile)
        except Exception as e:
            ok_all = False
            details.append(f"{eng}: 读不到云端为它设的停止宽限（{e}）")
            continue
        if stop_timeout is None:
            ok_all = False
            details.append(f"{eng}: 云端没为它设停止宽限，无从判断 {need:g}s 的收尾够不够")
        elif need <= stop_timeout:
            details.append(f"{eng}: 收尾需 {need:g}s ≤ 云端停止宽限 {stop_timeout}s")
        else:
            ok_all = False
            # 后果按引擎的下限构成分写：Nova 的下限是单个 AI 操作的时长上界加收尾余量，只有停止落在一次长操作的早期才会截断；
            # 其余引擎（Midscene）的下限是收尾各段超时预算加余量之和、与 AI 操作时长无关，收尾实际耗时超过停止宽限即被截断，
            # 不限于某个停止时机；下限是最坏情形，低于它不等于每次停止都被截断，故只写「收尾较慢时可能」（ADR 0049 决策 5）。
            if eng == "novaact":
                consequence = ("极端情形（停止信号正好落在一次耗满时长上限的 AI 操作刚开始时）收尾会被强制终止："
                               "浏览器会话改由云端会话超时回收、该 scope 最后一两张截图可能没有保存至 S3")
            else:
                consequence = "收尾较慢时，worker 可能在释放会话或保存产物之前被强制终止"
            details.append(
                f"{eng}: 收尾需 {need:g}s > 云端停止宽限 {stop_timeout}s——{consequence}。"
                f"云端宽限尚未达到平台上限时，可让部署方运行一次 {_deploy_cmd(target, '--stop-timeout <秒数> …')} 提高超时配置；"
                f"已达平台上限时则无法再提高——这条差距来自平台限制，属已知并接受的代价，不必处理"
            )
    note = "。只提交、不在本机执行时不需要本机 worker"
    if len(not_compared) == len(revisions):  # 解析到的引擎本机都取不到：一项比对都没做
        add("backend", "worker.grace", True, "未查：" + "；".join(not_compared) + note, skipped=True)
        return
    add("backend", "worker.grace", ok_all, "；".join(details + not_compared) + (note if not_compared else ""), required=False)


def _grace_skip_reason(engine: str, error: Exception) -> str:
    """停止宽限比对取不到某个引擎的最短收尾宽限时，说明里写的那一种原因：显式覆写的拉起命令解析不了、没有定位到 worker、协议版本不同、
    其余的不可用。第一种写定位链给的那一句处置指引，与 `engines.<引擎>` 行同一句：使用方明确指了一个 worker 而它没有生效，报成没有定位到
    会把人引向重装（ADR 0037 决策 3「miss 语义」条）。后两种的原因句与 `engines.<引擎>` 行写的是同一句（`compose.EngineCheck.reason`：
    只陈述事实，协议版本不同时写两边的值、不加固定话）。"""
    if isinstance(error, compose.WorkerOverrideUnparsableError):
        return f"它的拉起命令没有生效（{error}）"
    if isinstance(error, compose.WorkerNotFoundError):
        return "本机没有定位到它的 worker"
    reason = compose.EngineCheck(engine, failure=error).reason
    if isinstance(error, compose.WorkerProtocolMismatchError):
        return f"它的 worker 协议版本不同（{reason}）"
    return f"它的 worker 不可用（{reason}）"


def _doctor_provider(args, add) -> None:
    """doctor 的 provider 段（只在查云端时出：部署工具链只用于部署云端后端）：按 entry point 结构化判「没装 / 装了多个 / 装了但坏 /
    装了且可自检」，别靠匹配错误文案。provider 段是**部署能力清单**，doctor 不知道这台机器要不要部署：装了但加载失败是可选项失败（云端
    提交用不到部署 provider，部署时 `gherkai deploy` 在入口点名加载失败的 entry point、以退出码 2 结束）；provider 自报的工具链缺项按它给的
    required（缺省可选），入口在人读尾行单独点出。没装、装了多个而未指名、装上的不提供自检三种情形记未查：有没有装已经查到，
    没有执行的是部署工具链的自检（ADR 0041 决策四）。"""
    eps = _deploy.provider_entry_points()
    if not eps:
        add("provider", "deploy-aws", True, "未装 [deploy-aws] extra（只有部署方需要）", skipped=True)
        return
    # doctor 没有 --provider：加载失败那一句只给重装一条出路
    provider, provider_name, perr = _deploy.resolve_provider(None, accepts_provider_option=False)
    if provider is None and len(eps) > 1:
        add("provider", "deploy-aws", True, perr or "装了多个部署 provider：本项未查", skipped=True)  # 不是故障，doctor 不替部署方猜哪个云
        return
    if provider is None:
        add("provider", "deploy-aws", False, perr or "provider 不可用", required=False)
        return
    if not hasattr(provider, "doctor"):
        add("provider", getattr(provider, "name", "provider"), True, "provider 未提供自检", skipped=True)
        return
    args.provider = provider_name  # 交给 provider 的 Namespace 都带选中它的 entry point 名（ADR 0037 决策 6 的 provider 契约）
    try:
        for c in provider.doctor(args):
            # 可选的 skipped（ADR 0037 决策 6 的契约）：同时报了 ok=False 的按它报告的问题输出，不让未查的标记盖住失败
            add("provider", c["name"], c["ok"], c["detail"], required=c.get("required", False),
                skipped=bool(c.get("skipped", False)) and bool(c["ok"]))
    except Exception as e:
        add("provider", getattr(provider, "name", "provider"), False, f"provider 自检出错：{e}", required=False)


def _finite_float(raw: str) -> float:
    """`--default-job-timeout` 的类型转换（ADR 0034「job timeout」节②）：只收有限数。`float()` 会收下 nan / inf / 1e400，而三路推进器一律用
    `>` 比较 deadline，它们会把预算静默变成「永不超时」；报错形态与 argparse 其它类型错一致（退出码 2）。"""
    import math

    try:
        v = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"须为数字（收到 {raw!r}）") from None
    if not math.isfinite(v):
        raise argparse.ArgumentTypeError(f"须为有限数（收到 {raw!r}）")
    return v


def _load_and_plan(args) -> "list | int":
    """plan / run / submit 的共享前置装配：votes、筛选值与 `--expose-local` 取值的校验 → 读 feature → plan
    → 拒绝零 scenario 批（筛空或不加筛选）。

    成功返回 `Job[]`；任一前置失败返回**退出码 2**（用例或配置违约、规模超出上限、读不到、语法错、`--expose-local` 的取值不是 origin，
    均"没开始执行就被拒"，对齐 docs/user-guide/running-and-results.md「退出码」一节的分层）。
    `--expose-local` 经 `tunnel.normalize_origin` 校验，归一化后的值写回 `args.expose_local`：plan 的标注行与
    `_setup_tunnel` 起隧道、映射 job 文本用的是同一个 origin；plan 因此同样报出取值错误，run / submit 在起隧道与落库之前拒绝。
    _cmd_plan 直接调它，_cmd_run 与 _cmd_submit 经 `_plan_and_preflight` 调它（曾各手抄一份、会漂移）。
    """
    # 0) 校验：投票次数取 1 到 5（ADR 0014「现状与未决」）。小于 1 与大于 5 是同一处检查，命令行与配置文件的取值都在这里核对，
    #    说明经 _option_origin 点名来源。小于 1 时 worker 执行 0 次 AI 断言：votes=0 全判失败（假阴性），votes<0 更危险，
    #    0 > 负数/2 恒成立，**零 AI 调用却全绿**（假阳性）。大于 5：五票仍判不稳的断言，问题在模型对这条断言判不准，投票只压随机
    #    抖动、治不了系统性判否；上限同时封住一个 step 的报告引用条数，是单条事件的大小有上界的来源之一（ADR 0024「字段语义」节
    #    「单条事件的大小」条）。入口拦截，不让坏值流进 definition 与 worker。
    votes = args.assertion_votes
    if not MIN_ASSERTION_VOTES <= votes <= MAX_ASSERTION_VOTES:
        if votes < MIN_ASSERTION_VOTES:
            why = "投票次数小于 1 会让 AI 断言不被执行"
        else:
            why = (f"{MAX_ASSERTION_VOTES} 票仍判不稳的断言，再增加票数也判不准，请改写这条断言的措辞或改成确定性 step；"
                   f"需要更多票数时分多次执行、合计各次的票")
        _progress(f"{_option_origin(args, 'assertion_votes')} 须为 {MIN_ASSERTION_VOTES} 到 {MAX_ASSERTION_VOTES} 之间的整数"
                  f"（收到 {votes}）：{why}")
        return 2
    # 筛选 flag 的空值拒收（ADR 0041 决策一）：空值静默降级成「不筛、这个 run 全做」是最贵的静默错误（整个 run 实际运行）
    for raw in (getattr(args, "tags", None) or []):
        if not {t.strip().lstrip("@") for t in raw.split(",") if t.strip().lstrip("@")}:
            _progress(f"--tags 的值不能为空（收到 {raw!r}）：想运行全部 scenario 就别给这个 flag")
            return 2
    for raw in (getattr(args, "scenario", None) or []):
        if not raw.strip():
            _progress("--scenario 的值不能为空：给 <文件>:<行号>、行号，或标题的一段文字")
            return 2
    for raw in (getattr(args, "scope", None) or []):
        if not raw.strip():
            _progress("--scope 的值不能为空：给报告里的 scope_id（@scope 的名字，或 <文件>:<行号>）")
            return 2
    # `--expose-local` 的 origin 校验（ADR 0035 决策 2）：判据与归一化只在 tunnel.normalize_origin 一处
    # （NgrokTunnel.start 与 map_origin_in_jobs 也调它），这里不另写一套；tunnel 模块只依赖标准库与 core，plan 不因此多加载重依赖。
    if getattr(args, "expose_local", None):
        from gherkai_runtime.tunnel import TunnelError, normalize_origin
        try:
            args.expose_local = normalize_origin(args.expose_local)
        except TunnelError as e:
            _progress(str(e))
            return 2
    # 1) 读 feature（组合根的事，core 不碰 FS）→ FeatureSource[]
    #    保序按 uri 去重：core 窄腰只接 uri 互异的列表，收集去重这类便利逻辑由调用方（组合根/CLI）负责
    #    （ADR 0025）——`gherkai run features/*.feature features/a.feature` 这类 glob+显式并列不该撞库级违约。
    #    去重键取 load_feature 算出的 uri，不在这里重抄一份路径归一规则（那规则的单一事实源在 load_feature）。
    features = []
    seen_uris: set[str] = set()
    dup_paths: list[Path] = []
    try:
        for f in args.features:
            src = compose.load_feature(f)
            if src.uri in seen_uris:
                dup_paths.append(f)
                continue
            seen_uris.add(src.uri)
            features.append(src)
    except UnicodeDecodeError as e:
        # 不是 UTF-8 编码：说明点名这个文件（解析之后的绝对路径，ADR 0041 决策六「输出里的本机路径」条）与第一个无法解码的字节的
        # 位置（从 1 数起），不带解码器的原话；与项目配置文件不是 UTF-8 时的说法一致。退出码 2，与 OSError 那一支相同
        _progress(f"读 feature 失败：{Path(f).resolve()} 不是 UTF-8 编码的文本，第 {e.start + 1} 个字节无法按 UTF-8 解码")
        return 2
    except OSError as e:
        # 不止「文件不存在」：给了目录（IsADirectoryError）/ 无读权限同属「没开始执行就被拒」的输入问题，一律以退出码 2 结束
        # （退出码分层见 ADR 0030 决定七「失败退出码分层」），不让它们以 traceback 形态逃出。
        _progress(f"读 feature 失败：{e}")
        return 2
    if dup_paths:
        # 点名被忽略的路径：使用方多半是 glob 撞了显式并列，也可能是打错了文件名，看得见才好判断。
        _progress(
            f"同一个 .feature 传了多次，已按一次算（忽略 {len(dup_paths)} 个重复路径："
            + "、".join(str(p) for p in dup_paths) + "）"
        )
    # 2) plan：.feature → Job[]（uri 互异/engine 冲突等违约 → FeatureContractError；gherkin 语法错 → FeatureParseError）
    try:
        # 获取预算（ADR 0051 决策 2）：项目配置 [devices] acquire-timeout-s > 内建 600 秒；设备 scope 的缺省墙钟与下限由它推出。
        project = getattr(args, "project_config", _config.NO_CONFIG)
        acquire_s = _devsel.acquire_timeout_for(project)
        cfg = PlanConfig(
            default_engine=args.default_engine,
            default_assertion_votes=args.assertion_votes,
            # 两层设定的缺省层（ADR 0019 @timeout / ADR 0034「job timeout」节）：标了 @timeout: 的 scope 按 tag 走；未标的用显式给出的
            # --default-job-timeout（None 即「未指定」，plan 层按目标补缺省；<=0 对任何目标取上限，三态原样传入、不在这里归一）。
            # 载体在 definition（Job.timeout_s），三路推进器（同步 schedule / 本机后台推进进程 / cloud）各自 enforce。
            default_job_timeout_s=args.default_job_timeout,
            default_desktop_job_timeout_s=DEFAULT_DESKTOP_JOB_TIMEOUT_S,
            default_device_job_timeout_s=acquire_s + DEFAULT_DEVICE_JOB_TIMEOUT_EXTRA_S,
            min_device_job_timeout_s=acquire_s + MIN_DEVICE_JOB_TIMEOUT_EXTRA_S,
            apps=project.app_ids(),  # 应用别名表（ADR 0053 [apps]）：别名 → 平台 → 包名或 bundle id，纯数据
        )
        select = _build_selector(args)
        jobs = plan(features, cfg, select=select)
        if not jobs and select is None:
            # 零 scenario 批（ADR 0041 决策一）：不加筛选时 plan 产出零个 job，同样以退出码 2 拒绝——零 job 的 run 判 passed、
            # 退出码 0 是空洞的成功（run 级聚合对空输入返回 passed 只是函数层兜底）。消息说清没有可执行的 scenario 并点名文件
            # （筛空那一条另列全部候选）；括号里只举常见原因：空文件、只有 Background 或只有 Rule 的文件同样走到这里。
            _progress("没有可执行的 scenario：" + "、".join(f.uri for f in features)
                      + " 里一个 scenario 都没有（常见原因：只有 Feature 头，或 Scenario Outline 的 Examples 没有数据行）")
            return 2
        if select is not None:
            # 筛选（ADR 0041 决策一）：筛空即以退出码 2 结束并列出全部候选——别静默运行空批；有筛掉的就打一行 N/M 让人/agent 确认没选错。
            # 候选与总数直接 parse（不再调一次 plan：那会把跨文件 scope 合并的 warning 打两遍），顺带带上 tags 便于改 --tags。
            from gherkai_core.parse import parse_feature
            everything = [p for f in features for p in parse_feature(f.uri, f.text)]
            picked = sum(len(j.scenarios) for j in jobs)
            if not jobs:
                _progress(f"没有 scenario 匹配 {_selection_label(args)}。可选的 scenario（id  标题  tags）：")
                for p in everything:
                    _progress(f"  {p.scenario.id}  {p.scenario.name}  {' '.join(p.tags)}")  # @scope:x 即 --scope x 的值
                return 2
            if picked < len(everything):
                _progress(f"筛选：{picked}/{len(everything)} scenario（{_selection_label(args)}）")
        # 引擎名校验（配置错在 plan 层即拦、以退出码 2 结束——否则 local run 要到起 job 时 resolver 才报错，那时已开始执行、只能给退出码 1
        # 且错误形态差）。--default-engine 已被 argparse choices 拦，此处兜的是 @engine tag 拼错。
        unknown = sorted({j.engine for j in jobs} - set(_names.ENGINES))
        if unknown:
            _progress(f"未知引擎 {unknown}（可用：{sorted(_names.ENGINES)}）——@engine tag 拼错？")
            return 2
        return jobs
    except FeatureContractError as e:
        # 前缀不预设原因：FeatureContractError 既有 tag 与配置的矛盾，也有规模超出上限、标识超长与重复给出的文件
        # （ADR 0025「一个 run 的规模上限」），原因与改法由说明本身给出；plan、run、submit 三处同一句。
        _progress(f"用例预检未通过，拒绝运行：{e}")
        return 2
    except FeatureParseError as e:
        _progress(f"feature 语法错误（gherkin 解析失败，含行:列）：\n{e}")
        return 2


def _validate_max_concurrency(args) -> bool:
    """`--max-concurrency` 入口校验（对齐 `--grace`/`--assertion-votes` 的入口校验惯例）。

    <1 不是「慢一点」而是**永远不动**：并发闸取 min(声明, cap) 后 <=0 会让 `plan_next` 永不提议起 job——
    三路推进器（同步 schedule / 本机后台推进进程 / cloud 推进器）都空转，run 提交出去却卡死在 pending。
    入口拦截（退出码 2「没开始执行就被拒」），不让坏值流进 definition。返回 False 表示调用方以退出码 2 结束。

    用 getattr 取值：`plan` 子命令没有这个 flag（纯本地不执行 job），取不到就不校验。
    """
    mc = getattr(args, "max_concurrency", None)
    if mc is not None and mc < 1:
        _progress(f"{_option_origin(args, 'max_concurrency')}={mc} 无效：须 ≥ 1（<=0 会让 run 永不起 job、卡死在 pending）")
        return False
    return True


def _validate_worker_variant(args) -> bool:
    """`--worker-variant` 入口校验 + 本机后端提示（对齐 `--max-concurrency` 的入口校验惯例，ADR 0038）。

    **校验点是 `names.validate_variant`**：variant 名就是 ECR 里的 tag，字符集、长度与保留名由那一处单点持有，推送方与
    提交侧的解析调的是同一处（ADR 0038「概念模型」节）。它不取发行版本，取不到本机发行版本时照常校验；坏名字在
    「没开始执行就被拒」层以退出码 2 结束，而不是拖到 preflight 读 SSM 后报一句绕远的「没有读到有效登记」。
    **本机后端只提示不校验**：该 flag 在 local 完全不参与（确定性 step 直接从 steps 目录读、不经镜像），
    对一个从不消费的值做硬校验没有意义——同云端后端遇到 `--steps-dir` 时「警告不拦」的口径。
    用 getattr 取值：只有 `submit` 有这个 flag（`run` 只有本机后端、不收它），取不到就不校验。返回 False 表示调用方以退出码 2 结束。
    """
    variant = getattr(args, "worker_variant", None)
    if variant is None:
        return True
    if getattr(args, "backend", None) != "cloud":
        _progress("--worker-variant 不生效：worker 镜像 variant 只作用于 --backend cloud"
                  "（本机后端的确定性 step 直接从 steps 目录读、不经镜像）")
        return True
    try:
        _names.validate_variant(variant)
    except ValueError as e:
        _progress(f"--worker-variant 无效：{e}")
        return False
    return True


def _plan_capabilities(jobs, steps_dir: str | None) -> "dict[str, dict | compose.WorkerUnavailableError] | int":
    """plan 的第一次 worker 查询：本次用到的每个引擎各取一次能力自述，先于匹配查询（ADR 0036 决策 4「匹配查询的前置」）。

    契约（含协议版本）由 `compose.query_capabilities` 当场核，与 `run` / `submit` 的执行前预检、`list-deterministic`
    同一道闸门——匹配查询的输入不带版本号，旧 worker 的回答形状可能完全合法，只有先核自述才看得出不兼容。
    返回 {引擎: 自述对象，或取不到时的 WorkerUnavailableError}：这一结果在本次 plan 内复用（目标拒绝、标注的目标交集都用它，
    取不到也不再重问），故自述取到时每引擎至多 spawn 两次（自述一次、匹配查询一次）。以下情形打诊断、返回退出码 2，
    都不发匹配查询；用到的引擎都问完才返回，每个这样的引擎各给一句（ADR 0037 决策 4「加载失败 fail-loud」：对本 run 用到的每个引擎
    恒探一次，与 `run` / `submit` 的执行前预检相同）：worker 非零退出（使用方 steps 加载失败，或这个 worker 不认能力自述这个入口）、自述与命令行工具不兼容
    （读不出协议版本、协议版本不同、其余部分不合约定，都原样输出 compose 给的那一句；在 job 模式先自检的 worker 不认这个入口时
    归读不出协议版本）、`NOVA_ACT_TIMEOUT_S` 取值不合法——plan 不比 `run` 宽。只有取不到（定位不到 worker、起不来、超时、输出不是
    合法 JSON，或输出里有按双精度读成无穷的数字、超出可读范围的整数）降级：那是环境问题，只让该引擎的目标不核对，匹配查询照发。
    """
    out: dict = {}
    refused = False
    for engine in sorted({j.engine for j in jobs}):
        try:
            out[engine] = compose.query_capabilities(engine, cli_version=_installed_version(), steps_dir=steps_dir)
        except compose.WorkerUnavailableError as e:
            out[engine] = e
        except (ValueError, RuntimeError) as e:  # 非零退出、自述不兼容与 NOVA_ACT_TIMEOUT_S 取值不合法，写法见 _self_describe_failure
            _progress(_self_describe_failure(engine, e, outcome="plan 拒绝出结果"))
            refused = True
    return 2 if refused else out


def _probe_deterministic_dispatch(jobs, steps_dir: str | None,
                                  capabilities: "dict[str, dict | compose.WorkerUnavailableError]") -> dict | None:
    """plan 的派发预期标注（ADR 0036 决策 4）：按引擎分组 step 文本、批量问 worker 命中结果。

    返回 {(scope_id, scenario_id, step_index): probe} 或 None（全部引擎都没问成）；命中条目在该 scope 目标上带运行期前提时，
    probe 另带 `requires`（ADR 0049 决策 6）。match 用**裸 step 文本**加关键字
    ——与 worker 实际执行时派发的匹配面完全一致（不 unquote、不拼 argument，ADR 0024；关键字只用于核对条目的
    keywords 声明，ADR 0050 决策 1）。
    `capabilities` 是 `_plan_capabilities` 先取到的那份结果（协议版本已在那一步核过），命中之后的目标交集用它、不再重问。
    按引擎 best-effort：某引擎的匹配查询取不到结果（WorkerUnavailableError）只让该引擎的 job 无标注（stderr 警告），
    不影响其他引擎与 plan 本体——**含定位链 miss**（该引擎运行时没装，ADR 0037 决策 3 明确 plan 保持本降级、不像
    run/submit 那样以退出码 2 结束）。其余失败原样抛出、由 `_cmd_plan` 以退出码 2 结束：典型是 worker 起来了但非零退出
    （WorkerSelfDescribeError：使用方 steps 加载失败，或 worker 拒绝了查询的输入、stderr 里陈述输入与它的形态不合；协议版本
    此前已在能力自述那一步核过）——降级成无标注等于静默把定制 step 换成 AI（ADR 0037 决策 4）。
    steps_dir 透传给 worker 查询入口，使标注反映使用方定制 step（ADR 0037 决策 4）。
    """
    by_engine: dict[str, list[tuple[tuple, dict, object]]] = {}
    for j in jobs:
        for sc in j.scenarios:
            for st in sc.steps:
                by_engine.setdefault(j.engine, []).append(((j.scope_id, sc.id, st.index), {"keyword": st.keyword, "text": st.text}, j.target))
    dispatch: dict = {}
    ok_any = False
    for engine, items in by_engine.items():
        try:
            probes = compose.match_deterministic(engine, [it for _, it, _t in items], cli_version=_installed_version(),
                                                 steps_dir=steps_dir)
        except compose.WorkerUnavailableError as e:
            _progress(f"（标注降级）引擎 {engine} 的确定性命中查询失败，该引擎 step 无派发标注：{e}")
            continue
        ok_any = True
        caps = capabilities.get(engine)
        if isinstance(caps, dict):
            available = _available_step_targets(caps)
        else:  # 自述取不到（上一步已记下原因）：命中照标确定性，只是不按 scope 目标核对
            _progress(f"（标注降级）引擎 {engine} 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性：{caps}")
            available = None
        for (key, item, target), probe in zip(items, probes):
            if not probe:  # AI=None 不进表，渲染端缺失即不标
                continue
            # 命中与目标无关（ADR 0050 决策 1），命中之后再看这条 step 在该 scope 的目标上有没有实现（声明与 worker 支持的交集，
            # ADR 0049 决策 3、6）：没有即走 AI——不进表（--json 里 deterministic 为 null）、stderr 说明原因，不标「确定性」
            avail = available.get(probe["pattern"]) if "pattern" in probe and available is not None else None
            if avail is not None:
                matched = [t for t in avail if t["device"] == target.device and target.ui_kind in t["ui_kinds"]]
                if not matched:
                    label = render.spaced(compose.target_label(target.device, target.ui_kind))
                    _progress(f"提示：scope {key[0]!r} 的 step「{item['text']}」命中确定性 step「{probe.get('description', probe['pattern'])}」，"
                              f"但这条 step 在{label}上没有实现，将由 AI 执行。")
                    continue
                # 与 scope 目标对应的交集条目带前提时附到命中结果上（ADR 0049 决策 6）：文本标注写明前提，--json 的
                # deterministic 带 requires 键、无前提省略。worker 注册期保证一个 step 在一个目标上只有一份实现，故至多一条。
                if matched[0].get("requires"):
                    probe = {**probe, "requires": list(matched[0]["requires"])}
            dispatch[key] = probe
    return dispatch if ok_any else None


def _available_step_targets(caps: dict) -> "dict[str, list]":
    """plan 标注用：该引擎每条确定性 step 实际可用的目标（声明与 worker 支持目标的交集，ADR 0049 决策 3），按模式索引。
    caps 是 `_plan_capabilities` 取到的那份自述（取不到时调用方不调本函数，标注退回「命中即标确定性」）。"""
    supported = compose.worker_targets(caps)
    return {e["pattern"]: compose.available_targets(compose.step_targets(e), supported) for e in caps["deterministic_steps"]}


def _check_tunnel_prerequisites(args) -> int | None:
    """给了 `--expose-local` 时先查隧道的两项前置：隧道组件装好且能加载、设了令牌的环境变量（ADR 0035 决策 1「前置条件」）。
    缺了打印那一句、返回 2；没给 `--expose-local` 时什么都不做（不导入隧道组件，装不装都没有影响，ADR 0037 决策 2c）。

    `run`、本机 `submit` 与云端 `submit` 经 `_plan_and_preflight` 共用这一处，排在补全运行定义、上传安装包与连云端之前，缺前置时
    不上传、不起后台进程、不连 AWS；`plan` 不调（它不起隧道）。三种宿主起隧道时经同一处导入，同一情形给出同一句。"""
    if not getattr(args, "expose_local", None):
        return None
    from gherkai_runtime import tunnel as _tunnel

    try:
        _tunnel.make_tunnel(args.tunnel).check_prerequisites()
    except _tunnel.TunnelError as e:
        _progress(str(e))
        return 2
    return None


def _local_report_root(args) -> "Path | int":
    """本机后端的报告目录：解析成绝对路径（解析其中的符号链接，ADR 0054 决策四「边界检查」一条），再做路径长度的入口检查（ADR 0030
    决定四「报告目录的路径长度」条，判据在 `compose.report_dir_too_long`）。不过即打印那一句、返回 2，什么都不建。

    凡用本机报告目录的命令都经这一处取它，在第一次访问报告目录之前：`run`（生成记录时）与本机 `submit` 在前置检查里、判断报告目录
    所在的文件系统之前（`_check_report_dir_boundary`）；本机的 `status`（含 `--wait`）、`explain`、`list-runs`、`settle-runs` 在云端
    分支之后。云端后端（报告落点是键前缀）与 `run --no-report` 不经这里。解析只在这里做一次：各命令输出里的报告目录、run 目录与文件
    位置，以及给使用者照抄的整条命令带的 `--report-dir`（与 `--backend local` 一起经 `compose.local_locator` 拼出），都用这里的结果，
    不回显使用者原样给的写法（ADR 0041 决策六「输出里的本机路径」）。路径能否按 UTF-8 编码不在这里查：只有会起 worker 的 `run` 与本机
    `submit` 查（`_check_report_dir_boundary`），这样的报告目录里没有起过 worker 的 run，查看类命令照常读它。"""
    report_root = Path(args.report_dir).resolve()
    too_long = compose.report_dir_too_long(report_root)
    if too_long is not None:
        _progress(_report_dir_too_long_message(too_long))
        return 2
    return report_root


def _check_report_dir_boundary(args) -> "Path | int | None":
    """本机后端报告目录在前置检查里的三项（ADR 0030 决定四「报告目录的路径长度」条与「报告目录的路径能按 UTF-8 编码」条；ADR 0054
    决策四「前置检查里的一次」）：先经 `_local_report_root` 做路径长度的检查（超长路径的打开会得到「名字太长」，不先查就会被报成写记录
    失败）；再查路径能否按 UTF-8 编码（`compose.report_dir_not_utf8`），不能即打印 `_report_dir_not_utf8_message` 的那一句、返回 2——
    这一项只在这里查，不放进 `_local_report_root`，查看类命令不查；最后做边界检查——报告目录所在的文件系统不在本平台的清单里、或判断
    不了，打印 `_filesystem_rejected_message` 的那一句、返回 2；打开报告目录（或它最近一层已存在的上级）失败（路径上有文件、没有权限、
    符号链接成环）打印写记录失败的那一句、返回 2。都过了返回解析之后的报告目录，之后建 run 与交给后台推进进程的都是这一个路径。云端
    后端与 `run --no-report` 不建本机 run，什么都不做、返回 None。

    `run` 与本机 `submit` 经 `_plan_and_preflight` 共用这一处，排在补全运行定义、上传安装包、起隧道之前；本机 `submit` 由提交进程
    自己做，不过时不启动后台推进进程。这一次只为早拒：判断只读、什么都不建，保证来自建 run 时对暂存目录同一次打开的判断与取锁
    （`run_dir.create_run_dir`），前置检查之后报告目录被换掉也由那里挡住。"""
    if args.backend == "cloud" or getattr(args, "no_report", False):
        return None
    from gherkai_core.adapters.run_store import run_dir

    report_root = _local_report_root(args)
    if isinstance(report_root, int):
        return report_root
    not_utf8 = compose.report_dir_not_utf8(report_root)
    if not_utf8 is not None:
        _progress(_report_dir_not_utf8_message(not_utf8))
        return 2
    try:
        check = run_dir.check_report_dir(report_root)
    except OSError as e:
        _progress(_record_not_written_message(e, report_dir=report_root))
        return 2
    if check.verdict is not run_dir.Boundary.INSIDE:
        _progress(_filesystem_rejected_message(check))
        return 2
    return report_root


def _tunnel_established_line(origin: str, public_url: str) -> str:
    """公网地址那一行（ADR 0035 决策 3「公网地址那一行」）：三种组合同一句。前台 `run` 在建成隧道时打出，两种 `submit` 由提交进程
    在收到后台进程的回报之后打出。不报存活时长：隧道随持有它的进程退出而关闭，没有另一个时长。"""
    return (f"隧道已建立：{origin} → {public_url}"
            "（访问受本次运行专用的会话保护；持有隧道的 gherkai 进程退出时隧道随之关闭）")


def _setup_tunnel(args, jobs, *, closes_at: datetime) -> "tuple[list, dict | None, object | None] | int":
    """前台 `run` 的 `--expose-local`：起隧道并映射运行定义（编排在 `tunnel_host.start_tunnel_for_jobs`，ADR 0035 决策 1、2、4）。

    `closes_at` 是本 run 的到点时刻（运行期限加 300 秒，`deadline.run_times` 算出），写进流量策略的到点拒绝。返回 (jobs, headers,
    info)——没给 `--expose-local` 时 (jobs, None, None)；隧道起不来时原样打印那一句、返回 2（「没开始执行就被拒」，与运行前检查
    同一层）。关闭会话由调用方登记（前台 `run` 经 atexit）。
    """
    if not getattr(args, "expose_local", None):
        return jobs, None, None
    from gherkai_runtime import tunnel as _tunnel
    from gherkai_runtime import tunnel_host

    try:
        setup = tunnel_host.start_tunnel_for_jobs(
            jobs, local_origin=args.expose_local, provider=args.tunnel, closes_at=closes_at)
    except _tunnel.TunnelError as e:
        _progress(str(e))
        return 2
    _progress(_tunnel_established_line(args.expose_local, setup.info.url))
    return list(setup.jobs), setup.extra_http_headers, setup.info


def _plan_and_preflight(args, *, list_jobs: bool) -> "Prepared | int":
    """`run` 与 `submit` 的共享前置（同一序列，次序本身是判据）：入口 flag 校验 → plan → 隧道的前置检查 → 本机后端报告目录的
    边界检查 → steps 目录解析 → 本机后端 worker 运行时 preflight → 设备选择与安装包定位（含本机后端的项目 ARN 与应用桶的取值）。
    成功返回 `Prepared`（全部已解析的输入）；任一步失败返回**退出码**（调用方原样返回）。

    **整块只碰本机、不碰 AWS、不起隧道、不落库**（给了 `--expose-local` 时导入一次隧道组件做前置检查；末步之前给了 steps 目录时会起
    本地瞬时 worker 子进程做自述——非执行 job）——故排在调用方各自的选项校验、起隧道 / 探云端资源 / 落库之前，让配置错落在
    「没开始执行就被拒」层（各步自己的判据见 `_validate_max_concurrency` / `_validate_worker_variant` / `_load_and_plan` /
    `_check_tunnel_prerequisites` / `_check_report_dir_boundary` / `_resolve_steps_dir_for_backend` / `_preflight_worker_runtimes` /
    `_device_selections` / `_app_entries`）。抽出的理由同 `_load_and_plan`：run 与 submit 曾各手抄一份、会漂移。
    本机后端**要碰 AWS 的两步**（项目 ARN 的账号比对、安装包上传）与随后的写前校验不在这里：它们在 `submission.complete_local_definition`，
    由调用方在自己的选项校验（`run` 的 `--grace`）之后、起隧道之前调——配置错的 run 不该先上传几百 MB 再被拒。云端后端对应的两步在
    `submission.complete_cloud_definition`，由云端 `submit` 在数据版本比对与资源 preflight 之后调。
    `list_jobs`：`run` 在计数行后再逐 job 打一行（scope/engine/scenario 数）；`submit` 只打计数行（进度看 `status`）。
    """
    if not _validate_max_concurrency(args):  # 最早：读 feature/起隧道/preflight 之前（真零副作用）
        return 2
    if not _validate_worker_variant(args):   # 同上层（入口校验，ADR 0038）；本机后端在此只打一行「不生效」
        return 2
    jobs = _load_and_plan(args)  # votes/筛选值校验 + 读 feature + plan（前置失败返回退出码 2）
    if isinstance(jobs, int):
        return jobs
    # 隧道的两项前置紧接 plan（origin 已在上一步归一化）：早于 steps 目录、worker 预检、设备选择、安装包与账号比对，
    # 云端的各道闸都在本函数之后，缺前置时不连 AWS（ADR 0035 决策 1「前置条件」）
    bad = _check_tunnel_prerequisites(args)
    if bad is not None:
        return bad
    # 本机后端报告目录的路径长度与边界检查（前置检查里的那一次）：同在不起隧道、不上传、不启动后台推进进程这一层，见
    # _check_report_dir_boundary；过了即得到解析之后的报告目录，随 Prepared 交给建 run 的一方
    report_root = _check_report_dir_boundary(args)
    if isinstance(report_root, int):
        return report_root
    # 进度走 stderr（不受 --json 开关；stdout 始终只放核心产出）
    _progress(f"plan: {len(jobs)} job(s)  (default_engine={args.default_engine})")
    if list_jobs:
        for j in jobs:
            _progress(f"  - scope={j.scope_id!r} engine={j.engine} target={j.target.as_text()} scenarios={len(j.scenarios)}")

    # 使用方确定性 step 目录（ADR 0037 决策 4）：解析一次 → 写进 definition + 注给本进程/宿主起的 worker。
    steps_dir = _resolve_steps_dir_for_backend(args)
    if isinstance(steps_dir, int):
        return steps_dir
    # worker 运行时 preflight（ADR 0037 决策 3 miss 分叉）：**仅本机后端**——worker 在本机 spawn，定位链 miss
    # 要在 spawn/提交之前以退出码 2 结束，不该变成一批 job 级 engine_error（submit 更坏：「提交成功」后逐 job error、
    # 诊断只落后台日志）。云端后端 worker 在 Fargate，本机没有也正常（那个后端探镜像/task-def，见 `_submit_cloud`）。
    if args.backend != "cloud":
        # --expose-local 下另要求 worker 声明会话预热支持（ADR 0051 决策 13）：在起隧道之前拒绝，不需要拆
        miss = _preflight_worker_runtimes(jobs, steps_dir, require_session_warmup=bool(getattr(args, "expose_local", None)))
        if miss is not None:
            return miss
    # 设备选择（ADR 0053 决策 4）两个后端都在这里解析：纯本地、零 AWS；未指定设备在提交前以退出码 2 结束（不自动挑设备）。
    selections = _device_selections(args, jobs)
    if isinstance(selections, int):
        return selections
    bad = _require_device_selections(selections)
    if bad is not None:
        return bad
    entries = _app_entries(args, jobs)  # 安装包存在性（零 AWS）：两个后端都在提交前核
    if isinstance(entries, int):
        return entries
    prepared = Prepared(jobs=jobs, steps_dir=steps_dir, device_selections=selections, app_entries=entries,
                        report_root=report_root)
    if args.backend != "cloud":
        # 本机后端：项目 ARN 与应用桶的取值（选项 / 环境变量 / 配置文件，含 ARN 形态核对）在这里，零 AWS、缺失即以退出码 2 结束；
        # 要碰 AWS 的账号比对与上传、以及随后的写前校验在 submission.complete_local_definition（调用方在自己的选项校验之后调）。
        project = _local_project_arn_value(args, selections)
        if isinstance(project, int):
            return project
        bucket = _local_app_bucket(args, entries)
        if isinstance(bucket, int):
            return bucket
        if project is not None:
            prepared.local_project_arn, prepared.local_project_source = project
        prepared.local_app_bucket = bucket
    # 云端后端：项目 ARN 读 SSM、安装包进产物桶，放在数据版本比对与资源 preflight 之后（云端 submit 调 submission.complete_cloud_definition）
    return prepared


def _build_run_meta(jobs, *, times: "deadline.RunTimes", max_concurrency: int, steps_dir: "str | None",
                    tunnel_headers: "dict | None", warmup_url: "str | None", worker_protocol_version: int) -> RunMeta:
    """组装 definition（ADR 0016/0027）：新 run_id + 创建时刻 + jobs + 运行期限 + run 级执行参数。

    三种建 run 的一方共用：前台 `run`、本机后台推进进程（`_advance_submitted`）、云端 `submit`；run_id 在此生成，调用方从
    `run_meta.run_id` 取回。不读命令行参数、不读钟、不算期限：创建时刻与期限都在 `times` 里（`deadline.run_times` 由创建时刻那一次
    读数算出，ADR 0054 决策二「落点是运行定义」），run_id 的时间前缀也取那一次读数（ADR 0027「run_id：归集索引的主键」）。
    `steps_dir` 在云端后端恒 None（`_resolve_steps_dir_for_backend` 已清零）；`tunnel_headers` 是隧道注入的额外请求头（ADR 0035
    决策 4），空表归一成 None；`warmup_url` 是隧道的会话预热地址（ADR 0051 决策 13），与额外请求头在隧道模式下恒成对出现、不经隧道
    都为 None。云端的 worker variant 两个字段由调用方另行合入。`worker_protocol_version` 是这个 run 记下的 worker 协议版本（ADR 0037
    决策 7「各入口比什么」里「运行定义记下 worker_protocol_version」一段）：本机两种建 run 的一方传本 CLI 的 `WORKER_PROTOCOL_VERSION`
    （执行之前已与本机 worker 比过），云端 `submit` 传命令开头那一次读到的后端的值（已与本 CLI、所选镜像的值比过）。
    """
    return RunMeta(
        run_id=compose.new_run_id(times.created), created_at=times.created_at, jobs=tuple(jobs),
        deadline_at=times.deadline_at, worker_protocol_version=worker_protocol_version,
        extra_http_headers=tuple(tunnel_headers.items()) if tunnel_headers else None,
        max_concurrency=max_concurrency,
        steps_dir=steps_dir,
        cli_version=_installed_version(),  # 写出版本只记不比（ADR 0037 决策 7）；未装成包为 None
        session_warmup_url=warmup_url,
    )


_PLATFORM_NAMES = {"darwin": "macOS", "linux": "Linux"}  # 说明里的平台名，键同 run_dir.ALLOWED_FILESYSTEMS


def _allowed_filesystems_text() -> str:
    """说明里的清单片段，按 `run_dir.ALLOWED_FILESYSTEMS` 的次序拼出，如「macOS 支持 apfs；Linux 支持 ext4、tmpfs」。"""
    from gherkai_core.adapters.run_store import run_dir

    return "；".join(f"{_PLATFORM_NAMES.get(platform, platform)} 支持 {'、'.join(types)}"
                     for platform, types in run_dir.ALLOWED_FILESYSTEMS.items())


# 边界检查不过时说明里的对象与结果（`_filesystem_rejected_message` 的两个参数）：缺省是建 run 一侧对报告目录的那一句
_REPORT_DIR = "报告目录"
_RUN_DIR = "run 目录"
_SETTLE_REJECTED_OUTCOME = "没有处理其中的 run"
_WAIT_REJECTED_OUTCOME = "本命令不等待它，也没有改动它的记录"


def _filesystem_rejected_message(check: "run_dir.BoundaryCheck", *, subject: str = _REPORT_DIR,
                                 outcome: str = "没有建立 run") -> str:
    """本机后端的目录没有通过边界检查时的一句（ADR 0054 决策四）：前置检查里的那一次（`_check_report_dir_boundary`）与建 run 时被拒
    （`_run_record_failure` 收到的 `RunDirRejected`）同一函数、同一句，前台 `run` 与本机 `submit` 相同；`settle-runs` 对报告目录、
    等待中的 `status --wait` 对 run 目录的那一次也经这里，只换说明里的对象（`subject`）与本命令因此没有做的事（`outcome`）。类型不在
    清单里时说出检测到的类型（报告目录还不存在时另说按哪一层上级判断的）；判断不了时说出原因。原因、处理办法与清单三样都在句子里。

    判断不了时另给云端后端这条出路：原因可能在整台机器上（平台不是 macOS 或 Linux、读不到挂载信息），这时换哪个目录都判断不了。
    这一句对判断不了的各种原因都一样，不按原因片段分支：原因片段只供人读。"""
    from gherkai_core.adapters.run_store import run_dir

    why = f"在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，{outcome}。"
    move = f"请把报告目录（--report-dir 选项，或配置文件里的 report-dir）换到本机磁盘上的目录（{_allowed_filesystems_text()}）"
    if check.verdict is run_dir.Boundary.UNKNOWN:
        return (f"无法判断{subject} {check.requested} 所在的文件系统（{check.unknown_reason}）：{why}{move}"
                "；仍然判断不了时可以改用云端后端。")
    if check.checked != check.requested:
        where = (f"{subject} {check.requested} 还不存在，按最近一层已存在的上级 {check.checked} 判断，"
                 f"它所在的文件系统是 {check.fs_type}")
    else:
        where = f"{subject} {check.requested} 所在的文件系统是 {check.fs_type}"
    return f"{where}，本机后端不支持：{why}{move}；多台机器共用运行记录请用云端后端。"


def _report_dir_too_long_message(too_long: "compose.ReportDirPathTooLong | compose.ReportDirNameTooLong") -> str:
    """报告目录没有通过路径长度的入口检查时的一句（ADR 0030 决定四「报告目录的路径长度」条）：各命令、前台与后台同一句，两种情形
    两句（路径太长；路径里有一层名字太长），选哪一句看结果的类型、不看文字。说出了什么问题与怎么办。"""
    how = "请换一个路径较短的报告目录（--report-dir 选项，或配置文件里的 report-dir）。"
    if isinstance(too_long, compose.ReportDirPathTooLong):
        return (f"报告目录 {too_long.path} 的路径太长（解析之后共 {too_long.total_bytes} 字节）：本机后端只使用路径不超过 "
                f"{too_long.limit_bytes} 字节的报告目录，每个 run 的记录、事件库与产物都放在它下面，路径再长就建不出或打不开。{how}")
    return (f"报告目录 {too_long.path} 的路径里有一层名字太长（{too_long.name}）：所在的文件系统不接受这样长的名字，"
            f"这个报告目录建不出来。{how}")


def _report_dir_not_utf8_message(not_utf8: "compose.ReportDirNotUtf8") -> str:
    """报告目录的路径不能按 UTF-8 编码时的一句（ADR 0030 决定四「报告目录的路径能按 UTF-8 编码」条）：`run` 与本机 `submit` 在前置
    检查里给它（`_check_report_dir_boundary`），前台与后台同一句。说出了什么问题与怎么办。

    回显的路径先按文件系统编码还原成字节，再把不是 UTF-8 的字节写成 `\\xff` 的形式，与使用者手里的字节一致；直接打印字符串会显示成
    解释器内部的代理码元（`\\udcff`）。"""
    shown = os.fsencode(not_utf8.path).decode("utf-8", "backslashreplace")
    return (f"报告目录 {shown} 的路径里有不能按 UTF-8 编码的字符：执行时引擎 worker 报告的产物位置由这个路径拼成，必须能按 UTF-8 写出。"
            "请换一个各层名字都按 UTF-8 编码的报告目录（--report-dir 选项，或配置文件里的 report-dir）。")


def _record_not_written_message(e: BaseException, *, report_dir) -> str:
    """写这个 run 的记录失败、记录还没有写下时的一句：`_run_record_failure` 在 `created` 为假时给它，前置检查里打不开报告目录时
    （`_check_report_dir_boundary`）也给它。"""
    return (f"在报告目录 {report_dir} 里写这个 run 的记录失败：{e}。还没有开始执行；"
            "请检查这个目录的读写权限与所在磁盘的剩余空间后重新执行。")


def _unended_run_remedy(run_id: str, *, report_dir, again: str) -> str:
    """管它的进程退出而 run 未结束的各出口共用的尾句（ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）：给出把这个 run 记为已
    结束的 `settle-runs` 整条命令，前台与后台同一说法；`again` 是「执行」或「提交」，按这个 run 出自 `run` 还是 `submit` 取，这是
    方式固有的差别。"""
    return (f"请检查这个目录所在磁盘的剩余空间与读写权限，再用 {compose.settle_runs_command(run_id, report_dir=report_dir)} "
            f"把这个 run 记为已结束，然后重新{again}。")


# 出自 `run` 与出自 `submit` 的 run 在说明里怎样说「再来一次」（`_unended_run_remedy` 的 again）
_AGAIN_RUN = "执行"
_AGAIN_SUBMIT = "提交"


def _run_record_failure(e: BaseException, *, report_dir, run_id: str, created: bool, again: str = _AGAIN_RUN) -> str:
    """本机建 run 失败时的一句（ADR 0030 决定七；前台 `run` 与本机后台推进进程同一函数、同一句，都以退出码 2 结束、不打回溯）。

    按这个次序分开说：报告目录没有通过边界检查（`RunDirRejected`，与前置检查里被拒时同一句）；给 run 的目录加锁失败
    （`LifetimeLockUnavailable`，ADR 0054 决策三「结果的判读」）；暂存目录连续被另一个进程占着（`StagingContended`）；run 已存在
    （只认 `RunAlreadyExists`：以 run 标识命名的位置被文件或符号链接占着时改名以别的错误失败，按写记录失败报出）；记录还没有写下
    （`created` 为假）；记录已写下、准备执行用的文件失败（建事件库、打开 `reconcile.log` 或前台 `--quiet` 的 worker 日志），这时 run
    停在 pending、没有开始执行，也没有推进器，说明给出把它记为已结束的 `settle-runs` 整条命令（`_unended_run_remedy`），`again`
    按前台（执行）与经 `submit` 报出（提交）取。锁不可用是 OSError 的子类，所以排在写记录失败之前判断。"""
    from gherkai_core.adapters.run_store import run_dir

    if isinstance(e, run_dir.RunDirRejected):
        return _filesystem_rejected_message(e.check)
    if isinstance(e, run_dir.LifetimeLockUnavailable):
        return (f"在报告目录 {report_dir} 里给这个 run 的目录加锁失败（{e.strerror}），没有建立 run：不能加锁的目录上无法确认"
                "执行 run 的 gherkai 进程是否还在。请检查这个目录所在的文件系统与访问权限后重新执行。")
    if isinstance(e, run_dir.StagingContended):
        return (f"在报告目录 {report_dir} 里准备这个 run 的目录时，连续 {e.attempts} 次遇到另一个进程同时在处理同一个暂存目录，"
                "没有建立 run。请稍后重新执行。")
    if isinstance(e, RunAlreadyExists):
        return f"run {run_id} 已经存在，没有重新建立。请重新执行这条命令。"
    if not created:
        return _record_not_written_message(e, report_dir=report_dir)
    return (f"run {run_id} 的记录已经写下，但在报告目录 {report_dir} 里准备执行用的文件失败：{e}。"
            "还没有开始执行，这个 run 在记录里停在 pending。"
            + _unended_run_remedy(run_id, report_dir=report_dir, again=again))


# 前台 run 在开始执行之前被 Ctrl-C 打断、记录里没有这个 run 时的一句：起隧道期间，建 run 之前看到中断时，以及 --no-report 在启动第一个
# job 之前看到中断时
_STOPPED_BEFORE_START = "已停止，没有开始执行。"


def _end_interrupted_before_start(persistence: RunPersistence, run_meta: RunMeta, *, report_dir, exit_code: int) -> int:
    """前台 `run` 建 run 之后、启动第一个 job 之前看到中断（ADR 0035 决策 3「前台 `run`」一条）：这个进程持着生命期锁、就是这个 run 的
    推进器，不启动任何 job，由它自己做结束写，来路取使用方中断（ADR 0031 决定三「结束写」小节说明表「使用方中断」一行；已启动的 job
    数为零，全部 job 记 skipped），写成之后生成报告。走与执行期间被中断同一处收尾（`RunPersistence.finalize`），执行事实是零个判出结果
    的 job、余下的 job 因中断不再启动。

    只记标志的中断处理器这时仍装着，这一步期间再收到的中断只记下、不打断它。说这个 run 已因中断记为已结束的那一句只在 finalize 正常
    返回（结束写已经写成）之后给；结束写本身失败时说明这个 run 停在未结束、给出把它记为已结束的命令（`_end_before_start_failed`），结束写
    写成之后读回记录失败时按运行期落库失败的说明结束（`_store_failure_notice`），记录已被别处结束时照「已被别处结束」的说明结束，读到
    未结束而解析不了的运行态时与执行期间同一句（`_unreadable_state_stop_notice`，是不是这一种同样按记录里的事实判断）。退出码都是调用方
    按信号取的 exit_code。标准输出不输出（没有开始执行，没有汇总）。"""
    from gherkai_core.schedule import Execution

    run_id = run_meta.run_id
    try:
        persistence.finalize(Execution(run_meta=run_meta, results=(), stopped_by="interrupt", duration_ms=0.0))
    except RunAlreadyEnded as e:
        _progress(_ended_elsewhere_notice(run_id, e))
    except OSError as e:
        if persistence.ended_run:
            _progress(_store_failure_notice(run_id, e, report_dir=report_dir, run_ended=True))
        else:
            _progress(_end_before_start_failed(run_id, e, report_dir=report_dir))
    except UNREADABLE_RECORD_ERRORS:
        unreadable = _run_state_unreadable(Path(report_dir), run_id)
        if unreadable is None:
            raise
        _progress(_unreadable_state_stop_notice(run_id, unreadable, report_dir=report_dir, stopped="执行"))
    else:
        _progress(f"已停止：run {run_id} 已因中断记为已结束，没有 job 开始执行；可用 "
                  f"{_status_cmd(run_id, report_dir=report_dir)} 查看。")
    return exit_code


def _end_before_start_failed(run_id: str, error: OSError, *, report_dir) -> str:
    """前台 `run` 启动第一个 job 之前看到中断、把 run 记为已结束的那次结束写失败时的一句：发生了什么，记录现在是什么样（没有 job 启动过，
    记录没有改动，这个 run 停在未结束），怎么办（`_unended_run_remedy`，ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）。"""
    return (f"已停止：run {run_id} 没有 job 开始执行，但把它记为已结束时读写本机的运行记录失败：{error}。"
            f"记录在 {Path(report_dir) / run_id}，这个 run 在记录里停在未结束（全部 job 仍为 pending），"
            f"可用 {_status_cmd(run_id, report_dir=report_dir)} 查看。"
            + _unended_run_remedy(run_id, report_dir=report_dir, again=_AGAIN_RUN))


def _per_job_tail_s(backend: str, grace_s: float) -> float:
    """运行期限算式里的每 job 尾段（ADR 0054 决策二）：云端后端取固定的 210 秒，本机后端取 `2 × G + 10` 秒。G 由调用方给出：前台 `run`
    是这次调用解析出的停止宽限，本机 `submit` 是这个 run 用到的各引擎自报宽限里最大的一个（`_local_submit_grace`）；云端不用它。"""
    from gherkai_runtime import deadline

    return deadline.CLOUD_PER_JOB_TAIL_S if backend == "cloud" else deadline.local_per_job_tail_s(grace_s)


def _local_submit_grace(jobs) -> "float | int":
    """本机 `submit` 的停止宽限 G（只用于算运行期限）：没有 run 级的 `--grace`，后台推进按各 job 所属引擎的自报宽限停止 worker，
    期限取这个 run 用到的各引擎里最大的一个。正常路径上运行前检查已问过能力自述，这里命中进程内缓存；查不到时与 `run` 同样以
    退出码 2 结束（返回 2），不回落猜的常量。"""
    grace = 0.0
    for engine in sorted({j.engine for j in jobs}):
        try:
            grace = max(grace, compose.engine_min_grace(engine, cli_version=_installed_version()))
        except (ValueError, RuntimeError) as e:  # 非零退出 / 起不来 / 不兼容：写法与运行前检查相同（_self_describe_failure）
            _progress(_self_describe_failure(engine, e, outcome="拒绝运行"))
            return 2
    return grace


def _cmd_plan(args) -> int:
    """用例预检：读 feature → plan → 渲染 scope/job 分组 + 派发预期标注（ADR 0036）。
    **零 AWS、零花费、零副作用**（会起本地瞬时 worker 子进程取能力自述、做匹配查询——非执行 job；只有取不到结果时降级）。

    与 _cmd_run 共用 `_load_and_plan`（votes 校验 + load_feature + plan），但到此为止——
    省钱验证 feature 写法、看分组、暴露 FeatureContractError。退出码：0 通过；2 用例或配置违约、规模超出上限。
    """
    jobs = _load_and_plan(args)
    if isinstance(jobs, int):  # 前置失败 → 退出码
        return jobs
    steps_dir = _resolve_steps_dir(args)
    if isinstance(steps_dir, int):
        return steps_dir

    # 能力自述先于一切匹配查询（ADR 0036 决策 4「匹配查询的前置」）：每个引擎问一次、核协议版本，不兼容即以退出码 2 结束
    capabilities = _plan_capabilities(jobs, steps_dir)
    if isinstance(capabilities, int):
        return capabilities
    # 目标拒绝（ADR 0048 决策 4）：按引擎能力自述核对各 job 的测试目标，不受支持即与其它用例契约违约同样以退出码 2 结束、消息给出改法；
    # 与执行前预检同一判据、对全部 job 核对（plan 不比 run 宽）。自述取不到（引擎没装、超时等）只警告、不判定——桌面网页所有
    # worker 都支持，故只在该引擎有非桌面 job 时提示。
    rejections: list[str] = []
    for engine, caps in capabilities.items():
        engine_jobs = [j for j in jobs if j.engine == engine]
        if isinstance(caps, compose.WorkerUnavailableError):
            if any(not j.target.is_desktop for j in engine_jobs):
                _progress(f"（目标核对降级）引擎 {engine} 的能力自述取不到，该引擎 job 的测试目标未核对——不受支持的目标仍会在执行前被拒绝："
                          f"本机后端由执行前预检拒绝，云端后端在提交时按所选变体的登记拒绝：{caps}")
            continue
        rejections.extend(_target_rejections(engine_jobs, caps))
    if rejections:
        for msg in rejections:
            _progress(msg)
        return 2
    # 设备选择的标注（ADR 0053 决策 4）：原样展示各平台配置的 ARN 或筛选条件；未指定只标注并警告，退出码仍为 0（缺的是执行环境，
    # 不是 feature 契约）；ARN 形态不对与其它配置错同样以退出码 2 结束。plan 不调用 Device Farm。
    devices = _device_selections(args, jobs)
    if isinstance(devices, int):
        return devices
    for platform, sel in devices.items():
        if sel is None:
            _progress(_devsel.unspecified_message(platform))
    if isinstance(_app_entries(args, jobs), int):  # 应用 scope 的安装包只核对存在，不读内容、不算哈希（ADR 0053 决策 3）
        return 2

    # 派发预期标注（ADR 0036 决策 4）：按引擎批量问 worker「哪些 step 命中确定性」。best-effort——
    # 引擎环境未装、查询取不到结果只降级为无标注+stderr 警告，plan 核心功能保持零依赖（不因标注挂掉）。
    try:
        dispatch = _probe_deterministic_dispatch(jobs, steps_dir, capabilities)
    except compose.WorkerSelfDescribeError as e:
        # 不降级（ADR 0036 决策 4）：成因可能是使用方 steps 加载失败，也可能是 worker 拒绝了查询的输入（它的 stderr 里那一句陈述
        # 输入与它的形态不合），都不能降级成「无标注」——那等于把定制 step 悄悄换成 AI。能力自述此前已通过（协议版本相同、steps 已加载），
        # 所以不接自述失败的成因提示（那是能力自述这个入口的两种成因），只原样转述 worker 的报错。
        _progress(f"向引擎 worker 查询确定性 step 失败，plan 拒绝出结果（否则标注静默缺失，即定制 step 被悄悄换成 AI）：{e}")
        return 2
    except (ValueError, RuntimeError) as e:  # 取不到之外的其余失败同样不降级（只有取不到是环境问题）
        _progress(f"向引擎 worker 查询确定性 step 失败，plan 拒绝出结果：{e}")
        return 2

    # 核心产出 → stdout（与 run 的输出契约一致：--json 单文档 / 否则人看文本）
    if args.json:
        print(json.dumps(render.plan_to_dict(jobs, args.default_engine, dispatch, devices=devices), ensure_ascii=False, indent=2))
    else:
        print(render.render_plan_text(jobs, args.default_engine, dispatch, devices=devices))
    if dispatch and any(p_ and "conflict" in p_ for p_ in dispatch.values()):
        # 「一条 step 最多命中一条模式」是注册表侧的硬约束（判据见 ADR 0022）；下面这句是产品面文案。
        _progress("⚠ 存在命中多条确定性模式的 step（见上标注）：实际执行时这些 step 将 error——"
                  "请测试开发收紧注册表里的匹配模式，让每条 step 只命中一条。")
    if dispatch and any(p_ and "keyword_mismatch" in p_ for p_ in dispatch.values()):
        # 条目的关键字声明是注册表侧的契约（ADR 0050 决策 1）；典型是 Then 后只写了一个地址。
        _progress("⚠ 存在写法与关键字不符的 step（见上标注）：实际执行时这些 step 将 error——"
                  "请改用标注里给出的关键字，或改写这一步。")
    if getattr(args, "expose_local", None):
        # 标注而不替换（ADR 0035 决策 2）：隧道 URL 是运行时产物，plan 零副作用、显示原始地址
        _progress(f"注：{args.expose_local} 将在 run/submit 时经隧道替换为公网 URL（plan 显示原始地址）")
    return 0


def _print_artifact_lines(locations: dict, *, report: bool = True) -> None:
    """产物落点三行（报告 / 运行元信息 / 判定明细）→ stderr：**`run` 结束与 `status` 终态共用这一份**
    （两处对标输出，两个后端的产物指针都可直接复制；曾各抄一份，文案或键名一改就分叉）。

    `locations` 是 compose 单点拼的落点表。缺 `report_index` 键表示报告写入被隔离的失败（ADR 0030 决定三）
    → 该行给「写失败」提示、不打裸值；`status` 侧拿的是 compose 给的约定落点、必有该键，故只有 `run` 会走到回落。
    `report` 为假时不给报告那一行：`status --wait` 刚处置了这个 run 而报告没有生成，原因已另有一句说明（ADR 0054 决策七「报告」）。
    """
    lead = "\n"
    if report:
        _progress(f"{lead}报告: {locations.get('report_index', '<报告写入失败，已跳过；判定结果不受影响、仍已落库>')}")
        lead = ""
    _progress(f"{lead}运行元信息: {locations['run_meta']}、{locations['run_state']}")
    _progress(f"判定明细: {locations['jobs_dir']}")


def _cmd_submit(args) -> int:
    """[后台运行] 提交完就走（ADR 0034、ADR 0035 决策 3）：共享前置 → 按后端分流 → 打印 run_id → 退出。

    - **local**：补全运行定义之后以新会话启动本机后台推进进程，经它的标准输入交出建 run 所需的输入（`_submit_local`）；起隧道
      （给了 `--expose-local` 时）、建 run 与推进都在后台推进进程里（`_advance_submitted`），提交进程收到它的回报即输出结果并退出。
    - **cloud**：过云端各道闸、补全运行定义之后建 run（写 definition 到 DDB，不起 task），之后云端 Lambda 事件驱动链推进
      （runs Stream INSERT→kicker 起首批→events Stream→reconciler 逐个写下 job 的终态，直到 run 结束），**提交完真关机也能运行到结束**；
      给了 `--expose-local` 时另以新会话启动本机的隧道守护进程持有隧道（`_submit_cloud`）。submit 机器没有任何 ECS 写或执行权限
      （只读探活与 variant 解析要 DescribeClusters / DescribeTaskDefinition / ListTaskDefinitions，完整权限面见 `_submit_cloud`
      里 create_run 前的注释）。
    退出码表示提交成功与否（非 run 判定；判定由 status 查）。
    """
    # 共享前置（与 run 同一份，见 _plan_and_preflight）：入口校验 → plan → 隧道前置 → 本机后端报告目录的边界检查 → steps 目录 →
    # 本机后端 worker preflight。
    prepped = _plan_and_preflight(args, list_jobs=False)  # 逐 job 明细归 run；submit 只打计数行（进度看 status）
    if isinstance(prepped, int):
        return prepped
    if args.backend == "cloud":
        return _submit_cloud(args, prepped)
    # AWS 身份先于填 definition 与启动后台推进进程解析：profile 名不存在时在这里以退出码 2 结束，不上传、不起后台进程
    identity = _aws_identity(args)
    if isinstance(identity, int):
        return identity
    # 运行期限要用的停止宽限（ADR 0054 决策二）：只依赖 jobs 用到的引擎，排在上传安装包之前，查不到能力自述时零副作用地拒绝
    grace = _local_submit_grace(prepped.jobs)
    if isinstance(grace, int):
        return grace
    # 本机后端填完 definition（账号比对、设备请求、安装包上传、写前校验）：全部零副作用校验之后、启动后台推进进程之前
    jobs = _complete_local_definition(args, prepped)
    if isinstance(jobs, int):
        return jobs
    return _submit_local(args, prepped, jobs, identity=identity, per_job_tail_s=_per_job_tail_s("local", grace))


def _close_owned(fds: list[int]) -> None:
    """关闭并移出列表里的描述符：先移出再关，重复调用不会把同一个号关两次（号会被复用）。"""
    while fds:
        handoff.close_quietly(fds.pop())


def _start_background(entry: str, *, owned: list[int]) -> tuple[int, int]:
    """以新会话启动 submit 的一种后台进程（`_reconcile` 或 `_tunnel_watch`，ADR 0035 决策 3），返回 (它标准输入的写端, 回报管道的
    读端)。这两个描述符一建出就放进 `owned`，由调用方关闭或转交给 `handoff.WatchChannel`；子进程用的那两端在这里关掉，写端因此只在
    子进程里，它退出时调用方读到文件结束。`Popen` 失败抛 OSError。

    - `-P`：不把当前目录放进模块搜索路径。后台进程继承使用方的项目目录（cwd 继承提交进程，ADR 0037 决策 3），不加时项目里与标准库
      或隧道组件同名的文件会被优先导入（ADR 0035 决策 3「启动方式」）。
    - 标准输出与标准错误都接提交进程的 fd 2：提交进程的标准输出只放 run 标识，后台进程接 fd 1 的话 `out=$(gherkai submit …)`
      会一直等它。回报之前它的输出（崩溃的回溯）因此直接到使用者的终端，回报之后由它自己改接日志（`handoff.redirect_output`）。
    - 标准输入是这里建的管道：写端按 PEP 446 不可继承、只在提交进程手里，后台进程据此判断提交进程还在不在。不用 `stdin=PIPE`：
      那样同一个描述符另有一个 `Popen.stdin` 文件对象，回收时会再关一次。
    - 回报管道的写端经 `pass_fds` 交给子进程，它进门即设为不可继承，之后起的子进程拿不到。
    """
    import subprocess as _sp

    child_ends: list[int] = []
    try:
        stdin_r, stdin_w = os.pipe()
        child_ends.append(stdin_r)
        owned.append(stdin_w)
        report_r, report_w = os.pipe()
        owned.append(report_r)
        child_ends.append(report_w)
        _sp.Popen([sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", str(report_w)],
                  stdin=stdin_r, stdout=2, stderr=2, pass_fds=(report_w,), start_new_session=True)
    finally:
        _close_owned(child_ends)
    return stdin_w, report_r


def _ignore_interrupts_from_here() -> None:
    """submit 开始写出 run 标识之前调用：从这里到进程退出，SIGINT 的处置是忽略，命令的结果不再因 Ctrl-C 改变（ADR 0035 决策 3）。

    边界：开始写出 run 标识之后到达的 Ctrl-C 不改变结果，照常以 0 结束；在此之前被打断的以 130 结束、标准输出为空。理由：到这一步
    run 已经建成，标识即将交给调用方；已经写进管道的字节收不回来，所以结果在写之前定下，不让「标准输出里有标识、退出码却是 130」出现。
    调用方把它放在接住 KeyboardInterrupt 的那个 try 里：调用之前已经到达、还没有抛出的中断在设置处置时抛出，仍走 130 的出口，什么都
    没有写出。不在主线程（不能改信号处置）时什么都不做。"""
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, signal.SIG_IGN)


def _submit_local(args, prepped: Prepared, jobs, *, identity: "tuple[str | None, str | None]",
                  per_job_tail_s: float) -> int:
    """本机 submit 的提交进程（ADR 0035 决策 3「本机 `submit`」）：以新会话启动后台推进进程，经它的标准输入交出建 run 所需的输入，
    等它的回报，按回报输出结果并退出。提交进程自己不起隧道、不建 run。

    交出的是补全之后、隧道映射之前的 jobs，连同解析后的 region / profile、steps 目录、并发上限与每 job 尾段：后台推进进程不读配置
    文件（ADR 0053 决策 1），凡来自配置的值都按解析之后的值交出。标准输入的写端一直开到收到回报：后台推进进程在建 run 之前查这一端，
    读到文件结束即不建 run。回报读不出（`handoff.HandoffUnreadable`）时以退出码 2 结束，说明是哪一种、run 可能已经建立，请先确认再决定
    是否重新提交（ADR 0037 决策 7「标准 JSON」条）。从启动到开始写出 run 标识之间被 Ctrl-C 打断时以 130 结束并说明（后台推进进程在另一个
    会话里，收不到终端的信号），标准输出不输出；关闭标准输入在说明之前。中断落在收到「建成」的回报之后时，说明 run 已经提交、给出查进度的命令，
    与云端 submit 建 run 之后被中断的说法同型；带隧道时这一句之前给出公网地址那一行，已经给出的不重复（以 0 结束与被打断都恰好一次，
    ADR 0035 决策 3「隧道的说明只看 `submit` 知不知道后台进程手里有这个 run」一条）。读回报或解回报的途中被打断时 submit 无从知道
    后台推进进程手里有没有 run，只说已停止等待提交结果。开始写出 run 标识之后到达的 Ctrl-C 不改变结果（`_ignore_interrupts_from_here`）。
    """
    region, profile = identity
    payload = handoff.encode_advancer_input(handoff.AdvancerInput(
        jobs=tuple(jobs), steps_dir=prepped.steps_dir, max_concurrency=args.max_concurrency,
        per_job_tail_s=per_job_tail_s, expose_local=args.expose_local or None, tunnel_provider=args.tunnel,
        region=region, profile=profile, report_dir=str(prepped.report_root)))  # 前置检查里解析并检查过的那一个
    list_cmd = _list_runs_cmd(report_dir=prepped.report_root)  # 提示里的路径取前置检查里解析之后的那一个
    owned: list[int] = []
    report: "handoff.AdvancerReport | None" = None
    url_noted = False  # 公网地址那一行是否已经给出
    try:
        try:
            stdin_w, report_r = _start_background("_reconcile", owned=owned)
        except OSError as e:
            _progress(f"无法启动后台推进进程：{e}。没有提交。")
            return 2
        handoff.write_all(stdin_w, payload)  # 后台推进进程已不在时写不进，下面随即读到文件结束
        try:
            line = handoff.read_line(report_r)
            report = handoff.decode_advancer_report(line) if line else None
        except handoff.HandoffUnreadable as e:
            # 回报读不出：它交回的可能是「建成」，这时 run 已经建立并在执行（之后不再查提交命令在不在），所以先确认再决定是否重新提交
            _close_owned(owned)
            _progress(f"提交命令读不出{_ADVANCER_PROCESS}交回的提交结果：提交结果{e.said}。这次提交可能已经建立了 run 并在执行，"
                      f"请先用 {list_cmd} 确认，再决定是否重新提交；重新提交仍然如此时，请重新安装 gherkai。")
            return 2
        _close_owned(owned)
        if report is None:
            # 被信号结束的后台推进进程不留输出，所以「原因在上面」只在它有输出时成立
            # 这时 run 可能已经建成而没有推进器、提交命令不知道它的标识：给不带 run 标识的 settle-runs 整条命令，它同时清理建 run 中途
            # 留下的暂存目录（ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）
            _progress("后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。它退出之前可能已经"
                      f"建立了这个 run：可以用 {compose.settle_runs_command(report_dir=prepped.report_root)} 把执行它的进程已不在的 run "
                      "记为已结束，同时清理建立 run 时中断留下的暂存目录。处理好原因之后请重新提交。")
            return 2
        if report.exit_code != 0:
            _progress(report.message)  # 后台推进进程给出的整句（起隧道失败、建 run 失败），原样输出
            return report.exit_code
        if report.public_url is not None:
            # 给出这一行与记下它已经给出之间不被中断隔开：被打断的出口据 url_noted 补上或不重复
            with _sigint_deferred():
                _progress(_tunnel_established_line(args.expose_local, report.public_url))
                url_noted = True
        _progress(f"已提交（本机后台推进中）。查进度：{_status_cmd(report.run_id, report_dir=prepped.report_root)}")
        _ignore_interrupts_from_here()  # 之后到返回之间没有非零的出口
        print(report.run_id)
        return 0
    except KeyboardInterrupt:
        _close_owned(owned)
        if report is not None and report.exit_code == 0 and report.run_id:
            # 已经收到「建成」的回报：run 已经提交，与云端 submit 建 run 之后被中断同一句。后台推进进程手里有这个 run、持有隧道，
            # 带隧道时这一句之前给出公网地址那一行，已经给出的不重复（ADR 0035 决策 3「隧道的说明只看 `submit` 知不知道后台进程手里有
            # 这个 run」一条）
            if report.public_url is not None and not url_noted:
                _progress(_tunnel_established_line(args.expose_local, report.public_url))
            _progress(f"run {report.run_id} 已经提交，提交命令随后被中断。"
                      f"查进度：{_status_cmd(report.run_id, report_dir=prepped.report_root)}")
        else:
            # 后台推进进程只在建 run 之前查一次提交命令是否还在（ADR 0035 决策 3）：查过之后才被打断的，run 照常建成
            _progress("已停止等待提交结果。这次提交可能仍会建立 run 并执行：后台推进进程在建立 run 之前查到提交命令已经退出时"
                      f"不建立、自行退出，查过之后照常建立并执行。请先用 {list_cmd} 确认，再决定是否重新提交。")
        return 128 + signal.SIGINT
    finally:
        _close_owned(owned)


def _definition_header_gate(run_store, run_id: str, *, say=None) -> "tuple[int | None, DefinitionHeader | None]":
    """读提交记录的头（记录格式版本、写出版本与期限，一次读出），按 run 比记录格式版本（ADR 0037 决策 7「各入口比什么」表「查看」
    一行），返回（退出码或 None，读到的头）：退出码不为 None 时调用方即以它结束；头为 None 表示 run 不存在，放过、由调用方既有的「未找到
    run」路径处理。记录格式版本只与本机的比是否相等，不同即以退出码 2 结束，说明在 core 一处拼出（`run_status.format_mismatch_view_message`，
    本机的发行版本由这里传入）。头本身读不出来（编码不对、不是 JSON 对象、记录格式版本不是整数）也以退出码 2 结束并说明——不让它变成
    裸异常（同一决策「查看与处置的出口」）；头里的写出版本不是字符串不算读不出，说明里写「未知」。本机与云端的 status / explain 四个
    读端都经这里（云端的 botocore 异常由调用方接）；list-runs 不经这里（ADR 0041 决策七「写出版本的标记」）。不带 `--wait` 的
    `status` 用返回的头里的期限给期限提示，不为它再读一次。`say` 是打出那一句的函数，缺省为 `_progress`：处置之后显示不了时，
    `status --wait --json` 经它把已记为已结束这件事并进这一句（`_show_status`）。"""
    try:
        header = run_store.peek_definition_header(run_id)
    except DefinitionContractError:
        (say or _progress)(_definition_contract_message(run_id))
        return 2, None
    if header is None or header.schema_version == RUN_RECORD_FORMAT_VERSION:
        return None, header
    (say or _progress)(format_mismatch_view_message(run_id, header.schema_version, header.cli_version,
                                                    cli_release=_installed_version()))
    return 2, header


# AWS 身份解析的入口守卫（ADR 0030 决定七：凭证与 region 不可用以退出码 2 结束、一句诊断、不冒 traceback）。region 没有从
# 选项、环境变量或配置文件给出时，解析要读所选 profile 的配置：profile 名不存在（拼错，或环境变量 / 配置文件指向已删的
# profile）时 boto3 在构造期就抛 ProfileNotFound。doctor 把同一失败写进自己的检查行，不走这里。
_AWS_IDENTITY_UNAVAILABLE = ("AWS 身份不可用：--profile / AWS_PROFILE / 配置文件 [common] profile 指定的 profile 读不出来，"
                             "或凭证链不可用：{e}")


def _aws_identity(args) -> "tuple[str | None, str | None] | int":
    """`compose.resolve_aws_identity` 的入口守卫：返回 (region, profile)；botocore 异常打一句诊断并返回退出码 2，别的异常照常上抛。"""
    try:
        return compose.resolve_aws_identity(args.region, args.profile, **_identity_layers(args))
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        _progress(_AWS_IDENTITY_UNAVAILABLE.format(e=e))
        return 2


def _cloud_target(args) -> "compose.CloudTarget | int":
    """`compose.resolve_cloud_target` 的入口守卫：prefix / region / profile 取自 args，配置文件层取自 `_config_layers`；各资源名只由
    prefix 推出。失败的处置同 `_aws_identity`。"""
    try:
        return compose.resolve_cloud_target(prefix=args.prefix, region=args.region, profile=args.profile,
                                            **_config_layers(args))
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        _progress(_AWS_IDENTITY_UNAVAILABLE.format(e=e))
        return 2


# 用到部署前缀的云端命令（ADR 0033「命名」节「prefix 的取值规则」条下「在哪些入口核、拒绝时怎样」）：用到报告前缀的五条，另加云端的
# list-runs
_DEPLOYMENT_PREFIX_COMMANDS = ("submit", "status", "explain", "settle-runs", "list-runs", "doctor")
# 部署前缀取自哪一层的说法（层次与顺序见 ADR 0053 决策 2）；配置文件那一层另点名文件
_PREFIX_ORIGINS = {compose.PrefixSource.OPTION: "--prefix", compose.PrefixSource.ENVIRONMENT: "环境变量 AWS_RESOURCE_PREFIX",
                   compose.PrefixSource.DEFAULT: f"缺省值 {_names.DEFAULT_PREFIX}"}


def _deployment_prefix_gate(args) -> int | None:
    """云端命令的部署前缀不合取值规则时在入口以退出码 2 结束（ADR 0033「命名」节「prefix 的取值规则」条）：前缀经
    `compose.resolve_prefix` 取得（与 `compose.resolve_cloud_target` 同一处取值顺序，配置文件层取自 `_config_layers`），经
    `names.validate_prefix` 判定（部署一侧用同一个函数）。不合规则的前缀下没有后端：部署只接受合规则的前缀。

    这是入参校验的一部分，只看字符串、不读 AWS，排在任何云端读之前（含云端后端接口版本的比对）：`main` 在合并配置之后、分派之前调用，
    `status --wait` 与 `settle-runs` 因此在装中断处理器之前就结束，`doctor` 不出检查项（与别的入参错误同一处理，ADR 0041 决策四）。
    适用的命令与云端判据同 `_reserved_report_prefix_gate`，另加云端的 `list-runs`（它用部署前缀、不用报告前缀）。本机后端的命令不在
    此列，[cloud] 节在本机后端下不生效。通过返回 None。"""
    if args.command not in _DEPLOYMENT_PREFIX_COMMANDS or not _uses_cloud_backend(args):
        return None
    prefix, source = compose.resolve_prefix(args.prefix, config_prefix=_config_layers(args)["config_prefix"])
    try:
        _names.validate_prefix(prefix)
    except ValueError as e:
        _progress(_deployment_prefix_message(args, source, e))
        return 2
    return None


def _deployment_prefix_message(args, source: "compose.PrefixSource", error: ValueError) -> str:
    """部署前缀不合规则时的一句：点名这个前缀取自哪一层，接判定给出的说明（前缀本身、不合之处与规则），再说怎么办。"""
    if source is compose.PrefixSource.CONFIG_FILE:
        origin = f"配置文件 {args.project_config.path} 的 [cloud] prefix"
    else:
        origin = _PREFIX_ORIGINS[source]
    return f"{origin} 给出的部署前缀不能用：{error}请改用部署这套云端后端时所用的前缀后重新执行。"


# 用到报告前缀的云端命令（ADR 0033「资源清单」3.「报告前缀不与这两个保留前缀重叠」）：云端的 list-runs 不用报告前缀、照旧忽略这个
# 参数（ADR 0041 决策七「命令形态」），不在其内
_REPORT_PREFIX_COMMANDS = ("submit", "status", "explain", "settle-runs", "doctor")


def _reserved_report_prefix_gate(args) -> int | None:
    """云端的报告前缀与产物桶根下的保留前缀重叠时在入口以退出码 2 结束（ADR 0033「资源清单」3.「报告前缀不与这两个保留前缀重叠」）：
    `--report-dir` 解析之后（各层取值来源已由 `apply_project_config` 合并，云端不绝对化）经 `compose.reserved_prefix_of` 规范化再判。
    这是入参校验的一部分，只看字符串、不读 AWS，排在任何云端读之前（含云端后端接口版本的比对）：`main` 在合并配置之后、分派之前调用，
    `status --wait` 与 `settle-runs` 因此在装中断处理器之前就结束。

    适用于用到报告前缀的云端命令：`submit`、`status`、`explain`、`settle-runs` 给出云端后端时，`doctor` 按它自己的云端判据（给了
    `--backend cloud` 或 `--prefix`）；判据与配置合成、`_cmd_doctor` 共用 `settings.uses_cloud_backend`。`doctor` 同样不出检查项、与
    别的入参错误同一处理（ADR 0041 决策四）。本机后端的报告目录是路径，不在此列。通过返回 None。"""
    if args.command not in _REPORT_PREFIX_COMMANDS or not _uses_cloud_backend(args):
        return None
    reserved = compose.reserved_prefix_of(args.report_dir)
    if reserved is None:
        return None
    _progress(_reserved_report_prefix_message(args, reserved))
    return 2


def _reserved_report_prefix_message(args, reserved: str) -> str:
    """保留前缀检查不过时的一句：陈述这个报告前缀（与它的来源）和它落进的那个前缀，再说怎么办。"""
    return (f"{_option_origin(args, 'report_dir')} 给出的报告前缀 {args.report_dir!r} 与产物桶的保留前缀 {reserved}/ 重叠"
            f"（等于它或在它之下）。"
            f"产物桶里的 {_names.DEFINITIONS_PREFIX} 与 {_names.APP_OBJECT_PREFIX} 分别存放提交记录与安装包，云端的报告前缀不能等于"
            f"它们，也不能落在它们之下。请换一个报告前缀（默认 {BUILTIN_DEFAULTS['report_dir']}）后重新执行。")


def _cloud_locator(*, prefix: str | None, region: str | None, profile: str | None) -> list[str]:
    """照抄的云端 gherkai 命令里定位后端的一段（ADR 0041 决策六「照抄的云端命令」一条）：`--backend cloud --prefix P --region R
    --profile NAME`。三项都是这条命令解析之后、交给 SDK 的值，解析出了就带、不论取自命令行选项、环境变量还是项目配置文件；region
    解析不出、profile 交给 SDK 自己的缺省时没有可带的值，不带。每个值经 `compose.copyable_option` 拼出：值经 shell 转义，以连字符开头
    的值写成 `--选项=值`。各条提示里的云端 status 由 `_status_cmd` 经这里拼出，`status` 另带的报告前缀由 `_status_cmd` 加上，不属于
    定位后端的这一段；查本机的 doctor 请人查云端的那条命令（`_cloud_doctor_cmd`）也经这里，它不解析前缀，prefix 给 None、写成占位。
    `--backend cloud` 之后的三项与照抄的部署命令同经 `compose.backend_locator` 拼出，带不带的判断只在那里。"""
    return ["--backend", "cloud", *compose.backend_locator(prefix=prefix, region=region, profile=profile)]


def _status_cmd(run_id: str, *, report_dir, cloud: "compose.CloudTarget | None" = None, wait: bool = False) -> str:
    """打给使用方照抄执行的 `gherkai status` 整条命令（ADR 0042 决策四：提示里的命令要能原样执行）。两个后端都带 `--backend` 与
    `--report-dir`，所以 report_dir 是必给的参数。本机的定位一段由 `compose.local_locator` 拼出：`--backend local` 加上入口
    （`_local_report_root`）解析之后的绝对路径，不取使用者原样给的写法：换了工作目录、原来的符号链接改了指向，照抄的命令仍找到这个
    run（ADR 0041 决策六「输出里的本机路径」）；执行照抄命令的目录里的项目配置文件把后端设为 cloud，照抄的命令也照样落在本机。云端
    另给这条命令解析出的云端目标，定位的一段由 `_cloud_locator` 拼出，report_dir 是这条命令的报告前缀：status 据它给出报告的位置，
    等待中的 status --wait 另据它读判定明细、写报告，并与后端所用的前缀比对；不带时照抄的命令取的是执行它的地方的缺省或项目配置文件里
    的值（ADR 0041 决策六「照抄的云端命令」一条）。每个值都经 shell 转义（路径带空格时不加引号就粘贴不了），选项与值经
    `compose.copyable_option` 拼出：云端的报告前缀是原样的值，以连字符开头时写成 `--report-dir=值`，照抄的命令才解析得出它。"""
    parts = ["gherkai", "status", shlex.quote(run_id)]
    if cloud is not None:
        parts += _cloud_locator(prefix=cloud.prefix, region=cloud.region, profile=cloud.profile)
        parts.append(compose.copyable_option("--report-dir", report_dir))
    else:
        parts += compose.local_locator(report_dir)
    if wait:
        parts.append("--wait")
    return " ".join(parts)


def _list_runs_cmd(*, report_dir) -> str:
    """打给使用方照抄执行的本机 `gherkai list-runs` 整条命令，带 `--backend local` 与入口解析之后的报告目录，这一段与本机的
    `_status_cmd` 同经 `compose.local_locator` 拼出。用在本机 submit 等回报时被打断的说明里：run 可能已经建立而提交命令没有拿到它的
    标识，用它找回。云端 submit 被打断时已经有 run 标识，给的是按标识查看的 `status`（`_cloud_submit_interrupted`）。"""
    return " ".join(["gherkai", "list-runs", *compose.local_locator(report_dir)])


def _cloud_data_versions_gate(target) -> "int | _data_versions.DataVersionsComparison":
    """云端每条命令开头的第一件事：读一次后端记下的数据版本，比云端后端接口版本（ADR 0037 决策 7「各入口比什么」表首行与「次序」段）。
    比得上时返回这一次的比较结果（读到的三个值在其中，云端 submit 用同一次读数接着比另两项）；否则在标准错误给一句、返回退出码 2。

    读到合法内容而接口版本不同、参数不存在（读不到数据版本）、内容读不懂，都以退出码 2 结束，另读一次版本戳放进说明，不读其余云端
    资源；读参数本身失败同样以退出码 2 结束，说明点名这个参数与区域。没有放行的选项，也不因本机发行版本取不到而跳过比较。比较与说明
    都在 runtime 的 `data_versions`，这里只把结果翻成退出码；发行版本用本 CLI 自己的（`_installed_version()`）。
    两次读都落在已授的 `/{prefix}backend/*` 通配内，与 variant 映射、Device Farm 项目参数同一条会话与区域的解析。
    """
    try:
        compared = _data_versions.compare_with_backend(prefix=target.prefix, region=target.region, profile=target.profile)
    except ImportError as e:
        _progress(f"--backend cloud 需要 boto3：{e}")
        return 2
    except _data_versions.DataVersionsReadError as e:
        _progress(str(e))
        return 2
    if compared.mismatch(_names.BACKEND_INTERFACE_FIELD) is not None:
        _progress(_data_versions.interface_problem_message(
            compared, cli_version=_installed_version(), release=_backend_release(target)))
        return 2
    return compared


def _backend_release(target) -> "_data_versions.BackendRelease":
    """另读一次后端版本戳：有一项比不上时放进说明，doctor 的数据版本一行要显示后端的发行版本，比得上时也读（ADR 0037 决策 7
    「版本戳另读」）。"""
    return _data_versions.read_backend_release(prefix=target.prefix, region=target.region, profile=target.profile)


def _cloud_submit_data_versions_gate(target, compared: "_data_versions.DataVersionsComparison") -> "int | None":
    """云端 submit 在接口版本相同之后，用开头那一次读数接着比 run 记录格式版本与本 CLI 自己的 worker 协议版本，按这个次序只报第一项
    不合（ADR 0037 决策 7「云端 submit 的各种组合」表）；都在资源 preflight 之前。比不上时在标准错误给一句、返回退出码 2。"""
    for field in (_names.RUN_RECORD_FORMAT_FIELD, _names.WORKER_PROTOCOL_FIELD):
        mismatch = compared.mismatch(field)
        if mismatch is not None:
            _progress(_data_versions.submit_mismatch_message(
                mismatch, cli_version=_installed_version(), release=_backend_release(target)))
            return 2
    return None


def _cloud_worker_variant_gate(args, target, jobs, *, backend_protocol_version: int) -> "int | dict":
    """cloud preflight 的**第三道闸**：把 `--worker-variant`（缺省为部署级默认指针）解析成本 run 用到的
    每个引擎的 task-def revision，再核所选镜像能不能用于这个 run（ADR 0038「运行时与 preflight」三项：存在性、协议版本、能力）。
    放行 → `{engine: WorkerResolution}`；拦下 → 2。

    **排在开头的数据版本比对与资源 preflight 之后**（ADR 0038「运行时与 preflight」节）：前两项比不上时重推镜像解决不了
    问题，先报「没有读到有效登记」会让部署方白推一轮镜像。
    **只按本 run 真用到的引擎判**（取自 jobs）——对齐既有 task-def 判据「不探全注册表，没用到的引擎不该拦」：单引擎
    团队不必为另一个引擎凭空推镜像。
    **严格以退出码 2 结束、不回落默认**：静默换一套确定性 step 集与「不判 steps 内容」的分工矛盾（ADR 0038 被拒方案）；
    存在性的说明由 `WorkerVariantError` 自带，此处原样转述。解析不取发行版本（variant 名与记录键都不带它）。
    解析之后的协议版本与能力两项见 `_cloud_worker_image_refusals`；`backend_protocol_version` 是命令开头那一次读到的后端的 worker 协议
    版本，不另读一次。三项都过才打印各引擎解析到的 variant 与 digest。
    """
    engines = sorted({j.engine for j in jobs})
    try:
        resolutions = compose.resolve_worker_variant(
            prefix=target.prefix, variant=getattr(args, "worker_variant", None),
            engines=engines, region=target.region, profile=target.profile,
        )
    except compose.WorkerVariantError as e:
        _progress(str(e))
        return 2
    except compose.WorkerDefaultInvalid as e:
        # 后端默认指针读到的值不能用作 variant 名（显式给的 `--worker-variant` 已在入口拦过）：事实部分与 doctor 的默认 variant 一行
        # 同一句（`compose.check_worker_default`），怎么办也相同
        _progress(f"{e}提交时用 --worker-variant 显式指定，或请部署方重设默认指针。")
        return 2
    except ImportError as e:
        _progress(f"--backend cloud 需要 boto3：{e}")
        return 2
    except Exception as e:
        if compose.is_botocore_error(e):
            _progress(f"--backend cloud 解析 worker 镜像 variant 失败（读 SSM {_names.ssm_path(target.prefix, 'worker-*')} "
                      f"或探 ECS/ECR——凭证/region/权限？）：{e}")
            return 2
        raise
    refusals = _cloud_worker_image_refusals(args, target, jobs, resolutions, backend_protocol_version=backend_protocol_version)
    if refusals:
        for line in refusals:
            _progress(line)
        return 2
    for engine in sorted(resolutions):  # 唯一的调用方 submit 没有 --quiet，恒打印（同它其它进度行）
        r = resolutions[engine]
        _progress(f"{engine}: variant {r.variant} · digest {_names.short_digest(r.digest)} · revision {r.revision_arn}")
    return resolutions


def _cloud_worker_image_refusals(args, target, jobs, resolutions: dict, *, backend_protocol_version: int) -> list[str]:
    """变体解析之后，逐个用到的引擎核所选镜像（ADR 0038「运行时与 preflight」协议版本与能力两项、ADR 0037 决策 7「云端 submit 的各种
    组合」表）；返回给使用方的各句，空表即都过。不在第一个被拒的引擎处停下：每个引擎都核，各给自己的说明。

    - 协议版本：经 `compose.check_variant_image` 拿记录里的值与后端的比，与 doctor 的逐引擎行同一个判断。有引擎不同时只报这一项：每个
      不同的引擎一行，另读一次版本戳放进说明，末尾的「没有写下任何记录。」与固定话只出现一次（`data_versions.submit_image_mismatch_message`）；
      协议版本都相同才往下，表里能力两行的前提就是协议版本都相同。
    - 能力对象：协议版本相同之后按本 CLI 的契约校验，不合约定的引擎一句，点名这个变体在这个引擎上的记录与全部不合项，不加固定话。
    - 能力满足这个 run：能力对象合约定的引擎，用本机执行前预检同一个判断核对它（`submission.session_warmup_rejection` 与
      `submission.target_rejections`，给出变体名，说明点名引擎与变体、改法含换用变体）：带 `--expose-local` 时声明会话预热支持，
      用到的测试目标都在 targets 里、job 墙钟预算不超过该目标的会话上限。一个引擎之内的次序与本机执行前预检相同（ADR 0038「运行时与
      preflight」：本机与云端在这几项上是同一种判定）：会话预热不满足即只给那一句，不再核这个引擎的目标；目标两项逐个 job 给出。
      能力不满足不是数据版本不合，不提发行版本、不加固定话。
    走到这里时还没有补全运行定义、起隧道、上传安装包或写任何记录。"""
    checks = [compose.check_variant_image(resolutions[e], backend_protocol_version=backend_protocol_version)
              for e in sorted(resolutions)]
    mismatched = [c.resolution for c in checks if not c.protocol_matches]
    if mismatched:
        message = _data_versions.submit_image_mismatch_message(
            mismatched, backend=backend_protocol_version, release=_backend_release(target))
        return message.splitlines()
    refusals: list[str] = []
    for c in checks:
        r = c.resolution
        if c.violations:
            refusals.append(f"{c.capability_reason(prefix=target.prefix, cli_version=_installed_version())}。没有写下任何记录。")
            continue
        if args.expose_local:
            refused = _session_warmup_rejection(r.engine, r.capabilities, variant=r.variant)
            if refused is not None:
                refusals.append(refused)
                continue
        refusals.extend(_target_rejections([j for j in jobs if j.engine == r.engine], r.capabilities, variant=r.variant))
    return refusals


def _worker_meta_fields(resolutions: dict) -> dict:
    """variant 解析结果 → definition 字段（ADR 0038）：人读的 variant 名 + 引擎 → revision ARN。

    variant 名取任一条解析结果——「**一个 run 一个 variant 名、跨引擎同名**」是 ADR 0038 的不变量
    （某引擎缺该 variant 时上面那道闸已以退出码 2 拦下），故各条 resolution 的 variant 恒同。
    空 dict（理论上不会有：plan 至少产一个 job）时两个字段都为 None，序列化照常写出这两个键、值为 null（两者是运行定义的必有键，
    不适用的值写 null，ADR 0037 决策 7「运行定义的必有键与 null」）。
    """
    if not resolutions:
        return {"worker_variant": None, "worker_task_defs": None}
    return {
        "worker_variant": next(iter(resolutions.values())).variant,
        "worker_task_defs": {e: r.revision_arn for e, r in resolutions.items()},
    }


# 云端守护进程在回报之前退出、或建 run 之前查到它已不在时的一句（ADR 0035 决策 3「云端 `submit`」）。被信号结束的守护进程不留
# 输出，所以「原因在上面」只在它有输出时成立
_DAEMON_GONE_BEFORE_SUBMIT = "持有隧道的本机后台进程退出了，没有提交；它退出之前如果有输出，原因在上面。处理好原因之后请重新执行。"


@contextlib.contextmanager
def _sigint_deferred():
    """块内到达的 SIGINT 推迟到块结束之后，再按原来的处置处理（缺省即抛 KeyboardInterrupt）：块里的一步与记下它结果的那一句之间
    不被中断隔开。两种 submit 给出隧道仍在用的几句时用它（ADR 0035 决策 3「隧道的说明只看 `submit` 知不知道后台进程手里有这个 run」
    一条）：云端把交出 run 的标识、记下交没交成与交成时的这几句放在一块里，中断落在写进守护进程与记下「交成了」之间时，说明会把已经
    交成的说成隧道已随中断关闭，落在这几句之间时会缺掉其中几句；本机把公网地址那一行与记下它已经给出放在一块里，被打断的出口据此补上
    还没给出的、不重复已经给出的，也不留下只写出半截的一行。块结束时恢复原处置，期间到达过 SIGINT 即再发一次给本进程：块里抛出的异常这时
    会被随之抛出的 KeyboardInterrupt 取代，要保留的结果在块内记下。不在主线程（不能改信号处置）时照常执行、不推迟。块里只放不会久等的
    一步：推迟期间 Ctrl-C 不起作用。

    这几个命令不用它：前台 `run`、`settle-runs` 与等待中的 `status --wait`（后两个在两个后端都是）整个命令期间只用只记标志的处理器
    （`_InterruptState`），在各步之间看标志（ADR 0054 决策三「建 run 不被中断打断」、决策八「中断」）。接住 KeyboardInterrupt 的一方分不清
    它来自块结束时再发的那一次、还是进入块之前就到的那一次，块的入口与出口各有几条字节码不在推迟之内（ADR 0054「被拒方案」）。"""
    pending: list[int] = []
    try:
        previous = signal.signal(signal.SIGINT, lambda signum, _frame: pending.append(signum))
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous if previous is not None else signal.SIG_DFL)
        if pending:
            signal.raise_signal(signal.SIGINT)


def _cloud_submit_interrupted(stage: str, run_id: "str | None", *, target: "compose.CloudTarget", report_dir: str,
                              tunnel_lost: bool) -> str:
    """云端 submit 在交接期间被 Ctrl-C 打断时的一句（ADR 0035 决策 3「云端 `submit`」），按建 run 进行到哪一步分三种说法：
    `before`（还没有开始建 run）、`creating`（中断落在建 run 里面：建 run 是数次网络往返，记录可能已经写下、也可能没有）、
    `created`（建 run 已经返回）。`tunnel_lost`：带隧道、且守护进程没有确认收到 run 的标识——它的标准输入随中断关闭，它随之关闭会话。
    隧道那半句只说隧道已不再可用，不说原因与时刻：守护进程可能在中断之前已经退出，它关闭会话也可能在 submit 退出之后才完成。守护进程
    确认收到了标识时这一句不提隧道：隧道仍在用的几句在交接的那一段里已经给出（`_submit_cloud`）。
    给出的命令是按 run 标识查看的 `status`（`_status_cmd`），按这次提交解析出的云端目标定位，另带这次提交的报告前缀 `report_dir`。
    `creating` 与建 run 结果不确定（`_cloud_create_uncertain`）是同一种不确定，同一条命令、同一种结构：先查看，过几秒仍查不到这个 run
    再重新提交（`_RESUBMIT_IF_STILL_ABSENT`），命令之后的提醒同出自 `_reminder_without_profile`。这时 run 标识已知，`status` 按标识
    强一致地读运行态；`list-runs` 的清单来自最终一致的索引，又只列最近的若干条，清单里没有它不能说明没有写入（ADR 0035 决策 3「云端
    `submit`」）。"""
    if stage == "before":
        return "已停止提交，没有建立 run。"
    if stage == "creating":
        tail = "隧道已不再可用，这个 run 如果已经写入，其中要访问被测应用的 job 会失败。" if tunnel_lost else ""
        return (f"提交被中断。run {run_id} 可能已经写入云端，请先用 {_status_cmd(run_id, cloud=target, report_dir=report_dir)} "
                f"查看{_reminder_without_profile(target)}；{_RESUBMIT_IF_STILL_ABSENT}{tail}")
    tail = "隧道已不再可用，这个 run 里要访问被测应用的 job 会失败。" if tunnel_lost else ""
    return f"run {run_id} 已经提交，提交命令随后被中断。{tail}查进度：{_status_cmd(run_id, cloud=target, report_dir=report_dir)}"


# 照抄的云端命令里没有 profile 时（profile 交给了 SDK 的缺省），run 可能已经写入的两句（建 run 结果不确定、中断落在建 run 中间）在
# 命令之后另作的提醒。这时 gherkai 一侧决定 profile 的两项输入不在命令里：执行它的终端里的环境变量 AWS_PROFILE，与执行时读到的项目
# 配置文件（文件按当前目录、`--config` 与 GHERKAI_CONFIG 选定），提醒请使用者复现这两项（ADR 0041 决策六「照抄的云端命令」一条，
# ADR 0030 决定六「建 run 的次序与失败时留下的」一项）
_PROFILE_FROM_TERMINAL_REMINDER = ("（这条命令没有带 profile，请在环境变量与这次提交时相同的终端里、同一个项目目录下执行，"
                                   "提交时给过 --config 的照样带上）")
# 同两句在提醒之后的「怎么办」：最后一次写的请求可能还在路上、稍后才在服务端生效，刚出错或刚中断时立刻查一次查不到还不足以重新提交，
# 所以请使用者过几秒仍查不到再重新提交（ADR 0030 决定六「建 run 的次序与失败时留下的」一项）
_RESUBMIT_IF_STILL_ABSENT = "过几秒仍查不到这个 run 再重新提交。"


def _reminder_without_profile(target: "compose.CloudTarget") -> str:
    """run 可能已经写入、请使用者照抄命令查看、过几秒仍查不到再重新提交的两句（`_cloud_create_uncertain` 与 `_cloud_submit_interrupted` 的
    `creating`）在命令之后的提醒：命令里没有 profile 时（`CloudTarget.profile` 为 None，交给了 SDK 的缺省）给出
    `_PROFILE_FROM_TERMINAL_REMINDER`，带着 profile 时为空。两句经这里取，带不带提醒与命令里带不带 profile 是同一个判断。"""
    return "" if target.profile is not None else _PROFILE_FROM_TERMINAL_REMINDER


def _cloud_create_uncertain(run_id: str, cause: "BaseException | None", *, target: "compose.CloudTarget", report_dir: str,
                            tunneled: bool) -> str:
    """云端 submit 建 run 时写运行态那一步出错（`errors.RunCreationUncertain`）的一句：不确定 run 有没有建成，先按给出的标识查看，
    过几秒仍查不到再重新提交（`_RESUBMIT_IF_STILL_ABSENT`，ADR 0030 决定六「建 run 的次序与失败时留下的」一项）。没有建成的 run 没有
    运行状态记录，`status` 按标识查不到它；最后一次写的请求可能稍后才生效，刚出错时立刻查一次查不到还不足以重新提交。

    查看的命令与提交成功时给的同一条（`_status_cmd`），带这次提交的前缀、region 与报告前缀，解析出了 profile 时也在命令里（ADR 0041
    决策六「照抄的云端命令」一条）。命令里没有 profile 时（`CloudTarget.profile` 为 None，交给了 SDK 的缺省），gherkai 一侧决定
    profile 的两项输入不在命令里：执行它的终端里的环境变量 AWS_PROFILE，与执行时读到的项目配置文件，所以命令之后提醒使用者在环境
    变量相同的终端里、同一个项目目录下执行（`_reminder_without_profile`，与中断落在建 run 中间时那一句共用）。照抄的命令最终取到
    什么身份由执行环境定，不在 gherkai 能说的范围内（ADR 0041 决策六「照抄的云端命令」的边界）。
    `tunneled`：带隧道，守护进程已随失败关闭，run 如果已经建成，其中要访问被测应用的 job 会失败。"""
    tail = "隧道已不再可用，这个 run 如果已经建成，其中要访问被测应用的 job 会失败。" if tunneled else ""
    return (f"submit --backend cloud 写入 run {run_id} 的运行状态记录时出错（{cause}），不确定这个 run 有没有建成。"
            f"请先用 {_status_cmd(run_id, cloud=target, report_dir=report_dir)} 查看{_reminder_without_profile(target)}；"
            f"{_RESUBMIT_IF_STILL_ABSENT}{tail}")


def _cloud_create_failed(target, error: BaseException) -> str:
    """云端 submit 建 run 时在写运行态之前的两步（jobs 对象、提交记录的头）以读写错误失败的一句：这个 run 确定没有建成（ADR 0030
    决定六「建 run 的次序与失败时留下的」一项）。说明点名出错的那项资源：资源检查不探测产物桶，桶这一侧的问题（桶在部署之后被改动、
    提交者没有被授予定义前缀上的写）由写 jobs 对象这一步报出，说明里点名桶（ADR 0033 preflight 节「preflight 探哪些资源」条）。
    哪一项按 AWS 错误所属的请求判断（S3 的 PutObject 是 jobs 对象，DynamoDB 的 PutItem 是头）；没有收到响应的错误（网络、凭证）分不出
    是哪一步，两项都点名。"""
    operation = getattr(error, "operation_name", None)
    bucket = f"产物桶 {target.bucket}"
    table = f"{compose.RUNS_TABLE_KIND} {target.runs_table}"
    where = bucket if operation == "PutObject" else table if operation == "PutItem" else f"{table} 或{bucket}"
    return (f"submit --backend cloud 写提交记录失败（{where}，用 --prefix={target.prefix!r} 拼出）：{error}。"
            "没有建立 run，处理好原因之后请重新提交。")


def _start_tunnel_watch(args, target, times: "deadline.RunTimes") -> "handoff.WatchChannel | int":
    """云端 submit 启动隧道守护进程并等它回报（ADR 0035 决策 3「云端 `submit`」）：以新会话启动 `_tunnel_watch`，经它的标准输入
    交出到点时刻（运行期限加 300 秒）、origin、隧道服务、runs 表、region 与 profile，读一行回报。

    建成即返回持有两个描述符（守护进程标准输入的写端、回报管道的读端）的 `handoff.WatchChannel`，由调用方 `release`；守护进程保持
    回报管道的写端打开，调用方在建 run 之前据此查它还在不在。没有建成返回退出码：起不来守护进程、它在回报之前退出、回报里是起隧道
    失败、回报读不出（`handoff.HandoffUnreadable`，说明是哪一种，ADR 0037 决策 7「标准 JSON」条）都是 2，等待期间被 Ctrl-C 打断是
    130。没有建成的出口都先关闭两个描述符再说明：守护进程还在起隧道或已经建成时，读到标准输入关闭即关闭会话、退出；回报读不出时它可能
    已经起了隧道，先关标准输入、等它退出（有时限）再关回报管道并说明。"""
    from gherkai_core.serialize import instant_to_iso

    payload = handoff.encode_watch_input(handoff.WatchInput(
        local_origin=args.expose_local, tunnel_provider=args.tunnel,
        closes_at=instant_to_iso(times.tunnel_closes_at), runs_table=target.runs_table,
        region=target.region, profile=target.profile))
    owned: list[int] = []
    try:
        try:
            stdin_w, report_r = _start_background("_tunnel_watch", owned=owned)
        except OSError as e:
            _close_owned(owned)
            _progress(f"无法启动持有隧道的本机后台进程：{e}。没有提交。")
            return 2
        handoff.write_all(stdin_w, payload)  # 守护进程已不在时写不进，下面随即读到文件结束
        try:
            line = handoff.read_line(report_r)
            report = handoff.decode_watch_report(line) if line else None
        except handoff.HandoffUnreadable as e:
            # 回报读不出：守护进程可能已经起了隧道。与建 run 失败的出口相同，先关闭它的标准输入、等它关闭会话退出（有时限）再说明
            # （`_release_after_the_daemon_exits` 的理由：说明请使用者重新提交，立刻重试时上一条会话还在线会占用同一个地址）
            from gherkai_runtime import tunnel as _tunnel

            owned.remove(stdin_w)
            handoff.close_quietly(stdin_w)
            handoff.wait_readable(report_r, _tunnel.CLOSE_TIMEOUT_S + 1)
            _close_owned(owned)
            _progress(f"提交命令读不出{_TUNNEL_DAEMON}交回的结果：结果{e.said}。没有提交；请重新提交，仍然如此时请重新安装 "
                      "gherkai 之后再提交。")
            return 2
        if report is None:
            _close_owned(owned)
            _progress(_DAEMON_GONE_BEFORE_SUBMIT)
            return 2
        if report.exit_code != 0:
            _close_owned(owned)
            _progress(report.message)  # 守护进程给出的整句（起隧道失败），原样输出
            return report.exit_code
        channel = handoff.WatchChannel(public_url=report.public_url, warmup_url=report.warmup_url,
                                       stdin_fd=stdin_w, report_fd=report_r)
        owned.clear()  # 两个描述符从这里起归句柄所有
        return channel
    except KeyboardInterrupt:
        _close_owned(owned)
        _progress(_cloud_submit_interrupted("before", None, target=target, report_dir=args.report_dir, tunnel_lost=False))
        return 128 + signal.SIGINT
    finally:
        _close_owned(owned)


def _release_after_the_daemon_exits(channel: "handoff.WatchChannel") -> None:
    """建 run 失败的出口：关闭守护进程的标准输入，等它关闭会话、退出之后再返回，最多等关闭会话的时限（`tunnel.CLOSE_TIMEOUT_S`）
    加 1 秒（ADR 0035 决策 3「云端 `submit`」）。先关会话再报错：报错之后使用者可能立刻重试，新注册的 ngrok 账号上这条会话还在线时，
    重试会以地址已被占用失败。到时守护进程还没有退出就不再等：它关闭会话本身有时限，退出时会话随之消失。"""
    from gherkai_runtime import tunnel as _tunnel

    channel.release(wait_s=_tunnel.CLOSE_TIMEOUT_S + 1)


def _submit_cloud(args, prepped: Prepared) -> int:
    """cloud submit（ADR 0034；隧道见 ADR 0035 决策 3「云端 `submit`」）：过云端各道闸、补全运行定义 → 取创建时刻与期限 → 给了
    `--expose-local` 时启动隧道守护进程、拿到公网地址 → 生成运行定义 → create_run 写 definition 到 DDB（不起 task）→ 把 run 的
    标识交给守护进程 → 输出 run_id。之后云端 Lambda 事件驱动链接管推进。

    各道闸（数据版本、资源 preflight、worker variant 与所选镜像的协议版本和能力、设备请求与安装包）都在生成运行定义之前，所需的 job
    与有没有隧道取自补全之前的 jobs 与命令行参数（ADR 0035 决策 3「云端 `submit`」）；闸拦下时守护进程还没有启动。守护进程回报之后、紧挨建 run
    之前查一次它还在不在，不在即不建 run、退出码 2；建 run 失败时先关闭它的标准输入、等它关闭会话退出（等待有时限）再报错、退出码 2。
    建 run 之后交不出 run 的标识（守护进程这时才没了）照常输出 run 标识、退出码 0，另说明隧道已不再可用。从启动守护进程到开始写出
    run 标识之间被 Ctrl-C 打断以 130 结束，按建 run 进行到哪一步说明（`_cloud_submit_interrupted`），标准输出不输出；开始写出 run 标识
    之后到达的 Ctrl-C 不改变结果（`_ignore_interrupts_from_here`）。隧道仍在用的几句（公网地址那一行、持有说明与保持开机联网）只看守护
    进程收没收到 run 的标识：收到了，以 0 结束与被 Ctrl-C 打断都恰好给出一次，被打断时在中断那一句之前（ADR 0035 决策 3「隧道的说明只看
    `submit` 知不知道后台进程手里有这个 run」一条）。

    冷启动由 kicker Lambda 做：create_run 写 definition（INSERT）→ runs 表 Stream 触发 kicker → tick 起首批 →
    events Stream → reconciler 接管（补起后续、写下各 job 的终态）。submit 只写 runs 表、不起 task、没有 ECS 写或执行权限——机器权限收窄到只剩
    「runs 表写 + preflight」（见下正文注释）。
    """
    from gherkai_runtime import deadline, tunnel_host

    # 各资源名一律按 prefix 推（判据见 _build_parser 里 submit 的 flag 面注释）
    target = _cloud_target(args)
    if isinstance(target, int):
        return target
    engines = sorted({j.engine for j in prepped.jobs})

    # 数据版本先于资源 preflight（ADR 0037 决策 7「次序」段）：开头比接口版本，同一次读数接着比记录格式版本与本 CLI 的协议版本
    compared = _cloud_data_versions_gate(target)
    if isinstance(compared, int):
        return compared
    rc = _cloud_submit_data_versions_gate(target, compared)
    if rc is not None:
        return rc

    # preflight（runs 表/events 表/cluster + 本 run 用到引擎的 task-def + 事件驱动链三 Lambda + 推进器
    # REPORT_DIR 与 --report-dir 一致性）——配置错在提交前暴露、以退出码 2 结束。链上任一 Lambda 缺就会提交成功但 run 永不
    # 推进/收敛（kicker 缺则卡 pending、reconciler 缺则起首批之后没有由事件驱动的推进、exit-observer 缺则退出信号断链）；前缀不一致则
    # 运行结束但结果落在提交者没指定的前缀下（ADR 0033 preflight 节）。都必须挡在提交前。探针全只读，权限收窄不破。不探测产物桶：桶这一侧
    # 的问题由下面建 run 时写 jobs 对象（带设备目标时是在它之前上传安装包）那一步报出、点名桶（同一节「preflight 探哪些资源」条）。
    try:
        err = compose.preflight_cloud_resources(
            prefix=target.prefix, events_table=target.events_table,
            cluster=target.cluster, runs_table=target.runs_table,
            task_defs=[_names.task_def_name(target.prefix, e) for e in engines],
            lambda_fns=target.detached_chain_lambdas, report_dir=args.report_dir,
            # 声明超部署侧 cap 时提示（ADR 0034 机制四）：钳制不改产物落点、run 照常运行，故只警告、不以退出码 2 结束
            # （对照上面 REPORT_DIR 的退出码 2——判据是分岔后果：钳制是 no-op，产物写去别处不是）。
            declared_max_concurrency=args.max_concurrency, on_warn=_progress,
            region=target.region, profile=target.profile,
        )
    except ImportError as e:
        _progress(f"submit --backend cloud 需要 boto3：{e}")
        return 2
    if err:
        _progress(err)
        return 2

    # worker 镜像 variant 解析（ADR 0038）：**在资源 preflight 之后**，把 variant 落成各引擎的精确 revision ARN
    # 写进 definition——云端推进器（kicker/reconciler）照 definition 起 task，故不写进去就到不了它们。解析之后核所选镜像的协议版本
    # （与开头那一次读到的后端值比）与能力，都在补全运行定义、起隧道、上传安装包之前
    resolutions = _cloud_worker_variant_gate(
        args, target, prepped.jobs, backend_protocol_version=compared.backend.values[_names.WORKER_PROTOCOL_FIELD])
    if isinstance(resolutions, int):
        return resolutions
    # 填完 definition（设备请求读 SSM、安装包进产物桶、写前校验，ADR 0048 决策 3）：在数据版本比对与资源 preflight 之后、起隧道与落库
    # 之前；收的是隧道映射之前的 job
    filled = _complete_cloud_definition(args, target, prepped, prepped.jobs)
    if isinstance(filled, int):
        return filled
    # 创建时刻与期限（ADR 0054 决策二「落点是运行定义」）：补全运行定义之后、启动守护进程之前读一次钟，守护进程拿到的到点时刻与
    # 写进运行定义的期限出自同一次读数
    times = deadline.run_times(compose.now(), filled, per_job_tail_s=deadline.CLOUD_PER_JOB_TAIL_S)

    channel: "handoff.WatchChannel | None" = None
    stage = "before"
    run_id = None
    handed: "bool | None" = None  # 守护进程是否收到了 run 的标识；None 表示还没有交
    try:
        headers = None
        if args.expose_local:
            # 先放进临时变量、确认不是退出码再交给 channel：中断落在两者之间时，下面的处理只对句柄调 release
            started = _start_tunnel_watch(args, target, times)
            if isinstance(started, int):
                return started
            channel = started
            filled, headers = tunnel_host.map_jobs_to_tunnel(
                filled, local_origin=args.expose_local, public_url=channel.public_url)
        # 运行定义记下后端的 worker 协议版本（ADR 0037 决策 7「各入口比什么」）：取命令开头那一次读数，不再读一次参数；走到这里时它已与
        # 本 CLI 的值比过、相同
        run_meta = replace(
            _build_run_meta(filled, times=times, max_concurrency=args.max_concurrency, steps_dir=prepped.steps_dir,
                            tunnel_headers=headers, warmup_url=channel.warmup_url if channel is not None else None,
                            worker_protocol_version=compared.backend.values[_names.WORKER_PROTOCOL_FIELD]),
            **_worker_meta_fields(resolutions))
        run_id = run_meta.run_id

        # **只 create_run 写提交记录**（产物桶定义前缀下的 jobs 对象，runs 表里的头与运行态）——不起任何 task、不读网络参数、不碰 ECS
        # （ADR 0034）：冷启动由 kicker Lambda 做（runs 表 Stream 的 INSERT 触发它 tick 起首批）。submit 机器权限面因此收窄到
        # 「runs 表写 + 定义前缀上的写对象 + preflight（探表、cluster、task-def 与三个 Lambda，不探桶）+ 数据版本参数（比不上时另读版本戳）
        # 与 variant 映射的 SSM 读」，带设备 scope 时另加 Device Farm 项目参数的 SSM 读、带应用 scope 时另加产物桶 apps/ 前缀的读写与
        # 打标签（ADR 0051 决策 10，权限表登记在 ADR 0033）——无需 RunTask/PassRole，
        # 契合「提交完就走、只需提交那一下的最小权限」（受限 CI runner / 临时凭证场景）。之后全程云端 Lambda 链推进、不依赖 submit 机器。
        run_store, _rs, _rp = compose.build_cloud_stores(
            table=target.runs_table, bucket=target.bucket, prefix=args.report_dir,
            region=target.region, profile=target.profile,
            detached=True,  # STATE 带后台执行标记：只作描述（list-runs --json），kicker 由 STATE 的新建触发、不看它
        )
        # 建 run 之前查一次守护进程还在不在（与本机后台推进进程查 submit 同一条判据）：不在即不建，免得留下一开始就没有隧道的 run。
        # 紧挨建 run、在装配存储之后查，查过之后到建 run 之间不再有别的步骤
        if channel is not None and channel.daemon_gone():
            _progress(_DAEMON_GONE_BEFORE_SUBMIT)
            return 2
        stage = "creating"
        try:
            # 写 definition（INSERT）→ runs Stream → kicker Lambda 冷启动
            run_store.create_run(run_meta, initial_run_state(run_meta, started_at=compose.now_iso()))
        except RunAlreadyExists:
            if channel is not None:
                _release_after_the_daemon_exits(channel)
            _progress(f"run {run_id} 已经存在，没有重新建立。请重新执行这条命令。")
            return 2
        except RunCreationUncertain as e:
            # 写运行态那一步出错：run 可能已经建成、后端可能已开始执行，照「没有建成」请使用者重新提交会多出一个 run（ADR 0030 决定六
            # 「建 run 的次序与失败时留下的」一项）。守护进程照其它失败一样关闭（ADR 0035 决策 3「云端 `submit`」）：以失败结束的命令
            # 不留下开着的公网隧道；交给它而 run 其实没有建成时，它读不到这个 run，会把隧道一直开到到点时刻
            if channel is not None:
                _release_after_the_daemon_exits(channel)
            _progress(_cloud_create_uncertain(run_id, e.__cause__, target=target, report_dir=args.report_dir,
                                              tunneled=channel is not None))
            return 2
        except Exception as e:
            if not compose.is_botocore_error(e):
                raise
            if channel is not None:
                _release_after_the_daemon_exits(channel)
            # 出在运行态之前的各步：运行态还没有写，这个 run 确定没有建成
            _progress(_cloud_create_failed(target, e))
            return 2
        stage = "created"

        status_cmd = _status_cmd(run_id, cloud=target, report_dir=args.report_dir)
        if channel is None:
            _progress(f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：{status_cmd}")
        else:
            # 写进守护进程、记下交没交成、交成时给出隧道仍在用的几句，其间不被中断隔开（ADR 0035 决策 3「隧道的说明只看 `submit` 知不知道
            # 后台进程手里有这个 run」一条）：中断的说明据 handed 判断隧道还在不在；handed 为真时这几句已经给出，被打断的出口不再给
            with _sigint_deferred():
                handed = channel.hand_over(run_id)
                if handed:
                    _progress(_tunnel_established_line(args.expose_local, channel.public_url))
                    _progress(f"隧道由本机的后台进程持有（日志 {handoff.watch_log_path(run_id)}），它在 run 结束时关闭隧道。"
                              "注意：本机需保持开机联网直到 run 终态——关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败"
                              "告终。")
            if not handed:
                # 查过之后守护进程才没了：run 已经建成、由云端推进，与守护进程在 submit 退出之后才没了是同一种情形
                _progress(f"run {run_id} 已经提交，但持有隧道的本机后台进程已经退出（它退出之前如果有输出，原因在上面），"
                          "隧道已不再可用：这个 run 里要访问被测应用的 job 会失败。处理好原因之后请重新提交。")
            _progress(f"已提交到云端（提交记录已落库，云端已接管推进）。查进度：{status_cmd}")
        _ignore_interrupts_from_here()  # 之后到返回之间没有非零的出口
        print(run_id)
        return 0
    except KeyboardInterrupt:
        if channel is not None:
            channel.release()  # 先关守护进程的标准输入，再说明；不等它退出：使用者按 Ctrl-C 是要立刻停下
        _progress(_cloud_submit_interrupted(stage, run_id, target=target, report_dir=args.report_dir,
                                            tunnel_lost=channel is not None and handed is not True))
        return 128 + signal.SIGINT
    finally:
        if channel is not None:
            channel.release()


def _render_status(state, args, *, locations: dict, deadline_at: "datetime | None" = None, hint: "str | None" = None,
                   report_written: bool = True) -> int:
    """渲染 RunState + 调用方给出的提示 + 终态产物位置 + 退出码——**local/cloud 共享一份**（保两路一致，ADR 0034）。

    state 已确认非 None（调用方先查）。locations 是该 run 的产物落点（compose 单点拼，与 `run` 结束时打的同一份）：人读方式下只在终态
    输出那几行——报告在 run 结束之后才生成，未终态时输出的报告位置指向还不存在的文件；`report_written` 为假（本命令处置了这个 run、
    报告没有生成，ADR 0054 决策七「报告」）时人读方式不给报告那一行。
    --json 机读：文档由 `render.status_to_dict` 组装——RunState 键形状不变，另**附加**取自提交记录的 `deadline_at`（读不到时省键）与
    `artifacts`（约定落点、无论终态都给，ADR 0041 决策三）；落点上有没有内容不由它表达，各键何时有内容以 CLI `--json` 契约页的
    字段表为准（出处登记见 ADR 0034 机制三「run 级状态只进不退」条④「收尾各步的先后与之后会不会变」）。
    `deadline_at` 是调用方过记录格式版本的闸时读到的那份头里的期限（`DefinitionHeader.deadline_at`），本函数不读存储。
    `hint` 是调用方按它自己的条件算好的一句提示，只在不带 --wait、不是 --json 时打到 stderr，不改变输出里的状态值与退出码。
    退出码：PASSED→0 / pending·running（未达终态、非 --wait）→0（查询本身成功）/ 其余终态→1。
    """
    if args.json:
        doc = render.status_to_dict(state, artifacts=locations, deadline_at=deadline_at)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print(render.render_run_state(state))
        if state.status in TERMINAL_STATUSES:
            _print_artifact_lines(locations, report=report_written)  # 与 `run` 结束时同一份（见其 docstring）
        if hint is not None and not args.wait:
            _progress(hint)
    if state.status == Status.PASSED:
        return 0
    if state.status not in TERMINAL_STATUSES:  # 未达终态（查询本身成功，判定退出码留给 --wait）
        return 0
    return 1


def _cmd_status(args) -> int:
    """[后台运行] 查 run 进度/结果（退出码见 ADR 0031 决定五「status」条与「status --wait」条）。

    - 不带 --wait：只读、不碰锁，显示一次（`_show_status`，两个后端共用）：本机读报告目录里的记录；云端只读提交记录的头与运行态，不取
      jobs 对象（`_status_cloud`）。
    - 带 --wait：两个后端同一条路径（`_status_wait`）：每次轮询做一次 run 处置（`settle.settle_run`），条件成立即把 run 记为已结束，到
      终态再按不带 --wait 的规则显示（ADR 0054 决策八「等待中的 status --wait」）；不认领、不推进、不起 worker，云端也不调用 kicker。
    渲染、提示与退出码经 `_render_status` 共享（两路一致，ADR 0034）。

    被 Ctrl-C 打断而只记标志的处理器没有装着时（不带 --wait 的整个命令，带 --wait 的装上之前与恢复之后）：KeyboardInterrupt 在这里接住，
    打 interrupted["notice"] 里的那一句、以退出码 130 结束，不让回溯到用户终端（ADR 0039）。缺省是本命令没有改动记录的那一句，两个后端
    相同（本命令这时只读过记录，也不知道这个 run 是否还在执行，不说）；带 --wait 的写成处置之后它已换成「已记为已结束」那一句。
    """
    interrupted = {"notice": _status_interrupted_notice(args.run_id)}
    try:
        return _cmd_status_body(args, interrupted)
    except KeyboardInterrupt:
        _progress(interrupted["notice"])
        return 128 + signal.SIGINT


# 等待中的 `status --wait` 的轮询间隔：每次轮询做一次处置，条件成立之后这个 run 至多晚这么久被记为已结束。云端每次轮询都是计费的读，
# 间隔放长；这是方式固有的差别、不影响判定（ADR 0054 决策八「等待中的 status --wait」）
_LOCAL_WAIT_POLL_S = 1.0
_CLOUD_WAIT_POLL_S = 3.0
# 把一个轮询间隔分成不超过这么长的小段，每段之前看一次中断的标志：按下 Ctrl-C 之后至多这么久即停止等待
_WAIT_SLICE_S = 0.2


def _cmd_status_body(args, interrupted: dict) -> int:
    if args.wait:
        return _status_wait(args, interrupted)
    if args.backend == "cloud":
        return _status_cloud(args)
    report_root = _local_report_root(args)
    if isinstance(report_root, int):
        return report_root
    return _show_status(args, compose.build_local_stores(report_dir=report_root)[0], _Backend(report_root=report_root))


@dataclass(frozen=True)
class _Backend:
    """`status` 与两个处置入口按后端选的说明、查看命令、落点与轮询间隔（ADR 0054 决策八：两个后端用同一个判定与同一个等待函数，差别只在
    说明与方式固有的轮询间隔）。判断只看处置的结果与结构化字段，不看这里拼出的文字。本机给 `report_root`（入口解析之后的绝对路径）；
    云端给 `cloud`（已解析的云端目标）与这条命令的报告前缀 `report_dir`。"""

    report_root: "Path | None" = None
    cloud: "compose.CloudTarget | None" = None
    report_dir: "str | None" = None

    @property
    def is_cloud(self) -> bool:
        return self.cloud is not None

    @property
    def poll_s(self) -> float:
        return _CLOUD_WAIT_POLL_S if self.is_cloud else _LOCAL_WAIT_POLL_S

    def status_cmd(self, run_id: str, *, wait: bool = False) -> str:
        """这个 run 的 `status` 整条命令（本机带 `compose.local_locator` 拼出的 --backend local 与报告目录，云端带 `_cloud_locator` 拼出的
        定位参数与这条命令的报告前缀）；`wait` 为真时带 --wait。"""
        if self.is_cloud:
            return _status_cmd(run_id, cloud=self.cloud, report_dir=self.report_dir, wait=wait)
        return _status_cmd(run_id, report_dir=self.report_root, wait=wait)

    def not_found(self, run_id: str) -> str:
        """按标识找不到 run 的一句：status、explain、settle-runs 同一句（ADR 0041 决策六；云端见 ADR 0054 决策八「给与不给 run_id」）。"""
        return _cloud_run_not_found(run_id) if self.is_cloud else _run_not_found(run_id)

    def unreadable_state(self, run_id: str, error: BaseException) -> str:
        """运行态读不出时以退出码 2 结束的一句：不带 --wait 的 status、等待中的 --wait 与 explain 同一句。"""
        if self.is_cloud:
            return (f"run {run_id} 的运行状态记录读不出（{error}），本命令不能显示它："
                    f"{render.cloud_unreadable_state_remedy(self.cloud.runs_table)}。")
        return _unreadable_state_message(run_id, error, self.report_root)

    def read_failure(self, run_id: str, error: BaseException) -> "str | None":
        """显示时读这个 run 的记录本身失败的一句；不是这个后端的读失败返回 None，调用方接着判断。"""
        if self.is_cloud:
            return f"status --backend cloud 云端不可达（表/凭证/region）：{error}" if compose.is_botocore_error(error) else None
        return _status_read_failure(run_id, self.report_root, error) if isinstance(error, OSError) else None

    def detail_read_failure(self, run_id: str, error: BaseException) -> "str | None":
        """explain 读被点名的判定明细时，读取本身失败的一句（ADR 0042 决策四「数据来源」段：以退出码 2 结束）；不是这个后端的读失败
        返回 None，调用方照常抛出。本机与读这个 run 的别的记录失败同一句，原错误里带着明细文件的路径；云端点名读对象的权限：没有列举
        权限时，取一个不存在的键得到的也是拒绝访问。"""
        if self.is_cloud:
            if not compose.is_botocore_error(error):
                return None
            return (f"explain --backend cloud 读判定明细失败：需要读桶 {self.cloud.bucket} 里对象的权限；"
                    f"--prefix/--report-dir/凭证/region 也一并核对。{error}")
        return _status_read_failure(run_id, self.report_root, error) if isinstance(error, OSError) else None

    def artifact_locations(self, run_id: str) -> dict:
        if self.is_cloud:
            return compose.cloud_artifact_locations(bucket=self.cloud.bucket, report_prefix=self.report_dir,
                                                    table=self.cloud.runs_table, run_id=run_id)
        return compose.local_artifact_locations(str(self.report_root), run_id)

    def settle_location(self) -> dict:
        """`settle-runs --json` 的落点字段（ADR 0054 决策八「机读输出」）。"""
        if self.is_cloud:
            return compose.cloud_settle_location(prefix=self.cloud.prefix, region=self.cloud.region, table=self.cloud.runs_table,
                                                 bucket=self.cloud.bucket, report_prefix=self.report_dir)
        return compose.local_run_list_location(self.report_root)

    def report_prefix_problem(self) -> "str | None":
        """云端比对报告前缀（ADR 0054 决策八「云端处置方的报告前缀」），不通过时给出以退出码 2 结束的那一句；本机不比对，记录与报告在同一个
        run 目录里。调用方守「一条命令至多一次」与时机。"""
        if not self.is_cloud:
            return None
        return compose.check_advancer_report_prefix(prefix=self.cloud.prefix, report_dir=self.report_dir,
                                                    region=self.cloud.region, profile=self.cloud.profile)

    def undecidable(self, run_id: str, r) -> str:
        """等待中的 `status --wait` 既没有锁可凭、也没有期限可等时以退出码 2 结束的一句（ADR 0054 决策八「以退出码 2 结束的」）：本机是
        锁不可用而提交记录也读不出，云端是期限读不出（提交记录不存在而运行态在、提交记录内容不合法）。"""
        if not self.is_cloud:
            return _wait_undecidable_message(run_id, r, self.report_root)
        return (f"run {run_id} 的提交记录{render.definition_problem(r)}，读不到它允许运行到什么时候。云端后端的 run 只能按这个时刻"
                "记为已结束，所以本命令不等待，也没有改动它的记录；"
                f"只查看它现在的状态可用 {self.status_cmd(run_id)}。")

    def record_failure_remedy(self, failure) -> str:
        """读写记录失败的「怎么办」：按类别与后端选句（ADR 0054 决策八「读写记录失败的类别」），判断只看类别与结构化字段。"""
        from gherkai_runtime import settle

        kind = settle.RecordFailure
        if failure.category is kind.CREDENTIALS:
            if not self.is_cloud:
                return f"请检查报告目录 {self.report_root} 的读写权限后重新执行"
            text = "请检查凭证、权限与 region 后重新执行"
            if failure.jobs_object_unavailable:
                text += "；权限无误时，可能是这个 run 的提交记录已不完整"
            return text
        if failure.category is kind.CONTENDED:
            return "这个 run 同时有别的写入，请稍后重新执行同一条命令"
        if failure.category is kind.THROTTLED:
            return "读写被限流，请稍后重新执行同一条命令"
        if failure.category is kind.LISTING_INCOMPLETE:
            return "还有 run 没有读到，请稍后重新执行同一条命令"
        if failure.category is kind.RESOURCE_MISSING and self.is_cloud:
            return (f"{compose.resource_named_from_prefix(compose.RUNS_TABLE_KIND, self.cloud.runs_table, self.cloud.prefix)}"
                    " 不存在")
        if self.is_cloud:
            return "请检查网络与 region 之后重新执行"
        return f"请检查报告目录 {self.report_root} 所在的磁盘后重新执行"


def _status_wait(args, interrupted: dict) -> int:
    """等待中的 `status --wait`，两个后端同一条路径（ADR 0054 决策八「等待中的 status --wait」与「中断」）：开始时、先于任何云端读装上
    只记标志的中断处理器，到命令结束时先写完标准输出、再恢复（`_InterruptState.finish`）；再取处置目标（`_settle_target`，云端在其中先
    比云端后端接口版本），等待与处置见 `_wait_and_settle`，等到之后照不带 --wait 的规则显示（`_show_status`）。显示期间收到的中断只记下，
    不改变显示与退出码。装上之前收到的中断与恢复处理器之后才抛出的中断由 `_cmd_status` 接住，说明取 `interrupted["notice"]`。"""
    from gherkai_runtime import settle

    interrupt = _InterruptState()
    previous = interrupt.install()
    try:
        resolved = _settle_target(args, listing=False)
        if isinstance(resolved, int):
            return resolved
        target, backend = resolved
        done = _wait_and_settle(args, target, backend, interrupt, interrupted)
        if isinstance(done, int):
            return done
        return _show_status(args, target.run_store, backend,
                            settled=done if done.outcome is settle.Outcome.SETTLED else None)
    finally:
        interrupt.finish(previous)


def _settle_target(args, *, listing: bool):
    """两个处置入口的处置目标与后端（ADR 0054 决策八）：返回 (处置目标, `_Backend`)，或以一句说明结束时的退出码 2。

    本机：报告目录经路径长度的入口检查（`_local_report_root`），装配 `settle.local_target`。云端：解析云端目标（不连 AWS），比云端后端
    接口版本（先于任何别的云端读，ADR 0037 决策 7；比对的逻辑与说明在 `_cloud_data_versions_gate`），装配 `settle.cloud_target`（带 jobs
    对象的存取，报告写在 `--report-dir` 这个报告前缀之下）；`listing` 为真时（不给 run 标识的 `settle-runs`）装配时先过与 `list-runs` 相同的
    索引就绪检查，不就绪与 DescribeTable 得到的 AWS 错误各按 ADR 0033 preflight 节「不存在」「探测得到别的错误」两条说明。"""
    from gherkai_runtime import settle

    if args.backend != "cloud":
        report_root = _local_report_root(args)
        if isinstance(report_root, int):
            return report_root
        return settle.local_target(report_root), _Backend(report_root=report_root)
    cloud = _cloud_target(args)
    if isinstance(cloud, int):
        return cloud
    compared = _cloud_data_versions_gate(cloud)
    if isinstance(compared, int):
        return compared
    try:
        target = settle.cloud_target(table=cloud.runs_table, bucket=cloud.bucket, report_dir=args.report_dir,
                                     region=cloud.region, profile=cloud.profile, listing=listing)
    except compose.RunListIndexUnavailable as e:
        _progress(e.message(prefix=cloud.prefix, region=cloud.region, profile=cloud.profile))
        return 2
    except ImportError as e:
        _progress(f"--backend cloud 需要 boto3：{e}")
        return 2
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        _progress(compose.runs_table_probe_failure(cloud.runs_table, cloud.prefix, e))  # 只有索引核对的 DescribeTable 发请求
        return 2
    return target, _Backend(cloud=cloud, report_dir=args.report_dir)


def _show_status(args, run_store, backend: _Backend, *, settled=None) -> int:
    """`status` 的显示，两个后端共用，不带 --wait 与等待结束之后都经这里（ADR 0031 决定五「status」条）：按 run 比记录格式版本 → 读运行态
    → 渲染。不碰锁、不做边界检查（ADR 0054 决策四「其余命令不碰锁，也不查」）。这个 run 由别的格式写出（记录格式版本与本机不同）或头不合法、
    运行态解析不了、读记录失败、run 不存在，都以一句说明、退出码 2 结束，不显示这个 run；说明按后端取（`_Backend`）。

    `settled` 是本命令（等待中的 `status --wait`）刚写成的那次处置的结果，没有处置时为 None（ADR 0054 决策八「等待中的 status
    --wait」）。人读方式下先说一句本命令已把它记为已结束及原因（`_settled_notice`）。`--json` 下这件事由 JSON 文档里的状态体现，不另说；
    显示不了、以 2 结束而没有 JSON 文档时，它并进那一句诊断（`_settled_but_not_shown`）；报告没有生成及其原因是诊断，给出 JSON 文档时
    同样写到标准错误。报告没有生成时人读方式不给报告那一行（`_render_status` 的 `report_written`）。"""
    machine_settled = settled is not None and args.json
    if settled is not None and not args.json:
        _progress(_settled_notice(settled, machine=False, cloud=backend.is_cloud))

    def say(message: str) -> None:
        _progress(_settled_but_not_shown(settled, message) if machine_settled else message)

    try:
        bad, header = _definition_header_gate(run_store, args.run_id, say=say)
    except Exception as e:
        failure = backend.read_failure(args.run_id, e)
        if failure is None:
            raise
        say(failure)
        return 2
    if bad is not None:
        return bad
    try:
        state = run_store.load_run_state(args.run_id)
    except Exception as e:
        failure = backend.read_failure(args.run_id, e)  # 先于「内容解析不了」：botocore 里有继承 ValueError 的异常
        if failure is not None:
            say(failure)
            return 2
        if not isinstance(e, UNREADABLE_RECORD_ERRORS):
            raise
        say(backend.unreadable_state(args.run_id, e))
        return 2
    if state is None:
        say(backend.not_found(args.run_id))
        return 2
    if machine_settled and (notice := _settled_notice(settled, machine=True, cloud=backend.is_cloud)) is not None:
        _progress(notice)
    # 期限取自比记录格式版本时读到的那份头，不另读：--json 的 `deadline_at`（ADR 0041 决策三）与期限提示（ADR 0041 决策七「人读形态」，与
    # list-runs 的提示列同一句、同一个判断）都用它。提示只给不带 --wait 的人读输出，只看记录与期限、不碰锁
    deadline = header.deadline_at if header is not None else None
    hint = None
    if not args.json and not args.wait:
        hint = render.overdue_hint(state, deadline, compose.now())
    return _render_status(state, args, locations=backend.artifact_locations(args.run_id), deadline_at=deadline, hint=hint,
                          report_written=settled is None or bool(settled.report_written))


def _wait_and_settle(args, target, backend: _Backend, interrupt: "_InterruptState", interrupted: dict):
    """等待中的 `status --wait`，两个后端同一个等待函数（ADR 0054 决策八「等待中的 status --wait」）：每次轮询做一次处置
    （`settle.settle_run`，判定与动作只在那里，`settle-runs` 与后端到期结束调同一个），条件成立即处置；返回结束等待的那一次结果（本命令
    写成的 settled，或已结束），或结束时的退出码。本命令写成处置时即把 `interrupted["notice"]` 换成「已记为已结束」那一句（`_cmd_status`
    接住恢复处理器之后才抛出的中断时用它）。它只盯到终态、条件成立时处置，不推进；云端不调用 kicker（唤醒推进的只有流与定时触发，ADR 0034
    「推进器与触发源」）。轮询间隔按后端取（`_Backend.poll_s`）。

    云端比对一次报告前缀（ADR 0054 决策八「云端处置方的报告前缀」）：第一次处置只判定、不写，得出继续等待或要处置时比对，不通过即以那一句
    与退出码 2 结束、不处置也不开始等待；通过之后要处置的随即再处置一次（这一次写），继续等待的开始等待。已结束、运行态读不出、期限读不出与
    记录格式版本不合的 run 各按自己的出口结束、不比对。本机不比对。

    中断由调用方装上的只记标志的处理器记下（`interrupt`），不打断正在做的处置（ADR 0054 决策八「中断」）。每次处置返回之后先看标志：已
    收到即不再做下一步，按这次处置的结果说明（本命令写成了就是「已记为已结束」那一句，否则是「没有改动」那一句），按信号取退出码；处置
    本身以 run 不存在或读写记录失败结束时按那两种出口以 2 结束、不另按中断说明，与 `settle-runs` 读写记录失败时一样。等待的间隔分成小段，
    每段之前看一次（`_wait_interval_interrupted`），看到即以「没有改动」那一句结束。只在等得到头的两种情形下等待：锁被持有（有进程在管
    这个 run，只在本机），或期限读得出（至多等到期限加 300 秒）。其余各出口：
    - 别的格式写出的 run（记录格式版本与本机不同）：记录格式版本不同的那一句（`run_status.format_mismatch_view_message`）、2（第一次
      处置读提交记录即给出这个结果，没有改动任何东西，所以它就在开始等待之前；提交记录不存在或内容不合法不在其内，按期限读不出处理）；
    - run 不存在（含等待期间被删去）：未找到 run、2；run 目录不过边界检查（本机）：说明、2，不处置也不只读地等下去；
    - 运行态读不出：与不带 --wait 的 status 同一句（`_Backend.unreadable_state`）、2，不等待：两个后端的每次写都整条原子落下，读不出是
      持续的状态，等不出结果；
    - 既没有锁可凭、也没有期限可等（本机锁不可用而期限也读不出，云端期限读不出）：`_Backend.undecidable`、2，不等待；
    - 读写记录失败：按类别说明（`_wait_record_failure_message`）、2；
    - 其余跳过（锁被持有；锁不可用而期限读得出；云端期限之内）继续等待，按结构化的原因与错误码每种说明一次（`_wait_notice_key`），
      `--json` 下不说明。
    """
    from gherkai_runtime import settle

    noticed: set = set()
    compared = not backend.is_cloud
    while True:
        try:
            r = settle.settle_run(target, args.run_id, clock=compose.now, dry_run=not compared)
        except settle.RunGone:
            _progress(backend.not_found(args.run_id))
            return 2
        except settle.RecordAccessFailed as failure:
            _progress(_wait_record_failure_message(args.run_id, failure, backend))
            return 2
        settled = r.outcome is settle.Outcome.SETTLED
        if settled:
            interrupted["notice"] = _wait_interrupted_notice(args.run_id, backend, settled=True, result=r)
        if interrupt.received():
            _progress(_wait_interrupted_notice(args.run_id, backend, settled=settled, result=r))
            return interrupt.by_signal()
        if r.reason is settle.Reason.OTHER_VERSION:
            e = r.definition_error  # UnsupportedDefinitionSchema：这个 run 的记录格式版本与原样的写出版本
            _progress(format_mismatch_view_message(args.run_id, e.found, e.cli_version, cli_release=_installed_version()))
            return 2
        if r.reason is settle.Reason.UNREADABLE:
            _progress(backend.unreadable_state(args.run_id, r.state_error))
            return 2
        if r.reason is settle.Reason.UNSUPPORTED_FILESYSTEM:
            _progress(_filesystem_rejected_message(r.boundary, subject=_RUN_DIR, outcome=_WAIT_REJECTED_OUTCOME))
            return 2
        if settled or r.reason is settle.Reason.ALREADY_FINISHED:
            return r
        if r.reason is settle.Reason.UNDETERMINED and r.deadline is None:
            _progress(backend.undecidable(args.run_id, r))
            return 2
        if not compared:
            problem = backend.report_prefix_problem()
            if problem is not None:
                _progress(problem)
                return 2
            compared = True
            if r.outcome is settle.Outcome.WOULD_SETTLE:
                continue  # 比对通过：要处置的这一次真处置，不先等待
        key = _wait_notice_key(r)
        if key is not None and key not in noticed:
            noticed.add(key)
            if not args.json:  # 等待中的说明是人读提示，--json 下不给（ADR 0041 决策三）
                _progress(_wait_notice(args.run_id, r))
        if _wait_interval_interrupted(interrupt, backend.poll_s):
            _progress(_wait_interrupted_notice(args.run_id, backend, settled=False))
            return interrupt.by_signal()


def _wait_interval_interrupted(interrupt: "_InterruptState", poll_s: float) -> bool:
    """等一个轮询间隔（poll_s 秒），分成不超过 `_WAIT_SLICE_S` 的小段，每段之前与最后一段之后各看一次中断的标志；看到即返回 True、
    不再等余下的部分。睡眠被信号打断之后会睡满这一段，所以按下 Ctrl-C 之后至多一段的时间即有反应。"""
    import math as _math
    import time as _time

    slices = _math.ceil(round(poll_s / _WAIT_SLICE_S, 6))
    for _ in range(slices):
        if interrupt.received():
            return True
        _time.sleep(poll_s / slices)
    return interrupt.received()


def _wait_notice_key(r) -> "tuple | None":
    """等待中的说明是否已给过，按结构化的事实判断、不按文字（ADR 0054 决策八「等待中的 status --wait」）：原因，加上决定选哪一句的
    结构字段（锁被持有时提交记录读得怎样，锁不可用时加锁失败的错误码）。要说明的只有继续等待的两种：锁被持有而期限读不出，锁不可用而
    期限读得出；锁被持有而期限读得到是正常的等待，云端期限读得出而未过期限加 300 秒同样，都不说明；别的结果不继续等待，都返回 None。"""
    from gherkai_runtime import settle

    if r.reason is settle.Reason.LOCK_HELD and r.deadline is None:
        return (r.reason, r.definition)
    if r.reason is settle.Reason.UNDETERMINED and r.deadline is not None:
        return (r.reason, getattr(r.lock_error, "errno", None))
    return None


def _wait_notice(run_id: str, r) -> str:
    """等待中的一句说明（只描述；何时给出由 `_wait_notice_key` 决定）：锁被持有而提交记录读不出，或锁不可用而期限读得出。"""
    from gherkai_runtime import settle

    stop = "可按 Ctrl-C 停止等待。"
    if r.reason is settle.Reason.LOCK_HELD:
        return (f"run {run_id} 的提交记录{render.definition_problem(r)}，不知道它允许运行到什么时候：本命令只在执行它的 gherkai 进程"
                f"退出之后把它记为已结束；{stop}")
    return (f"无法确认执行 run {run_id} 的 gherkai 进程是否还在（在 run 目录上加锁失败：{render.error_text(r.lock_error)}）。"
            f"到 {render.overdue_label(r.deadline)} 仍没有结束时，本命令把它记为已超过允许运行的时间；{stop}")


def _wait_undecidable_message(run_id: str, r, report_root: Path) -> str:
    """本机等待中的 `status --wait` 遇到锁不可用、提交记录也读不出时以退出码 2 结束的一句（ADR 0054 决策八「以退出码 2 结束的」）：发生了
    什么（加锁失败的原因、读不到允许运行到什么时候）、为什么不等（既不能凭锁判断，也没有可以等到的时刻）与怎么办。"""
    return (f"无法确认执行 run {run_id} 的 gherkai 进程是否还在（在 run 目录上加锁失败：{render.error_text(r.lock_error)}），"
            f"它的提交记录也{render.definition_problem(r)}，不知道它允许运行到什么时候。本命令既不能凭锁判断执行它的进程是否已退出，"
            "也不知道该等到什么时刻，所以不等待，也没有改动它的记录。"
            f"请检查 run 目录 {report_root / run_id} 所在的文件系统与访问权限后重新执行；只查看它现在的状态可用 "
            f"{_status_cmd(run_id, report_dir=report_root)}。")


def _wait_record_failure_message(run_id: str, failure, backend: _Backend) -> str:
    """等待中的 `status --wait` 处置时读写记录失败、以退出码 2 结束的一句（ADR 0054 决策八「读写记录失败的类别」）：原错误、本命令有没有
    把它记为已结束（失败出在结束写这一步时写的是不确定、重新执行即可看到，判断只看 `write_uncertain`），再按类别与后端给怎么办。"""
    if failure.write_uncertain:
        outcome = "不确定本命令有没有把它记为已结束，重新执行同一条命令即可看到"
    else:
        outcome = "本命令没有把它记为已结束"
    return f"读写 run {run_id} 的记录失败：{_record_failure_error_text(failure)}。{outcome}；{backend.record_failure_remedy(failure)}。"


def _record_failure_error_text(failure) -> str:
    """读写记录失败那一句里的原错误。取不到 jobs 对象（拒绝访问或「键不存在」）时不带错误的种类，只说取不到哪一个：两者给出同一句说明，
    不随部署方授没授桶的列举权限而变（ADR 0054 决策八「读写记录失败的类别」）；其余带上原错误。"""
    if failure.jobs_object_unavailable:
        return f"取不到这个 run 的提交记录里的 job 列表（{getattr(failure.error, 'ref', '')}）"
    return str(failure.error)


def _unreadable_state_message(run_id: str, error: BaseException, report_root: Path) -> str:
    """本机 `status` 读到解析不了的运行态时以退出码 2 结束的一句：不带 --wait 与等待中的 --wait 同一句（ADR 0054 决策八「以退出码 2
    结束的」），怎么办与 settle-runs 的 `unreadable` 同一句（`render.unreadable_state_remedy`）。"""
    return (f"run {run_id} 的运行状态记录读不出（{error}），本命令不能显示它："
            f"{render.unreadable_state_remedy(report_root / run_id)}。")


def _settled_notice(r, *, machine: bool, cloud: bool) -> "str | None":
    """本命令处置写成之后的一句：本命令已把它记为已结束及原因（人读提示，--json 下不给）；报告没有生成时一并说明原因，这一半是诊断、
    --json 下也给（ADR 0054 决策八「等待中的 status --wait」，决策七「报告」）。两者都不需要时返回 None。`status --wait` 两种方式都用它
    （--json 下显示不了、以 2 结束时不用它，改由 `_settled_but_not_shown` 并进那一句诊断）；`settle-runs` 的人读输出在表格里说明，只在
    --json 下用它的机读那一种。`cloud` 是这个 run 所在的后端，照原样交给 `render.settle_reason_text`：那里只有运行态读不出的原因按后端
    选句，写成的处置不会是它（原因只会是进程已退出或已过期限加 300 秒），所以这里两个后端得到的句子相同，传它只为不替那个函数假定后端。"""
    written = bool(r.report_written)
    if machine and written:
        return None
    text = f"本命令已把 run {r.run_id} 记为已结束"
    if not machine:
        text += f"：{render.settle_reason_text(r, cloud=cloud)}"
    if not written:
        text += f"{'，' if machine else '；'}报告没有生成：{r.report_missing.detail}"
    return text + "。"


def _settled_but_not_shown(r, message: str) -> str:
    """`status --wait --json` 处置了这个 run、随后显示不了它而以 2 结束时的那一句诊断：已把它记为已结束这件事（报告没有生成时连同原因）
    并进以 2 结束的原因 message（ADR 0054 决策八「等待中的 status --wait」）。没有 JSON 文档，不说就无从得知这个 run 已被本命令改动。"""
    report = "" if r.report_written else f"（报告没有生成：{r.report_missing.detail}）"
    return f"本命令已把 run {r.run_id} 记为已结束{report}，但显示不了它：{message}"


def _status_interrupted_notice(run_id: str) -> str:
    """`status` 在只记标志的处理器没有装着时被 Ctrl-C 打断的说明（不带 --wait 的，与带 --wait 而处理器还没有装上的）：这时本命令只读过
    记录。两个后端同一句；不说这个 run 是否还在执行：本命令这时不知道。"""
    return f"已停止，本命令没有改动 run {run_id} 的记录。"


def _wait_interrupted_notice(run_id: str, backend: _Backend, *, settled: bool, result=None) -> str:
    """等待中的 `status --wait` 被 Ctrl-C 打断时的说明：本命令处置之前与之后各一句（ADR 0054 决策八「中断」），两个后端相同，查看它的
    命令按后端带定位参数。处置之后的那一句在报告没有生成时带上原因（`result` 是那一次处置的结果）：这一半是诊断，两种输出方式都给，被打断
    时也不省（ADR 0054 决策七「报告」）。"""
    if settled:
        report = "" if result is None or result.report_written else f"报告没有生成：{result.report_missing.detail}；"
        return f"已停止：本命令已把 run {run_id} 记为已结束，{report}可用 {backend.status_cmd(run_id)} 查看。"
    return f"已停止等待，本命令没有改动 run {run_id} 的记录；可以再执行同一条命令接着等待。"


def _status_read_failure(run_id: str, report_root: Path, e: OSError) -> str:
    """本机 `status` 读这个 run 的记录本身失败（没有权限一类）时的一句。"""
    return f"读取 run {run_id} 的记录失败：{e}。请检查报告目录 {report_root} 的读权限后重新执行。"


def _run_not_found(run_id: str) -> str:
    """本机按标识找不到 run 时的一句：status、explain、settle-runs 同一句（ADR 0041 决策六）。"""
    return f"未找到 run：{run_id}（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）"


def _cloud_run_not_found(run_id: str) -> str:
    """云端按标识找不到 run（运行态不存在）时的一句：status、explain、settle-runs 同一句（ADR 0054 决策八「给与不给 run_id」）。"""
    return f"未找到 run：{run_id}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）"


def _status_cloud(args) -> int:
    """不带 --wait 的云端 status：解析云端目标（纯字符串推导与本机 profile 配置读取、不连 AWS）→ 比云端后端接口版本（先于任何云端读，
    ADR 0037 决策 7）→ 显示（`_show_status`）。只读提交记录的头与运行态：不取 jobs 对象、不起 S3 client（ADR 0030 决定六「读整份定义」
    一项），所以装配的 RunStore 不带 jobs 对象的存取。不解析 worker variant（ADR 0038）：它只读运行态、不起 task，definition 里的
    revision 是提交时定死的。"""
    cloud = _cloud_target(args)
    if isinstance(cloud, int):
        return cloud
    compared = _cloud_data_versions_gate(cloud)
    if isinstance(compared, int):
        return compared

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    run_store = DynamoDBRunStore(compose._make_ddb_table(cloud.runs_table, region=cloud.region, profile=cloud.profile))
    return _show_status(args, run_store, _Backend(cloud=cloud, report_dir=args.report_dir))


# ============================================================================
# list-runs（ADR 0041 决策七）：列出一个后端里的 run，找回 run_id。只读、零副作用（不推进、不处置、不碰锁、不起 task）；
# 退出码只有 0（读到了清单，空清单与含「无法读取」行的清单也是 0）与 2（参数不合法或读不到这个后端），不表判定。
# 默认清单的口径（列哪些状态、终态取几条、两次端口调用怎么合并）只在这里，端口与 adapter 不承载它。
# ============================================================================

_LIST_RUNS_DEFAULT_LIMIT = 20
# 非终态的两个状态在云端共用一个状态分组、一次查询读出，pending 与 running 只由读回的状态区分，两者之间没有查询次序
_LIST_RUNS_NON_TERMINAL = (Status.PENDING, Status.RUNNING)
# 终态集取 core 真源，顺序固定为 Status 的声明序（不另行枚举，新增终态自动进清单）
_LIST_RUNS_TERMINAL = tuple(s for s in Status if s in TERMINAL_STATUSES)


def _positive_int(raw: str) -> int:
    """`--limit` 的类型转换：只收正整数；报错形态与 argparse 其它类型错一致（退出码 2）。"""
    try:
        v = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"须为正整数（收到 {raw!r}）") from None
    if v < 1:
        raise argparse.ArgumentTypeError(f"须为正整数（收到 {raw!r}）")
    return v


def _merge_run_listings(run_store, wanted: frozenset, *, limit: int) -> list:
    """两次 `RunStore.list_runs` 合并成一份清单（ADR 0041 决策七「CLI 的合并」）。

    先非终态（`limit=None`）、后终态（`limit=limit`），`wanted` 只含一侧的状态时只做那一次调用。端口不按状态复筛，所以这里
    按 `wanted` 过滤**读回的** run 级状态（`RunListing.status`，显示不了的行同样按它）；按 run_id 去重，两份都有时保留后一次读回的那份
    （运行态只向终态推进，后读的不会更旧）；读回的状态是终态的可读行按 run_id 降序截前 `limit` 条，显示不了的终态行不占名额、过滤之后
    全部保留，最后整体按 run_id 降序。先非终态的依据：正常生命周期里 run 只从非终态的分组走向终态分组（收尾的那次写同时改分组），先查
    非终态才不会漏掉两次调用之间收尾的 run；这一顺序收窄了「两次调用之间换状态、或云端索引尚未跟上，run 在两份结果里都不出现」的窗口。
    run 级状态读不出的行（`status` 为 None）没有状态可归，不参与过滤与截取、找到即列出。
    """
    found: dict = {}
    for part, part_limit in ((_LIST_RUNS_NON_TERMINAL, None), (_LIST_RUNS_TERMINAL, limit)):
        statuses = [s for s in part if s in wanted]
        if not statuses:
            continue
        for item in run_store.list_runs(statuses, limit=part_limit):
            found[item.run_id] = item
    stateless = [i for i in found.values() if i.status is None]
    kept = [i for i in found.values() if i.status is not None and i.status in wanted]
    ongoing = [i for i in kept if i.status not in TERMINAL_STATUSES]
    finished = sorted((i for i in kept if i.status in TERMINAL_STATUSES and i.state is not None),
                      key=lambda i: i.run_id, reverse=True)[:limit]
    undisplayable = [i for i in kept if i.status in TERMINAL_STATUSES and i.state is None]
    return sorted(stateless + ongoing + finished + undisplayable, key=lambda i: i.run_id, reverse=True)


def _run_noun(wanted: frozenset) -> str:
    """空清单提示里的「run」：给了 --status 时说清是哪些状态的 run，免得把「没有这些状态的 run」说成「没有 run」。"""
    if wanted == frozenset(Status):
        return "任何 run"
    return "状态为 " + "、".join(s.value for s in Status if s in wanted) + " 的 run"


def _emit_run_list(args, location: dict, items: list, *, empty_hint: str) -> int:
    """输出清单：`--json` 恒为一个文档（空清单也是，不打人读提示，ADR 0041 决策三）；人读形态为表格，空清单只打一行落点提示。
    本机的 run 记录格式版本由渲染器取 core 的常量，列举判断一行按哪种格式解析时用的也是它（`render.run_list_to_dict`、
    `render.record_format_mark`）。"""
    # 本 CLI 的发行版本只作事实：进 --json 顶层的 cli_version 与表格上方讲记录格式不同的那一句，不用来判断哪一行能不能查看；
    # 未装成包时为 None
    mine = _installed_version()
    if args.json:
        print(json.dumps(render.run_list_to_dict(location, items, cli_version=mine), ensure_ascii=False, indent=2))
    elif not items:
        print(empty_hint)
    else:
        print(render.render_run_list(items, cli_version=mine, now=compose.now()))  # 期限提示与这次读的墙钟比
    return 0


def _cmd_list_runs(args) -> int:
    """[查询] 列出一个后端里的 run（ADR 0041 决策七）。

    按三项定位参数选定**一个**后端，不跨后端、不跨报告落点搜（决策六）。本机逐目录读 `run_state.json`（目录不存在按空清单，
    提示说明目录不存在；目录不可读以退出码 2 结束）；云端先比云端后端接口版本，再经 compose 装配（含索引就绪检查）后读。
    清单不因记录格式版本拒绝任何一行，只做标注（决策七「写出版本的标记」）：记录格式与本机相同的 run 按本格式读；别的格式写出的
    run，与提交记录不存在或读不出的 run，只读运行态的公共部分，照常列出并标出记录格式。
    """
    wanted = frozenset(Status(s) for s in args.status) if args.status else frozenset(Status)
    if args.backend == "cloud":
        return _list_runs_cloud(args, wanted)

    report_root = _local_report_root(args)  # 解析与路径长度的入口检查，先于第一次访问报告目录
    if isinstance(report_root, int):
        return report_root
    location = compose.local_run_list_location(report_root)
    run_store, _rs, _rp, _mk = compose.build_local_stores(report_dir=str(report_root))
    try:
        items = _merge_run_listings(run_store, wanted, limit=args.limit)
    except OSError as e:
        _progress(f"无法读取本机后端的报告目录 {location['report_dir']}（请检查目录权限，或 --report-dir 是否正确）：{e}")
        return 2
    if not Path(location["report_dir"]).exists():
        where = f"本机后端的报告目录 {location['report_dir']} 不存在，这里还没有 run"
    else:
        where = f"本机后端的报告目录 {location['report_dir']} 下没有{_run_noun(wanted)}"
    return _emit_run_list(args, location, items,
                          empty_hint=f"{where}。请核对 --report-dir 是否与执行 run 或 submit 时所用的一致。")


def _list_runs_cloud(args, wanted: frozenset) -> int:
    """云端 list-runs：比云端后端接口版本 → 装配（索引就绪检查在 compose 的装配路径上）→ 两次端口调用。机器只需读权限
    （数据版本参数的 SSM 读、DescribeTable、索引上的 Query 与表上的 BatchGetItem，权限清单在 ADR 0033「编排进程角色」段）。"""
    target = _cloud_target(args)
    if isinstance(target, int):
        return target
    # 接口版本先于任何别的云端读（ADR 0037 决策 7「次序」段）；清单不解析 worker variant、不起 task
    compared = _cloud_data_versions_gate(target)
    if isinstance(compared, int):
        return compared
    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete

    location = compose.cloud_run_list_location(prefix=target.prefix, region=target.region, table=target.runs_table)
    # 装配、就绪检查与两次读都以退出码 2 结束、不给出缺行的清单：索引缺失或未就绪与批量读回重试耗尽转述各自的整句；就绪检查的
    # DescribeTable 得到 AWS 错误时按资源检查的口径说明（表不存在与读不到分开说，与不给 run 标识的云端 settle-runs 同一句），
    # 两次读的 AWS 错误打一句诊断；非 AWS 错误原样抛出
    try:
        run_store = compose.build_cloud_run_list_store(table=target.runs_table, region=target.region, profile=target.profile)
    except compose.RunListIndexUnavailable as e:
        _progress(e.message(prefix=target.prefix, region=target.region, profile=target.profile))
        return 2
    except ImportError as e:
        _progress(f"--backend cloud 需要 boto3：{e}")
        return 2
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        _progress(compose.runs_table_probe_failure(target.runs_table, target.prefix, e))
        return 2
    try:
        items = _merge_run_listings(run_store, wanted, limit=args.limit)
    except RunListingIncomplete as e:
        _progress(str(e))
        return 2
    except Exception as e:
        if not compose.is_botocore_error(e):
            raise
        _progress(f"list-runs --backend cloud 读不到运行状态表 {location['ddb_table']}（表、索引、凭证、region 或权限）：{e}")
        return 2
    return _emit_run_list(args, location, items, empty_hint=(
        f"云端后端里没有{_run_noun(wanted)}（前缀 {location['prefix']}，region {location['region']}，运行状态表 {location['ddb_table']}）。"
        f"请核对 --prefix、--region 与 --profile 是否与执行 submit 时所用的一致。"))


# ============================================================================
# settle-runs（ADR 0054 决策八「settle-runs」一条）：run 处置与清理暂存目录，两个后端都接。判定与动作在 runtime 的 settle 模块（等待中的
# `status --wait` 与云端的后端到期结束调同一个），这里只有调用序、各项之间看中断的标志、云端报告前缀比对的时机、输出与退出码。
# ============================================================================

# settle-runs 被 Ctrl-C 打断时的两句：已处理过一项，与一项都还没有处理
_SETTLE_STOPPED_AFTER_SOME = "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。"
_SETTLE_STOPPED_BEFORE_ANY = "已停止，没有改动任何记录；可以再执行同一条命令。"
# 不给 run 标识、列举完成而列出的 run 为零时的一句：两个后端同一句，只陈述读到的结果，不断言没有未结束的 run（云端的清单来自最终一致的
# 索引，刚提交的 run 可能还没列出）
_SETTLE_NONE_LISTED = "没有列出未结束的 run。"


class _SettleBatch:
    """一次 settle-runs 已经做到哪里：已处理的 run（`runs`，次序同处理的次序）与暂存目录（`staging`；只给 run 标识时与云端后端不清理暂存
    目录，为 None）、列举出的 run 标识（`listed`：不给 run 标识、列举完成时才有，其余为 None；只有它为空时才说没有列出未结束的 run）、
    报告目录是否不存在（本机）、读写记录失败（`failure`，`settle.RecordAccessFailed`）、报告前缀比对不通过时的那一句（`prefix_problem`，
    云端）。中途被打断或失败时，输出与说明都按这里记下的事实给出。"""

    def __init__(self, location: dict, *, clean_staging: bool) -> None:
        self.location = location
        self.runs: list = []
        self.staging: "list | None" = [] if clean_staging else None
        self.listed: "list | None" = None
        self.missing = False
        self.failure = None
        self.prefix_problem: "str | None" = None

    def processed(self) -> bool:
        return bool(self.runs) or bool(self.staging)


def _cmd_settle_runs(args) -> int:
    """[处置] 把管它的进程已不在、或已过期限加 300 秒的未结束 run 记为已结束（ADR 0054 决策八「settle-runs」一条，退出码见 ADR 0031
    决定五「settle-runs」条）。两个后端同一条路径。

    开始时、先于任何云端读装上只记标志的中断处理器，到命令结束时先写完标准输出、再恢复（`_InterruptState.finish`，ADR 0054 决策八「中断」）：
    Ctrl-C 与 SIGTERM 只记下、不打断正在做的一项，`_settle_runs_body` 在每一项之前看标志，输出只做一次。装上之前收到的中断在这里接住，
    那时什么都还没有处理：一句「没有改动」的说明，以 130 结束。之后取处置目标（`_settle_target`：本机过路径长度的入口检查；云端先比云端
    后端接口版本，不给 run 标识时再过索引就绪检查），这一步以 2 结束时不输出。"""
    interrupt = _InterruptState()
    try:
        previous = interrupt.install()
    except KeyboardInterrupt:
        _progress(_SETTLE_STOPPED_BEFORE_ANY)
        return 128 + signal.SIGINT
    try:
        resolved = _settle_target(args, listing=args.run_id is None)
        if isinstance(resolved, int):
            return resolved
        target, backend = resolved
        batch = _SettleBatch(backend.settle_location(), clean_staging=not backend.is_cloud and args.run_id is None)
        return _settle_runs_main(args, target, backend, batch, interrupt)
    finally:
        interrupt.finish(previous)


def _settle_runs_main(args, target, backend: _Backend, batch: _SettleBatch, interrupt: _InterruptState) -> int:
    """处理、输出、给退出码。输出只做一次，先输出已处理的部分，再给说明：

    - 读写记录失败（`settle.RecordAccessFailed`）就此停止，按类别说明之后以 2 结束；失败出在结束写之前的各步时出错的那个 run 没有改动
      （这些步只读），出在结束写这一步时写成与否不确定（`write_uncertain`），说明照实写出。它是停下的原因，同时收到过中断时也按它结束。
    - 云端报告前缀比对不通过（含读不到推进 Lambda 的配置）：那一句、2，与读写记录失败同样先输出此前判为跳过的各项。
    - 处理因中断停下、还有没处理的项（`interrupt.acted`，由 `_settle_runs_body` 的检查点记下）：说明其余没有处理、可以再执行同一条
      命令，按信号取退出码。最后一项期间或输出期间才收到的中断没有让命令少做事，不改变说明与退出码（ADR 0054 决策八「中断」）。
    - 其余为 0。"""
    from gherkai_runtime import settle

    try:
        early = _settle_runs_body(args, target, backend, batch, interrupt)
    except settle.RecordAccessFailed as failure:
        batch.failure = failure
    else:
        if early is not None:
            return early
    _emit_settle_runs(args, backend, batch)
    if batch.failure is not None:
        _progress(_settle_access_failure(backend, batch.failure, processed=batch.processed(), single=args.run_id is not None))
        return 2
    if batch.prefix_problem is not None:
        _progress(batch.prefix_problem)
        return 2
    if interrupt.acted:
        _progress(_SETTLE_STOPPED_AFTER_SOME if batch.processed() else _SETTLE_STOPPED_BEFORE_ANY)
        return interrupt.by_signal()
    return 0


def _settle_runs_body(args, target, backend: _Backend, batch: _SettleBatch, interrupt: _InterruptState) -> "int | None":
    """settle-runs 的处理，结果逐项记进 batch。返回 None 表示照常输出；返回 2 表示以一句说明结束、不输出（给出的 run 不存在、报告目录
    不过边界检查）。读写记录失败抛 `settle.RecordAccessFailed`。

    本机先只读地对报告目录做一次边界检查（`run_dir.check_existing_dir`：只把「不存在」当作不存在，别的打开失败是读写记录失败）：不存在时
    没有可处理的 run，不给标识的照常结束，给了标识的按 run 不存在以 2 结束；不过即以 2 结束、不处理其中的 run（ADR 0054 决策四）。之后
    给了 run 标识只处置那一个（这个名字下已没有 run、含不合名字规则的标识与暂存目录的名字，按 run 不存在以 2 结束）；不给时先列出全部
    未结束与运行态读不出的 run（`settle.unfinished_run_ids`），逐个处置（列举之后已不在的略过），本机再逐个清理暂存目录（已不是暂存目录的
    不记），云端没有暂存目录。云端比对一次报告前缀（`_settle_one`）。中断只记下、不打断正在做的一项（ADR 0054 决策八「中断」）：每一项之前
    看一次标志（`interrupt.stop_requested`；不给标识时于是列举之后与每一项之后都看过，给了标识时在那一次处置之前看），已收到即不再做
    下一项、照常返回，并记下命令因中断停下；最后一项之后才收到的不改变结果。读写记录失败不在循环里接，冒到 `_settle_runs_main`，这时
    batch 里已有的就是已处理的部分。"""
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_runtime import settle

    if not backend.is_cloud:
        check = _record_read(lambda: run_dir.check_existing_dir(backend.report_root))
        if check is None:
            if args.run_id is not None:
                _progress(backend.not_found(args.run_id))
                return 2
            batch.missing = True
            return None
        if check.verdict is not run_dir.Boundary.INSIDE:
            _progress(_filesystem_rejected_message(check, outcome=_SETTLE_REJECTED_OUTCOME))
            return 2
    compared = {"done": not backend.is_cloud}
    if args.run_id is not None:
        if interrupt.stop_requested():
            return None
        try:
            _settle_one(args, target, backend, batch, args.run_id, compared)
        except settle.RunGone:
            _progress(backend.not_found(args.run_id))
            return 2
        return None
    batch.listed = settle.unfinished_run_ids(target)
    for run_id in batch.listed:
        if interrupt.stop_requested():
            return None
        try:
            if not _settle_one(args, target, backend, batch, run_id, compared):
                return None
        except settle.RunGone:
            pass  # 列举之后已不在：它已不是这个后端里的 run，略过、不中止其余的处理
    if batch.staging is None:
        return None
    for name in _record_read(target.run_dirs.staging_names):
        if interrupt.stop_requested():
            return None
        swept = _record_read(lambda: target.run_dirs.sweep_staging_dir(name, dry_run=args.dry_run))
        if swept is not None:
            batch.staging.append(swept)
    return None


def _settle_one(args, target, backend: _Backend, batch: _SettleBatch, run_id: str, compared: dict) -> bool:
    """处置一个 run，结果记进 batch；返回 False 表示云端报告前缀比对不通过、就此停止（那一句记进 `batch.prefix_problem`）。这个名字下已
    没有 run 抛 `settle.RunGone`，读写记录失败抛 `settle.RecordAccessFailed`。

    云端比对一次报告前缀（ADR 0054 决策八「云端处置方的报告前缀」）：比对之前的各次处置只判定、不写，在第一个要处置的 run 处比对
    （`--dry-run` 同样比对：真处置时会失败的配置在预览时就报出），通过之后再处置它（`--dry-run` 下沿用这一次判定的结果）。`compared`
    在这次命令的各个 run 之间共用，比对过即置为真。本机不比对。"""
    from gherkai_runtime import settle

    r = settle.settle_run(target, run_id, clock=compose.now, dry_run=args.dry_run or not compared["done"])
    if not compared["done"] and r.outcome is settle.Outcome.WOULD_SETTLE:
        problem = backend.report_prefix_problem()
        if problem is not None:
            batch.prefix_problem = problem
            return False
        compared["done"] = True
        if not args.dry_run:
            r = settle.settle_run(target, run_id, clock=compose.now, dry_run=False)
    batch.runs.append(r)
    return True


def _record_read(read):
    """执行一次对本机报告目录本身的读（边界检查、列出与清理暂存目录）：OSError 按读写记录失败归类、抛 `settle.RecordAccessFailed`
    （与处置里的读写同一处归类，`settle.record_access_failure`）。"""
    from gherkai_runtime import settle

    try:
        return read()
    except OSError as e:
        raise settle.record_access_failure(e) from e


def _emit_settle_runs(args, backend: _Backend, batch: _SettleBatch) -> None:
    """输出已处理的部分（只调用一次）。`--json` 下 stdout 是一个对象（ADR 0054 决策八「settle-runs」一条的机读输出）；人读输出是表格，
    只有不给 run 标识、列举完成而列出的 run 为零时才说没有列出未结束的 run：给了 run 标识时、列举没有完成时（读写记录失败）、列出的
    run 一个都没有处理完就停下时都不说。报告目录不存在时是另一句。标准输出在这里写完（`_flush_stdout`），之后才是标准错误上的诊断与
    说明：两者重定向到同一处时，次序与「先输出已处理的部分，再给说明」一致。"""
    from gherkai_runtime import settle

    if batch.missing:
        empty = f"报告目录 {backend.report_root} 不存在，这里还没有 run。"
    elif batch.listed is not None and not batch.listed:
        empty = _SETTLE_NONE_LISTED
    else:
        empty = None
    if args.json:
        print(json.dumps(render.settle_runs_to_dict(batch.location, dry_run=args.dry_run, runs=batch.runs, staging=batch.staging),
                         ensure_ascii=False, indent=2))
    else:
        text = render.render_settle_runs(batch.runs, batch.staging, empty_line=empty, cloud=backend.is_cloud)
        if text:
            print(text)
    _flush_stdout()
    if args.json:
        # 报告没有生成及其原因是诊断：--json 下写到标准错误（JSON 里只有 report_written 这一个布尔）
        for r in batch.runs:
            if r.outcome is settle.Outcome.SETTLED:
                notice = _settled_notice(r, machine=True, cloud=backend.is_cloud)
                if notice is not None:
                    _progress(notice)


def _settle_access_failure(backend: _Backend, failure, *, processed: bool, single: bool) -> str:
    """settle-runs 读写记录失败、就此停止时的一句（ADR 0054 决策八「读写记录失败的类别」与「给与不给 run_id」）：原错误、改动了什么（失败
    出在结束写这一步时出错的那个写成与否不确定，给了 run 标识时重新执行同一条命令即可看到，没给时给出查看它的命令，判断只看 `write_uncertain`），再按类别与后端给怎么办。`single` 为真
    表示给了 run 标识、只处理那一个，这时没有「其余的」可说。"""
    if failure.write_uncertain and single:
        done = "不确定本命令有没有把它记为已结束，重新执行同一条命令即可看到"
    elif failure.write_uncertain:
        # 不给 run 标识时重新执行同一条命令看不到它：那次写其实已生效的话，它已结束、不再列出，所以给出查看它的命令
        done = (("上面列出的已处理完，" if processed else "")
                + f"不确定出错的那个有没有被记为已结束（可用 {backend.status_cmd(failure.run_id)} 查看），其余的没有改动")
    elif processed:
        done = "上面列出的已处理完，出错的那个与其余的没有改动"
    else:
        done = "没有改动任何记录"
    head = "读写记录失败" if failure.run_id is None else f"读写 run {failure.run_id} 的记录失败"
    return f"{head}：{_record_failure_error_text(failure)}。{done}；{backend.record_failure_remedy(failure)}。"


# ============================================================================
# explain（ADR 0042 决策四）：判定明细 + step 级机读证据 → 「哪步、问什么、看见什么、为什么」
# 只读、**退出码只 0/2**：它是证据渲染器、不重复表判定（判定码看 run / status --wait），故 run 判 failed 时
# explain 仍以退出码 0 结束；2 用于参数错、run 或 scope 不存在、记录读不到或两份记录对不上、云端后端不可用（ADR 0042 决策四「退出码」）。
# ============================================================================


def _explain_scenario_matches(scenario, sels: list[str]) -> bool:
    """explain 的 `--scenario` 匹配：id 全等 / 行号 / 标题子串，多个 SEL 之间「或」。

    **另起一份、不复用 `_build_selector`**：那个谓词按 `ParsedScenario` 的 uri 切尾、按 tags 判，而 explain
    只读 RunStore/ResultStore、不重解 `.feature`——uri 与 tags 都拿不到。可匹配的只有 job 定义里的
    `Scenario.id` 与 `Scenario.name`。三种匹配**按序试、互斥**（与 run/plan 的 `_scenario_hit` 规则一致）：id 全等 →
    纯数字（可带前导 `:`）只当行号、**不回落标题子串**（否则 `--scenario 3` 会命中标题含 3 的 scenario）→ 标题子串。
    行号匹配取 `scenario_id`（`<uri>:<行>[:<example 行>]`）尾部的连续数字段比对：uri 自身以「数字冒号段」结尾时
    可能误命中，接受这个边角（ADR 0042 决策四明记为有损）。
    """
    tail: list[str] = []
    for seg in reversed(scenario.id.split(":")):
        if not seg.isdigit():
            break
        tail.append(seg)
    for sel in sels:
        if sel == scenario.id:
            return True
        bare = sel.lstrip(":")
        if bare.isascii() and bare.isdecimal():
            if bare in tail:
                return True
            continue  # 数字只当行号，不回落到标题
        if sel in scenario.name:
            return True
    return False


def _explain_read_evidence(refs, read_bytes) -> "tuple[dict | None, str | None]":
    """读该 step 的机读证据 → `(evidence | None, evidence_missing | None)`（ADR 0042 决策四）。

    只解引用 kind 为 `EVIDENCE_REF_KIND` 的 ref（gherkai 自有 schema，解引用的 kind 只有它，见 model 的 DEREFERENCED_REF_KINDS），
    引擎原生产物（report/trajectory/summary）仍只当链接、永不解析（ADR 0042 决策五按层收窄 0027 的消费端规则）。每 step 至多一份，
    多了取首条。
    三种缺口分开表达：`no_ref`（本就不产 / 抽取失败，结果树分不出来）、`unreadable`（读不到，或按 UTF-8 严格解码、按只供显示的内容的
    标准 JSON 读法读不成：`wire.read_display_json`，ADR 0037 决策 7「读的一方」的「标准 JSON」条；字符串里不成对的代理项照常读出，写到
    标准输出时由入口写成转义）、`unsupported_schema`（版本不认识）。**读失败不打提示行**：证据是 best-effort 的注释（0042 决策二），
    缺口已由 evidence_missing 自述，而 `--json` 要求 stdout 只有一个文档、人读视图也不该被逐 step 的噪声淹。
    """
    ev_refs = [r for r in refs if r.kind == EVIDENCE_REF_KIND]
    if not ev_refs:
        return None, "no_ref"
    try:
        doc = read_display_json(read_bytes(ev_refs[0].ref).decode("utf-8"))
    except Exception:  # 文件或对象不在（如产物被手动清理）/ 无权限 / 不是标准 JSON：一律归「读不到」
        # （evidence.json 先上传、再随 step_done 发出 ref，worker 被杀不会留下指向未上传文件的 ref）
        return None, "unreadable"
    if not isinstance(doc, dict) or doc.get("schema_version") != 1:
        return None, "unsupported_schema"
    return doc, None


def _explain_empty(args, state, *, hint: str) -> int:
    """没有判定明细可渲染时的输出：人读打一行提示、`--json` 仍只打一个（scopes 为空的）文档。恒以退出码 0 结束。

    退出码 0 而非 2 是刻意的（ADR 0042 决策四）：查询本身成功了，「明细还没落地」不是错——判定码看 status --wait。
    """
    if args.json:
        # results 为空 → evidence_reader 不会被调到，给个占位即可（形状仍由渲染器单点产出，不在此手拼）
        doc = render.explain_to_dict(run_id=state.run_id, status=state.status.value, results=[], session_sources={},
                                     evidence_reader=lambda refs: (None, None))
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        _progress(hint)
    return 0


def _explain_skeleton(job: Job, js: JobState) -> JobResult:
    """由结束写结束的 job 在 explain 里的那一项（ADR 0042 决策四「数据来源」段）：它没有判定明细，以运行定义里的 job 定义为骨架，状态、
    说明与会话标识取运行态（ADR 0031 决定三「结束写」小节），没有 scenario 记录，已执行的 step 由事件流补取（决策七）。

    会话记录与设备计量按有没有认领时刻分：没有认领时刻的 job 没有启动过 worker、没有会话（这由运行态的记录确定，不靠事件），设备 job
    的两个计量键在这里按目标填成 0（`project.apply_device_metering`）；带认领时刻的 job 执行中被结束，它的会话只在事件流里，这里不填，
    由 `_explain_session_views` 按补取的结果给出（没有读到会话记录时两键为 null）。"""
    from gherkai_core.project import apply_device_metering

    jr = JobResult(job=job, status=js.status, session_id=js.session_id, message=js.message)
    if not claimed_without_detail(js):
        apply_device_metering(jr)
    return jr


def _explain_definition(run_store, run_id: str, backend: "_Backend") -> "RunMeta | None | int":
    """explain 读整份运行定义（ADR 0042 决策四「数据来源」段：job 定义是由结束写结束的 job 唯一的骨架来源，云端要取 jobs 对象）：返回
    运行定义，提交记录不存在返回 None，读不到时打一句说明、返回退出码 2，不显示半份结果。

    取 jobs 对象失败（`JobsObjectUnreadable`）按读写记录失败说明，不论得到的是拒绝访问还是「键不存在」：原错误与怎么办与处置方取不到
    它时同一句（`_record_failure_error_text`、`_Backend.record_failure_remedy`；ADR 0030 决定六「jobs 对象取不到时」一项）。读提交记录的
    头那一次的失败与 explain 别的读同一句：云端的 AWS 错误原样抛给调用方，与读头、读运行态的失败一并由 `_explain_cloud` 接住；本机的
    与读运行态失败同一句（`_status_read_failure`）。读取本身的失败先于「内容不合法」判断：botocore 里有继承 ValueError 的异常。内容
    不合法（定义违约）与读头时形态违约同一句（`_definition_contract_message`）。"""
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectUnreadable
    from gherkai_runtime import settle

    try:
        return run_store.load_run_meta(run_id)
    except JobsObjectUnreadable as e:
        failure = settle.record_access_failure(e, run_id=run_id)
        _progress(f"读取 run {run_id} 的记录失败：{_record_failure_error_text(failure)}。本命令不能显示它；"
                  f"{backend.record_failure_remedy(failure)}。")
        return 2
    except Exception as e:
        if backend.is_cloud and compose.is_botocore_error(e):
            raise
        if not backend.is_cloud and isinstance(e, OSError):
            _progress(_status_read_failure(run_id, backend.report_root, e))
            return 2
        if not isinstance(e, UNREADABLE_RECORD_ERRORS):
            raise
        _progress(_definition_contract_message(run_id))
        return 2


def _definition_missing_message(run_id: str, backend: "_Backend") -> str:
    """运行态在而提交记录不存在时 explain 以退出码 2 结束的一句：读不到 job 定义，不显示半份结果（ADR 0042 决策四「数据来源」段）。"""
    return (f"run {run_id} 的提交记录不存在，读不到它的 job 定义，本命令不能显示它；"
            f"只查看它现在的状态可用 {backend.status_cmd(run_id)}。")


def _needs_recovery(jr) -> bool:
    """这个 job 要不要从事件流补取（ADR 0042 决策七）：被中止或出错，且骨架里仍有无记录的 step。"""
    if jr.status not in (Status.ABORTED, Status.ERROR):
        return False
    recorded = {(sr.scenario_id, st.index) for sr in jr.scenarios for st in sr.steps}
    return any((sc.id, st.index) not in recorded for sc in jr.job.scenarios for st in sc.steps)


# 事件流里没有读到某个 job 的会话记录时的两句原因（ADR 0042 决策七「explain 的用法」）：只陈述读到了什么，不断言为什么。前一句是一条
# 这个 job 的事件行都没有读到，后一句是读到了它的事件、其中没有会话事件。explain 要读事件流的时候正是执行方非正常结束的时候，事件流的
# 完整性这时没有哪一方保证（本机一条事件写不进时 job 被停下，写不进的那一条与停下之前 worker 发出的后续事件不在库里；推进进程被强杀时
# 管道里还没读走的事件；云端 task 在会话建成与写开启事件之间被结束；事件逐条过期），所以「没有读到」既说明不了 worker 没有启动，也说明
# 不了没有开过会话，两句都不带推断。
_NO_EVENTS_FOR_SCOPE = "事件流里没有读到这个 job 的事件"
_NO_SESSION_EVENTS = "读到的这个 job 的事件里没有会话记录"
# 执行中被结束的设备 job 没有取到会话记录时，接在原因之后的「怎么办」：会话是否开启过、是否已经停止，这次查看无法确认。接不接的规则只在
# `_with_device_console_hint` 一处
_DEVICE_SESSIONS_UNCONFIRMED = "无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对"
_CLAIM_UNREADABLE = "运行状态记录里这个 job 开始执行的时刻（claimed_at）缺失或读不出，无法确认事件流里它的记录是否已开始过期"


def _recovery_defect(e: Exception) -> str:
    """读取或归约事件时意外出错（产品自身的缺陷）的原因句。worker 发出的不合协议的事件（云端还有条目形态不合的 events 表条目）不走到
    这里：读端在那一条截断、交出截断记录（ADR 0042 决策七第 1 条），补取读到截断处为止，不算补取失败；走到这里的是读端与归约自身的
    缺陷，云端另有平台写的退出条目解不出。读取时与归约时同属一类、都用这一句：本机读取时与两个后端归约时就是这一句，云端读取时另在
    句首点名 events 表。不带重新执行 explain：缺陷不随重新执行消失，重新执行仍是同一结果（决策七「explain 的用法」）。"""
    return f"事件流记录在补取时意外出错：{e}"


def _events_withheld(needing: "list[JobState]",
                     events_retention_s: "float | None") -> "tuple[dict[str, str], frozenset[str]]":
    """要从事件流补取的 job 里因事件保留期不从事件流补取的那些，按 scope_id 给原因（ADR 0042 决策七「explain 的用法」）。在读事件之前
    判断：这些 job 不进读事件的 scope 清单。

    一个 job 的每条 worker 事件都在认领之后写入，各按写入时刻加保留期逐条过期，最早的一条最早在认领时刻加保留期过期。这个时刻前后的
    区别决定了两边分别处理：过了它，删除是常态，这个 job 的事件都会被删、只是时机与先后不定，读到的缺了任意一部分都在预期之内，按它补会
    把被删的 step 显示成没有执行过、把剩下的会话当成全部，所以不读；保留期之内，缺条只出自执行方非正常结束的几种少见来路
    （`_NO_EVENTS_FOR_SCOPE` 处列出的），所以读到什么报告什么、不声称完整，没有读到会话记录的 job 两个计量键为 null。
    认领时刻缺失或读不出时无法确认事件是否已开始过期，同样不读。两类要补取的 job 都按这一条：没有判定明细
    的 job 因此 step、会话与计量都不补，有判定明细的 job 只是不补 step，会话与计量照旧取自明细。判断只取读事件之前的这一次时钟读数，
    读完不再判断。

    `needing` 是要补取的各 job 在运行态里的条目（认领时刻取自这里）。`events_retention_s` 是事件保留期，现在的时刻取执行 explain 的这台
    机器的时钟（`compose.now`）；为 None 表示事件不过期（本机事件库），没有这个判断。

    返回 (原因, 确知已过保留期的 job)：后者是认领时刻读得出、现在不早于认领时刻加保留期的那些，认领时刻读不出的只在前者里。到设备
    控制台核对的那一句按后者决定接不接（`_with_device_console_hint`），与这次显示的是哪一句原因无关。"""
    if events_retention_s is None:
        return {}, frozenset()
    from datetime import timedelta

    from gherkai_core.serialize import instant_from_iso

    horizon = compose.now() - timedelta(seconds=events_retention_s)
    days = round(events_retention_s / 86400)
    past = f"这个 job 开始执行已超过 {days} 天，云端 events 表的记录只保留 {days} 天、按写入时刻逐条过期，可能已不完整"
    out: dict[str, str] = {}
    expired: set[str] = set()
    for js in needing:
        try:
            claimed = instant_from_iso(js.claimed_at)
        except ValueError:  # 缺失（None）与读不出、不带时区都在这里
            out[js.scope_id] = _CLAIM_UNREADABLE
            continue
        if claimed <= horizon:  # 现在不早于认领时刻加保留期
            out[js.scope_id] = past
            expired.add(js.scope_id)
    return out, frozenset(expired)


def _explain_recover(results, recover, *, states: "Mapping[str, JobState]", unclaimed: "frozenset[str]",
                     claimed_without: "frozenset[str]", events_retention_s: "float | None", recorded_protocol: int):
    """对需要补取的 job 读事件流（一次读齐全部需要的 scope），归约出判定真值里没有的 scenario 的 step 记录与会话记录（ADR 0042 决策七）。
    要补取的有两类：被中止或出错、骨架里仍有无记录 step 的 job（`_needs_recovery`）；认领过却没有判定明细的 job（`claimed_without`，
    取它的会话记录，不论还有没有无记录的 step）。运行态里没有认领时刻的 job（`unclaimed`：由结束写记 skipped 的，与运行定义不可用时由
    pending 记 error 的）没有启动过 worker，不补取（ADR 0042 决策四「记录缺口的两种情形」条），也就没有补取失败的提示。

    读事件之前先比这个 run 的运行定义记下的 worker 协议版本（`recorded_protocol`）与本 CLI 的（ADR 0037 决策 7「各入口比什么」）：不同
    即一个 job 都不补取、不调 recover（云端因此不查询 events 表），要补取的各 job 都以协议版本不同为原因；会话与计量的补取随之一并
    挡住，没有判定明细的 job 会话为空、两个计量键为 null。这一比较先于事件保留期：两者同时成立时给协议版本那一句。协议版本相同时进
    `_read_events_and_recover`：先按事件保留期筛，再读、再逐个归约。原因定下之后，到设备控制台核对的那一句按一条规则接
    （`_with_device_console_hint`）。

    返回 (recovered, truncations, errors)：recovered 按 scope_id 给读到了事件的 job 的 `RecoveredScope`；truncations 按 scope_id 给
    这次读取里事件流截断的原因（`RecoveredScope.truncation`；归约意外出错的 job 由 `project.scope_truncation` 从同一份记录取），
    普通事件为零的 job 与归约出错的 job 也在其中：截断这一事实不随「没有读到这个 job 的事件」与「归约时意外出错」两个出口丢掉（ADR
    0042 决策四「数据来源」段）；errors 按 scope_id 给原因，由 explain_to_dict 落到该 scope 的
    aborted_hint，补到了 step 而没有读到会话记录的 job 与 recovered 两边都有。普通事件为零的 job 不进 recovered：渲染层据「recovered
    里有它」认定读到了它的事件、step 已照常补上（`render._recovery_hint_prefix`），没有读到事件与不补取时提示要连同 step 与会话记录
    一并说明。
    """
    needing = [jr for jr in results if jr.scope_id not in unclaimed
               and (jr.scope_id in claimed_without or _needs_recovery(jr))]
    withheld, expired = _events_withheld([states[jr.scope_id] for jr in needing], events_retention_s)
    if recorded_protocol != WORKER_PROTOCOL_VERSION:
        reason = protocol_mismatch_explain_reason(recorded_protocol)
        recovered, truncations, errors = {}, {}, {jr.scope_id: reason for jr in needing}
    else:
        recovered, truncations, errors = _read_events_and_recover(needing, recover, withheld=withheld,
                                                                  claimed_without=claimed_without)
    return recovered, truncations, _with_device_console_hint(errors, needing, claimed_without=claimed_without, expired=expired)


def _read_events_and_recover(needing, recover, *, withheld: "Mapping[str, str]", claimed_without: "frozenset[str]"):
    """协议版本相同时的补取（`_explain_recover`）：`withheld` 是按事件保留期筛掉的 job 与原因（`_events_withheld`），这些 job 不进
    读取的 scope 清单、直接给出原因，余下的一个都没有时不读事件。recover(scope_ids) → (records | None, 原因)：读不到时给出产品语言
    的原因；读到了则每个 job 的全部记录（事件、退出记录与截断记录）各自经 project.recover_from_events 投影（判据是判定真值里没有的
    scenario；会话记录与事件流截断出自同一次读取）。读事件是这次查看里的一次读取：读取这一步失败（查询中途失败，或读取时意外出错）时，
    这次要补取的各 job 都按补取失败给同一句原因，不保留先读全的那几个 job（补到哪些取决于查询的次序，而读不到是整张表或整个库层面的
    事，ADR 0042 决策七「explain 的用法」）；归约时意外出错只记在那个 job，其余 job 照常补取。worker 发出的不合协议的事件不是补取
    失败：读端在那一条截断，补取读到截断处为止。事件流里一条该 job 的事件都没有读到时同样算补取失败，不能让它与「本来就没执行」混成
    同一种无提示。

    认领过却没有判定明细的 job 只报告读到的：读到了会话记录才给出会话与计量；读到了它的事件、其中没有会话事件时，step 照常补上，另给
    一句没有读到会话记录的原因。没有读到不作证据（`_NO_EVENTS_FOR_SCOPE` 处的说明），所以这时不按「没有开过会话」给 0。返回值的形态
    同 `_explain_recover`，原因里还没有接到设备控制台核对的那一句。"""
    from gherkai_core.project import recover_from_events, scope_truncation

    errors = dict(withheld)
    reading = [jr for jr in needing if jr.scope_id not in errors]
    if not reading:
        return {}, {}, errors
    records, error = recover([jr.scope_id for jr in reading])
    if records is None:
        return {}, {}, {**errors, **{jr.scope_id: error for jr in reading}}
    recovered, truncations = {}, {}
    for jr in reading:
        mine = [r for r in records if r.scope_id == jr.scope_id]
        try:
            rec = recover_from_events(jr.job, mine, recorded={sr.scenario_id for sr in jr.scenarios})
        except Exception as e:  # 归约时意外出错（产品自身的缺陷）：只落这个 job 的原因，与读取时意外出错同一类的一句
            errors[jr.scope_id] = _recovery_defect(e)
            # 截断是读回的记录本身记着的事实、不经归约（补取交出的截断也出自这一处）：归约出错时照样从这份记录取下，不随这个 job 的
            # 补取失败一起丢掉（ADR 0042 决策四「数据来源」段）
            truncation = scope_truncation(mine)
            if truncation is not None:
                truncations[jr.scope_id] = truncation
            continue
        if rec.truncation is not None:
            truncations[jr.scope_id] = rec.truncation
        # 只数事件行：退出记录与截断记录不算「这个 job 的事件」——云端 events 表的退出记录不带过期时间；本机 worker 没发任何事件就退出
        # 时也只剩它。拿它当有记录会把这种情形混成「补到零条、也不说明原因」
        if not any(r.kind == "event" for r in mine):
            errors[jr.scope_id] = _NO_EVENTS_FOR_SCOPE
            continue
        recovered[jr.scope_id] = rec
        if jr.scope_id in claimed_without and not _sessions_read(rec):
            errors[jr.scope_id] = _NO_SESSION_EVENTS
    return recovered, truncations, errors


def _sessions_read(rec) -> bool:
    """这次查看从事件流读到了这个 job 的会话记录：补取有结果（`RecoveredScope`），其中的会话不为空（会话开启或关闭事件，含结果未知的
    创建尝试）。认领过却没有判定明细的 job 取不取会话与计量只看它：`_read_events_and_recover` 据它给没有读到会话记录的原因，
    `_explain_session_views` 据它决定会话、计量与来源，两处同一个判断。"""
    return rec is not None and bool(rec.sessions)


def _with_device_console_hint(errors: "Mapping[str, str]", needing, *, claimed_without: "frozenset[str]",
                              expired: "frozenset[str]") -> "dict[str, str]":
    """到设备控制台核对的那一句按一条规则接在原因之后（ADR 0042 决策七「explain 的用法」）：要取会话的设备 job（认领过却没有判定明细，
    会话只能从事件流取）凡是这次没有取到会话记录的（不补取，或补取而没有读到），都接 `_DEVICE_SESSIONS_UNCONFIRMED`；唯一的例外是确知
    已过事件保留期的（`expired`，认领时刻读得出、现在不早于认领时刻加保留期）：保留期远长于远程访问会话从创建起至多 150 分钟的时长
    上限，那样的会话早已停下。接不接只取决于会话是否已经停止知道不知道，不看原因是哪一句：协议版本不同、认领时刻读不出、没有事件流记录、
    云端找不到 events 表、读不到表或库、意外出错、没有读到这个 job 的事件、读到的事件里没有会话记录，都按这一条。有判定明细的 job
    会话取自明细，桌面 job 的浏览器会话不在设备控制台，都原样返回。

    要取会话的 job 在 `errors` 里有原因，恰是因为这次没有取到它的会话记录：读到了会话记录的不进 `errors`（`_read_events_and_recover`
    只在没有读到会话记录时给它原因，不补取时每个 job 都没有取到），所以按 `errors` 的键接，不另看补取的结果。`needing` 是要补取的各
    job（`errors` 的键都在其中）。"""
    from gherkai_core.project import is_device_job

    jobs = {jr.scope_id: jr.job for jr in needing}
    return {sid: (f"{reason}；{_DEVICE_SESSIONS_UNCONFIRMED}"
                  if sid in claimed_without and sid not in expired and is_device_job(jobs[sid]) else reason)
            for sid, reason in errors.items()}


def _explain_session_views(results, *, without_detail: "frozenset[str]", claimed_without: "frozenset[str]",
                           recovered, truncations: "Mapping[str, str]") -> "tuple[list, dict]":
    """给认领过却没有判定明细的 job 填上会话记录与设备计量（ADR 0042 决策四「JSON 形态」、决策七），在说明之后追加事件流截断与释放
    提示，并给出每个 job 的会话来源。

    这些 job 执行中被结束写结束，开过的会话只记在事件流里（ADR 0051 决策 7）。只报告读到的：从事件流读到了会话记录（`recovered` 里有
    它、其中的会话不为空）即取这些会话记录，设备 job 由同一个计量函数算出两个计量键（`project.apply_device_metering`），会话里有未确认
    停止的，说明之后追加与终结函数同一句的释放提示（`project.append_release_hint`）。没有取到会话记录的（不补取：这个 run 记下的
    worker 协议版本与本机不同、过了事件保留期或认领时刻读不出；补取而没有读到：读到了这个 job 的别的事件而其中没有会话事件、一条事件
    都没有读到、读不到）会话记录为空、两个计量键保持 None（机读输出为 null，原因在 aborted_hint，由 `_explain_recover` 给出），不按 0
    计：事件流不完整时没有读到证明不了没有开过会话。

    这次读取里事件流截断过的（`truncations` 里有它，普通事件为零的也在其中），说明之后先追加与终结函数同一处生成的截断的事实与核对
    提示（`project.append_truncation_note`；判定出自结束写、不出自截断），再接释放提示，读没读到会话记录都一样（ADR 0042 决策四
    「数据来源」段）。状态与归因都不改。有判定明细的 job（含为补 step 读过事件流的）说明里已由终结函数带上这两段，与没有启动过的 job
    一样原样不动。本机与云端共用这一处，差别只在读事件的方式与事件会不会过期（`_explain_emit`）。

    `without_detail` 是没有判定明细的 job，`claimed_without` 是其中带认领时刻的。返回 (results, sources)：sources 按 scope_id 给会话与
    计量的来源，`verdict`（判定明细）、`events`（事件流补取）或 None（没有可取的来源：没有启动过，或没有取到会话记录）。"""
    from gherkai_core.project import append_release_hint, append_truncation_note, apply_device_metering

    out, sources = [], {}
    for jr in results:
        sid = jr.scope_id
        if sid not in claimed_without:
            out.append(jr)
            sources[sid] = None if sid in without_detail else "verdict"
            continue
        message = append_truncation_note(jr.message, truncations.get(sid), decided_by_truncation=False)
        rec = recovered.get(sid)
        if not _sessions_read(rec):
            out.append(replace(jr, message=message))
            sources[sid] = None
            continue
        viewed = replace(jr, sessions=list(rec.sessions), message=append_release_hint(message, rec.sessions, job=jr.job))
        apply_device_metering(viewed)
        out.append(viewed)
        sources[sid] = "events"
    return out, sources


def _explain_emit(args, state, meta: RunMeta, result_store, *, backend: "_Backend", read_bytes, wait_hint: str,
                  recover, events_retention_s: "float | None") -> int:
    """local/cloud 共用的后半段：取判定明细 → 筛 scenario/step → 合成文档 → 打文本或 JSON。

    列出哪些 job、各从哪里取（ADR 0042 决策四「数据来源」段）：不给 `scope_id` 时是运行态里已结束的全部 job，按 scope_id 排序（两个后端
    同一种次序）；给了时是那一个。运行态点名了判定明细的（由执行结果结束）取那一份明细，状态换成运行态里的（状态的权威是运行态，ADR
    0030 决定三），scenario、step、归因与说明仍取明细；没有点名的（由结束写结束）以 `meta` 里的 job 定义为骨架、状态与说明取运行态
    （`_explain_skeleton`），所以调用方要先读整份运行定义（`_explain_definition`）。

    `recover(scope_ids)` 读这些 scope 的事件流记录（ADR 0042 决策七），只在有被中止、带无记录 step 的 job，或认领过却没有判定明细的
    job，且 `meta` 记下的 worker 协议版本与本 CLI 的相同时才调（`_explain_recover`）。运行态里没有认领时刻的 job 没有启动过 worker：
    不补取，文本形态也不指去看 worker 日志。`events_retention_s` 是
    这个后端的事件保留期（云端 events 表的 TTL；本机事件库不过期，为 None），据它在读事件之前筛掉过了保留期、事件可能已不全的 job
    （`_events_withheld`）。两个后端只在这两项上不同：读事件的方式与事件会不会过期，补取与会话、计量的判断都在这里。

    明细只按运行态里各 job 点名的标识取，读法与前台收尾、后台报告共用一处（`named_details.load_named_details`）：云端每份一次
    GetObject、不列举前缀，所以只要读对象的权限（ADR 0042 决策四「数据来源」段；ADR 0030 决定三「点名」条）。存储里没被点名的明细
    （存下之后终态没有写成、由结束写结束的 job 先前存下的）不读、不展示。被点名的那一份读不到时打一句说明、以退出码 2 结束：不在存放
    处或属于别的 job 是记录残缺，读取本身失败的说明按后端给出（`_Backend.detail_read_failure`），读得到而解析不了（不是合法的 JSON、
    形态违约、封闭集合外的取值，`serialize.UNREADABLE_RECORD_ERRORS`）是点名这个 job 的一句（`_detail_unreadable_message`；单个 run
    的查询哪一步读不出即以退出码 2 结束，ADR 0041 决策七「不合约定的记录」①），两个后端在这一处同样处理。

    `wait_hint` 是各自的 `status --wait` 整条命令（local 用 `compose.local_locator` 拼出的定位参数，cloud 用 `_cloud_locator` 拼出的
    定位参数与报告前缀），取法同 `_render_status`：本函数两路共用，定位信息只有调用方手里有（cloud 的前缀、region 与 profile 的来源
    已解析、不在 args 上），故必传、不在此自算——「怎么办」给出的命令要能原样运行成功。
    """
    run_id = args.run_id
    not_landed = f"判定明细尚未落地，可先用 {wait_hint} 等到终态"
    # 先看运行态、再读明细（状态的权威是运行态，ADR 0030 决定三）：只有记下 job 终态的那次写点名明细，未结束的 job 没有点名，
    # 即使它的明细已先于终态存下，那份结果也还没有被采用，不读、不展示
    if args.scope_id:
        js = state.jobs.get(args.scope_id)
        if js is None:
            # 建 run 时运行态即列出全部 job，运行态里没有的只会是 scope 写错。候选按 scope_id 排序，两个后端同一种次序
            _progress(f"未找到 scope：{args.scope_id}（这个 run 的 scope：{'、'.join(sorted(state.jobs)) or '无'}）")
            return 2
        if js.status not in TERMINAL_STATUSES:
            # 这个 job 还没有结束：按「尚未落地」提示、退出码 0，不论别的 job 是否已有明细（ADR 0042 决策四「未终态的 run」段）
            return _explain_empty(args, state, hint=not_landed)
        ended = [js]
    else:
        ended = [state.jobs[sid] for sid in sorted(state.jobs) if state.jobs[sid].status in TERMINAL_STATUSES]
    definitions = {job.scope_id: job for job in meta.jobs}
    absent = [js.scope_id for js in ended if js.scope_id not in definitions]
    if absent:
        # 运行态里有、运行定义里没有的 job：两份记录对不上，按提交记录形态不对说明，不显示半份结果
        _progress(_definition_contract_message(run_id, f"其中没有 job {'、'.join(absent)} 的定义"))
        return 2
    details: dict[str, JobResult] = {}
    for js in ended:
        if js.result_id is None:
            continue
        try:  # 逐个 job 读：读不出时，说明里能指出是哪一个 job
            details |= load_named_details(run_id, [js], result_store)
        except NamedDetailMissing as e:
            # 记录残缺（被点名的那一份不在存放处，或属于别的 job）：说明读不到哪一份、还能怎样看，退出码 2，不当作没有明细
            _progress(f"{e}。{_DETAIL_REMEDY}")
            return 2
        except Exception as e:
            # 读取本身失败（本机没有读权限、云端拒绝访问一类）先于「内容解析不了」：botocore 里有继承 ValueError 的异常。两者都以
            # 退出码 2 结束，不显示半份结果，也不让回溯到用户终端
            failure = backend.detail_read_failure(run_id, e)
            if failure is None:
                if not isinstance(e, UNREADABLE_RECORD_ERRORS):
                    raise
                failure = _detail_unreadable_message(run_id, js.scope_id)
            _progress(failure)
            return 2
    results = [replace(details[js.scope_id], status=js.status) if js.result_id is not None
               else _explain_skeleton(definitions[js.scope_id], js)
               for js in ended]
    if not results and state.status not in TERMINAL_STATUSES:
        # run 未结束而还没有 job 结束：「没得渲染」不是错（已结束的 run 里每个 job 都已结束，不会走到这里）
        return _explain_empty(args, state, hint=not_landed)
    # 没有启动过 worker 的 job：由结束写结束、运行态里没有认领时刻的（起 worker 之前先认领）。有判定明细的 job 认领过。
    # 认领过却没有判定明细的 job（执行中被结束写结束；认领之后、起 worker 之前执行它的一方就已退出的也在其中）：它开过的会话只在
    # 事件流里，与 step 记录同一次补取（ADR 0042 决策七）
    without_detail = frozenset(js.scope_id for js in ended if js.result_id is None)
    claimed_without = frozenset(js.scope_id for js in ended if claimed_without_detail(js))
    unclaimed = without_detail - claimed_without

    scenario_ids = None
    sels = list(args.scenario or [])
    if sels:
        matched = [sc for jr in results for sc in jr.job.scenarios if _explain_scenario_matches(sc, sels)]
        if not matched:
            # 候选取自本命令列出的那些 job 的定义（给了 scope_id 时只有那一个），与匹配的范围相同，含没有判定明细、按 job 定义列出的 job
            _progress(f"没有 scenario 匹配 --scenario {' '.join(sels)}。可以匹配的是已结束的 job 里的这些 scenario（id  标题  步数）：")
            for jr in results:
                for sc in jr.job.scenarios:
                    _progress(f"  {sc.id}  {sc.name}  {len(sc.steps)} step")
            return 2
        if args.step is not None:
            with_step = [sc for sc in matched if any(st.index == args.step for st in sc.steps)]
            if not with_step:
                _progress(f"命中的 scenario 都没有第 {args.step} 步（步号是 scenario 内 0 起的书写序号）。"
                          "命中的是（id  步数）：")
                for sc in matched:
                    _progress(f"  {sc.id}  {len(sc.steps)} step")
                return 2
            matched = with_step
        scenario_ids = {sc.id for sc in matched}

    # 被中止 job 的 step 记录与没有判定明细的 job 的会话记录从事件流补取（ADR 0042 决策七）；协议版本与本机不同、读不到或过了事件保留期
    # 只影响 aborted_hint 与设备计量（为 null），不改退出码
    recovered, truncations, recovery_errors = _explain_recover(
        results, recover, states={js.scope_id: js for js in ended}, unclaimed=unclaimed, claimed_without=claimed_without,
        events_retention_s=events_retention_s, recorded_protocol=meta.worker_protocol_version)
    results, session_sources = _explain_session_views(results, without_detail=without_detail, claimed_without=claimed_without,
                                                      recovered=recovered, truncations=truncations)
    # 显式点名一步（--step）即展开它的证据——点名就是想看，不必再给 --all（ADR 0042 决策四）
    expand_passed = bool(args.all) or args.step is not None
    doc = render.explain_to_dict(
        run_id=state.run_id, status=state.status.value, results=results,
        recovered=recovered, recovery_errors=recovery_errors, session_sources=session_sources,
        evidence_reader=lambda refs: _explain_read_evidence(refs, read_bytes),
        # --json 契约要求证据全给；文本模式「不展开就不读」，省掉云端逐 step 一次 GetObject 的白下载
        wants_evidence=(None if args.json
                        else lambda st: render.explain_step_expands(st, expand_passed=expand_passed)),
        scenario_ids=scenario_ids, step_index=args.step)
    if args.json:  # 提示行一律不打：stdout 只有这一个文档，机读侧靠顶层 status 自明
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        return 0
    if state.status not in TERMINAL_STATUSES:
        # run 未结束也能读到已完成的 job：前台与后台都在每个 job 得出结果时存下它的判定明细、写下终态并点名——说清「这只是已完成
        # 部分」，免得读者以为剩下的没执行
        _progress("run 仍在运行，以下为已完成部分")
    print(render.render_explain_text(doc, expand_passed=expand_passed, full=args.full, unclaimed=unclaimed))
    return 0


def _cmd_explain(args) -> int:
    """[查询] 看一个 run 的 step 级证据（ADR 0042 决策四）。

    local：读 `--report-dir` 下的 run；cloud：**先比云端后端接口版本**（先于任何别的云端读，同 status），再读 DDB/S3。
    """
    if args.step is not None and not args.scenario:
        _progress("--step 要和 --scenario 一起给：步号是某条 scenario 内的序号，单给它不知道是哪条 scenario 的第几步")
        return 2
    for raw in (args.scenario or []):
        if not raw.strip():  # 空串会子串匹配上每条标题（静默命中全部），拒掉
            _progress("--scenario 的值不能为空：给 scenario id、行号，或标题的一段文字")
            return 2
    if args.backend == "cloud":
        return _explain_cloud(args)

    report_root = _local_report_root(args)  # 解析与路径长度的入口检查，先于第一次访问报告目录
    if isinstance(report_root, int):
        return report_root
    run_store, result_store, _rp, _mk = compose.build_local_stores(report_dir=str(report_root))
    backend = _Backend(report_root=report_root)
    try:
        bad, _header = _definition_header_gate(run_store, args.run_id)  # 先于读运行态（ADR 0037 决策 7）
    except OSError as e:  # 读取本身失败（没有权限一类）：与本机 status 同一句，不打回溯
        _progress(_status_read_failure(args.run_id, report_root, e))
        return 2
    if bad is not None:
        return bad
    meta = _explain_definition(run_store, args.run_id, backend)  # 整份运行定义：job 定义是骨架（ADR 0042 决策四「数据来源」段）
    if isinstance(meta, int):
        return meta
    try:
        state = run_store.load_run_state(args.run_id)
    except OSError as e:  # 读取本身失败（没有权限一类）：与本机 status 同一句，不打回溯
        _progress(_status_read_failure(args.run_id, report_root, e))
        return 2
    except UNREADABLE_RECORD_ERRORS as e:  # 内容解析不了：与本机 status 同一句（ADR 0054 决策八「以退出码 2 结束的」）
        _progress(_unreadable_state_message(args.run_id, e, report_root))
        return 2
    if state is None:
        _progress(_run_not_found(args.run_id))
        return 2
    if meta is None:
        _progress(_definition_missing_message(args.run_id, backend))
        return 2
    def recover(scope_ids):
        # 补取是附加视图，读不到只落到 aborted_hint 的原因，不让 explain 失败。原因的分法与云端一支相同，分三类（ADR 0042 决策七
        # 「explain 的用法」）：找不到存放事件的地方（run 目录里没有库文件）只陈述它不在、不推断来由，也不带重新执行：建 run 的进程在
        # 认领第一个 job 之前就建好这个库，要补取的 job 都认领过；读不到库（库文件损坏、打不开、没有读权限，sqlite3 与文件系统的错误）时
        # 句末带上重新执行 explain；意外出错（其余异常，产品自身的缺陷）时不带，重新执行仍是同一结果。库里不合协议的行不抛出：读端在那一行
        # 截断、交出截断记录。库以只读方式打开、不建表（`compose.build_local_event_log`），库文件损坏或读不了在读取时抛出；库里还没有表时
        # 按没有事件读
        try:
            log = compose.build_local_event_log(report_root, args.run_id)
            if log is None:
                return None, "本机没有这个 run 的事件流记录（run 目录里没有 events.db）"
            return log.records(), None
        except (sqlite3.Error, OSError) as e:
            return None, f"事件流记录读取失败：{e}。处理好原因之后重新执行 explain"
        except Exception as e:
            return None, _recovery_defect(e)

    return _explain_emit(
        args, state, meta, result_store, backend=backend, read_bytes=compose.read_resource, recover=recover,
        events_retention_s=None,  # 本机事件库只由执行这个 run 的进程写入，不过期
        # --report-dir 无条件带（即便是默认值）、取入口解析之后的绝对路径，与 submit 的查进度提示同惯例
        wait_hint=_status_cmd(args.run_id, report_dir=report_root, wait=True),
    )


def _explain_cloud(args) -> int:
    """cloud explain：DDB 读提交记录的头与运行态，S3 读 jobs 对象、判定明细与证据。

    次序同 `_status_cloud`：`_cloud_target`（纯字符串推导与本机 profile 配置读取、不连 AWS）→ 比云端后端接口版本（先于任何别的云端读，
    ADR 0037 决策 7）→ 装 store（带 jobs 对象的存取，`compose.build_cloud_stores`）→ 记录格式版本的闸 → 读整份运行定义
    （`_explain_definition`，取不到 jobs 对象即以退出码 2 结束）→ 读运行态。权限面与 status 不同（ADR 0042 决策四「数据来源」段）：
    同样要数据版本参数的读 + runs 表 GetItem，另需产物桶两处的读对象权限：定义前缀上的（jobs 对象）与报告前缀上的（判定明细与证据）；都按键
    取、不列举前缀，不需要列举对象的权限，也不需要 Lambda 上的任何权限。没有列举权限时取一个不存在的明细键得到的是拒绝访问而不是键
    不存在，按缺读对象的权限报出，说法仍然属实。运行态读不出时与云端 status 同一句、以退出码 2 结束（`_Backend.unreadable_state`）。
    runs 表上的几次读（头、整份运行定义里的头、运行态）得到 AWS 错误时是同一句，取 jobs 对象失败时是处置方的那一句（`_explain_definition`）。
    """
    target = _cloud_target(args)
    if isinstance(target, int):
        return target
    compared = _cloud_data_versions_gate(target)
    if isinstance(compared, int):
        return compared

    handle: dict = {}

    def read_bytes(uri: str) -> bytes:
        # s3 client 建一次复用（一个 run 可能读几十份证据，别逐次建 session）；boto3 仍惰性 import 在钩子里
        if "s3" not in handle:
            handle["s3"] = compose._make_s3_client(region=target.region, profile=target.profile)
        return compose.read_resource(uri, s3=handle["s3"])

    backend = _Backend(cloud=target, report_dir=args.report_dir)
    try:
        run_store, result_store, _rp = compose.build_cloud_stores(
            table=target.runs_table, bucket=target.bucket, prefix=args.report_dir,
            region=target.region, profile=target.profile)
        bad, _header = _definition_header_gate(run_store, args.run_id)  # 先于运行态读（ADR 0037 决策 7）
        if bad is not None:
            return bad
        meta = _explain_definition(run_store, args.run_id, backend)  # 整份运行定义，取 jobs 对象（ADR 0042 决策四「数据来源」段）
        if isinstance(meta, int):
            return meta
        state = run_store.load_run_state(args.run_id)
    except ImportError as e:
        _progress(f"--backend cloud 需要 boto3：{e}")
        return 2
    except Exception as e:
        if compose.is_botocore_error(e):  # 先于「内容解析不了」：botocore 里有继承 ValueError 的异常
            _progress(f"explain --backend cloud 云端不可达（表/凭证/region）：{e}")
            return 2
        if not isinstance(e, UNREADABLE_RECORD_ERRORS):
            raise
        # 运行态解析不了：与云端 status 同一句（ADR 0054 决策八「以退出码 2 结束的」）
        _progress(backend.unreadable_state(args.run_id, e))
        return 2
    if state is None:
        _progress(_cloud_run_not_found(args.run_id))
        return 2
    if meta is None:
        _progress(_definition_missing_message(args.run_id, backend))
        return 2
    def recover(scope_ids):
        # 云端的事件流在 events 表：按 run 与需要补取的 scope 点查（dynamodb:Query）。表名按 --prefix 推导、与部署侧同一命名真源
        # （ADR 0033「命名：资源名由一个前缀推出」一节），explain 不另收 --events-table（同 submit，见解析器处的注）。补取是附加视图：找不到表、
        # 缺权限、表不可达、读取时意外出错一律只归到 aborted_hint 的原因，与本机分支同一口径，不让 explain 因此失败。逐个 scope 的查询中途
        # 失败时整次读取作废（`_explain_recover`）。原因的分法与本机一支相同，分三类（ADR 0042 决策七「explain 的用法」）：服务回答找不到
        # events 表（`ResourceNotFoundException`，归类与处置方读写记录时同一处，`settle.record_access_failure`）只陈述没有找到这张表与它由
        # 前缀拼出的名字：这个错误码分不出表是不存在、正在建立还是正在删除，查网络、凭证与权限或重新执行都找不到原因；别的 botocore 错误
        # （不可达或缺权限）句末带上重新执行 explain；意外出错（其余异常，产品自身的缺陷，如平台写的退出条目解不出）时不带，重新执行仍得到
        # 同一结果。worker 写的不合协议的条目不抛出：读端在那一条截断、交出截断记录
        from gherkai_runtime import settle

        try:
            log = compose.build_cloud_event_log(events_table=target.events_table, run_id=args.run_id, scope_ids=scope_ids,
                                                region=target.region, profile=target.profile)
            return log.records(), None
        except Exception as e:
            if not compose.is_botocore_error(e):
                return None, f"云端 events 表 {target.events_table} 里的{_recovery_defect(e)}"
            failure = settle.record_access_failure(e)
            if failure is not None and failure.category is settle.RecordFailure.RESOURCE_MISSING:
                return None, ("云端没有找到"
                              f"{compose.resource_named_from_prefix(compose.EVENTS_TABLE_KIND, target.events_table, target.prefix)}")
            return None, (f"云端事件流记录读取失败（events 表 {target.events_table} 不可达或缺读权限）：{e}。"
                          "排除网络、凭证与权限问题之后重新执行 explain")

    from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S

    # 读判定明细本身失败的说明在共用的后半段（`_Backend.detail_read_failure`）；证据读失败在 `_explain_read_evidence` 里归为 evidence_missing
    return _explain_emit(
        args, state, meta, result_store, backend=backend, read_bytes=read_bytes, recover=recover,
        events_retention_s=EVENTS_TTL_S,  # events 表的记录逐条按 TTL 过期（ADR 0033「events 表开 TTL」条）
        # 定位参数取已解析的云端目标（args.prefix 可能是 None，靠环境变量或默认值才定下前缀），与云端别的照抄命令同一处拼出
        wait_hint=backend.status_cmd(args.run_id, wait=True),
    )


def _definition_contract_message(run_id: str, detail: str | None = None) -> str:
    """提交记录读得到而读不出时打印的一句（ADR 0037 决策 7「查看与处置的出口」）：`status`（含处置之后的 `status --wait`）读头、
    `explain` 读头与读整份运行定义时遇到编码不对、不是 JSON 对象、形态违约，打印这句、以退出码 2 结束。两个后端同一句。

    只陈述这条提交记录读不出、本命令不能显示它：读端的异常文字带内部的键名与形态描述，不进这一句；这里也不说「用写出它的那个版本查看」：
    同一记录格式版本之内各个发行版本的读法相同，换一个版本读出的结果一样。`detail` 是调用方给出的、产品语言的一小段事实（例如运行态
    与提交记录对不上时缺了哪几个 job 的定义），放在括号里。"""
    what = f"（{detail}）" if detail else ""
    return f"run {run_id} 的提交记录不完整或形态不对{what}，本命令不能显示它。"


# explain 读不到或读不出某个 job 的判定明细时，说明之后接的「怎么办」：这个 job 的状态在运行态里，status 照常显示；明细本身不能复原
_DETAIL_REMEDY = "这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。"


def _detail_unreadable_message(run_id: str, scope_id: str) -> str:
    """explain 读到的那一份判定明细解析不了时以退出码 2 结束的一句（`_explain_emit`）：哪个 job 的明细读不出、怎么办。两个后端同一句；
    解析异常的文字带内部的键名与取值，不进这一句。"""
    return f"run {run_id} 中 job {scope_id} 的判定明细读不出：内容不完整或形态不对。{_DETAIL_REMEDY}"


def _restore_default_termination_signals() -> None:
    """把 SIGTERM、SIGHUP 与 SIGINT 的处置设成缺省（结束进程），不装处理器：submit 启动的两种后台进程进门第一步调用（ADR 0035 决策 3）。
    处置为忽略时会被子进程继承，如经 nohup 启动的 submit 把 SIGHUP 设成了忽略，不恢复的话对后台进程发这个信号结束不了它。SIGINT 同样
    取缺省处置：后台进程在另一个会话里，收不到终端的 Ctrl-C，发给它的 SIGINT 与 SIGTERM 一样只是结束这个进程；不让它在解释器里变成
    中断，也就没有走到一半的收尾。这三个信号的屏蔽一并解除：屏蔽字与忽略一样会被子进程继承，启动方屏蔽着它们时，不解除的话信号只会
    挂起、结束不了这个进程。"""
    signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    for signum in signals:
        signal.signal(signum, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)


def _cmd_reconcile(args) -> int:
    """本机后台推进进程的入口（本机 submit 以新会话启动它，非使用方直接调，ADR 0035 决策 3「本机 `submit`」）。

    进门先把 SIGTERM、SIGHUP 与 SIGINT 设成缺省处置（`_restore_default_termination_signals`）。回报描述符随即设为不可继承（之后起的
    worker 拿不到它）；从标准输入读一行输入（`_read_advancer_input`），读到文件结束或读不出即以退出码 2 结束、不建 run；否则交给
    `_advance_submitted`，返回它的退出码。两个描述符随进程退出关闭。

    **无 `--steps-dir` 等选项**：使用方 step 目录、并发上限、region / profile 都由 submit 按解析之后的值经标准输入交来，随运行定义
    走（`RunMeta.steps_dir`）；本进程 CWD 与提交进程可能不同，重解析 `./steps` 或读配置文件必分叉（ADR 0037 决策 4、ADR 0053 决策 1）。
    """
    _restore_default_termination_signals()
    os.set_inheritable(args.report_fd, False)
    inp = _read_advancer_input(0, report_fd=args.report_fd)
    if inp is None:
        return 2
    return _advance_submitted(inp, report_fd=args.report_fd, input_fd=0)


# 两种后台进程在给使用者的说明里的称呼（submit 原样输出它们交回的那一句）
_ADVANCER_PROCESS = "后台推进进程"
_TUNNEL_DAEMON = "持有隧道的本机后台进程"


def _handed_input_unreadable(peer: str, error: "handoff.HandoffUnreadable") -> str:
    """后台进程读不出 submit 交来的输入时经回报交回、由 submit 原样输出的那一句：哪一方读不出、是哪一种（`error.said`，ADR 0037 决策 7
    「标准 JSON」条），没有提交、怎么办。两端出自同一个安装，交来的输入本应读得出：先请重新提交，仍然如此再请重新安装。"""
    return (f"{peer}读不出提交命令交给它的输入：输入{error.said}。没有提交；请重新提交，仍然如此时请重新安装 gherkai 之后再提交。")


def _read_advancer_input(fd: int, *, report_fd: int) -> "handoff.AdvancerInput | None":
    """本机后台推进进程读 submit 交来的那一行输入（ADR 0035 决策 3「本机 `submit`」）。读到文件结束（submit 在交完输入之前已不在）返回
    None，不输出、不回报；读不出（`handoff.HandoffUnreadable`）时经回报管道交回退出码 2 与 `_handed_input_unreadable` 那一句、返回
    None，submit 原样输出它。说明经回报交给 submit、不写到标准错误：回报之前后台进程不往标准错误写字（同一决策「输出」）。"""
    try:
        line = handoff.read_line(fd)
        return handoff.decode_advancer_input(line) if line else None
    except handoff.HandoffUnreadable as e:
        handoff.write_all(report_fd, handoff.encode_advancer_report(handoff.AdvancerReport(
            run_id=None, public_url=None, exit_code=2, message=_handed_input_unreadable(_ADVANCER_PROCESS, e))))
        return None


def _read_watch_input(fd: int, *, report_fd: int) -> "handoff.WatchInput | None":
    """隧道守护进程读 submit 交来的那一行输入（ADR 0035 决策 3「云端 `submit`」），出口与 `_read_advancer_input` 相同：读到文件结束返回
    None、不输出不回报；读不出时经回报管道交回退出码 2 与 `_handed_input_unreadable` 那一句、返回 None，没有起隧道。"""
    try:
        line = handoff.read_line(fd)
        return handoff.decode_watch_input(line) if line else None
    except handoff.HandoffUnreadable as e:
        handoff.write_all(report_fd, handoff.encode_watch_report(handoff.WatchReport(
            public_url=None, warmup_url=None, exit_code=2, message=_handed_input_unreadable(_TUNNEL_DAEMON, e))))
        return None


def _advance_submitted(inp: "handoff.AdvancerInput", *, report_fd: int, input_fd: int,
                       redirect_output: "Callable[[int], None]" = handoff.redirect_output) -> int:
    """本机后台推进进程的主体（ADR 0035 决策 3「本机 `submit`」）：建 run、回报 submit、推进到 run 结束，返回进程的退出码。

    1. 取创建时刻，算出期限与到点时刻（`deadline.run_times`，只读一次钟）。
    2. 给了 `expose_local` 即起隧道并映射运行定义；起不来即回报那一句与退出码 2，返回 2。
    3. 生成运行定义：推进用的就是内存里的这一份，不从记录读回。
    4. 查 submit 还在不在：对它交来的标准输入做一次非阻塞读，读到文件结束即已不在，不建 run、不输出，返回 2。
    5. 建 run（边界检查、在暂存目录上取锁、写定义与运行态、改名成 run 标识，`LocalRunStore.create_run`；运行态带后台执行标记，
       只作描述）；锁交给本进程的持有者，持有到进程退出。这一次调用不被异步的异常打断：本进程对 SIGINT 取缺省处置（入口设好），
       期间收到 SIGINT 即结束、不回报，留下的与被 SIGKILL 结束时相同（ADR 0054 决策三「锁取在暂存目录上、写完再改名」）。
       6. 装配推进所需的各部分（含建事件库，`detached.assemble_local_run`）；7. 打开 `reconcile.log`。第 5 到 7 步失败（读写本机
       文件失败、报告目录没有通过边界检查、取不到锁、暂存目录连续被占用）时先关闭会话，再回报 `_run_record_failure` 的那一句与退出码
       2：回报一到 submit 就退出，使用者可能立刻重试。
    8. 回报建成（run 的标识与公网地址）。9. 把输出改接日志（`redirect_output`）；回报没有送达（submit 在第 4 步之后才退出）时在日志
       里记一句，照常推进。10. 推进到 run 结束（`detached.advance_local_run`）；读写本机运行记录（含事件库）失败、或读到的运行态
       解析不了时记一句、返回 1，这时 run 停在未结束（说明见下方两个分支）。11. 返回 0。

    回报之前不启动子进程、不往标准错误写字（崩溃的回溯除外）：这时标准输出与标准错误都接在 submit 的标准错误上，子进程会继承它，
    调用方经管道捕获 submit 的输出时要等那个子进程退出才读到文件结束（ADR 0035 决策 3「输出」）。一切出口（含未捕获的异常）都在
    `finally` 里关闭会话（`TunnelInfo.close()` 可以重复调用）；不装信号处理器，被信号结束时会话随进程消失。

    两个描述符都归调用方关闭（进程入口里即进程退出），本函数不关：回报写端在返回之前一直开着，回报之前的异常把回溯写到 submit 的标准
    错误之后 submit 才读到文件结束，它说「原因在上面」才成立；回报之后它已不可继承，之后起的 worker 拿不到。云端守护进程的主体
    （`tunnel_host.hold_tunnel_for_cloud_run`）是同一约定。`redirect_output` 供测试换成不改接描述符的替身。
    """
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_runtime import deadline, detached, tunnel_host
    from gherkai_runtime import tunnel as _tunnel

    report_root = Path(inp.report_dir)  # 提交进程交来的是解析之后的路径
    times = deadline.run_times(compose.now(), inp.jobs, per_job_tail_s=inp.per_job_tail_s)
    info = None
    try:
        jobs, headers = inp.jobs, None
        if inp.expose_local:
            try:
                setup = tunnel_host.start_tunnel_for_jobs(
                    inp.jobs, local_origin=inp.expose_local, provider=inp.tunnel_provider,
                    closes_at=times.tunnel_closes_at)
            except _tunnel.TunnelError as e:
                handoff.write_all(report_fd, handoff.encode_advancer_report(
                    handoff.AdvancerReport(run_id=None, public_url=None, exit_code=2, message=str(e))))
                return 2
            jobs, headers, info = setup.jobs, setup.extra_http_headers, setup.info
        meta = _build_run_meta(jobs, times=times, max_concurrency=inp.max_concurrency, steps_dir=inp.steps_dir,
                               tunnel_headers=headers, warmup_url=info.warmup_url if info is not None else None,
                               worker_protocol_version=WORKER_PROTOCOL_VERSION)
        if handoff.peer_closed(input_fd):
            return 2  # 没有人会收到 run 的标识：在建 run 之前停下，没有记录要收拾（会话在 finally 里关闭）
        created = False
        try:
            # 建 run 的 store 带本进程的持有者：在暂存目录上取到的生命期锁交给它、持有到进程退出（ADR 0054 决策三）
            run_store = compose.build_local_stores(report_dir=report_root, detached=True,
                                                   lock_holder=compose.process_lock_holder())[0]
            # 本进程对 SIGINT 取缺省处置、收到即结束，建 run 的那一次调用里没有解释器层面的中断（ADR 0054 决策三）
            run_store.create_run(meta, initial_run_state(meta, started_at=compose.now_iso()))
            created = True
            advancer = detached.assemble_local_run(meta, str(report_root), region=inp.region, profile=inp.profile,
                                                   cli_version=_installed_version())
            log_fd = handoff.open_log(report_root / meta.run_id / "reconcile.log")
        # 建事件库失败抛 sqlite3.OperationalError，它不是 OSError；锁不可用是 OSError 的子类，另两种建 run 的拒绝不是
        except (OSError, sqlite3.Error, run_dir.RunDirRejected, run_dir.StagingContended) as e:
            if info is not None:
                info.close()
            handoff.write_all(report_fd, handoff.encode_advancer_report(handoff.AdvancerReport(
                run_id=None, public_url=None, exit_code=2,
                message=_run_record_failure(e, report_dir=report_root, run_id=meta.run_id, created=created,
                                            again=_AGAIN_SUBMIT))))
            return 2
        delivered = handoff.write_all(report_fd, handoff.encode_advancer_report(handoff.AdvancerReport(
            run_id=meta.run_id, public_url=info.url if info is not None else None, exit_code=0, message=None)))
        redirect_output(log_fd)
        if not delivered:
            # 检查之后 submit 才退出：run 已经建成，与 submit 收到回报之后、输出之前被结束相同，照常推进（ADR 0035 决策 3）
            _progress(f"提交命令在收到提交结果之前已经退出；run {meta.run_id} 已经建立，照常执行。")
        try:
            detached.advance_local_run(advancer, meta)
        except (OSError, sqlite3.Error) as e:
            # 保存判定明细的退避重试用尽、读写运行态失败（ADR 0030 决定三「保存明细失败」条），或事件库出错（sqlite3.Error 不是
            # OSError）：这个 run 没有结束、本进程不做结束写，打一句说明（写进 reconcile.log）、不打回溯，以退出码 1 结束。说明给出把它
            # 记为已结束的 settle-runs 整条命令（ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）
            _progress(_advance_store_failure_notice(meta.run_id, e, report_dir=report_root))
            return 1
        except UNREADABLE_RECORD_ERRORS:
            # 推进中读到的运行态解析不了：是不是这一种按记录里的事实判断（再读一次运行态，run 未结束而解析不了才是），不按异常的类型猜：
            # 别的值错误原样抛出；说明里的原错误取这次读给出的解析错误。判断与说明与前台 run 同一处（`_run_state_unreadable`、
            # `_unreadable_state_stop_notice`）
            unreadable = _run_state_unreadable(report_root, meta.run_id)
            if unreadable is None:
                raise
            _progress(_unreadable_state_stop_notice(meta.run_id, unreadable, report_dir=report_root, stopped="后台推进"))
            return 1
        return 0
    finally:
        if info is not None:
            info.close()


def _run_state_unreadable(report_root: Path, run_id: str) -> Exception | None:
    """这个 run 的运行态现在读不出时交回解析给出的异常，否则为 None。读不出是 run 未结束而读得到的内容解析不了
    （`RunStore.load_run_state_unless_finished` 的结果，与处置同一判据；run 级状态已是终态的不算读不出，ADR 0054 决策六末条），交回的
    是这次读的 `RunStateRead.error`；读得出、读不到或读取本身失败都为 None。前台 `run` 与本机后台推进进程在执行中遇到「读不出」口径之内
    的异常时都经它判断是不是这一种，说明里的原错误也取它交回的这一个：判断与说明出自同一次读。调用方捕获的那个异常可能出自另一个同时
    发生的故障（如执行事实不自洽），照它说明会让读者去查记录里并没有坏的那一项。"""
    try:
        read = compose.build_local_stores(report_dir=report_root)[0].load_run_state_unless_finished(run_id)
    except OSError:
        return None
    return read.error if read is not None and read.unreadable else None


def _unreadable_state_stop_notice(run_id: str, error: BaseException, *, report_dir, stopped: str) -> str:
    """推进 run 的进程在执行中或收尾时读到未结束而解析不了的运行态、就此停下时的一句（前台 `run` 与本机后台推进进程共用）：发生了
    什么、原错误、怎么办。原错误 `error` 是确认读不出的那一次读给出的解析错误（`_run_state_unreadable` 交回的那一个）。这样的 run
    处置方也不结束（ADR 0054 决策六末条），怎么办取 settle-runs 对它的同一句（`render.unreadable_state_remedy`），不说可以记为已结束。
    `stopped` 是停下的那一方：前台为「执行」，后台推进进程为「后台推进」；两处只有这一项不同，陈述的事实与出路相同。"""
    return (f"run {run_id} 的运行状态记录读不出，{stopped}已停止：{error}。"
            f"{render.unreadable_state_remedy(Path(report_dir) / run_id)}。")


def _advance_store_failure_notice(run_id: str, error: BaseException, *, report_dir) -> str:
    """本机后台推进进程读写本机运行记录（含事件库）失败时的一句说明：发生了什么、记录在哪里、怎么办（ADR 0030 决定三「保存明细失败」
    条）。这个 run 没有结束、执行中的 job 在记录里仍为 running，也没有推进器了：尾句给出把它记为已结束的 settle-runs 整条命令，再重新
    提交（`_unended_run_remedy`，与前台 run 同一说法，ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）。"""
    run_dir = Path(report_dir) / run_id  # 提交进程交来的是解析之后的报告目录
    return (f"run {run_id} 读写本机的运行记录失败，后台推进已停止：{error}。记录在 {run_dir}，出错时执行中的 job 在记录里仍为 "
            "running。" + _unended_run_remedy(run_id, report_dir=report_dir, again=_AGAIN_SUBMIT))


def _cmd_tunnel_watch(args) -> int:
    """云端 submit 的隧道守护进程入口（submit 以新会话启动它，非使用方直接调，ADR 0035 决策 3「云端 `submit`」）。

    进门先把 SIGTERM、SIGHUP 与 SIGINT 设成缺省处置（`_restore_default_termination_signals`），不装信号处理器：收到这三个信号时进程
    结束，隧道随之消失（ADR 0035 决策 3「寿命」）。回报描述符随即设为不可继承；从标准输入读一行输入（`_read_watch_input`），读到文件
    结束或读不出即以退出码 2 结束、不起隧道；否则交给守护进程的主体 `tunnel_host.hold_tunnel_for_cloud_run`，返回它的退出码。主体收到
    run 的标识之后把输出改接守护进程的日志，各句经 `note` 以 `tunnel-watch:` 开头写进去（标准输出这时已是日志）。
    """
    _restore_default_termination_signals()
    from gherkai_runtime import tunnel_host

    os.set_inheritable(args.report_fd, False)
    inp = _read_watch_input(0, report_fd=args.report_fd)
    if inp is None:
        return 2
    return tunnel_host.hold_tunnel_for_cloud_run(inp, report_fd=args.report_fd, input_fd=0, note=_tunnel_watch_note)


def _tunnel_watch_note(text: str) -> None:
    """隧道守护进程记一句：以 `tunnel-watch:` 开头写到标准输出并立即冲刷。守护进程的主体只在收到 run 的标识、把输出改接日志之后调用它，
    所以这一句写进守护进程的日志。"""
    print(f"tunnel-watch: {text}", flush=True)


def _cmd_run(args) -> int:
    # 云端后端只支持 submit（ADR 0016 决策 A）：run 给出 cloud（命令行，或配置文件 [common] backend，ADR 0053 决策 3）即以退出码 2
    # 结束并指向 submit。排在一切检查之前：不读 feature、不问 worker、不连 AWS、不起隧道、不落库。
    if args.backend == "cloud":
        _progress(_run_cloud_backend_message(args))
        return 2

    # 0/1/2) 共享前置（与 submit 同一份，见 _plan_and_preflight）：入口校验 → plan（+ 逐 job 明细）→ 隧道前置 →
    #        报告目录的边界检查 → steps 目录 → 本机的 worker preflight。整块排在起隧道 / begin 之前。
    prepped = _plan_and_preflight(args, list_jobs=True)  # run 逐 job 打一行（本机批量运行看得见分组）
    if isinstance(prepped, int):
        return prepped
    jobs, steps_dir = prepped.jobs, prepped.steps_dir

    # 2a) grace 硬约束（ADR 0024）：按本 run 各引擎的下限取 max（grace 是 run 级单值），**下限由各引擎 worker
    #     自报**（compose.engine_min_grace 查一次 `--capabilities`、进程内缓存；查不到即 fail-loud 并以退出码 2 结束，不回落
    #     猜的常量——那等于让 core 的 grace 护栏形同废除）。
    #     显式给了过小 grace → 入口友好拒绝（对齐 votes 校验惯例，退出码 2「没开始执行就被拒」）。core 侧还有 enforce
    #     兜底（任何前端都受同一护栏），此处只为在 cli 给出清晰诊断、避免 core ValueError 冒到提交者面前。
    #     **必须排在起隧道 / persistence.begin 之前**：只依赖 jobs，早拒才真「零副作用」——否则配置错也已起隧道、
    #     并落下永不 finalize 的半成品 run 记录。
    min_grace = 0.0
    for _engine in sorted({j.engine for j in jobs}):
        try:
            # 正常路径上运行前检查已带 steps 目录问过一次 → 这里命中进程内缓存（下限与 step 无关，见
            # compose.engine_min_grace）；缓存没命中就是真去问，故 fail-loud 的兜底照留。
            min_grace = max(min_grace, compose.engine_min_grace(_engine, cli_version=_installed_version()))
        except (ValueError, RuntimeError) as e:  # 非零退出 / 起不来 / 不兼容：写法与运行前检查相同（_self_describe_failure）
            _progress(_self_describe_failure(_engine, e, outcome="拒绝运行"))
            return 2
    import math as _math
    if args.grace is not None and (not _math.isfinite(args.grace) or args.grace <= 0 or args.grace < min_grace):
        # nan/inf 同拒：inf 会让 SIGKILL 兜底永不触发（软停失效就是挂死），与 @timeout 的判据相同。
        _progress(
            f"--grace={args.grace} 无效：须为有限正数且 ≥ {min_grace}s"
            "（这是本 run 用到的引擎自己报的最短收尾宽限；更短时 worker 可能在释放会话或保存产物之前被强制终止）"
        )
        return 2
    # --grace 哨兵默认（None）→ 跟随本 run 引擎自报的下限（Nova 自然 ≥ 单 act 上界 + 收尾；midscene-only 回到小值）。
    grace = args.grace if args.grace is not None else max(min_grace, ScheduleOpts.grace_period_s)
    # AWS 身份（region / profile，ADR 0016 决策 C）：本机发起的 AWS 调用与 subprocess worker 都用。排在填 definition 与起隧道之前：
    # profile 名不存在时由 _aws_identity 在这里以退出码 2 结束，不上传、不起隧道。
    # - profile：解析链见 compose.resolve_aws_identity；注入 subprocess worker（它继承本机 ~/.aws，profile 名合法）。
    # - region：解析链落实成**具体字符串**（见 compose.resolve_region）。profile config 回落是关键：AgentCore
    #   validate_region 不吃 profile config、要显式 region 字符串，不落实则 profile-only 下 worker InvalidRegionError
    #   崩。落实后 subprocess worker 的 env 与本进程发起的 AWS 调用同源、消除分叉。
    # 均可为 None，表示真无（fail-loud、不硬编码 east，对齐 store 宽容边界）。
    identity = _aws_identity(args)
    if isinstance(identity, int):
        return identity
    region, profile = identity
    # 填完 definition（账号比对、设备请求、安装包上传、写前校验）：全部零副作用校验之后、起隧道之前（submission.complete_local_definition）
    jobs = _complete_local_definition(args, prepped)
    if isinstance(jobs, int):
        return jobs

    # 2b) 创建时刻与期限（ADR 0054 决策二「落点是运行定义」）：补全运行定义之后、起隧道之前读一次钟，期限与隧道边缘的到点时刻都由
    #     这一次读数推出；本机后端的每 job 尾段取上面 2a 解析出的停止宽限。给不给 --expose-local、--no-report 都在这里取、都带期限。
    from gherkai_runtime import deadline

    times = deadline.run_times(compose.now(), jobs, per_job_tail_s=_per_job_tail_s("local", grace))

    # 2c) --expose-local：起隧道 + 把 jobs 文本中的 origin 替换成公网 URL（ADR 0035）。隧道是本进程里的一个会话，本进程就是它的宿主：
    #     正常路径上经 atexit 关闭（正常结束、Ctrl-C 都经过它）；宿主怎样退出（含未捕获的异常、被信号结束），隧道都随之消失
    #     （ADR 0035 决策 3「寿命」）。
    #     起好隧道之后紧接着装上只记标志的中断处理器（ADR 0054 决策三「建 run 不被中断打断」），装它的那一句与起隧道在同一个接住
    #     KeyboardInterrupt 的保护区里：起隧道期间仍靠 KeyboardInterrupt 打断阻塞的等待，隧道起好与处理器装上之间没有不受保护的一步
    #     （设置处置之前还没有抛出的中断在设置时抛出，仍落在这个保护区里）。装上之后到命令结束，Ctrl-C 与 SIGTERM 只记下，由
    #     `_run_after_tunnel` 里的两处检查与 schedule 的轮询处理；在命令的每个出口先写完标准输出、再恢复处理器（`_InterruptState.finish`）。
    interrupt = _InterruptState()
    try:
        tunneled = _setup_tunnel(args, jobs, closes_at=times.tunnel_closes_at)
        previous_handlers = interrupt.install()
    except KeyboardInterrupt:
        # 起隧道期间按 Ctrl-C（最长为起隧道的时限）：还没有生成运行定义、没有落库，一句说明、130，与本机 submit 同一时段被中断时一样
        # 不打回溯。迟到建成的监听由起隧道的那个线程关闭，已经建成的会话随本进程退出消失
        _progress(_STOPPED_BEFORE_START)
        return 128 + signal.SIGINT
    try:
        return _run_after_tunnel(args, tunneled, steps_dir=steps_dir, report_root=prepped.report_root, times=times,
                                 grace=grace, min_grace=min_grace, region=region, profile=profile, interrupt=interrupt)
    finally:
        interrupt.finish(previous_handlers)


def _run_after_tunnel(args, tunneled, *, steps_dir, report_root, times, grace: float, min_grace: float, region, profile,
                      interrupt: "_InterruptState") -> int:
    """前台 `run` 起好隧道之后的各步：生成运行定义、建 run、准备执行、执行、收尾与输出（`_cmd_run` 的后半）。

    调用方已装上只记标志的中断处理器（`interrupt`），并在这里返回之后写完标准输出、恢复原处理器，所以这里没有中断引起的异常：建 run
    之前与启动第一个 job 之前（开场提示之前）各看一次标志（ADR 0054 决策三「建 run 不被中断打断」，两处的出口见 ADR 0035 决策 3
    「前台 `run`」一条），执行期间由 schedule 轮询，收尾与输出期间到的中断只记下。`tunneled` 是 `_setup_tunnel` 的返回值（隧道起不来时
    是退出码）。"""
    use_json = args.json
    if isinstance(tunneled, int):
        return tunneled
    jobs, tunnel_headers, tunnel_info = tunneled
    if tunnel_info is not None:
        import atexit

        atexit.register(tunnel_info.close)

    # 3) 组合根：构造 RunMeta（definition 先于执行，ADR 0016/0027；与本机后台推进进程、云端 submit 同一份，见 _build_run_meta）
    #    + 注入具体引擎 resolver（core 引擎无关）
    run_meta = _build_run_meta(jobs, times=times, max_concurrency=args.max_concurrency, steps_dir=steps_dir,
                               tunnel_headers=tunnel_headers,
                               warmup_url=tunnel_info.warmup_url if tunnel_info is not None else None,
                               worker_protocol_version=WORKER_PROTOCOL_VERSION)
    run_id = run_meta.run_id
    do_report = not args.no_report  # RunReport 默认生成；--no-report 跳过（零落盘运行路径）
    worker_log_fh = None  # --quiet 时打开的 worker 日志句柄，见 build_engines 处
    worker_log_path: Path | None = None
    # 两个引擎的产物落点（ADR 0027/0037 决策 3）：
    # - 归集方式（默认）：落 <report_dir>/<run_id>/ 下**本次 run 专属的绝对路径**目录，与 RunReport 同处、长期留存。
    #   **必须绝对路径**：worker 是 cwd 与 cli 不同的子进程，相对路径两侧解析到不同位置 → 产物落错地方，
    #   且 worker 产出的 file://<相对> 是坏 URI。
    # - `--no-report` 方式：**真不生成**——不注入落点，并经 no_artifacts 令 worker 不产生/不上报引擎原生产物
    #   （Midscene 关 generateReport；Nova SDK 无关闭开关、不给目录时写进自己 mkdtemp 的临时目录、不上报）。
    #   曾一度改为「落系统临时目录、不清」，被否：提交者要的 --no-report 就是不生成 report。
    # 报告目录 report_root 取前置检查里解析并检查过的那一个（`_check_report_dir_boundary`）；--no-report 时为 None、不用它
    if do_report:
        artifact_root = report_root / run_id
        nova_logs_dir: Path | None = artifact_root / _names.ARTIFACT_SUBDIR["novaact"]  # 子目录名单点（三宿主同名，ADR 0029）
        midscene_run_dir: Path | None = artifact_root / _names.ARTIFACT_SUBDIR["midscene"]
    else:
        nova_logs_dir = midscene_run_dir = None
    # 产物 S3 落点：CLI 恒不注入（worker 报 file://、不上传）；云端后端的落点由推进器装配 FargateEngine 时注入（ADR 0016 决策 C）。
    # 「subprocess+注入 S3 落点」是内部预演路径（ADR 0016 决策 B / 0029），由 tools/e2e_harness.py 自拼 worker env 直起 worker 实现，
    # 不经 CLI/compose。

    # 3b) 落库：组合根注入本机三个 store adapter，RunPersistence 负责「随进度落库」的统一编排（ADR 0030 决定二）。
    #     --no-report 则不落库（零落盘运行路径）：persistence=None，schedule 不接回调、零落盘，执行照常。
    #     建 run、--quiet 的 worker 日志与建事件库在同一个 try 里：读写本机文件失败（建事件库抛的 sqlite3.Error 不是 OSError）、报告目录
    #     没有通过边界检查、取不到生命期锁、暂存目录连续被占用，都以 `_run_record_failure` 的一句、退出码 2 结束，不打回溯，与本机后台
    #     推进进程同一句（ADR 0030 决定七）；隧道由 atexit 关闭。
    #     建 run 的 store 带本进程的持有者：建 run 时在暂存目录上取到的生命期锁交给它、持有到进程退出（ADR 0054 决策三）。报告目录用
    #     解析之后的路径，与前置检查里的边界检查、本机后台推进进程相同（ADR 0054 决策四）。
    #     这一段里收到的中断只记下、不打断其中的任何一步（处理器在起好隧道之后就已装上）。建 run 之前看一次标志：已收到即不建 run，
    #     什么都没有留下，一句「没有开始执行」（--no-report 没有记录，同一句）；建 run 期间与之后收到的，在启动第一个 job 之前的那一次
    #     检查里处理（见下）。
    from gherkai_core.adapters.run_store import run_dir

    persistence: RunPersistence | None = None
    make_artifacts = None  # compose 返回的 artifacts 落点组装器（file:// URI）
    event_log = None
    created = False
    try:
        if do_report:
            run_store, result_store, report_store, make_artifacts = compose.build_local_stores(
                report_dir=report_root, lock_holder=compose.process_lock_holder())
            persistence = RunPersistence(
                run_id, run_store=run_store, result_store=result_store, report_store=report_store,
                # 终态写与结束写的结束时刻取自这里，与调度循环的墙钟是同一个读取点（ADR 0054 决策二「各执行方的落实」）
                clock=compose.now,
            )
        if interrupt.received():
            _progress(_STOPPED_BEFORE_START)
            return interrupt.by_signal()
        if do_report:
            # begin 必在 schedule 之前：写 definition + 初始全 pending 态（满足「提交即返回 runId」，ADR 0027）
            persistence.begin(run_meta, started_at=compose.now_iso())
            created = True
        # CLI 一侧只装配 SubprocessEngine（ADR 0033「组合根接线（非 IaC）」节「执行 adapter 按组合根分」条）；--no-report 只跳过落库、
        # 执行引擎不变（同节「--no-report 只跳过落库、不改执行引擎」条）。
        if args.quiet:
            # --quiet 也管 worker 日志（ADR 0041 决策二）：落 <run_dir>/worker.log（--no-report 时落系统临时目录），
            # 结束只打一行位置——agent 的上下文别被 SDK 的 think/act 流水灌满；人看流水就用默认取值、不给这个 flag。
            import tempfile as _tf
            worker_log_path = ((report_root / run_id / "worker.log") if do_report
                               else Path(_tf.gettempdir()) / f"gherkai-worker-{run_id}.log")
            worker_log_path.parent.mkdir(parents=True, exist_ok=True)
            worker_log_fh = open(worker_log_path, "a", encoding="utf-8")
        # 同步 run 也落事件流（ADR 0042 决策七）：与 submit 同一文件 <report_dir>/<run_id>/events.db，供 explain 对被中止 job 补取
        # 已执行 step 的记录与证据；--no-report 的零落盘运行不写。
        if do_report:
            from gherkai_core.adapters.event_log import SqliteEventLog as _SqliteEventLog
            event_log = _SqliteEventLog(compose.events_db_path(report_root, run_id))
    except (OSError, sqlite3.Error, run_dir.RunDirRejected, run_dir.StagingContended) as e:  # 锁不可用是 OSError 的子类
        if worker_log_fh is not None:
            worker_log_fh.close()
        if not do_report:
            raise  # 没有记录可写：这里的失败只会是系统临时目录里的 worker 日志，不是写记录失败
        _progress(_run_record_failure(e, report_dir=report_root, run_id=run_id, created=created, again=_AGAIN_RUN))
        return 2

    # 组合根注入引擎 resolver（延后到此：需 run_id + store 装配后）。
    engines = compose.build_engines(
        no_artifacts=not do_report,  # --no-report：worker 不生成/不上报原生产物（ADR 0037 决策 3）
        event_log=event_log,
        nova_logs_dir=nova_logs_dir, midscene_run_dir=midscene_run_dir,
        region=region, profile=profile,
        extra_http_headers=tunnel_headers,  # 隧道模式的额外请求头（ADR 0035 决策 4；None 表示不注入）
        session_warmup_url=run_meta.session_warmup_url,  # 会话预热地址（ADR 0051 决策 13），与写进 definition 的同一个值
        steps_dir=steps_dir,  # 使用方确定性 step 目录（ADR 0037 决策 4；与写进 definition 的同一个值）
        # 本 run 的 id（ADR 0024「run_id + scope_id 注入 worker」条）：经 env RUN_ID 注给 worker，编码会话名的 run 段；
        # 与是否生成报告无关，--no-report 下照传
        run_id=run_id,
        cli_version=_installed_version(),  # 定位链第四级按命令行工具自己的发行版本取 worker 包（ADR 0037 决策 3）
        worker_log=worker_log_fh,  # --quiet 时的 worker 日志落点；None 表示 stderr 透传（默认）
    )
    resolver = compose.make_resolver(engines)

    # 4) sink：逐事件进度 → stderr（诊断；--quiet 静音。不再受 --json 影响——走 stderr 不污染 stdout 数据）
    #    一行的形态由 render.progress_line 给出：前缀 `[core <scope>:event]` 与 worker 透传行 `[worker <scope>:err]` 同一视觉骨架、
    #    都顶格，scope 取调度连同事件交来的 job，不读事件体（ADR 0030 决定一「回调的形态」小节）。
    def progress_sink(job: Job, ev: Event) -> None:
        if args.quiet:
            return
        _progress(render.progress_line(job, ev))

    # 实时写（ADR 0030）：sink 始终是纯进度（不再装饰落库）；落库走两个旁路注入——
    #   on_event（sink_lock 外，收 ScopeStarted 或非 attempted 的 SessionOpened 即把调度交来的那个 job 刷成 RUNNING 并记会话血缘
    #   （ADR 0051 决策 4），按这个 job 定位、不读事件体里的 scopeId，不阻塞别的 worker 的进度显示）
    #   on_job_complete（主线程，每 job 完成落数据面+控制面终态）。--no-report（persistence=None）则零落盘运行、两者皆 None，
    #   ScheduleOpts.record 同为 None（见下 _run_schedule）。
    on_event = persistence.on_event if persistence else None
    on_job_complete = persistence.on_job_complete if persistence else None

    # 启动第一个 job 之前看一次中断的标志（ADR 0054 决策三「建 run 不被中断打断」），排在开场提示之前：已收到中断时不打出「开始运行」
    # 那一行。建 run 与准备执行的各步期间收到的中断在这里处理，不调 schedule、不启动任何 job，与执行期间被中断而已启动的 job 数为零
    # 是同一个出口。有记录时这个进程持着生命期锁、就是推进器，由它自己按使用方中断做结束写并生成报告（`_end_interrupted_before_start`，
    # ADR 0035 决策 3「前台 `run`」一条）；--no-report 没有记录，与建 run 之前被中断同一句。这次检查之后才到的中断（含写开场提示期间
    # 到达的）由 schedule 的轮询处理。
    if interrupt.received():
        if worker_log_fh is not None:
            worker_log_fh.close()
        if persistence is None:
            _progress(_STOPPED_BEFORE_START)
            return interrupt.by_signal()
        return _end_interrupted_before_start(persistence, run_meta, report_dir=report_root, exit_code=interrupt.by_signal())

    # 这里起的是 schedule 的进程内驱动，非 reconcile.tick 那条推进路径（ADR 0034）。
    # 开场提示按目标说明会建立哪种会话：桌面 scope 是 AgentCore 云端浏览器会话，设备 scope 是 Device Farm 远程访问会话。
    has_desktop = any(j.target.is_desktop for j in jobs)
    has_device = any(not j.target.is_desktop for j in jobs)
    if has_desktop and has_device:
        sessions = "AgentCore 云端浏览器会话与 Device Farm 远程访问会话（将产生 AWS 费用）"
    elif has_device:
        sessions = "Device Farm 远程访问会话（将产生 AWS 费用）"
    else:
        sessions = "AgentCore 云端浏览器会话（将产生 AWS 费用）"
    _progress(
        f"run_id={run_id}  开始运行：启动 worker 建立{sessions}  "
        f"max_concurrency={args.max_concurrency} "
        f"default_job_timeout={'按目标缺省' if args.default_job_timeout is None else f'{args.default_job_timeout:g}s'} ..."
    )

    # 5) schedule：执行 RunMeta（definition）→ 执行事实 Execution（判出结果的 job、余下的 job 不再启动的来源、整体墙钟时长；
    #    各 job 恒有墙钟预算，运行期限封顶，ADR 0054 决策二）。run 与 job 的状态不在其中，由下面第 6 步从记录组装。
    #    job 一完成即经 on_job_complete 实时落库（明细先存、终态后写，ADR 0030 决定三）；起 worker 之前经 record 认领。
    #    过了期限减提前量即不再启动 job：没有启动的 job 留在 pending，由第 6 步的结束写记为 skipped 并带到期的说明。
    #    运行期落库失败：run 已开始执行，落库回调（on_event/on_job_complete）、认领或重试之前的读中途抛存储异常时，schedule 先 stop
    #    所有 worker 再冒泡；这里给一句说明（不打回溯），以非零退出码结束（ADR 0030 决定七「失败退出码分层」）。
    # 使用方中断（ADR 0024 终止契约「使用方中断」条）：SIGINT / SIGTERM 的处理器只置标志（零 I/O），schedule 轮询它；
    # 首次中断协作停止全部 worker（释放会话），再次中断强制结束。提示语在主线程由 on_interrupt 打出，退出码按信号取 128 加信号号。
    # 处理器由 `_cmd_run` 装到命令结束（收尾与输出也在其内）：`schedule` 返回之后才到的中断只记标志，不打断结束写、读回运行态、生成
    # 报告与输出汇总，退出码仍只看调度循环是否处置过中断。
    def _on_interrupt(level: int) -> None:
        interrupt.acted = True
        _progress(_interrupt_prompt(level, grace=grace))

    store_failure: OSError | None = None  # 运行期读写本机运行记录的失败（见 _store_failure_notice）
    # 执行中或收尾时读到的运行态未结束而解析不了（见 _unreadable_state_stop_notice）：是不是这一种按记录里的事实判断，与本机后台推进进程
    # 同一处（`_run_state_unreadable`：再读一次，run 未结束而解析不了才是，记下的是这次读给出的解析错误）；别的值错误原样抛出。run 已被
    # 别处结束、其余部分坏了的不是这一种，由收尾的「已被别处结束」出口说明
    unreadable: Exception | None = None
    execution = None
    try:
        execution = schedule(
            run_meta, resolver, progress_sink,
            ScheduleOpts(
                max_concurrency=args.max_concurrency,
                fail_fast=args.fail_fast,
                # 停止宽限，也是停止后的等待预算：本机句柄等满它即强杀，进程退出就是事件流结束
                # （ADR 0034 机制二「停止后继续有界消费完整事件流」条）
                grace_period_s=grace,
                min_grace_s=min_grace,  # core enforce grace ≥ 此下限（引擎无关关系，ADR 0024）
                interrupt=interrupt.level,
                on_interrupt=_on_interrupt,
                # 运行期限与 job 截止时刻按墙钟比较（ADR 0054 决策二）：注入组合根写时间戳的同一个读取点，
                # `--no-report` 也注入（没有记录照样遵守期限）
                wall_clock=compose.now,
                # 服从记录（ADR 0054 决策五）：落库服务提供认领、重试之前的读与停手信号；`--no-report` 没有记录，不认领、不读
                record=persistence,
            ),
            on_job_complete=on_job_complete,
            on_event=on_event,
        )
    except OSError as e:
        if persistence is None:  # 没有记录的执行不读写运行记录：这里的 OSError 另有来源，原样抛出
            raise
        store_failure = e
    except UNREADABLE_RECORD_ERRORS:
        unreadable = None if persistence is None else _run_state_unreadable(report_root, run_id)
        if unreadable is None:
            raise
    finally:
        if worker_log_fh is not None:
            worker_log_fh.close()  # 任何路径都关（异常/提前 return 也不留句柄）；下面只读它的路径

    # 6) run 结束（ADR 0030 决定三）：各 job 的终态已由 on_job_complete 逐个写下（明细先存、终态后写并随之写 run 状态）。
    #    finalize 在本进程的终态写没有使 run 成为终态时做结束写（来路取 schedule 交来的那一条，没有启动的 job 记 skipped），
    #    再读一次运行态、从记录组装 RunResult，最后生成报告（派生视图，写失败被隔离）。汇总、--json、退出码与报告都出自这份组装
    #    结果；为组装而读运行态的那一次不在报告的失败隔离之内，读失败与其它运行期落库失败同一出口。
    #    `--no-report` 没有记录：按同一套规则在内存里算出运行态，经同一处组装。
    #    artifacts 落点指针由 compose 的 make_artifacts 组装（file:// URI）。
    #    本次执行结束之前这个 run 已被别处记为已结束（ADR 0054 决策五「执行方服从记录」）：已有的终态不覆盖、报告不生成，
    #    finalize 抛 RunAlreadyEnded；出口见下方 `ended_elsewhere` 分支。
    artifacts: dict[str, str] = {}
    ended_elsewhere: RunAlreadyEnded | None = None
    result = None
    if store_failure is None and unreadable is None:
        if persistence:
            try:
                finalized = persistence.finalize(execution)
            except RunAlreadyEnded as e:
                ended_elsewhere = e
            except OSError as e:
                store_failure = e
            except UNREADABLE_RECORD_ERRORS:
                unreadable = _run_state_unreadable(report_root, run_id)
                if unreadable is None:
                    raise
            else:
                result = finalized.result
                artifacts = make_artifacts(run_id, finalized.report_index)  # report_index=None（report 写失败被隔离）时该键省略
        else:
            result = result_without_record(execution, ended_at=compose.now_iso())
    if worker_log_fh is not None:
        artifacts = {**artifacts, "worker_log": worker_log_path.as_uri()}  # --quiet 落盘的 worker 日志位置

    if store_failure is not None:
        # 运行期落库失败（ADR 0030 决定七「失败退出码分层」）：stdout 不输出，stderr 一句说明（发生了什么、记录在哪里、怎么办），
        # 不打回溯。本进程已使 run 成为终态时记录已完整，说明改为不必重新执行。退出码取 1；处理过使用方中断时仍按信号取，与本函数
        # 末尾的规则一致。
        _progress(_store_failure_notice(run_id, store_failure, report_dir=report_root,
                                        run_ended=persistence.ended_run))
        if worker_log_fh is not None:
            _progress(f"worker 日志: {artifacts['worker_log']}")
        return interrupt.exit_code(otherwise=1)

    if unreadable is not None:
        # 运行态未结束而解析不了：执行中的 worker 已被停下（schedule 对落库回调、认领与重试之前的读抛出的任何异常都先停下它们再冒泡），
        # 这个 run 停在未结束，处置方也不结束它。与运行期落库失败同样的出口：stdout 不输出，stderr 一句说明（与后台推进进程同一句，只有
        # 停下的那一方不同）、不打回溯，退出码取 1，处理过使用方中断时仍按信号取
        _progress(_unreadable_state_stop_notice(run_id, unreadable, report_dir=report_root, stopped="执行"))
        if worker_log_fh is not None:
            _progress(f"worker 日志: {artifacts['worker_log']}")
        return interrupt.exit_code(otherwise=1)

    if ended_elsewhere is not None:
        # run 由别处结束，结果以记录为准、用 status 读；本次执行看到的只是其中一部分，所以不输出汇总与 --json 文档
        # （ADR 0054 决策五），说明与判定明细的落点走 stderr。退出码取 1，处理过使用方中断时仍按信号取（ADR 0031 决定五「run」条）。
        _progress(_ended_elsewhere_notice(run_id, ended_elsewhere))
        # 得知之前没有 job 判出结果时，明细目录还没有建出来，不指向不存在的位置。这次探测只决定要不要多打一行：探测本身失败
        # （例如目录已不可访问）按没有处理，不让它盖掉上面的说明与退出码
        try:
            has_details = (report_root / run_id / "jobs").is_dir()
        except OSError:
            has_details = False
        if has_details:
            _progress(f"判定明细: {make_artifacts(run_id, None)['jobs_dir']}")
        if worker_log_fh is not None:
            _progress(f"worker 日志: {artifacts['worker_log']}")
        return interrupt.exit_code(otherwise=1)

    # 7) 核心产出 → stdout（--json：单一 JSON 文档，把产物落点折进同一对象保可解析；否则人看文本汇总）。
    #    产物落点提示属诊断 → stderr（不论模式），不污染被重定向的 stdout 主输出。
    if use_json:
        print(json.dumps(render.run_json_doc(result, artifacts=artifacts), ensure_ascii=False, indent=2))
    else:
        print(render.render_text(result))
    if "run_meta" in artifacts:  # 落过库才有这三行（--quiet --no-report 时 artifacts 只有 worker_log）
        _print_artifact_lines(artifacts)  # 与 `status` 终态同一份（含 report_index 缺席时的回落文案）
    if worker_log_fh is not None:
        _progress(f"worker 日志: {artifacts['worker_log']}")

    # 退出码取自 run 的状态（ADR 0031 决定五「数据源」与「run」条）：有记录时是上面从记录组装出的 run 状态，`--no-report` 是在内存里
    # 按同一套规则算出的；passed 为 0，其余终态为 1。使用方中断的 run 按信号取（SIGINT 130、SIGTERM 143），汇总与产物指针照常已输出；
    # 以 schedule 是否处置过为准：全部 job 完成后才到的中断没有改变任何结果，按 run 的状态给退出码。
    return interrupt.exit_code(otherwise=0 if result.status == Status.PASSED else 1)


def _ended_elsewhere_notice(run_id: str, ended: RunAlreadyEnded) -> str:
    """`run` 发现这个 run 已被别处结束时的终端说明（ADR 0054 决策五）：本次执行没有覆盖已有的记录、也没有生成报告，以及记录里的状态与
    run 级原因（有才给）。不说本次的结果已写入：得知 run 已结束之后，本次执行不再存明细、不再写终态（ADR 0054 决策五「执行方得知
    run 已结束之后就不存明细」条），结果以记录为准。状态与原因取 `RunAlreadyEnded` 带的：读回了完整的运行态（`recorded`）时给状态与
    原因；只有 run 级状态（`status`，记录的其余部分没有读回）时只给状态，不提原因：记录里也可能本来没有原因；都没有（完整读回与 run
    级状态都没有读出）时写明记录里的状态没有读出来。"""
    head = f"run {run_id} 在本次执行结束之前已被记为已结束，本次执行没有覆盖这条记录，也没有生成报告。"
    if ended.status is None:
        return head + "记录里的状态这一次没有读出来。"
    recorded = ended.recorded
    reason = f"，原因：{recorded.message}" if recorded is not None and recorded.message else ""
    return head + f"记录里的状态为 {ended.status.value}{reason}。"


def _store_failure_notice(run_id: str, error: OSError, *, report_dir, run_ended: bool) -> str:
    """本机 `run` 运行期读写运行记录失败时的终端说明（ADR 0030 决定七「失败退出码分层」）：发生了什么、记录在哪里、怎么办。

    存明细、写运行态与读回记录都读写本机文件，失败表现为 OSError（磁盘满、没有写权限、目录被删除；运行态点名的那一份明细读不到时
    同样是 OSError 的子类）。两种情形说法不同：
    - run_ended 为 False（失败在 run 成为终态之前）：执行中的 worker 已被停下，执行中的 job 在记录里仍为 running（没有启动的仍为
      pending），这个 run 停在未结束、没有推进器，尾句给出把它记为已结束的 `settle-runs` 整条命令再重新执行（`_unended_run_remedy`，
      与后台推进进程同一说法，ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）。
    - run_ended 为 True（本进程已使 run 成为终态，失败出在为组装汇总而读回运行态与被点名明细的那一次）：记录已是这个 run 的最终状态，只是汇总
      没有输出、报告没有生成，用 `status` 查看即可，不必重新执行。
    """
    run_dir = Path(report_dir) / run_id
    status_cmd = _status_cmd(run_id, report_dir=report_dir)
    if run_ended:
        return (f"run {run_id} 已结束，结果已写进本机的运行记录，但读回运行记录失败，没有输出汇总，也没有生成报告：{error}。"
                f"记录在 {run_dir}，已是这个 run 的最终状态，可用 {status_cmd} 查看，不必重新执行；"
                "查看也失败时，请检查这个目录的读权限。")
    return (f"run {run_id} 读写本机的运行记录失败，执行已停止，没有输出汇总：{error}。"
            f"记录在 {run_dir}，其中的状态可用 {status_cmd} 查看，"
            "出错时执行中的 job 在记录里仍为 running。" + _unended_run_remedy(run_id, report_dir=report_dir, again=_AGAIN_RUN))


def _interrupt_prompt(level: int, *, grace: float) -> str:
    """使用方中断的两级提示：首次协作停止、再次整组强杀（ADR 0024 终止契约「使用方中断」条）；第二级提醒到控制台核对会话。"""
    console = "会话可能未释放，请到 AWS 控制台核对并手动停止（设备目标看 Device Farm 的远程访问会话，桌面目标看 AgentCore 的浏览器会话）"
    if level == 1:
        return (f"收到中断信号，正在停止 worker 并释放会话，给 worker 的释放宽限为 {grace:g} 秒、到期强制结束后再收集结果；"
                "再发一次中断（如再按一次 Ctrl-C）会立即结束 worker，会话可能来不及释放、继续计费")
    return f"再次收到中断信号，立即结束 worker；{console}"


def _run_cloud_backend_message(args) -> str:
    """`run` 给出云端后端时的一句（ADR 0016 决策 A「云端后端只支持 submit」；配置文件给出时与命令行相同，ADR 0053 决策 3）：
    说明 run 只在本机执行、云端后端经 submit 提交；后端由配置文件给出时另说怎样在本机执行（选项优先于配置文件）。查看结果的命令不在
    这里写出：照抄的云端 status 要带上提交解析出的定位参数与报告前缀（ADR 0041 决策六「照抄的云端命令」一条），这里还没有解析它们，
    所以请使用者按要提交到的后端给出 `--prefix`、`--region` 与 `--profile` 提交、再用 submit 成功时给出的那条 status 命令。不请使用者
    沿用 run 的参数：run 没有 `--prefix`，它的 `--report-dir` 是本机目录，而云端 submit 的 `--report-dir` 是报告前缀。
    两处调用：`main` 在参数解析之后（命令行给出云端后端时；那时还没有合成配置文件，来源恒为命令行），以及 `_cmd_run` 入口
    （配置文件给出云端后端时）。"""
    origin = _option_origin(args, "backend")
    msg = (f"gherkai run 只在本机执行，不支持云端后端（{origin} 给出的是 cloud）：要在云端后端执行，"
           "请用 gherkai submit --backend cloud 提交（按要提交到的后端给出 --prefix、--region 与 --profile），"
           "再用提交成功时给出的 status 命令查看进度")
    if "backend" in getattr(args, "config_filled", set()):
        msg += "；要在本机执行，给 --backend local（命令行选项优先于配置文件）"
    return msg + "。"


def _flush_stdout() -> None:
    """把标准输出缓冲里的内容写出。装只记标志的中断处理器的三个命令在恢复原处理器之前调用（`_InterruptState.finish`），`settle-runs`
    另在输出之后、说明之前调用：标准输出接管道或文件时按块缓冲，不在这里写出，真正的写出发生在解释器退出时，那时处理器已经恢复成原来
    的处置，读得慢的管道上收到的信号会使已经做完的处置不出现在输出里（ADR 0054 决策八「中断」：输出在处理器还装着时写完并刷新）。读的
    一方写不进（管道一直不读）时这里一直等待，期间的中断只被记下。读的一方已关闭（BrokenPipeError）时输出已无处可写，这里不报错，留给
    解释器退出时的缺省处理。"""
    if sys.stdout is None:
        return
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        pass


class _InterruptState:
    """只记标志的中断处理器（ADR 0024 终止契约「使用方中断」条）：SIGINT / SIGTERM 的处理器只记次数与首个信号号、零 I/O，装上之后
    解释器里不再有中断引起的异常，正在做的一步不被打断，各命令在自己的检查点看 `received()`（ADR 0054 决策三「建 run 不被中断打断」、
    决策八「中断」）。进入命令时已被设为忽略的信号不装、保持忽略（非交互 shell 的后台作业即是如此）。三处装它：前台 `run` 从起好隧道
    之后到命令结束，`settle-runs` 与等待中的 `status --wait` 从命令开始（先于任何云端读）到命令结束，两个后端相同；都在命令的每个出口经
    `finish` 先写完标准输出、再恢复原处理器。前台 `run` 执行期间由 schedule 经 level() 轮询（0 无 / 1 协作停止 / 2 强制），提示语由
    schedule 在主线程回调 on_interrupt 时打出。"""

    SIGNALS = (signal.SIGINT, signal.SIGTERM)
    # 恢复的次序：SIGINT 排在最后。原处置是缺省的 SIGINT 一经恢复，此后到达的 SIGINT 在下一条字节码抛出 KeyboardInterrupt；排在前面时，
    # 它会在恢复 SIGTERM 的那次调用里抛出，SIGTERM 就留在只记标志的处理器上
    RESTORE_ORDER = (signal.SIGTERM, signal.SIGINT)

    def __init__(self) -> None:
        self.count = 0
        self.signum: int | None = None
        # 命令是否因中断少做了事：前台 `run` 是 schedule 处置过（on_interrupt 被调过），`settle-runs` 是循环在检查点看到标志而停下、还有
        # 没处理的项（`stop_requested`）。退出码与说明只看它：最后一个检查点之后才收到的中断不改变结果（ADR 0054 决策八「中断」）
        self.acted = False

    def handler(self, signum, frame) -> None:  # noqa: ARG002 - 信号处理器的固定签名
        self.count += 1
        if self.signum is None:
            self.signum = signum

    def level(self) -> int:
        return min(self.count, 2)

    def received(self) -> bool:
        """是否已收到过中断（SIGINT 或 SIGTERM）。"""
        return self.signum is not None

    def stop_requested(self) -> bool:
        """`settle-runs` 的检查点：下一项开始之前看标志，已收到即记下命令因中断停下（`acted`）、返回 True，调用方不再做下一项。"""
        if not self.received():
            return False
        self.acted = True
        return True

    def by_signal(self) -> int:
        """按收到的第一个信号取的退出码：128 加信号号（SIGINT 130、SIGTERM 143）。只在 received() 为真时调用。"""
        return 128 + self.signum

    def exit_code(self, *, otherwise: int) -> int:
        """`run` 执行之后的退出码（ADR 0031 决定五「run」条）：schedule 处置过使用方中断时按信号取（`by_signal`），否则取 otherwise。
        正常结束、run 已被别处结束与运行期落库失败三个出口都经这里。"""
        if self.acted and self.received():
            return self.by_signal()
        return otherwise

    def install(self) -> dict:
        """装处理器，返回原处理器供 restore。跳过三种：现在的处置是忽略（SIG_IGN）的信号保持忽略，使用者对前台作业按的 Ctrl-C 不停下
        放到后台的命令；非主线程（不能装信号处理器）；平台没有该信号。跳过的信号不进返回值，restore 不碰它。

        两个信号先后装上（先 SIGINT、后 SIGTERM）。各自装上之前到达的那个信号按原来的处置：SIGTERM 是进程直接结束，这时调用方还没有
        改动任何记录（ADR 0054「边界与已知局限」里「其它局限」；不在装处理器期间屏蔽信号的理由见同篇「被拒方案」）。"""
        previous = {}
        for sig in self.SIGNALS:
            try:
                if signal.getsignal(sig) is signal.SIG_IGN:
                    continue
                previous[sig] = signal.signal(sig, self.handler)
            except (ValueError, OSError):  # 非主线程、或该信号不可用：这个信号就维持原处置
                continue
        return previous

    @classmethod
    def restore(cls, previous: dict) -> None:
        """按 `RESTORE_ORDER` 恢复 install 换下的处理器。"""
        for sig in cls.RESTORE_ORDER:
            if sig not in previous:
                continue
            try:
                signal.signal(sig, previous[sig])
            except (ValueError, OSError):
                continue

    @classmethod
    def finish(cls, previous: dict) -> None:
        """命令结束时：先写完标准输出（`_flush_stdout`），再恢复原处理器（`restore`）；写出本身出错时同样恢复。"""
        try:
            _flush_stdout()
        finally:
            cls.restore(previous)


def _deploy_provider(args) -> object:
    """取已解析的 provider（`main` 窥 argv 时解析、经 `set_defaults` 落在 args 上），并把选中它的 entry point 名放进 `args.provider`：
    交给 provider 的 Namespace 都带这一项，命令里没有给 `--provider` 时也带（ADR 0037 决策 6 的 provider 契约，`deploy` 模块头
    Provider 契约）。`deploy` 与 `destroy` 的各个动作（含 provider 的子命令）都经这里取 provider。

    分派到这里时 provider 恒已解析：解析失败的在 `main` 里早于 argparse 以退出码 2 结束，带 `-h`/`--help` 的由 argparse 输出帮助后结束。
    """
    args.provider = args._provider_name
    return args._provider_obj


def _cmd_deploy(args) -> int:
    """[部署方] 分派给 provider（ADR 0037 决策 6）：三个「不真部署」动作互斥，其余走真部署。前端零 IaC 知识。

    退出码即 provider 的返回值——前端只在「provider 不可用」时自己以退出码 2 结束（在 `main` 里，早于参数解析）；VPC 取值不一致/
    未 bootstrap 这类诊断与退出码归 provider，它才知道自己的账户状态。
    """
    provider = _deploy_provider(args)
    # provider 贴的子动词（worker 镜像族 push-worker/list-workers，ADR 0038）优先——接缝见 deploy.py 契约块。
    verb = getattr(args, "_deploy_verb", None)
    if verb is not None:
        conflict = _deploy.readonly_flag_conflict(args)  # 子动词 + 只读 flag 同给 → 拒，别让预览变成真推镜像
        if conflict:
            _progress(conflict)
            return 2
        return verb(args)
    if args.bootstrap:
        return provider.bootstrap(args)
    if args.diff:
        return provider.diff(args)
    if args.synth_only is not None:
        return provider.synth_only(args)
    return provider.deploy(args)


def _cmd_destroy(args) -> int:
    """[部署方] 拆栈：分派给 provider（哪些资源 RETAIN 是 IaC 侧的事，ADR 0033）。"""
    return _deploy_provider(args).destroy(args)


def _cmd_skill_install(args) -> int:
    """[使用方] 把包内那份 agent skill 收敛安装到目标目录（行为与判据见 `skill_install` 模块头，ADR 0043 决策三）。

    版本显式传进去：标记值与命令行工具别处记下的发行版本同一取法（`_installed_version()`，未装成包 → None → 标记记「版本未知」、
    安装照常完成）。
    """
    return _skill_install.install(args, version=_installed_version())


def main(argv: list[str] | None = None) -> int:
    # 两个输出流先设好写不出的字符怎样写（ADR 0041 决策三「写不出的字符」条）：在任何输出之前，各子命令、部署命令与经这里启动的两种
    # 后台进程都在其内
    escape_unencodable_output()
    # argv 落实成具体 list：要先窥一眼才知道该不该为它加载部署 provider（见 _peek_deploy_provider）。
    argv = list(sys.argv[1:] if argv is None else argv)
    provider, provider_name, provider_err = _peek_deploy_provider(argv)
    parser = _build_parser(provider=provider, provider_name=provider_name, provider_error=provider_err)
    # provider 不可用时抢在 argparse 之前报它：它的选项没贴上，部署方敲的 `--vpc default` 会被报成
    # 「unrecognized arguments」、把真因（没装 / 装坏了）盖掉。**-h/--help 例外**——帮助恒可用，
    # 降级的帮助自己在 epilog 里交代原因（provider_err 只在子命令是 deploy/destroy 时才非 None）。
    if provider_err is not None and not any(a in ("-h", "--help") for a in argv):
        _progress(provider_err)
        return 2
    args, unknown = parser.parse_known_args(argv)
    # 带 --json 的命令：标准输出的编码不是 UTF-8 时只写 ASCII（ADR 0041 决策三「写不出的字符」条）。判断取参数解析得到的值（部署命令
    # 的 list-workers 不给 --json 时没有这一项），不另行扫描命令行；在这条命令的任何输出之前
    if getattr(args, "json", False):
        write_json_output_as_ascii_unless_utf8()
    # run 在命令行上给出 cloud：先说明 run 只在本机执行、云端后端经 submit 提交（ADR 0016 决策 A「云端后端只支持 submit」），排在
    # 「不认识的参数」与「缺少 features」之前：照 submit 的写法在 run 上带着云端参数、或还没有给 feature 时，看到的也是这一句。
    # 后端取参数解析得到的值，这里不另行扫描命令行。
    if args.command == "run" and args.backend == "cloud":
        _progress(_run_cloud_backend_message(args))
        return 2
    if unknown:
        args = parser.parse_args(argv)  # 由 argparse 报出不认识的参数，并以退出码 2 结束
    # doctor 的 --backend local 与 --prefix 相抵：入参校验，在合成配置文件之前判（这时 args.backend 只是命令行上的值）
    bad = _doctor_sides_gate(args)
    if bad is not None:
        return bad
    bad = _apply_project_config(args, parser)  # 项目配置文件合成进取值顺序（ADR 0053）；不可用即以退出码 2 结束
    if bad is not None:
        return bad
    # run 缺少 features：配置文件给出云端后端时留给 _cmd_run 入口先指向 submit，其余情形在这里照参数解析的惯例报出、以退出码 2 结束。
    if args.command == "run" and not args.features and args.backend != "cloud":
        parser.run_parser.error("the following arguments are required: features")
    # 云端命令的部署前缀不合取值规则，与云端的报告前缀和产物桶的保留前缀重叠：都是入参校验，先于任何云端读（ADR 0033「命名」节
    # 「prefix 的取值规则」条、「资源清单」3.）
    bad = _deployment_prefix_gate(args)
    if bad is not None:
        return bad
    bad = _reserved_report_prefix_gate(args)
    if bad is not None:
        return bad

    if args.command == "list-deterministic":
        return _cmd_list_deterministic(args)
    if args.command == "list-engines":
        return _cmd_list_engines(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    if args.command == "plan":
        return _cmd_plan(args)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "submit":
        return _cmd_submit(args)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "explain":
        return _cmd_explain(args)
    if args.command == "list-runs":
        return _cmd_list_runs(args)
    if args.command == "settle-runs":
        return _cmd_settle_runs(args)
    if args.command == "_tunnel_watch":
        return _cmd_tunnel_watch(args)
    if args.command == "_reconcile":
        return _cmd_reconcile(args)
    if args.command == "deploy":
        return _cmd_deploy(args)
    if args.command == "destroy":
        return _cmd_destroy(args)
    if args.command == "skill":
        # 子动词只有 install（argparse 的 required=True + choices 已把别的形态挡在前面）
        return _cmd_skill_install(args)

    # 无子命令 → 打帮助
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())

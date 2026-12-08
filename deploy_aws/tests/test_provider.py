"""`Provider` 测试（ADR 0037 决策 6）：flag 面、context 拼装（含闭集护栏）、生成的 cdk.json、cdk 调用、VPC 取值三态、
deploy 与 --diff 在 cdk 之前的数据版本检查（ADR 0037 决策 7「`deploy` 入口的检查」；cdk 之后的重读在 `test_workers.py`），
以及 Device Farm 项目在 cdk 之前的找回或建立与只读取值（ADR 0051 决策 10）。

**入口**：部署命令（deploy 与它的子动词、`--diff`、`--synth-only`、`--bootstrap` 与 destroy）的用例从命令行的 main 进入（`_run`、
`_deploy`、`_verb_call`，经 `_deploy_exits.deploy_main`：前端发现并加载本 provider、贴选项、分派，交下的 entry point 名是 FRONT_NAME、
版本是 VERSION），取回整份出口；别的前端交来的 args（少了某一项）命令行给不出，那几条把 Provider 的方法交给 `call_exit`。flag 面、
context 拼装与纯逻辑的几条直接调用相应的函数。

**全部不碰 AWS、不起 cdk**：boto3 句柄、`gherkai_runtime.devicefarm` 的三个入口与 `subprocess.run` 都打桩（Device Farm 那一层
由 autouse 夹具 `df` 默认打桩，漏桩的用例会在构造 Device Farm 客户端时失败，而不是直连真账户）。示范用例（`_production_backend`）
例外：后端在 moto 上，cdk、容器引擎与 Device Farm 的替身由 `_deploy_exits.DeployRig` 换在它的模块头写的那一层。故这里的证据边界是「拼出来的
东西对不对、编排的先后与分支对不对」——cdk 实际运行（synth/deploy）、真 CloudFormation/SSM/Device Farm 的错误码形态，是另一层
（实际运行 synth 见提交记录；deploy 与部署方无 Device Farm 权限时的真实错误码需真账号）。数未结束的 run 的请求形态另经 moto 核一遍；
真实表上的读量、计数的滞后与索引建立中的表现要部署之后核。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import shlex
import sys
from pathlib import Path

import boto3
import pytest
from gherkai_runtime import data_versions as dv
from moto import mock_aws
from gherkai_runtime import devicefarm
from gherkai_runtime.compose import CloudTarget

from gherkai_deploy_aws import cli as provider_cli
from gherkai_deploy_aws import names
from gherkai_deploy_aws.cli import Provider, classify_vpc_state, vpc_spec_matches

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）；部署命令从命令行入口进入的装置在本目录
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _deploy_exits import WORK_DIR, Cdk, CdkCall, DeployRig, DeviceFarm, cdk_executable, deploy_main  # noqa: E402
from _exits import (  # noqa: E402
    AwsRequest, CallExit, Dir, Exit, File, Raised, Table, WorkerExit, aws_requests, call_exit, cli_exit, json_doc, matching_text,
    outcome, parse_output, process_exit, tree, typed,
)

VERSION = "1.4.0"
# 前端交给 provider 的 entry point 名（`args.provider`，接缝契约）：故意与 provider 自述的 `name`（aws）不同，说明里给出的部署命令带的
# 是它，才说明 `--provider` 的名字取自前端交来的这一项（ADR 0037 决策 6 的 provider 契约）
FRONT_NAME = "aws-front"
STORED_ARN = "arn:aws:devicefarm:us-west-2:111122223333:project:stored-0001"     # SSM 里记着的项目
CREATED_ARN = "arn:aws:devicefarm:us-west-2:111122223333:project:created-0002"   # 找回或建立得到的项目
PENDING = "pending"   # 没有可用的项目 ARN 时交给 stack 的「待建立」占位
# 夹具替换之前的真实现：只有专门验它的那条用例调用（见 test_has_aws_credentials_follows_the_credential_chain）
_REAL_HAS_AWS_CREDENTIALS = provider_cli._has_aws_credentials
# 夹具替换之前的 SSM 钩子：只有核「没有建任何 AWS 客户端」的那条用例换回它
# （见 test_push_worker_rejects_a_bad_variant_before_building_clients_or_probing_the_engine）
_REAL_MAKE_SSM_CLIENT = provider_cli._make_ssm_client
# 夹具替换之前的找回或建立项目：同名项目不止一个时的删除命令由它拼出，那条用例换回它、只替换 Device Farm 客户端
# （见 test_deploy_with_several_same_named_projects_exits_2_without_cdk）
_REAL_RESOLVE_OR_CREATE_PROJECT = devicefarm.resolve_or_create_project
# 夹具替换之前的 cdk 之后的镜像步骤：只有核它收到前端交来的 entry point 名的那条用例换回它
# （见 test_deploy_image_steps_name_the_entry_point_the_front_handed_over）
_REAL_WORKER_IMAGE_STEPS = Provider.__dict__["_worker_image_steps"]
# 夹具替换之前读后端的几个钩子与读项目记录：示范用例的后端在 moto 与部署命令入口装置的替身上，换回它们（见 `_production_backend`）
_REAL_MAKE_CFN_CLIENT = provider_cli._make_cfn_client
_REAL_MAKE_DDB_CLIENT = provider_cli._make_ddb_client
_REAL_READ_PROJECT_ARN = devicefarm.read_project_arn

# 部署命令解析出 profile 的几种给法（部署命令不读项目配置文件）：（命令行另给的选项，另设的环境变量，照抄的 aws 命令里 region 之后的那一段）。
# 只设 AWS_DEFAULT_PROFILE 时 profile 交给 SDK 的缺省，命令里不带；给它一个值，命令若带了 SDK 缺省的 profile 名就照得出
_DEPLOY_SIDE_PROFILES = [
    pytest.param(["--profile", "acme"], {}, " --profile acme", id="option"),
    pytest.param(["--profile=-qa"], {}, " --profile=-qa", id="option-leading-dash"),
    pytest.param([], {"AWS_PROFILE": "env-prof"}, " --profile env-prof", id="AWS_PROFILE"),
    pytest.param([], {"AWS_DEFAULT_PROFILE": "default-prof"}, "", id="AWS_DEFAULT_PROFILE-only"),
]


@pytest.fixture(autouse=True)
def _no_region_from_the_environment(monkeypatch):
    """本文件的用例在环境变量里没有 region 的情形下执行：各包共用的测试环境把 AWS_REGION 定为 us-east-1，这里去掉它，region 只来自
    用例给的 `--region`（或用例自己设的环境变量）。"""
    monkeypatch.delenv("AWS_REGION", raising=False)


class _DeviceFarmStub:
    """`gherkai_runtime.devicefarm` 三个入口的替身，并记下调用。默认：SSM 无记录、diff 核对时记录的项目存在、找回或建立的
    结果是新建了 CREATED_ARN、凭证链解析得出凭证。用例改属性即可换分支：`stored` / `read_error` 管读 SSM，
    `project_exists` / `verify_error` 管 diff 的只读核对，`resolution` / `resolve_error` 管找回或建立。"""

    def __init__(self) -> None:
        self.stored: str | None = None
        self.read_error: Exception | None = None
        self.resolution = devicefarm.ProjectResolution(arn=CREATED_ARN, source="created")
        self.resolve_error: Exception | None = None
        self.warn_text: str | None = None     # 给了就在找回或建立前经 warn 回调发出（模拟 SSM 记录的项目已不存在）
        self.project_exists = True
        self.verify_error: Exception | None = None
        self.has_credentials = True
        self.reads: list[str] = []        # 每次读 SSM 项目记录时的 prefix
        self.verifies: list[dict] = []    # 每次只读核对项目的入参
        self.resolves: list[dict] = []    # 每次找回或建立的入参
        self.events: list[str] | None = None  # 给了列表就按调用先后记 "devicefarm"（编排顺序用例用）

    def read_project_arn(self, ssm, prefix):
        self.reads.append(prefix)
        if self.read_error is not None:
            raise self.read_error
        return self.stored

    def verify_project(self, arn, *, profile):
        self.verifies.append({"arn": arn, "profile": profile})
        if self.verify_error is not None:
            raise self.verify_error
        return self.project_exists

    def resolve_or_create_project(self, prefix, *, profile, stored_arn, warn=None):
        self.resolves.append({"prefix": prefix, "profile": profile, "stored_arn": stored_arn})
        if self.events is not None:
            self.events.append("devicefarm")
        if self.warn_text is not None and warn is not None:
            warn(self.warn_text)
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.resolution


@pytest.fixture(autouse=True)
def df(monkeypatch) -> _DeviceFarmStub:
    """Device Farm 与项目记录读取一律打桩（autouse：现有 cdk 用例不经此就会直连真 SSM 与 Device Farm，仓库里出现过一次同类问题）。

    另把 Device Farm 客户端的构造点换成直接失败：任何漏桩的调用都会在这里失败并暴露出来，而不是悄悄连到真账户。SSM 句柄默认换成
    「参数不存在」的替身；`_stub_backend` 与个别用例会再覆盖它。
    """
    stub = _DeviceFarmStub()
    monkeypatch.setattr(devicefarm, "read_project_arn", stub.read_project_arn)
    monkeypatch.setattr(devicefarm, "verify_project", stub.verify_project)
    monkeypatch.setattr(devicefarm, "resolve_or_create_project", stub.resolve_or_create_project)

    def _no_client(**kw):
        pytest.fail("单测不该构造 Device Farm 客户端")  # pytest.fail 抛的是 BaseException，provider 的宽 except 接不住

    monkeypatch.setattr(devicefarm, "_make_devicefarm_client", _no_client)
    monkeypatch.setattr(provider_cli, "_has_aws_credentials", lambda **kw: stub.has_credentials)
    monkeypatch.setattr(provider_cli, "_make_ssm_client", lambda **kw: _Ssm())
    return stub


@pytest.fixture(autouse=True)
def _backend_reads(monkeypatch):
    """deploy 与 --diff 读 stack 的句柄缺省换成「stack 不存在」的替身（不读后端的数据版本，与第一次部署相同），数未结束的 run 的句柄
    缺省换成直接失败：现有用例不经此就会直连真 CloudFormation；没有摆好计数替身的用例走到计数即暴露。`_stub_backend` 再覆盖它们。"""
    monkeypatch.setattr(provider_cli, "_make_cfn_client", lambda **kw: _Cfn(False))

    def _no_ddb(**kw):
        pytest.fail("这条用例不该数未结束的 run")  # BaseException：provider 的宽 except 接不住

    monkeypatch.setattr(provider_cli, "_make_ddb_client", _no_ddb)


def _run(*argv: str, release: str | None = VERSION) -> Exit:
    """从命令行入口执行 `gherkai <argv>`（`deploy_main`：本机发行版本是 `release`，部署 provider 的 entry point 名是 FRONT_NAME），返回
    整份出口。各边界由本模块的夹具摆好（`cdk`、`df`、`_backend_reads`、`_stub_backend` 等），装置不另换。"""
    return deploy_main(argv, release=release, entry_point=FRONT_NAME)


# 「缺 --vpc」说明的开头与结尾：中间是按后端读到的情形给的那一句（读不到后端时没有这一句）
_VPC_HINT_HEAD = ("缺 --vpc：部署要显式选网络——`--vpc default`（用账户的默认 VPC）/ `--vpc new`（新建一套）/ `--vpc vpc-<id>`（用现有的某个）。"
                  "不给默认值是有意的：漏选会被当成「新建网络」、悄悄换掉在用的那套。")
_VPC_HINT_TAIL = "（`--bootstrap` 不需要此项。）\n"


def _no_project_record_hint(prefix: str) -> str:
    """deploy --diff 在后端没有 Device Farm 项目记录时的那一句提示。"""
    return (f"提示：后端没有 Device Farm 项目记录（SSM 参数 /{prefix}backend/device-farm-project），用于计算变更集的模板按未启用设备支持"
            "生成、不含设备支持相关的授权与项目 ARN 参数；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会先按名称 "
            f"{prefix}devices 找回或建立项目，实际变更会比这里多出这两部分。\n")


def _created_project(prefix: str) -> str:
    """deploy 在 Device Farm 里建立了项目（`df` 缺省的找回或建立结果）时的那一句。"""
    return f"已在 Device Farm（us-west-2）建立项目 {prefix}devices：{CREATED_ARN}\n"


def _vpc_mismatch(prefix: str, stored: str, requested: str = "default") -> str:
    """`--vpc` 与后端记录的 VPC 取值不一致时的说明（出路里的部署命令带前端交来的 provider 名与这次的定位，区域是 us-east-1）。"""
    return (f"`--vpc {requested}` 与后端记录的 VPC 取值 `{stored}` 不一致（/{prefix}backend/vpc）。改这个取值就是 VPC 级资源替换，"
            "worker 网络会被重建。\n"
            f"出路：① 先 `gherkai deploy --provider aws-front --prefix {prefix} --region us-east-1 --diff …`（带同一组 flag）核对变更集；"
            "② 确认无误后带 `--allow-vpc-change` 放行这一次。\n")


def _parse(*argv: str) -> argparse.Namespace:
    """走**真 parser**、按真实接线顺序拼（前端先声明命令面 flag，provider 再贴自己的选项）——不用
    SimpleNamespace 手捏 args，那会让 flag 面与消费侧各自漂移（默认值/dest 名笔误在手捏的 namespace 里测不出来）。"""
    # 前端那半边（cli/gherkai_cli/deploy.py）的中立版先贴、provider 再贴——`conflict_handler="resolve"` 令
    # provider 的声明生效（真实接线顺序，见 cli 模块头「两层声明」）。
    parser = argparse.ArgumentParser(prog="gherkai deploy", conflict_handler="resolve")
    parser.add_argument("--allow-vpc-change", action="store_true")
    parser.add_argument("--allow-data-version-change", action="store_true")
    parser.add_argument("--require-approval", default=None, metavar="MODE")
    Provider().add_arguments(parser)
    args = parser.parse_args(argv)
    # CLI 前端交进来的版本与选中这个 provider 的 entry point 名（接缝契约，见 cli 模块头与 gherkai_cli/deploy.py 的 Provider 契约）
    args.version, args.provider = VERSION, FRONT_NAME
    return args


# ---------------------------------------------------------------- flag 面

def test_vpc_absent_parses_but_every_synthesizing_verb_exits_2(cdk, df, monkeypatch):
    """`--vpc` 无隐式默认（ADR 0037 决策 6：漏给曾被合成为新建整套 VPC 的变更集）——但校验在**运行期**、
    不在 argparse：`--bootstrap` 是账户级动作、不合成 app，不该被拖着要一个无关选项。四个合成动词缺 `--vpc` → 以退出码 2 结束、
    **不调 cdk**，也不读项目记录、不碰 Device Farm。说明写出三种取值各是什么，产品面不带 construct 名与 cdk 行话（ADR 0039）。"""
    args = _parse("--prefix", "gherkai-", "--region", "us-east-1")
    assert args.vpc is None
    _stub_backend(monkeypatch, stack_exists=False, stored=None)  # 提示里的「怎么办」半句要读后端；这里钉首次部署那一格
    for command in (["deploy"], ["deploy", "--diff"], ["destroy"], ["deploy", "--synth-only", "out"]):
        assert _run(*command, "--prefix", "gherkai-", "--region", "us-east-1") == Exit(
            2, "", f"{_VPC_HINT_HEAD}首次部署按需选一个。{_VPC_HINT_TAIL}"), command
    assert cdk.calls == []  # 一次都没起 cdk
    assert df.reads == [] and df.resolves == []


def test_vpc_absent_hint_names_the_recorded_tier_for_an_existing_environment(cdk, monkeypatch):
    """环境已存在且后端记着上次的取值 → 提示直接报出那个取值（用户最需要的那句），仍以退出码 2 结束、不起 cdk。从命令行的入口进入
    （`gherkai deploy` 经 CLI 的 main 加载本 provider），整份比对退出码与两个输出流。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    assert cli_exit(["deploy", "--prefix", "vfy-", "--region", "us-east-1"]) == Exit(
        2, "", "缺 --vpc：部署要显式选网络——`--vpc default`（用账户的默认 VPC）/ `--vpc new`（新建一套）/ `--vpc vpc-<id>`（用现有的某个）。"
               "不给默认值是有意的：漏选会被当成「新建网络」、悄悄换掉在用的那套。这个环境上次部署用的是 `--vpc default`，沿用即可。"
               "（`--bootstrap` 不需要此项。）\n")
    assert cdk.calls == []


def test_vpc_absent_hint_for_existing_environment_without_record(cdk, monkeypatch):
    """环境已存在但没有取值记录（早于登记机制的部署）→ 说明要给当初那个取值，不臆造。"""
    _stub_backend(monkeypatch, stack_exists=True, stored=None)
    assert _run("deploy", "--prefix", "vfy-", "--region", "us-east-1") == Exit(
        2, "", f"{_VPC_HINT_HEAD}这个环境已存在但后端没有网络取值记录，请给当初部署用的那个取值。{_VPC_HINT_TAIL}")


def test_vpc_absent_hint_is_best_effort_when_backend_unreadable(cdk, monkeypatch):
    """读后端失败（凭证 / 权限）→ 提示退回通用版：仍以退出码 2 结束、不抛栈、不多一种失败。"""
    def boom(**kw):
        raise RuntimeError("no credentials")
    monkeypatch.setattr(provider_cli, "_make_hint_clients", boom)
    assert _run("deploy", "--prefix", "vfy-", "--region", "us-east-1") == Exit(2, "", f"{_VPC_HINT_HEAD}{_VPC_HINT_TAIL}")


def test_hint_clients_carry_a_bounded_timeout_budget():
    """提示专用句柄的超时预算要钉住取值：打桩 `_make_hint_clients` 的用例把它整体换掉，超时值被改大或
    重试配置被摘掉都照不出来。

    这里不打桩、真建两个 boto3 句柄——建句柄不发请求、也不要凭证，只要显式 region。
    重试按总尝试次数断：botocore 解析后落在 `total_max_attempts`，原始配置里的 `max_attempts` 是
    legacy 语义的重试次数（总尝试等于重试次数加一），两种形状折算成同一个数再比。
    """
    clients = provider_cli._make_hint_clients(region="us-east-1", profile=None)
    assert len(clients) == 2
    for client in clients:
        config = client.meta.config
        assert (config.connect_timeout, config.read_timeout) == (2, 3)
        retries = config.retries
        total_attempts = retries.get("total_max_attempts", retries.get("max_attempts", 0) + 1)
        assert total_attempts == 1, retries  # 连不上即放弃：一次尝试，不重试


def test_bootstrap_needs_no_vpc_and_never_loads_the_app(cdk, df, monkeypatch):
    """bootstrap 走显式 `aws://<account>/<region>`、不带 `--app`——cdk 有显式环境又无 app 时直奔凭证，
    不会执行 app（实际运行核过：带 `--app` 则即使给了显式环境也先执行 app、那就又要 `--vpc`）。不合成 app 也就不需要
    Device Farm 项目：不读项目记录。"""
    class _Sts:
        class meta:
            region_name = "us-east-1"

        @staticmethod
        def get_caller_identity():
            return {"Account": "123456789012"}

    monkeypatch.setattr(provider_cli, "_make_sts_client", lambda **kw: _Sts())
    assert _run("deploy", "--bootstrap", "--prefix", "gherkai-") == Exit(0, "", "")
    assert _argv(cdk) == ["cdk-stub", "bootstrap", "aws://123456789012/us-east-1"]
    assert df.reads == [] and df.resolves == []


def test_bootstrap_without_resolvable_region_exits_2(cdk, monkeypatch):
    """环境变量与本机的 AWS 配置文件里都没有 region（各包共用的测试环境与本文件的夹具已隔离），STS 取到了账户而 region 仍为空：以退出码
    2 结束、不调 cdk。"""
    asked: list = []

    class _Sts:
        class meta:
            region_name = None

        @staticmethod
        def get_caller_identity():
            asked.append("sts")
            return {"Account": "123456789012"}

    monkeypatch.setattr(provider_cli, "_make_sts_client", lambda **kw: _Sts())
    # 走到的必须是「取到了账户、region 仍为空」这一支：凭证或 profile 解析失败也以退出码 2 结束、消息里也有 region，不能混过去
    assert _run("deploy", "--bootstrap", "--prefix", "gherkai-") == Exit(
        2, "", "bootstrap 需要 region（--region / AWS_REGION / profile 配置）：bootstrap stack 按 region 建，不能猜。\n")
    assert asked == ["sts"] and cdk.calls == []


@pytest.mark.parametrize("value", ["default", "new", "vpc-0abc123"])
def test_vpc_accepts_three_dossiers(value):
    assert _parse("--vpc", value).vpc == value


@pytest.mark.parametrize("value", ["", "defaults", "sg-123", "vpc", "vpc-", "new:vpc-1"])
def test_vpc_rejects_anything_else(value):
    # 含 `vpc-`（空 id，笔误）与 `new:vpc-1`（后者是 SSM 里的**记账**形态、不是用户可给的取值——
    # 给了就该报错、别静默当 new）
    with pytest.raises(SystemExit):
        _parse("--vpc", value)


def test_contributed_flag_surface_is_exactly_the_provider_specific_set():
    """flag 面全集锁定（枚举型护栏）：三个 context 配置项 flag + AWS 定位二件套 + 三个「前端的中立版的 AWS
    精确化」（见 cli 模块头「两层声明」）+ 查询缓存选项 `--refresh-context`，**就这九个**。

    比全集而非「某个 flag 在不在」：少一个 → 用户够不到某个选项；多一个 → 越界抢走前端的命令面 flag。
    两种都只在接线后才暴露。
    """
    parser = argparse.ArgumentParser()
    Provider().add_arguments(parser)
    options = {opt for action in parser._actions for opt in action.option_strings} - {"-h", "--help"}
    assert options == {"--prefix", "--vpc", "--stop-timeout", "--region", "--profile",
                       "--allow-vpc-change", "--allow-data-version-change", "--require-approval", "--refresh-context"}


def test_the_three_action_knobs_are_only_on_deploy():
    """`--allow-vpc-change` / `--allow-data-version-change` / `--require-approval` **只贴 deploy**（枚举型全集比对，同上条口径）。

    destroy 三个都不消费：它不做 VPC 取值三态比对与数据版本检查，`cdk destroy` 也没有 `--require-approval`——贴上去就是
    `--help` 里三个恒无效的选项，且措辞讲的是 deploy 的变更集。前端的中立版同样只在 deploy 上（见 cli 模块头
    「两层声明」），故 destroy 上这三个 flag 只可能来自本 provider。
    """
    def _flags(prog: str) -> set[str]:
        parser = argparse.ArgumentParser(prog=prog, conflict_handler="resolve")
        Provider().add_arguments(parser)
        return {opt for action in parser._actions for opt in action.option_strings} - {"-h", "--help"}

    shared = {"--prefix", "--vpc", "--stop-timeout", "--region", "--profile", "--refresh-context"}
    # deploy 还多一个 `--container-engine`（第 2 步同步基础镜像要用它）、destroy 多一个 `--yes`——两者各自的专属项
    assert _flags("gherkai deploy") == shared | {"--allow-vpc-change", "--allow-data-version-change", "--require-approval",
                                                 "--container-engine"}
    assert _flags("gherkai destroy") == shared | {"--yes"}
    # destroy 上给这三个是 argparse 报错（退出码 2，与 preflight 一致），不静默忽略
    destroy = argparse.ArgumentParser(prog="gherkai destroy", conflict_handler="resolve")
    Provider().add_arguments(destroy)
    for argv in (["--vpc", "default", "--require-approval", "never"],
                 ["--vpc", "default", "--allow-vpc-change"],
                 ["--vpc", "default", "--allow-data-version-change"]):
        with pytest.raises(SystemExit) as exited:
            destroy.parse_args(argv)
        assert exited.value.code == 2, argv


def test_allow_data_version_change_help_states_the_rules_after_deploying():
    """`--allow-data-version-change` 的帮助按规则陈述部署之后的后果（ADR 0037 决策 7「输出只陈述事实」末项：这些后果由帮助文字按规则
    陈述，不由命令套到它读到的数上）：默认拦下的条件、后端遇到别的格式写出、尚未结束的 run 时把它结束、数据版本不同的 gherkai 不能
    提交、接口版本不同的云端命令即结束、镜像协议版本不同的变体不能用于提交，以及读取或计数失败时、协议版本要变而 cdk 之前确认不了
    基础镜像同步的前提时它不起作用（同一决策「基础镜像同步的前提」）。结束别的格式的 run 写成
    后端遇到它时怎样做，不写成部署之后这些 run 一定被结束：后端要被带到这个 run 才结束它，降级与回滚的方向不保证做到（同一决策
    「后端遇到别的格式写出的 run」里「保证的范围」）。"""
    parser = argparse.ArgumentParser(prog="gherkai deploy", conflict_handler="resolve")
    Provider().add_arguments(parser)
    [action] = [a for a in parser._actions if "--allow-data-version-change" in a.option_strings]
    for fact in ("以退出码 2 结束、不改动账户", "后端遇到记录格式版本或 worker 协议版本与它不同、尚未结束的 run 时把这个 run 结束",
                 "数据版本与后端不同的 gherkai 不能向它提交",
                 "云端后端接口版本不同的执行云端命令时即结束", "镜像的 worker 协议版本与后端不同的变体不能用于提交",
                 "读取数据版本或数未结束的 run 失败时本选项不起作用",
                 "本次的 worker 协议版本与后端记下的不同（含后端没有记下或读不懂数据版本）时，调用 cdk 之前要确认容器引擎可用、"
                 "两个引擎的基础镜像拉得到并且镜像标注合约定，确认不了即以退出码 2 结束、不改动账户，本选项同样不起作用"):
        assert fact in action.help, fact
    assert "会被后端结束" not in action.help
    assert action.default is False and getattr(_parse("--vpc", "new"), "allow_data_version_change") is False


def test_worker_subverb_surface_is_exactly_three_and_only_on_deploy():
    """子动词全集锁定（枚举型护栏）+ **只挂 deploy**。

    挂到 destroy 上不是「多个没用的命令」而是危险：前端的 destroy 分派不看 `_deploy_verb`，
    `gherkai destroy push-worker …` 会解析通过、然后去拆栈（见 `Provider._declares_worker_subverbs`）。
    """
    def _verbs(prog: str) -> set[str] | None:
        parser = argparse.ArgumentParser(prog=prog)
        Provider().add_arguments(parser)
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        return set(subs[0].choices) if subs else None

    assert _verbs("gherkai deploy") == {"push-worker", "list-workers", "delete-worker"}
    assert _verbs("gherkai destroy") is None
    assert _verbs("gherkai") is None  # 认不出就不贴（降级安全：子动词只经 deploy 可达）


def test_bare_deploy_still_parses_with_subverbs_present():
    """子动词 subparser **不可 required=True**：deploy 的默认动作是真部署，裸 `gherkai deploy` 必须照样过。"""
    args = _parse("--vpc", "default")
    assert getattr(args, "_deploy_verb", None) is None
    assert args.vpc == "default"


def test_push_worker_subverb_parses_and_binds_the_verb():
    args = _parse("push-worker", "acme-novaact:login", "--engine", "novaact", "--variant", "login",
                  "--set-default")
    assert args._deploy_verb.__func__ is Provider.push_worker
    assert (args.image, args.engine, args.variant, args.set_default) == (
        "acme-novaact:login", "novaact", "login", True)
    assert getattr(args, "container_engine", None) is None  # SUPPRESS 默认：不给则属性缺席，父层的值不被覆写


def test_push_worker_requires_engine_and_variant():
    for argv in (("push-worker", "img"), ("push-worker", "img", "--engine", "novaact"),
                 ("push-worker", "img", "--variant", "v"),
                 ("push-worker", "img", "--engine", "nope", "--variant", "v")):
        with pytest.raises(SystemExit):
            _parse(*argv)


# variant 名不合法时说明里的规则那一句
_VARIANT_RULE = "variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 `-`，总长不超过 128 个字符。"


@pytest.mark.parametrize("bad, said", [
    ("latest", "`latest` 是保留名，不能用作 variant 名，请换一个名字。"),
    ("-bad", f"variant 名不合法：'-bad'。{_VARIANT_RULE}"),
    ("v" * 129, f"variant 名不合法：'{'v' * 129}'。{_VARIANT_RULE}"),
], ids=["reserved", "leading-dash", "too-long"])
def test_push_worker_rejects_a_bad_variant_before_building_clients_or_probing_the_engine(monkeypatch, bad, said):
    """经 provider 的命令面给不合法的 variant 名（连字符开头的值写成等号形式才到得了变体名校验）：退出码 2，标准错误是校验给的那一句；
    变体名校验排在建 AWS 客户端与容器引擎探活之前（ADR 0038「push-worker 流程」步 1），两者一次都没有发生。"""
    import boto3

    from gherkai_deploy_aws import container, workers

    built, probed = [], []
    monkeypatch.setattr(workers, "make_aws", lambda **kw: built.append(kw))
    # 除 workers.make_aws 之外，provider_cli 的 _make_*_client 钩子与直接使用 boto3 的写法都经 Session.client 建客户端：在这一处
    # 记下服务名，不转发、不连 AWS。夹具把 SSM 钩子换成了替身，这里换回真实现，使它同样经过这一处
    monkeypatch.setattr(boto3.session.Session, "client", lambda self, service, *a, **kw: built.append(service))
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _REAL_MAKE_SSM_CLIENT)
    monkeypatch.setattr(container.ContainerEngine, "probe", lambda self: probed.append(self.name))
    assert outcome(names.validate_variant, bad) == Raised(ValueError, said)
    assert _run("deploy", "push-worker", "img", "--engine", "novaact", f"--variant={bad}", "--region", "us-east-1") == Exit(
        2, "", f"{said}\n")
    assert built == [] and probed == []


def test_locator_flags_work_on_either_side_of_the_subverb():
    """`--prefix` 在子动词**前**给也必须留住——子 parser 在新 namespace 里解析后整体覆盖回父层，
    普通默认值（None）会把父层已解析的值覆写掉（argparse 的经典坑，故子层用 `SUPPRESS`）。"""
    before = _parse("--prefix", "prod-", "push-worker", "img", "--engine", "novaact", "--variant", "v")
    assert before.prefix == "prod-"
    after = _parse("push-worker", "img", "--engine", "novaact", "--variant", "v", "--prefix", "prod-")
    assert after.prefix == "prod-"
    neither = _parse("list-workers")
    assert neither.prefix is None  # 父层默认仍在（解析链自己兜 AWS_RESOURCE_PREFIX）


def test_list_and_delete_worker_bind_their_verbs():
    assert _parse("list-workers")._deploy_verb.__func__ is Provider.list_workers
    assert _parse("delete-worker")._deploy_verb.__func__ is Provider.delete_worker


# delete-worker 执行时先输出的「尚未提供」两句的样例，也是帮助里它的说明
_DELETE_WORKER_NOT_PROVIDED = (
    "`delete-worker` 尚未提供。\n"
    "将来提供时会沿用 push-worker 的同一套清理规则（revision 退休满一段时间、且没有未结束的 run 仍在使用时才实际删除），"
    "并一并回收被删 variant 的 ECR 标签、重推时被替换下来的旧镜像层与 worker 镜像映射。")


def test_delete_worker_is_a_documented_placeholder():
    """留口子：以退出码 2 结束并说清「押后的是回收策略」，而不是让人只看到 argparse 的 invalid choice。帮助里的说明就是执行时
    先输出的两句。出路里照抄的命令带的 provider 名与定位的一段由 test_copyable_deploy_commands 核。"""
    # 没有给 region、环境里也没有：出路里照抄的命令只带解析得出的前缀
    assert _run("deploy", "delete-worker") == Exit(2, "", (
        f"{_DELETE_WORKER_NOT_PROVIDED}\n"
        "当前可用的命令：`gherkai deploy --provider aws-front list-workers --prefix gherkai-` 查看现有 variant 与待清理的 revision；"
        "重推同名 variant 会直接覆盖，无需先删除。\n"))
    parser = argparse.ArgumentParser(prog="gherkai deploy")
    Provider().add_arguments(parser)
    [subs] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert subs.choices["delete-worker"].description == _DELETE_WORKER_NOT_PROVIDED


def test_delete_worker_says_it_is_not_provided_even_when_the_profile_does_not_exist():
    """本机 AWS 配置有错（profile 不存在、又没有给 region）时，「尚未提供」两句照样先输出，出路换成解析目标失败的那一句，退出码仍是 2。
    整份输出逐字比：解析不出目标时不给 list-workers 一类的出路（那条命令带不出定位的一段），换了说法的出路同样照得出。"""
    from botocore.exceptions import ProfileNotFound

    reason = ProfileNotFound(profile="definitely-not-a-profile")  # 转述的原错误：现场构造 botocore 的同一个异常取它的文字
    assert _run("deploy", "delete-worker", "--profile", "definitely-not-a-profile") == Exit(
        2, "", f"{_DELETE_WORKER_NOT_PROVIDED}\n连不上 AWS：{reason}\n需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n")


def test_deploy_commands_given_by_the_provider_name_the_entry_point_the_front_handed_over():
    """说明里给出的部署命令里 `--provider` 的名字取前端交来的 `args.provider`（选中这个 provider 的 entry point 名），不取 provider
    自述的 `name`（ADR 0037 决策 6 的 provider 契约）：前端交来的名字与自述名不同时，命令里是前者。整份输出逐字比。"""
    assert Provider.name != FRONT_NAME
    assert _run("deploy", "delete-worker", "--prefix", "vfy-", "--region", "us-east-1") == Exit(2, "", (
        f"{_DELETE_WORKER_NOT_PROVIDED}\n"
        "当前可用的命令：`gherkai deploy --provider aws-front list-workers --prefix vfy- --region us-east-1` 查看现有 variant 与待清理的 "
        "revision；重推同名 variant 会直接覆盖，无需先删除。\n"))


def test_deploy_image_steps_name_the_entry_point_the_front_handed_over(cdk, df, monkeypatch):
    """cdk 成功之后镜像步骤建 AWS 客户端失败：收尾句里重新执行的命令带前端交来的 `args.provider`（与自述名不同时是前者），镜像步骤
    拿到的是 deploy 交下去的那一个名字。整份输出逐字比：镜像步骤没有做成任何一项，标准输出为空；cdk 之前的说明与镜像步骤失败的说明
    依次在标准错误上（ADR 0041 决策三：诊断走标准错误）。"""
    from gherkai_deploy_aws import workers

    def no_clients(**kw):
        raise RuntimeError("凭证读不出")

    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    monkeypatch.setattr(Provider, "_worker_image_steps", _REAL_WORKER_IMAGE_STEPS)
    monkeypatch.setattr(workers, "make_aws", no_clients)
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-") == Exit(1, "", (
        f"已在 Device Farm（us-west-2）建立项目 vfy-devices：{CREATED_ARN}\n"
        "连不上 AWS：凭证读不出\n需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n"
        "stack 已生效；worker 镜像步骤未完成。排除上面的原因之后可以重新执行 "
        "`gherkai deploy --provider aws-front --prefix vfy- --region us-east-1 …`。\n"))


def test_push_worker_names_the_entry_point_the_front_handed_over(cdk, monkeypatch):
    """push-worker 从命令行入口执行，后端（moto）记下了与本方相同的数据版本、还没有 worker 模板：以退出码 2 结束，说明里请
    部署方先运行的部署命令带前端交来的 `args.provider`（与自述名不同时是前者）与这条命令的定位的一段。客户端按这条命令解析出的 region 与
    profile 建立；容器引擎只做过探活。整份输出逐字比：说明在标准错误，标准输出为空（ADR 0041 决策三）。"""
    import boto3
    from moto import mock_aws

    from gherkai_deploy_aws import workers

    built: list = []
    with mock_aws():
        clients = {svc: boto3.client(svc, region_name="eu-west-1", aws_access_key_id="t", aws_secret_access_key="t")
                   for svc in ("ssm", "ecs", "ecr", "dynamodb")}
        clients["ssm"].put_parameter(Name="/vfy-backend/data-versions", Value=json.dumps(dv.local_data_versions()),
                                     Type="String")
        aws = workers.Aws(ssm=clients["ssm"], ecs=clients["ecs"], ecr=clients["ecr"], ddb=clients["dynamodb"])
        monkeypatch.setattr(workers, "make_aws", lambda *, region, profile: (built.append((region, profile)), aws)[1])
        got = _run("deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "login", "--set-default",
                   "--prefix", "vfy-", "--region", "eu-west-1", "--profile", "ops")
    assert got == Exit(2, "", (
        "读不到 novaact 的 worker task-def 模板（SSM /vfy-backend/worker-template/novaact）：这个参数由 stack 随 `gherkai deploy` 的 cdk "
        "事务写入。\n"
        "出路：先运行 `gherkai deploy --provider aws-front --prefix vfy- --region eu-west-1 --profile ops …`（本 prefix 的后端可能还没部署，"
        "或上次部署用的 CLI 版本还没有 worker 镜像机制）。\n"))
    assert built == [("eu-west-1", "ops")]
    assert cdk.engine.calls == [("probe",)]


def test_worker_verb_texts_do_not_tie_variants_to_a_release_version():
    """variant 名与 ECR 里的 tag 都不带发行版本，list-workers 列出全部 variant（ADR 0038「概念模型」节）：push-worker 的
    `--variant` 帮助、list-workers 的帮助与说明、delete-worker 的占位说明都不按发行版本区分 variant。"""
    parser = argparse.ArgumentParser(prog="gherkai deploy")
    Provider().add_arguments(parser)
    [subs] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    texts = {
        "push-worker --variant": next(a.help for a in subs.choices["push-worker"]._actions
                                      if "--variant" in a.option_strings),
        "list-workers 的帮助": next(a.help for a in subs._choices_actions if a.dest == "list-workers"),
        "list-workers 的说明": subs.choices["list-workers"].description,
        "delete-worker 的占位说明": provider_cli.DELETE_WORKER_PLACEHOLDER,
        "delete-worker 执行时的出路": provider_cli.DELETE_WORKER_OUTLET,
    }
    for where, text in texts.items():
        for old in ("CLI 版本", "当前版本", "旧版本"):
            assert old not in text, f"{where} 仍按发行版本描述 variant：{text}"


def test_list_workers_help_and_description_name_what_it_shows():
    """list-workers 的帮助与说明写出它列出的事实（ADR 0038「命令族」节 list-workers 条）：说明以「；」分成三段，依次逐项写出每个
    variant 一行的各项、表头的三项与表后的待清理 revision，每一项在它那一段里；一行的帮助至少点名镜像的 worker 协议版本与能力。"""
    parser = argparse.ArgumentParser(prog="gherkai deploy")
    Provider().add_arguments(parser)
    [subs] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    description = subs.choices["list-workers"].description
    expected = (("digest", "推送时间", "镜像的 worker 协议版本", "支持的测试目标", "是否支持会话预热", "revision"),
                ("后端的 worker 协议版本", "后端记下的发行版本", "默认指针"),
                ("已退休待清理与孤儿 revision",))
    parts = description.split("；")
    assert len(parts) == len(expected), description
    missing = [fact for part, facts in zip(parts, expected) for fact in facts if fact not in part]
    assert not missing, f"list-workers 的说明缺 {missing}：{description}"
    help_text = next(a.help for a in subs._choices_actions if a.dest == "list-workers")
    assert "worker 协议版本与能力" in help_text, help_text


def test_provider_name_is_aws():
    # entry point group `gherkai.deploy` 里的名字（多 provider 时 `--provider aws` 选它）
    assert Provider().name == "aws"


# ---------------------------------------------------------------- context 拼装

def _target(args: argparse.Namespace):
    """按真实解析链解析 args 的目标（deploy / `_run_cdk` 交给下游各步的就是这个值）。"""
    return Provider._resolve_target(args)


def _ctx(*argv: str, project: str | None = None) -> dict[str, str]:
    args = _parse(*argv)
    return Provider().build_context(args, target=_target(args), version=args.version, device_farm_project=project)


def test_context_new_dossier_gives_neither_vpc_knob():
    # `new` 表示 stack 自建 → `vpc_id`/`use_default_vpc` 两个配置项都不给（stack._network 的建新分支）
    assert _ctx("--vpc", "new") == {"prefix": "gherkai-", "version": VERSION, "device_farm_project": PENDING}


def test_context_default_dossier_sets_use_default_vpc():
    assert _ctx("--vpc", "default") == {"prefix": "gherkai-", "version": VERSION, "use_default_vpc": "true",
                                        "device_farm_project": PENDING}


def test_context_explicit_vpc_id():
    assert _ctx("--vpc", "vpc-0abc123") == {"prefix": "gherkai-", "version": VERSION, "vpc_id": "vpc-0abc123",
                                            "device_farm_project": PENDING}


def test_context_omits_stop_timeout_unless_given():
    # 不给则不进 context——默认值只在 stack 一处（别在命令侧再写一个 120，两处默认必漂）
    assert _ctx("--vpc", "new") == {"prefix": "gherkai-", "version": VERSION, "device_farm_project": PENDING}
    # context 值恒是字符串（cdk `-c k=v` 只能是串）
    assert _ctx("--vpc", "new", "--stop-timeout", "90") == {"prefix": "gherkai-", "version": VERSION, "stop_timeout": "90",
                                                           "device_farm_project": PENDING}


def test_context_prefix_follows_the_runtime_resolution_chain(monkeypatch):
    # prefix 走 compose.resolve_cloud_target 同一条链：flag > AWS_RESOURCE_PREFIX > gherkai-
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "stage-")
    assert _ctx("--vpc", "new") == {"prefix": "stage-", "version": VERSION, "device_farm_project": PENDING}
    assert _ctx("--vpc", "new", "--prefix", "prod-") == {"prefix": "prod-", "version": VERSION, "device_farm_project": PENDING}


_MISSING_CLI_VERSION = ("none", "empty", "absent")


def _drop_cli_version(args: argparse.Namespace, how: str) -> argparse.Namespace:
    """模拟取不到 CLI 自身版本：前端未装成包时有意给 None，别的前端可能给空串或根本不设这个属性。"""
    if how == "none":
        args.version = None
    elif how == "empty":
        args.version = ""
    else:
        del args.version
    return args


@pytest.mark.parametrize("how", _MISSING_CLI_VERSION)
@pytest.mark.parametrize("verb", ("deploy", "diff", "destroy", "synth"))
def test_missing_cli_version_writes_unknown_into_the_stamp(cdk, df, verb, how, tmp_path, monkeypatch):
    """取不到 CLI 自身版本时四个合成 stack 的动作照常执行，经 `-c version=unknown` 交给 stack（ADR 0037 决策 6「版本戳」：
    不因取不到而拒绝，也不自报本包的版本）；deploy 交给 worker 镜像步骤的也是这个值，那里按非纯发行版本跳过基础镜像同步。
    取不到版本时 provider 照常执行、不另外说明：不说取不到，也不要求先装成包，两条流与版本取得到时相同。"""
    monkeypatch.chdir(tmp_path)
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    said = {"deploy": _created_project("gherkai-"), "diff": _no_project_record_hint("gherkai-")}.get(verb, "")
    if how == "none":   # 命令行工具未装成包：前端交给 provider 的就是 None，从命令行入口执行
        command = ["deploy"] if verb == "deploy" else _verb_call(verb)[1]
        assert _run(*command, "--vpc", "default", "--region", "us-east-1", release=None) == Exit(0, "", said)
    else:               # 别的前端给空串或不设这一项：命令行入口给不出，直接交给 provider 的方法
        if verb == "deploy":
            method, args = Provider().deploy, _parse("--vpc", "default", "--region", "us-east-1")
        else:
            method, args = _provider_call(verb, "--vpc", "default", "--region", "us-east-1")
        assert call_exit(method, _drop_cli_version(args, how)) == CallExit(0, "", said)
    project = CREATED_ARN if verb == "deploy" else PENDING
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, ["prefix=gherkai-", "version=unknown", "use_default_vpc=true",
                                                         f"device_farm_project={project}"],
                                         exported=tmp_path / "exported" if verb == "synth" else None)
    assert typed(cdk.worker_steps) == ([_worker_step("gherkai-", version="unknown")] if verb == "deploy" else [])


@pytest.mark.parametrize("how", _MISSING_CLI_VERSION)
@pytest.mark.parametrize("verb", ("push-worker", "list-workers"))
def test_missing_cli_version_hands_unknown_to_the_worker_verbs(cdk, verb, how, monkeypatch):
    """push-worker 与 list-workers 不以取得发行版本为前提：取不到时交给 worker 镜像族的是 `unknown`（push-worker 把它记进
    revision 的血缘 tag `gherkai:version`，ADR 0038「push-worker 流程」步 6），不以退出码 2 结束，也不另外说明取不到版本。
    worker 镜像族收到的整份参数逐项比：除了版本，其余各项与取得到版本时相同。"""
    from gherkai_deploy_aws import workers

    seen: list = []

    def _record(*a, **kw):
        seen.append((a, kw))
        return 0

    monkeypatch.setattr(workers, "push_worker", _record)
    monkeypatch.setattr(workers, "list_workers", _record)
    argv = (["push-worker", "acme:img", "--engine", "novaact", "--variant", "login", "--region", "us-east-1"]
            if verb == "push-worker" else ["list-workers", "--region", "us-east-1"])
    if how == "none":   # 命令行工具未装成包：前端交给 provider 的就是 None，从命令行入口执行
        assert _run("deploy", *argv, release=None) == Exit(0, "", "")
    else:               # 别的前端给空串或不设这一项：命令行入口给不出，直接交给 provider 的方法
        method = Provider().push_worker if verb == "push-worker" else Provider().list_workers
        assert call_exit(method, _drop_cli_version(_parse(*argv), how)) == CallExit(0, "", "")
    target = _cloud_target("gherkai-")
    if verb == "push-worker":   # 容器引擎是 `cdk` 夹具换上的替身
        expected = (("acme:img",), {"engine": "novaact", "variant": "login", "set_default": False, "cli_version": "unknown",
                                    "target": target, "provider": FRONT_NAME, "container": cdk.engine})
    else:
        expected = ((), {"target": target, "provider": FRONT_NAME, "cli_version": "unknown", "as_json": False})
    assert typed(seen) == [expected]


def test_context_carries_the_resolved_project_arn_verbatim_and_pending_otherwise():
    """项目 ARN 由调用方解析好传入、原样进 context；没有可用的 ARN（None）时恒给「待建立」占位、不省略这个键：
    cdk 的命令行因此写明本次的取值，其它来源的同名 context 也补不进来。stack 对占位与缺省同样处理（不写参数、不授权）。"""
    assert _ctx("--vpc", "new", project=STORED_ARN) == {"prefix": "gherkai-", "version": VERSION, "device_farm_project": STORED_ARN}
    assert _ctx("--vpc", "new", project=None) == {"prefix": "gherkai-", "version": VERSION, "device_farm_project": PENDING}


def test_build_context_requires_the_project_to_be_decided_by_the_caller():
    """`device_farm_project` 是必给的关键字、没有默认值：漏传若静默成占位，deploy 就会撤掉已部署的设备授权。"""
    args = _parse("--vpc", "new")
    assert outcome(Provider().build_context, args, target=_target(args), version=VERSION) == Raised(
        TypeError, "Provider.build_context() missing 1 required keyword-only argument: 'device_farm_project'")


def test_build_context_does_no_io(df, monkeypatch):
    """build_context 是纯推导（ADR 0037 决策 6）：不读 SSM、不碰 Device Farm，找回或建立归 deploy、读现值归 `_run_cdk`。"""
    def _forbidden(**kw):
        raise AssertionError("build_context 不该建 AWS 句柄")

    monkeypatch.setattr(provider_cli, "_make_ssm_client", _forbidden)
    monkeypatch.setattr(provider_cli, "_has_aws_credentials", _forbidden)
    _ctx("--vpc", "default", project=STORED_ARN)
    assert df.reads == [] and df.resolves == []


# ADR 0037 决策 6 的 context 闭集：三个 flag 派生的四个配置项，加命令自派生的 version 与 device_farm_project
CONTEXT_CLOSED_SET = {"prefix", "version", "vpc_id", "use_default_vpc", "stop_timeout", "device_farm_project"}


def _app_context_keys() -> set[str]:
    """stack.py 与 app.py 源码里读的全部 context 键（`try_get_context` / `get_context` 的字面量实参）。"""
    pkg = Path(provider_cli.__file__).parent
    keys: set[str] = set()
    for name in ("stack.py", "app.py"):
        module = ast.parse((pkg / name).read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(module):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("try_get_context", "get_context")):
                arg = node.args[0] if node.args else None
                assert isinstance(arg, ast.Constant) and isinstance(arg.value, str), (
                    f"{name}:{node.lineno} 读 context 须用字面量键，否则本护栏无从核对闭集")
                keys.add(arg.value)
    return keys


def _all_option_dests(parser: argparse.ArgumentParser) -> tuple[set[str], set[str]]:
    """parser 及其子 parser 上全部选项字符串与 dest。"""
    options: set[str] = set()
    dests: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                o, d = _all_option_dests(sub)
                options |= o
                dests |= d
            continue
        options |= set(action.option_strings)
        dests.add(action.dest)
    return options, dests


def test_context_closed_set_matches_what_the_app_reads():
    """差集护栏：build_context 可能产出的键集合、stack 与 app 实际读的键集合、ADR 定的闭集，三者相等。

    命令多拼一个 app 不读的键是死配置；app 多读一个命令不拼的键，就只能从 cdk.json 或用户级配置这类隐式来源补进来——
    两种漂移都只在接线后才暴露。键集合按各条分支的并集取：三种 VPC 取值、给与不给 `--stop-timeout`、有与没有项目 ARN。
    """
    produced: set[str] = set()
    for argv in (("--vpc", "new"), ("--vpc", "default"), ("--vpc", "vpc-0abc123"), ("--vpc", "new", "--stop-timeout", "90")):
        for project in (None, STORED_ARN):
            produced |= set(_ctx(*argv, project=project))
    assert produced == CONTEXT_CLOSED_SET
    assert _app_context_keys() == CONTEXT_CLOSED_SET


def test_command_derived_context_keys_have_no_flag():
    """`version` 与 `device_farm_project` 由命令派生、有意不给 flag（ADR 0037 决策 6）：手填只会多出写错的机会。
    deploy 与 destroy 两个 parser（含子动词）上都不得出现对应的选项或 dest。"""
    for prog in ("gherkai deploy", "gherkai destroy"):
        parser = argparse.ArgumentParser(prog=prog, conflict_handler="resolve")
        Provider().add_arguments(parser)
        options, dests = _all_option_dests(parser)
        assert "device_farm_project" not in dests and "version" not in dests, prog
        assert not any("device-farm" in o or o == "--version" for o in options), (prog, sorted(options))


# ---------------------------------------------------------------- 生成的 cdk.json

def test_app_command_uses_current_interpreter_and_module():
    # **当前解释器**：PATH 上的 python 未必装了本包（uv tool 的隔离环境），且 asset 要从本 venv 复制
    assert Provider().app_command() == APP


def test_generated_cdk_json_carries_app_and_feature_flags_verbatim(tmp_path):
    """cdk.json 写在给出的目录里：app 是当前解释器执行本包的 CDK app；特性开关逐字沿用收编前那一组（换一组就是给已部署 stack 造无意义
    变更集）；设计参数**不进** cdk.json（一律 `-c` 显式传，免被 cdk.json 静默兜住）。"""
    assert outcome(Provider().write_cdk_json, tmp_path) == tmp_path / "cdk.json"
    text = (tmp_path / "cdk.json").read_bytes().decode("utf-8")
    assert json_doc(text) == _CDK_JSON


# ---------------------------------------------------------------- VPC 取值三态（纯逻辑）

@pytest.mark.parametrize("stored,requested,expected", [
    ("default", "default", True),
    ("vpc-0abc", "vpc-0abc", True),
    ("new:vpc-0abc", "new", True),          # new 取值带出所建 id → 按 new: 前缀匹配
    ("new", "new", True),                   # 兜住「值只写了 new」的历史形态
    ("default", "new", False),
    ("vpc-0abc", "vpc-0def", False),
    ("new:vpc-0abc", "vpc-0abc", False),    # 不对称：stack 拥有不等于复用外部 VPC（切换会删掉那个 VPC）
])
def test_vpc_spec_matches(stored, requested, expected):
    assert vpc_spec_matches(stored, requested) is expected


def test_classify_stack_absent_is_first_deploy_even_without_param():
    # 判序：stack 存在性**先于**参数存在性——否则每个新用户的第一次 deploy 都被当「无记录环境」拦下
    assert classify_vpc_state(stack_exists=False, stored_spec=None, requested="new") == "first-deploy"


def test_classify_four_states():
    assert classify_vpc_state(stack_exists=True, stored_spec=None, requested="new") == "unrecorded"
    assert classify_vpc_state(stack_exists=True, stored_spec="default", requested="default") == "match"
    assert classify_vpc_state(stack_exists=True, stored_spec="default", requested="new") == "mismatch"


# ---------------------------------------------------------------- VPC 取值三态（打桩 boto3）

class _ClientError(Exception):
    """botocore ClientError 的形状替身（`response["Error"]["Code"]` + 文案 + `operation_name`）——本包按鸭子类型读它。"""

    def __init__(self, code: str, message: str, *, operation: str | None = None) -> None:
        super().__init__(f"An error occurred ({code}): {message}")
        self.response = {"Error": {"Code": code, "Message": message}}
        self.operation_name = operation


def _botocore_like(name: str, message: str, *, base: str | None = None) -> Exception:
    """替身：类名（与可选的基类名）与 botocore.exceptions 里的同名异常相同——provider 按异常类的 MRO 类名识别凭证与 region 一类的
    问题，不 import botocore。名字是否仍在 botocore 里，由 `test_credential_error_names_exist_in_botocore` 守。"""
    bases = (type(base, (Exception,), {}),) if base else (Exception,)
    return type(name, bases, {})(message)


# 读 SSM 记录失败的错误样本、处置半句的类别与消息里引出的原异常：permission 列 ssm:GetParameter，credentials 提示配凭证与 region，
# other 不猜原因
_RECORD_READ_ERRORS = [
    (_ClientError("AccessDeniedException", "not authorized to perform ssm:GetParameter", operation="GetParameter"), "permission",
     "An error occurred (AccessDeniedException): not authorized to perform ssm:GetParameter"),
    (_ClientError("AccessDenied", "not authorized to perform sts:AssumeRole", operation="AssumeRole"), "credentials",
     "An error occurred (AccessDenied): not authorized to perform sts:AssumeRole"),
    (_botocore_like("NoCredentialsError", "Unable to locate credentials"), "credentials", "Unable to locate credentials"),
    (_botocore_like("CredentialRetrievalError", "Error when retrieving credentials from custom-process"), "credentials",
     "Error when retrieving credentials from custom-process"),
    (_botocore_like("UnauthorizedSSOTokenError", "The SSO session has expired", base="SSOError"), "credentials",
     "The SSO session has expired"),
    (_botocore_like("InvalidRegionError", "Provided region_name is invalid"), "credentials", "Provided region_name is invalid"),
    (_ClientError("ExpiredTokenException", "The security token included in the request is expired", operation="GetParameter"),
     "credentials", "An error occurred (ExpiredTokenException): The security token included in the request is expired"),
    (_ClientError("ThrottlingException", "Rate exceeded", operation="GetParameter"), "other",
     "An error occurred (ThrottlingException): Rate exceeded"),
    (ConnectionError("Could not connect to the endpoint URL"), "other", "Could not connect to the endpoint URL"),
    # 签名错误断不了是凭证问题（代理改写已签名请求也会产生），不猜原因
    (_ClientError("InvalidSignatureException", "The request signature we calculated does not match", operation="GetParameter"), "other",
     "An error occurred (InvalidSignatureException): The request signature we calculated does not match"),
    (_ClientError("SignatureDoesNotMatch", "signature mismatch", operation="GetParameter"), "other",
     "An error occurred (SignatureDoesNotMatch): signature mismatch"),
    (_ClientError("IncompleteSignature", "incomplete signature", operation="GetParameter"), "other",
     "An error occurred (IncompleteSignature): incomplete signature"),
]
_RECORD_READ_ERROR_IDS = ["ssm-denied", "assume-role-denied", "no-credentials", "credential-retrieval", "sso-subclass",
                          "invalid-region", "expired-token", "throttling", "network", "invalid-signature", "signature-mismatch",
                          "incomplete-signature"]
# 读 SSM 记录失败消息的处置半句，按错误类别（ADR 0051 决策 10「失败消息的形态」）
_RECORD_READ_HINTS = {
    "permission": "需要该参数的 ssm:GetParameter 权限。",
    "credentials": "需要可用的凭证与 region（--profile / AWS_PROFILE，--region / AWS_REGION）。",
    "other": "请按上面的错误信息处理；限流、网络或服务端故障可稍后重试。",
}
# diff、--synth-only 与 destroy 读不到项目记录时处置半句之后的那一句（deploy 是「本次没有改动后端。」）
_READ_ONLY_RECORD_TAIL = "读不到时不按「未启用设备支持」继续，以免结果与已部署的后端不一致。"


def _record_unreadable(said: str, kind: str, tail: str, prefix: str = "vfy-") -> str:
    """读不到 SSM 里的 Device Farm 项目记录时的说明：读的是哪个参数与原异常 `said`，再是 `kind` 那一类的处置半句与 `tail`。"""
    return (f"读不到 Device Farm 项目记录（SSM 参数 /{prefix}backend/device-farm-project）：{said}\n"
            f"{_RECORD_READ_HINTS[kind]}{tail}\n")


def test_credential_error_names_exist_in_botocore():
    """读 SSM 记录失败时按 MRO 类名识别凭证类错误：名单里每个名字都必须是 botocore 真实存在的异常类，防 botocore 改名后静默失效。"""
    import botocore.exceptions as be

    assert {n for n in provider_cli._CREDENTIAL_ERROR_NAMES if not hasattr(be, n)} == set()


def _botocore_error(code: str, operation: str = "GetParameter"):
    """真的 botocore `ClientError`：读数据版本参数与版本戳的一方先按异常类型认出 AWS 错误、再按错误码分流，形状替身认不出。"""
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": f"{code} message"}}, operation)


class _Cfn:
    """CloudFormation 替身：`describe_stacks` 记进 `calls`。"""

    def __init__(self, exists: bool, *, calls: list | None = None) -> None:
        self._exists = exists
        self.calls = calls if calls is not None else []

    def describe_stacks(self, StackName):  # noqa: N803（boto3 参数名）
        self.calls.append(("describe_stacks", StackName))
        if self._exists:
            return {"Stacks": [{"StackName": StackName}]}
        raise _ClientError("ValidationError", f"Stack with id {StackName} does not exist")


class _Ssm:
    """SSM 替身：参数按 `/{prefix}backend/` 之后的那一段取值（`values` 里没有即参数不存在，抛真的 botocore 错误），值是异常时抛出它；
    每次读记进 `calls`。只有读方法：被测代码调到任何写方法都会以 AttributeError 失败。"""

    def __init__(self, values: dict | None = None, *, calls: list | None = None, region: str = "us-east-1") -> None:
        self.values = dict(values or {})
        self.calls = calls if calls is not None else []
        self.meta = type("Meta", (), {"region_name": region})()

    def get_parameter(self, Name):  # noqa: N803
        key = Name.split("backend/", 1)[1]
        self.calls.append(("get_parameter", key))
        value = self.values.get(key)
        if value is None:
            raise _botocore_error("ParameterNotFound")
        if isinstance(value, BaseException):
            raise value
        return {"Parameter": {"Name": Name, "Value": value}}


class _Ddb:
    """DynamoDB 低层 client 替身：`describe_table` 按 `table` 给出（None 即表不存在，异常即抛出），`query` 依次给出 `pages` 里每页的
    条数（异常即抛出），翻页以 `LastEvaluatedKey` 表示。每次调用连同参数记进 `calls`；只有这两个读方法。"""

    def __init__(self, *, table: dict | BaseException | None, pages=(0,), calls: list | None = None) -> None:
        self.table, self.pages = table, list(pages)
        self.calls = calls if calls is not None else []

    def describe_table(self, TableName):  # noqa: N803
        self.calls.append(("describe_table", TableName))
        if self.table is None:
            raise _botocore_error("ResourceNotFoundException", "DescribeTable")
        if isinstance(self.table, BaseException):
            raise self.table
        return {"Table": self.table}

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        page = self.pages.pop(0)
        if isinstance(page, BaseException):
            raise page
        resp = {"Count": page, "ScannedCount": page}
        if self.pages:
            resp["LastEvaluatedKey"] = {"run_id": {"S": f"page-{len(self.pages)}"}}
        return resp


def _index(status: str | None = "ACTIVE", *, name: str = names.RUNS_STATUS_GROUP_GSI) -> dict:
    """DescribeTable 的 `Table`：表上只有一个索引，状态为 `status`（None 即这个索引没有给出状态）。"""
    gsi = {"IndexName": name} if status is None else {"IndexName": name, "IndexStatus": status}
    return {"TableName": "t", "GlobalSecondaryIndexes": [gsi]}


_LOCAL_DV = dv.local_data_versions()


def _dv_json(**changes: int) -> str:
    """数据版本参数的值：本方的三个值，按 `changes` 改其中几个。"""
    return json.dumps({**_LOCAL_DV, **changes})


def _bumped(field: str) -> int:
    return _LOCAL_DV[field] + 1


def _stub_backend(monkeypatch, *, stack_exists: bool, stored: str | None, data_versions=_dv_json(),
                  stamp=None, ddb: _Ddb | None = None, opened: list | None = None) -> list:
    """打桩后端读取，返回各替身共用的调用记录。**四个钩子都要打**：VPC 取值三态比对与数据版本检查走 `_make_cfn_client` /
    `_make_ssm_client`，数未结束的 run 走 `_make_ddb_client`，「缺 --vpc」提示走短超时的 `_make_hint_clients`——同一批桩数据喂
    各条路径各自的句柄来源。`stored` 是 VPC 取值参数；`data_versions` 是数据版本参数（缺省与本方相同，None 即不存在），`stamp`
    是版本戳；`ddb` 不给时建它即失败（数未结束的 run 不该发生）。`opened` 给出时，前三个钩子每建一个句柄记下 (服务, 收到的参数)，
    供核对句柄取的是哪个区域与 profile。"""
    calls: list = []
    opened = opened if opened is not None else []
    values = {names.VPC_KEY: stored, names.DATA_VERSIONS_KEY: data_versions, names.BACKEND_VERSION_KEY: stamp}

    def _hook(service: str, make):
        def _open(**kw):
            opened.append((service, kw))
            return make()
        return _open

    monkeypatch.setattr(provider_cli, "_make_cfn_client",
                        _hook("cloudformation", lambda: _Cfn(stack_exists, calls=calls)))
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _hook("ssm", lambda: _Ssm(values, calls=calls)))
    monkeypatch.setattr(provider_cli, "_make_hint_clients",
                        lambda **kw: (_Cfn(stack_exists), _Ssm(values)))
    if ddb is not None:
        ddb.calls = calls
        monkeypatch.setattr(provider_cli, "_make_ddb_client", _hook("dynamodb", lambda: ddb))
    return calls


def test_guard_first_deploy_proceeds(cdk, df, monkeypatch):
    # ① stack 不存在即真首次部署 → 放行：照常找回或建立项目、调 cdk
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", _created_project("gherkai-"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", ["prefix=gherkai-", f"version={VERSION}", f"device_farm_project={CREATED_ARN}"])


def test_guard_unrecorded_blocks_and_points_at_diff(cdk, df, monkeypatch):
    # ② 参数缺失 + stack 已存在即本机制之前部署的环境（最危险的那一次）→ 以退出码 2 结束，指路 --diff；从命令行入口进入，cdk 与
    # Device Farm 项目都没有碰
    _stub_backend(monkeypatch, stack_exists=True, stored=None)
    # 核对变更集的命令带前端交来的 provider 名与这次部署的定位的一段（ADR 0041 决策六「照抄的部署命令」一条）
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-") == Exit(2, "", (
        "stack BackendStack-vfy 已存在，但 /vfy-backend/vpc 没有 VPC 取值记录——这个部署早于 VPC 取值登记机制，本次 deploy 无从核对 "
        "`--vpc default` 是否与当初一致。这恰是最危险的那一次 deploy：取值给错会被当成新建一套网络、把在用的整套换掉。\n"
        "出路：① 先 `gherkai deploy --provider aws-front --prefix vfy- --region us-east-1 --diff …`（带同一组 flag）核对变更集；"
        "② 确认无误后带 `--allow-vpc-change` 放行这一次。\n"))
    assert cdk.calls == [] and df.resolves == []


def test_guard_unrecorded_allowed_once(cdk, df, monkeypatch):
    # 放行也要留声（不静默改 VPC 形态）
    _stub_backend(monkeypatch, stack_exists=True, stored=None)
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1", "--allow-vpc-change") == Exit(0, "", (
        "警告：stack BackendStack-gherkai 已存在，但 /gherkai-backend/vpc 没有 VPC 取值记录——这个部署早于 VPC 取值登记机制，本次 deploy "
        "无从核对 `--vpc default` 是否与当初一致。这恰是最危险的那一次 deploy：取值给错会被当成新建一套网络、把在用的整套换掉。\n"
        "已带 --allow-vpc-change，放行本次（deploy 成功后，后端会把这次的 `--vpc default` 记下来）。\n"
        f"{_created_project('gherkai-')}"))
    # 这个选项只作用于 VPC 取值比对：交给 cdk 的命令行与不带它时相同
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=gherkai-", f"version={VERSION}", "use_default_vpc=true", f"device_farm_project={CREATED_ARN}"])


def test_guard_match_proceeds(cdk, df, monkeypatch):
    # ③ 取值一致 → 放行（含 new 取值的 new:<id> 前缀匹配）
    _stub_backend(monkeypatch, stack_exists=True, stored="new:vpc-0abc")
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", _created_project("gherkai-"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", ["prefix=gherkai-", f"version={VERSION}", f"device_farm_project={CREATED_ARN}"])


def test_guard_mismatch_blocks(cdk, df, monkeypatch):
    # ③ 取值不一致 → 以退出码 2 结束（只强制显式给值挡不住第二次 deploy 敲错取值）；两个取值都点名，别让人猜
    _stub_backend(monkeypatch, stack_exists=True, stored="vpc-0abc123")
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1") == Exit(2, "", _vpc_mismatch("gherkai-", "vpc-0abc123"))
    assert cdk.calls == [] and df.resolves == []


def test_guard_mismatch_allowed(cdk, df, monkeypatch):
    _stub_backend(monkeypatch, stack_exists=True, stored="vpc-0abc123")
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1", "--allow-vpc-change") == Exit(0, "", (
        "警告：`--vpc default` 与后端记录的 VPC 取值 `vpc-0abc123` 不一致（/gherkai-backend/vpc）。改这个取值就是 VPC 级资源替换，"
        "worker 网络会被重建。\n"
        "已带 --allow-vpc-change，放行本次（deploy 成功后，后端会把这次的 `--vpc default` 记下来）。\n"
        f"{_created_project('gherkai-')}"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=gherkai-", f"version={VERSION}", "use_default_vpc=true", f"device_farm_project={CREATED_ARN}"])


def test_guard_unexpected_read_error_exits_2_not_traceback(cdk, df, monkeypatch):
    """凭证/权限/网络故障 → 退出码 2 + 一句话（对用户是「先修凭证」，与 Node 缺失同一类），不抛 traceback。注入的错误文字不含动作名：
    所需的权限由说明自己点名，原错误（网络、凭证一类）里往往没有它。读 stack 的句柄取的是这次命令的区域与 profile。"""
    opened: list = []

    def boom(**kw):
        opened.append(("cloudformation", kw))
        raise _ClientError("AccessDenied", "User is not authorized")
    monkeypatch.setattr(provider_cli, "_make_cfn_client", boom)
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1") == Exit(2, "", (
        "读不到后端 stack BackendStack-gherkai：An error occurred (AccessDenied): User is not authorized\n"
        "需要 cloudformation:DescribeStacks 权限，以及可用的凭证与 region。\n"))
    assert (opened, cdk.calls, df.resolves) == ([("cloudformation", {"region": "us-east-1", "profile": None})], [], [])


def test_a_bad_profile_exits_2_at_the_entry_not_a_traceback(cdk, df):
    """`--profile` 名不存在、且未给 `--region`/`AWS_REGION` → 退出码 2 + 一句可读的说明，不抛 botocore 堆栈。

    **解析链有意不打桩**、走真实推导：region 前三级都 miss 时解析会回落读 profile config，不存在的 profile 名
    在 `boto3.session.Session(...)` 构造期就抛 `ProfileNotFound`——抛点排在 `workers._connect` 之前，
    那一层的同类钩子照不到它（实际运行核过：没有这一口，`list-workers` / `push-worker` / `deploy` 三条
    都吐裸堆栈）。故只读动作与 deploy 那条入口各断言一次；`cdk` 夹具替换的是 deploy 解析目标之前的本地前置
    （工具链、容器引擎）与之后的 cdk、worker 镜像步骤，解析链本身照常执行。解析纯本地推导，这条不碰 AWS。

    deploy 的目标解析排在本地前置之后：同时漏给 `--vpc` 时报的是缺 `--vpc`，不是凭证错误（「缺 --vpc」提示
    自己的那次读取是 best-effort，解析不出就不给「怎么办」那半句）。
    """
    from botocore.exceptions import ProfileNotFound

    # 转述的原错误：现场构造 botocore 的同一个异常取它的文字
    unreachable = (f"连不上 AWS：{ProfileNotFound(profile='definitely-not-a-profile')}\n"
                   "需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n")
    assert _run("deploy", "list-workers", "--profile", "definitely-not-a-profile") == Exit(2, "", unreachable)
    assert _run("deploy", "--vpc", "default", "--profile", "definitely-not-a-profile") == Exit(2, "", unreachable)
    assert _run("deploy", "--profile", "definitely-not-a-profile") == Exit(2, "", f"{_VPC_HINT_HEAD}{_VPC_HINT_TAIL}")
    assert cdk.calls == [] and cdk.worker_steps == []
    assert df.reads == [] and df.resolves == []


def test_stack_not_found_detection_needs_both_code_and_text():
    """`ValidationError` 也用于别的参数问题——只看错误码会把真正的参数错误当「真首次部署」放行，
    那正是三态要挡的那次危险 deploy。故文案不含 does not exist 时必须照抛。"""
    class _Weird:
        def describe_stacks(self, StackName):  # noqa: N803
            raise _ClientError("ValidationError", "1 validation error detected: value at 'stackName' failed")

    assert outcome(provider_cli._stack_exists, _Weird(), "BackendStack-gherkai") == Raised(
        _ClientError, "An error occurred (ValidationError): 1 validation error detected: value at 'stackName' failed")


# ---------------------------------------------------------------- cdk 调用

APP = f"{shlex.quote(sys.executable)} -m gherkai_deploy_aws.app"   # 生成的 cdk.json 里的 app：当前解释器执行本包的 CDK app
# 生成的 cdk.json 读成的文档：app 与收编前那一组特性开关，逐字写出
_CDK_JSON = {"app": APP, "context": {
    "@aws-cdk/aws-lambda:recognizeLayerVersion": True,
    "@aws-cdk/core:checkSecretUsage": True,
    "@aws-cdk/aws-iam:minimizePolicies": True,
    "@aws-cdk/core:validateSnapshotRemovalPolicy": True,
    "@aws-cdk/aws-ecs:disableExplicitDeploymentControllerForCircuitBreaker": True,
    "@aws-cdk/core:target-partitions": ["aws", "aws-cn"],
}}


def _production_backend(monkeypatch) -> None:
    """示范用例的后端在 moto 与部署命令入口装置（`DeployRig`）的替身上：换回本模块 autouse 夹具换掉的读后端钩子与读项目记录，用固定的
    凭证与区域（moto 接受任何凭证）。Device Farm 的找回、核对与客户端由装置另换。"""
    monkeypatch.setattr(provider_cli, "_make_cfn_client", _REAL_MAKE_CFN_CLIENT)
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _REAL_MAKE_SSM_CLIENT)
    monkeypatch.setattr(provider_cli, "_make_ddb_client", _REAL_MAKE_DDB_CLIENT)
    monkeypatch.setattr(devicefarm, "read_project_arn", _REAL_READ_PROJECT_ARN)
    for var, value in (("AWS_ACCESS_KEY_ID", "t"), ("AWS_SECRET_ACCESS_KEY", "t")):
        monkeypatch.setenv(var, value)


class _Recorder:
    """`subprocess.run` 替身：记下 argv/cwd/env，返回给定 returncode。`files` 与 `calls` 一一对应：调用那一刻工作目录这一层的
    文件（文件名到内容，按 UTF-8 严格解码；没有给出工作目录时为 None），与部署命令入口装置的 `Cdk.files` 同一种记法。"""

    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[dict] = []
        self.files: list[dict[str, str] | None] = []
        self.worker_steps: list = []  # `Provider._worker_image_steps` 的调用记录（见 `cdk` 夹具）

    def __call__(self, argv, **kwargs):
        cwd = kwargs.get("cwd")
        self.calls.append({"argv": list(argv), "cwd": cwd, "env": kwargs.get("env")})
        self.files.append({name: entry.data.decode("utf-8") for name, entry in tree(cwd).items()
                           if isinstance(entry, File) and "/" not in name} if cwd else None)
        return type("R", (), {"returncode": self.returncode})()


def _base_ref(engine: str, version: str = VERSION) -> str:
    """GHCR 上这个发行版本的基础镜像（发布方的仓库名写在这里，不取自被测的常量）。"""
    return f"ghcr.io/zhiyanliu/gherkai-worker-{engine}:{version}"


def _base_labels(engine: str) -> dict[str, str]:
    """发布的基础镜像带的两个镜像标注：协议版本与本命令行工具相同，能力里的引擎是它自己（`engine` 与 `targets` 两个必有键）。"""
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    return {"gherkai.worker-protocol-version": str(WORKER_PROTOCOL_VERSION),
            "gherkai.worker-capabilities": json.dumps({"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]})}


class _FakeEngine:
    """容器引擎替身——deploy 前的容器引擎处置不该在单测里真实运行 docker。缺省时探活说「可用」，`pull` 拉得到，对拉下来的引用
    `inspect` 给出 linux/amd64 与发布的基础镜像带的两个标注（`_base_labels`）。用例改属性即可换分支：`probe_error` 是探活不可用时
    的那一句，`pull_errors` 按引用给出拉取失败时容器引擎的原话，`labels` 按引用换掉标注，`missing` 里的引用拉下之后读作不存在，
    `inspect_error` 给了即 `inspect` 抛出它。每次调用连同参数记进 `calls`；`tag`、`login`、`push` 也照记，账户不该被改动的用例断言
    它们一次都没有发生。`timeline` 给了列表时另按先后记一个字符串（如 `pull <引用>`），与 AWS 替身、Device Farm 与 cdk 的调用记在同一份
    记录里，看得出先后。"""

    name = "docker"

    def __init__(self) -> None:
        self.probe_error: str | None = None
        self.pull_errors: dict[str, str] = {}
        self.labels: dict[str, dict] = {}
        self.missing: set[str] = set()
        self.inspect_error: Exception | None = None
        self.calls: list = []
        self.timeline: list | None = None

    def _record(self, *call) -> None:
        self.calls.append(call)
        if self.timeline is not None:
            self.timeline.append(" ".join(str(part) for part in call[:2]))

    def probe(self):
        self._record("probe")
        return self.probe_error

    def pull(self, ref, *, platform=None):
        from gherkai_deploy_aws.container import ContainerError

        self._record("pull", ref, platform)
        if ref in self.pull_errors:
            raise ContainerError(self.pull_errors[ref])

    def inspect(self, ref):
        from gherkai_deploy_aws.container import ImageInfo

        self._record("inspect", ref)
        if self.inspect_error is not None:
            raise self.inspect_error
        if ref in self.missing:
            return ImageInfo(exists=False)
        engine = ref.rpartition(":")[0].rpartition("-")[2]
        labels = self.labels.get(ref, _base_labels(engine))
        return ImageInfo(exists=True, os="linux", architecture="amd64", labels=labels)

    def tag(self, src, dst):
        self._record("tag", src, dst)

    def login(self, registry, username, password):
        self._record("login", registry)

    def push(self, ref):
        self._record("push", ref)
        return "sha256:" + "0" * 64


@pytest.fixture
def cdk(monkeypatch) -> _Recorder:
    """把 Node 前置、cdk 定位、容器引擎与 worker 镜像四步都打桩掉，只留「拼出的 argv/env」这一层给断言。

    **四步必须打桩**：`deploy` 在 cdk 成功后会去连真 SSM/ECR/ECS 并 `docker pull` 基础镜像（ADR 0038）——单测里
    那是「不碰 AWS」这条底线的破口（实际运行过一次：测试直奔 NoCredentialsError 且真拉了一次 GHCR 镜像）。
    每次调用收到的目标、发行版本与 entry point 名按先后记在 `rec.worker_steps` 上（期望写法见 `_worker_step`）。容器引擎替身是
    `rec.engine`（同一条用例里各次 deploy 共用它）。cdk 之前的 Device Farm 项目找回或建立与项目记录读取由 autouse 夹具 `df` 打桩，
    本夹具不重复。
    """
    rec = _Recorder()
    rec.engine = _FakeEngine()
    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: ["cdk-stub"])
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    monkeypatch.setattr(Provider, "_container_engine", staticmethod(lambda args: rec.engine))

    def _steps(target, version, engine, *, provider):
        rec.worker_steps.append({"target": target, "version": version, "provider": provider})
        return 0

    monkeypatch.setattr(Provider, "_worker_image_steps", staticmethod(_steps))
    return rec


def _cloud_target(prefix: str, *, region: str | None = "us-east-1", profile: str | None = None) -> CloudTarget:
    """前缀 `prefix` 的目标：各资源名按前缀拼出（写出的字面量，不取自被测的解析）。"""
    return CloudTarget(prefix=prefix, region=region, profile=profile, runs_table=f"{prefix}runs", events_table=f"{prefix}events",
                       bucket=f"{prefix}artifacts", cluster=f"{prefix}cluster", kicker_lambda=f"{prefix}kicker",
                       reconciler_lambda=f"{prefix}reconciler", exit_observer_lambda=f"{prefix}exit-observer")


def _worker_step(prefix: str, *, version: str = VERSION) -> dict:
    """`cdk` 夹具记下的一次 worker 镜像步骤：这次部署的目标（区域 us-east-1、没有 profile）、发行版本与前端交来的 entry point 名。"""
    return {"target": _cloud_target(prefix), "version": version, "provider": FRONT_NAME}


def _argv(rec: _Recorder) -> list[str]:
    assert len(rec.calls) == 1, f"应恰调一次 cdk，实际 {len(rec.calls)}"
    return rec.calls[0]["argv"]


def _cdk_argv(verb: str, work_dir: str, context: list[str], *extra: str, exported: Path | None = None) -> list[str]:
    """cdk 替身（`_Recorder`）记下的整份 argv 的期望：`cdk-stub <verb> --app <APP> --output <输出目录>`，`context` 里的各项逐项经 `-c`
    传，最后是 `extra`。输出目录是工作目录下的 cdk.out，synth 是 `exported`（导出目录解析之后的绝对路径）。工作目录是每次新建的临时
    目录，名字随机，取自同一次调用记下的 cwd。"""
    output = f"{work_dir}/cdk.out" if exported is None else str(exported.resolve())
    return ["cdk-stub", verb, "--app", APP, "--output", output, *[a for c in context for a in ("-c", c)], *extra]


def _first_cdk_argv(rec: _Recorder, verb: str, context: list[str], *extra: str, exported: Path | None = None) -> list[str]:
    """`_cdk_argv` 给出的期望，工作目录取自 cdk 替身记下的第一次调用的 cwd（用例另由 `_argv` 核 cdk 恰被调用一次）。"""
    return _cdk_argv(verb, rec.calls[0]["cwd"], context, *extra, exported=exported)


def _vfy_context(project: str, *, vpc: str | None = "use_default_vpc=true") -> list[str]:
    """前缀 vfy-、版本 VERSION 的 context：`vpc` 是 VPC 取值摊成的那一项（`--vpc new` 时没有），`project` 是交给 stack 的项目 ARN。"""
    return ["prefix=vfy-", f"version={VERSION}", *([vpc] if vpc else []), f"device_farm_project={project}"]


def test_diff_hands_cdk_the_app_the_output_and_the_context_of_this_backend(monkeypatch):
    """示范：从命令行入口执行 `gherkai deploy --diff --vpc default --region us-east-1 --prefix prod-`，前缀 prod- 的 stack 还不在、没有
    Device Farm 项目记录。cdk diff 拿到整份命令行：app 是当前解释器执行本包的 CDK app，输出目录在这次的工作目录里，context 逐项经 `-c`
    传（`--vpc default` 摊成 use_default_vpc，没有项目记录即「待建立」占位）；区域经环境变量交给它。出口整份比对：退出码是 cdk 的 0、
    标准输出为空、标准错误是没有项目记录的那一句；cdk 的整份调用；整份请求序列只有读 stack 与读项目记录（stack 不在：不读数据版本）。"""
    _production_backend(monkeypatch)
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME, cdk=Cdk(0))
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--diff", "--vpc", "default", "--region", "us-east-1", "--prefix", "prod-"])
        seen = list(requests)
    assert got == Exit(0, "", (
        "提示：后端没有 Device Farm 项目记录（SSM 参数 /prod-backend/device-farm-project），用于计算变更集的模板按未启用设备支持生成、"
        "不含设备支持相关的授权与项目 ARN 参数；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会先按名称 prod-devices 找回或建立"
        "项目，实际变更会比这里多出这两部分。\n"))
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "diff", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=prod-", "-c", f"version={VERSION}",
         "-c", "use_default_vpc=true", "-c", "device_farm_project=pending"],
        {"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert seen == [AwsRequest("cloudformation", "DescribeStacks", {"StackName": "BackendStack-prod"}),
                    AwsRequest("ssm", "GetParameter", {"Name": "/prod-backend/device-farm-project"})]
    assert (rig.engines_built, rig.aws_built, rig.device_farm.calls) == ([], [], [])


def test_cdk_runs_in_the_work_dir_which_holds_the_generated_cdk_json(cdk):
    """cdk 在本次的工作目录里运行：调用那一刻目录里恰有生成的 cdk.json（app 与特性开关，特性开关因此生效）；目录用完即删。"""
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", _no_project_record_hint("gherkai-"))
    assert [{name: json_doc(text) for name, text in files.items()} for files in cdk.files] == [{"cdk.json": _CDK_JSON}]
    cwd = Path(cdk.calls[0]["cwd"])
    # 目录名后半段是随机的，按要素比
    assert typed(cwd.name) == matching_text(r"gherkai-deploy-.+")
    # 用完即删（不留临时目录，也不写仓库）
    assert not cwd.exists()


def _cdk_env(inherited: dict[str, str], work_dir: str, region: str) -> dict[str, str]:
    """交给 cdk 的整份环境的期望：执行命令之前的环境 `inherited`，加上指向工作目录的 Lambda asset 落点与 region 两项。"""
    return {**inherited, "GHERKAI_LAMBDA_ASSET_DIR": work_dir, "AWS_REGION": region, "AWS_DEFAULT_REGION": region}


def test_asset_dir_env_points_into_the_work_dir(cdk):
    """Lambda asset 的落点经环境变量指向本次的工作目录；交给 cdk 的环境是执行命令之前的环境加上这一项与 region 两项，继承来的变量
    一个不少（PATH、HOME 与凭证链用的变量 cdk 都要用）。工作目录每次新建、名字随机，取自记下的这次调用。"""
    inherited = dict(os.environ)
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", _no_project_record_hint("gherkai-"))
    work = cdk.calls[0]["cwd"]
    assert cdk.calls == [{"argv": _cdk_argv("diff", work, ["prefix=gherkai-", f"version={VERSION}", "device_farm_project=pending"]),
                          "cwd": work, "env": _cdk_env(inherited, work, "us-east-1")}]


def test_region_goes_through_env_and_profile_through_cdk_flag(cdk):
    """cdk 没有 --region，region 只能经环境变量交给它；profile 是 cdk 原生的选项，经命令行交给它、不进环境。交给 cdk 的环境是执行命令
    之前的环境加上三项（同上一条）。"""
    inherited = dict(os.environ)
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "eu-west-1", "--profile", "acme") == Exit(
        0, "", _no_project_record_hint("gherkai-"))
    work = cdk.calls[0]["cwd"]
    assert cdk.calls == [{
        "argv": _cdk_argv("diff", work, ["prefix=gherkai-", f"version={VERSION}", "device_farm_project=pending"], "--profile", "acme"),
        "cwd": work, "env": _cdk_env(inherited, work, "eu-west-1")}]


def test_deploy_passes_require_approval_through(cdk, monkeypatch):
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1", "--require-approval", "never") == Exit(
        0, "", _created_project("gherkai-"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=gherkai-", f"version={VERSION}", f"device_farm_project={CREATED_ARN}"], "--require-approval", "never")


def test_deploy_without_require_approval_leaves_it_to_cdk(cdk, monkeypatch):
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", _created_project("gherkai-"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=gherkai-", f"version={VERSION}", f"device_farm_project={CREATED_ARN}"])


def test_deploy_blocked_by_vpc_guard_never_invokes_cdk(cdk, df, monkeypatch):
    """被 VPC 取值三态拦下 → 不调 cdk，也不碰 Device Farm：找回或建立排在三态之后，被拦的部署不该先在账户里建出项目。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="vpc-0abc")
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1") == Exit(2, "", _vpc_mismatch("gherkai-", "vpc-0abc"))
    assert cdk.calls == [], "被三态拦下时绝不能已经调过 cdk"
    assert df.reads == [] and df.resolves == []


def test_deploy_runs_the_worker_image_steps_after_a_successful_cdk(cdk, monkeypatch):
    """cdk 成功 → 接着执行 worker 镜像第 2/3/4 步（第 1 步随 cdk 事务，ADR 0038）。"""
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1") == Exit(0, "", _created_project("gherkai-"))
    assert typed(cdk.worker_steps) == [_worker_step("gherkai-")]


def test_deploy_ends_with_the_cdk_exit_code_and_skips_the_worker_image_steps_when_cdk_fails(monkeypatch, tmp_path):
    """示范：从命令行入口执行 `gherkai deploy --vpc default --region eu-west-1 --prefix vfy- --profile ops`，stack 还不在（第一次部署），
    cdk 以 7 结束。cdk 之前读 stack 与项目记录、探活一次容器引擎（纯发行版本、第一次部署：可用，不输出）、建立 Device Farm 项目；cdk
    失败即不碰镜像（stack 没生效，推上去的 revision 会指着不存在的模板），退出码透传 cdk 自己的。提示里 bootstrap 的命令带这次部署的
    定位的一段与前端交来的 entry point 名（ADR 0041 决策六「照抄的部署命令」一条）：profile 取自选项时一并带上，cdk 也带同一个
    profile。出口整份比对：退出码 7、标准输出为空、标准错误是建立项目与 cdk 失败的两句；cdk 与容器引擎的整份调用，整份请求序列；cdk 之后
    的镜像步骤没有建任何 AWS 句柄。"""
    _production_backend(monkeypatch)
    config = tmp_path / "aws-config"
    config.write_text("[profile ops]\naws_access_key_id = t\naws_secret_access_key = t\n", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    engine = _FakeEngine()
    farm = DeviceFarm(resolution=devicefarm.ProjectResolution(arn=CREATED_ARN, source="created"))
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME, container=engine, cdk=Cdk(7), device_farm=farm)
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--vpc", "default", "--region", "eu-west-1", "--prefix", "vfy-", "--profile", "ops"])
        seen = list(requests)
    assert got == Exit(7, "", (
        f"已在 Device Farm（us-west-2）建立项目 vfy-devices：{CREATED_ARN}\n"
        "提示：cdk deploy 失败原因见上方 cdk 输出。首次在某账户/region 部署最常见的一种是环境未 bootstrap——若报错提到 bootstrap，先运行 "
        "`gherkai deploy --provider aws-front --prefix vfy- --region eu-west-1 --profile ops --bootstrap`。\n"))
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "deploy", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=vfy-", "-c", f"version={VERSION}",
         "-c", "use_default_vpc=true", "-c", f"device_farm_project={CREATED_ARN}", "--profile", "ops"],
        {"AWS_REGION": "eu-west-1", "AWS_DEFAULT_REGION": "eu-west-1", "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert (engine.calls, rig.engines_built) == ([("probe",)], ["docker"])
    assert farm.calls == [("resolve_or_create_project", "vfy-", "ops", None)]
    assert seen == [AwsRequest("cloudformation", "DescribeStacks", {"StackName": "BackendStack-vfy"}),
                    AwsRequest("ssm", "GetParameter", {"Name": "/vfy-backend/device-farm-project"})]
    assert rig.aws_built == []


def test_deploy_rejects_an_unimplemented_container_engine_before_touching_the_account(monkeypatch):
    """`GHERKAI_CONTAINER_ENGINE=podman` → 以退出码 2 结束且**不调 cdk**：纯参数问题，账户一个字节都不该动
    （区别于「docker 没装」——那只警告，退出码归 cdk 之后的四步）。

    位置与 Node 前置同一类（本地、不花网络、不要凭证）——**先于** VPC 取值比对：给错引擎名的人不该先被要求
    配好 AWS 凭证才看到「这个引擎本期没实装」（同 `deploy` 里 check_node 先于三态比对的理由）。
    """
    rec = _Recorder()
    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: ["cdk-stub"])
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    monkeypatch.setenv("GHERKAI_CONTAINER_ENGINE", "podman")
    assert _run("deploy", "--vpc", "default", "--region", "us-east-1") == Exit(
        2, "", "容器引擎 `podman` 未实装，当前支持：docker。podman 等 docker 兼容引擎尚未支持；需要的话请提 issue。\n")
    assert rec.calls == []


# ---------------------------------------------------------------- 前缀的取值规则在入口核（ADR 0033「命名」节「prefix 的取值规则」条）

# 不合规则的前缀与它在说明里的那一句（写出的字面量，不取自被测的说明）：大写与下划线两种不允许的字符，按首次出现的先后列出
_BAD_PREFIX = "My_env-"
_BAD_PREFIX_SAID = "前缀 'My_env-' 含不允许的字符 'M'、'_'。前缀只许小写字母、数字与连字符，至多 47 个字符。"
# 用到前缀的每一条部署命令（`--bootstrap` 不用前缀，另有一条），前缀经 `--prefix` 给出
_PREFIX_COMMANDS = [
    pytest.param(["deploy", "--vpc", "new"], id="deploy"),
    pytest.param(["deploy", "--diff", "--vpc", "new"], id="diff"),
    pytest.param(["deploy", "--synth-only", "exported", "--vpc", "new"], id="synth-only"),
    pytest.param(["destroy", "--vpc", "new", "--yes"], id="destroy"),
    pytest.param(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "login"], id="push-worker"),
    pytest.param(["deploy", "list-workers"], id="list-workers"),
    pytest.param(["deploy", "list-workers", "--json"], id="list-workers-json"),
]
# 前缀之外的定位：给出区域；或给出本机 AWS 配置里没有的 profile、不给区域（解析区域要读这个 profile 的配置，解析目标会在那里失败）
_LOCATORS = [
    pytest.param(["--region", "us-east-1"], id="region"),
    pytest.param(["--profile", "ghost"], id="unknown-profile"),
]
# 要合成 stack、必给 `--vpc` 的四条命令，都不带 `--vpc`
_COMMANDS_WITHOUT_VPC = [
    pytest.param(["deploy"], id="deploy"),
    pytest.param(["deploy", "--diff"], id="diff"),
    pytest.param(["deploy", "--synth-only", "exported"], id="synth-only"),
    pytest.param(["destroy", "--yes"], id="destroy"),
]


def _rejected_at_the_entry(monkeypatch, argv: list[str]) -> tuple[Exit, list, DeployRig]:
    """从命令行入口执行 `argv`（后端在 moto 与部署命令入口装置的替身上；不给 cdk 与容器引擎，调用 cdk 或用到容器引擎即让用例失败），
    返回（整份出口，整份请求序列，装置）。"""
    _production_backend(monkeypatch)
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME)
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(argv)
        seen = list(requests)
    return got, seen, rig


@pytest.mark.parametrize("locator", _LOCATORS)
@pytest.mark.parametrize("command", _PREFIX_COMMANDS)
def test_a_prefix_against_the_rule_is_refused_at_the_entry_of_every_command_that_uses_it(monkeypatch, tmp_path, command, locator):
    """`--prefix` 给出不合规则的前缀（大写与下划线）：每一条用到前缀的部署命令都以退出码 2 结束，标准输出为空，标准错误恰是点出来源、
    这个前缀、不允许的字符与规则本身的一句；不发任何 AWS 请求、不调 Device Farm、不调 cdk，不建 AWS 句柄。给出本机配置里没有的 profile
    时同样只有这一句，没有连不上 AWS 的那一句：前缀先于解析目标核。push-worker 与 deploy 在这一关之前选定了容器引擎的名字（不读 AWS 的
    入参校验），引擎对象没有用到。"""
    monkeypatch.chdir(tmp_path)
    got, seen, rig = _rejected_at_the_entry(monkeypatch, [*command, "--prefix", _BAD_PREFIX, *locator])
    assert got == Exit(2, "", f"--prefix 给出的{_BAD_PREFIX_SAID}\n")
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])
    assert rig.engines_built == (["docker"] if command[:2] in (["deploy", "--vpc"], ["deploy", "push-worker"]) else [])
    assert tree(tmp_path) == {".": Dir()}   # --synth-only 的导出目录也没有建


@pytest.mark.parametrize("locator", _LOCATORS)
def test_delete_worker_with_a_prefix_against_the_rule_says_it_is_not_provided_and_then_the_rule(monkeypatch, locator):
    """delete-worker 照旧先说「尚未提供」两句，出路换成前缀不合规则的那一句，不拿这个前缀拼 list-workers 命令；以退出码 2 结束，不发
    AWS 请求。给出本机配置里没有的 profile 时出路同样是前缀那一句，不是连不上 AWS 的那一句。"""
    got, seen, rig = _rejected_at_the_entry(monkeypatch, ["deploy", "delete-worker", "--prefix", _BAD_PREFIX, *locator])
    assert got == Exit(2, "", f"{_DELETE_WORKER_NOT_PROVIDED}\n--prefix 给出的{_BAD_PREFIX_SAID}\n")
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])


@pytest.mark.parametrize("command", _COMMANDS_WITHOUT_VPC)
def test_a_prefix_against_the_rule_is_refused_before_the_missing_vpc_hint_reads_the_backend(monkeypatch, tmp_path, command):
    """不合规则的前缀同时漏给 `--vpc`：要合成 stack 的四条命令（deploy、--diff、--synth-only、destroy）都只报前缀那一句，「缺 --vpc」的
    说明没有给出，它要读后端的那几次请求也没有发出。"""
    monkeypatch.chdir(tmp_path)
    got, seen, rig = _rejected_at_the_entry(monkeypatch, [*command, "--prefix", _BAD_PREFIX, "--region", "us-east-1"])
    assert got == Exit(2, "", f"--prefix 给出的{_BAD_PREFIX_SAID}\n")
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])
    assert tree(tmp_path) == {".": Dir()}


@pytest.mark.parametrize("given, from_env, said", [
    pytest.param(_BAD_PREFIX, "prod-", f"--prefix 给出的{_BAD_PREFIX_SAID}\n", id="option-against-the-rule"),
    pytest.param("", "Prod-", "环境变量 AWS_RESOURCE_PREFIX 给出的前缀 'Prod-' 含不允许的字符 'P'。前缀只许小写字母、数字与连字符，"
                              "至多 47 个字符。\n", id="empty-option-environment-against-the-rule"),
])
def test_the_entry_check_refuses_the_layer_the_resolution_chain_takes(monkeypatch, given, from_env, said):
    """`--prefix` 与环境变量 AWS_RESOURCE_PREFIX 同时给出、一个合规则一个不合：入口核的是解析链取用的那一层（`--prefix` 先于环境变量，
    空的 `--prefix` 落到环境变量）。`--prefix` 不合规则时被拒、说明点名 `--prefix`，环境变量合规则也不放行；`--prefix` 为空时核的是环境
    变量，被拒、说明点名环境变量。都在入口以退出码 2 结束，不发 AWS 请求。"""
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", from_env)
    got, seen, rig = _rejected_at_the_entry(monkeypatch, ["deploy", "--vpc", "new", "--prefix", given, "--region", "us-east-1"])
    assert got == Exit(2, "", said)
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])


@pytest.mark.parametrize("given, from_env, used", [
    pytest.param("prod-", "Prod-", "prod-", id="option-fine-environment-against-the-rule"),
    pytest.param("", "", "gherkai-", id="both-empty"),
])
def test_the_entry_check_lets_through_the_prefix_the_command_then_uses(monkeypatch, tmp_path, given, from_env, used):
    """入口放行的正是命令随后用的那个前缀：`--prefix` 合规则、环境变量不合时取 `--prefix`，照常执行；`--prefix` 与环境变量都为空时两层
    都落空，用缺省的 gherkai-。从命令行入口执行 `gherkai deploy --synth-only exported --vpc new --region us-east-1`，后端没有 Device Farm
    项目记录。出口整份比对：退出码是 cdk 的 0、两条流为空；cdk 的整份调用（context 里的 prefix 是这个前缀）；整份请求序列只有读这个前缀
    之下的项目记录。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", from_env)
    _production_backend(monkeypatch)
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME, cdk=Cdk(0))
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--synth-only", "exported", "--vpc", "new", "--prefix", given, "--region", "us-east-1"])
        seen = list(requests)
    assert got == Exit(0, "", "")
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "synth", "--app", APP, "--output", str((tmp_path / "exported").resolve()), "-c", f"prefix={used}",
         "-c", f"version={VERSION}", "-c", "device_farm_project=pending"],
        {"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert seen == [AwsRequest("ssm", "GetParameter", {"Name": f"/{used}backend/device-farm-project"})]
    assert (rig.engines_built, rig.aws_built, rig.device_farm.calls) == ([], [], [])


def test_a_prefix_from_the_environment_against_the_rule_is_refused_naming_the_variable(monkeypatch):
    """没有给 `--prefix`、环境变量 AWS_RESOURCE_PREFIX 给出不合规则的前缀：同样在入口以退出码 2 结束，说明点出这个环境变量。"""
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "Prod-")
    got, seen, rig = _rejected_at_the_entry(monkeypatch, ["deploy", "--vpc", "new", "--region", "us-east-1"])
    assert got == Exit(2, "", "环境变量 AWS_RESOURCE_PREFIX 给出的前缀 'Prod-' 含不允许的字符 'P'。前缀只许小写字母、数字与连字符，"
                              "至多 47 个字符。\n")
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])


def test_a_prefix_over_the_length_limit_is_refused_before_any_device_farm_project_is_found_or_created(monkeypatch):
    """48 个字符的前缀（只用允许的字符）：deploy 在入口以退出码 2 结束，说明给出当前长度、上限与起约束的 IAM 角色名；没有找回或建立
    Device Farm 项目，账户里不会先留下 `{prefix}devices`。"""
    prefix = "a" * 47 + "-"
    got, seen, rig = _rejected_at_the_entry(monkeypatch, ["deploy", "--vpc", "new", "--prefix", prefix, "--region", "us-east-1"])
    assert got == Exit(2, "", (
        f"--prefix 给出的前缀 '{prefix}' 有 48 个字符，超过上限 47：部署要建的 IAM 角色 '{prefix}timeout-scheduler' 由前缀加固定后缀"
        "组成，长度为 65 个字符，AWS 规定 IAM 角色名不能超过 64 个字符。前缀只许小写字母、数字与连字符，至多 47 个字符。\n"))
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built) == ([], [], [], [])


def test_bootstrap_does_not_use_the_prefix_and_runs_with_one_against_the_rule(cdk, df, monkeypatch):
    """`--bootstrap` 是账户级动作、不用前缀，不核前缀的规则：带不合规则的前缀照常执行 cdk bootstrap，以 cdk 的 0 结束、两条流为空。出口
    整份比对：AWS 一侧恰是建一个 STS 句柄（没有给区域与 profile）、取一次调用者身份，没有建别的句柄；cdk 恰调用一次，在新建的空工作目录
    里（没有 cdk.json），环境是执行命令之前的环境加上 region 两项；Device Farm 没有碰。"""
    aws: list = []   # 建句柄（服务，收到的参数）与发出的请求，按先后

    class _Sts:
        class meta:
            region_name = "us-east-1"

        @staticmethod
        def get_caller_identity():
            aws.append("GetCallerIdentity")
            return {"Account": "123456789012"}

    def _opens(service: str, make):
        def _open(**kw):
            aws.append((service, kw))
            return make()
        return _open

    monkeypatch.setattr(provider_cli, "_make_sts_client", _opens("sts", _Sts))
    monkeypatch.setattr(provider_cli, "_make_cfn_client", _opens("cloudformation", lambda: _Cfn(False, calls=aws)))
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _opens("ssm", lambda: _Ssm(calls=aws)))
    inherited = dict(os.environ)
    assert _run("deploy", "--bootstrap", "--prefix", _BAD_PREFIX) == Exit(0, "", "")
    assert typed((aws, cdk.calls, cdk.files, df.reads, df.verifies, df.resolves)) == typed((
        [("sts", {"region": None, "profile": None}), "GetCallerIdentity"],
        [{"argv": ["cdk-stub", "bootstrap", "aws://123456789012/us-east-1"], "cwd": matching_text(r".*/gherkai-deploy-[^/]+"),
          "env": {**inherited, "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1"}}],
        [{}], [], [], []))


def test_deploy_help_states_the_prefix_rule_and_the_limit(monkeypatch):
    """`gherkai deploy --help` 里 `--prefix` 一项写明取值规则与上限（ADR 0033「命名」节「prefix 的取值规则」条与长度上限一条）：只许
    小写字母、数字与连字符，至多 47 个字符。从命令行入口执行，前端发现并加载本 provider、贴上它的选项再打帮助；终端宽度固定为 1000 列，
    每一项的帮助各占一行、不折行。出口整份比对：退出码 0、标准输出是整份帮助、标准错误为空；没有 AWS 请求，没有建 AWS 句柄与容器引擎，
    没有调 Device Farm 与 cdk。"""
    monkeypatch.setenv("COLUMNS", "1000")
    _production_backend(monkeypatch)
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME)
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--help"])
        seen = list(requests)
    assert (seen, rig.device_farm.calls, rig.cdk.calls, rig.aws_built, rig.engines_built) == ([], [], [], [], [])
    assert got == Exit(0, (
        "usage: gherkai deploy [-h] [--provider NAME] [--diff | --synth-only DIR | --bootstrap] [--prefix P] [--vpc 取值] "
        "[--stop-timeout N] [--refresh-context] [--allow-vpc-change] [--allow-data-version-change] "
        "[--require-approval {never,any-change,broadening}] [--region R] [--profile P] [--container-engine 名] [子命令] ...\n"
        "\n"
        "部署/更新云端后端（表/桶/cluster/task-def/Lambda 链/VPC 等）。IaC 由 provider 包供给（装 `gherkai[deploy-aws]`；需 Node ≥22 在 "
        "PATH）。默认动作是真部署；下面三个 flag 各自换成一个只读/准备动作。\n"
        "\n"
        "options:\n"
        "  -h, --help            show this help message and exit\n"
        "  --provider NAME       用哪个部署 provider（entry point 名，如 aws）；装了一个时不必给、装了多个时必给\n"
        "  --diff                只呈变更集、不部署（先看清这次会改什么，尤其网络/IAM；数据版本与后端记下的不同时，一并列出两边的值）\n"
        "  --synth-only DIR      只把 IaC 合成的模板导出到 DIR、不连账户改动（交给自己的审批 / 发布流水线去 apply）\n"
        "  --bootstrap           只做 provider 的账户初始化（在 AWS 上即 cdk bootstrap，每账户 + region 一次）；未初始化就 deploy 会报错指回"
        "本 flag\n"
        "  --prefix P            资源名前缀（默认 gherkai-，或 AWS_RESOURCE_PREFIX；只许小写字母、数字与连字符，至多 47 个字符）；须与 "
        "submit 等云端命令的 --prefix 一致\n"
        "  --vpc 取值              VPC 来源三种取值：default（账户默认 VPC）/ new（本 stack 新建，跨两个可用区、不建 NAT 网关）/ "
        "vpc-<id>（复用现有）。deploy / --diff / --synth-only / destroy 必给、无隐式默认；--bootstrap 不需要（账户级动作、不合成 stack）\n"
        "  --stop-timeout N      worker container 收到 SIGTERM 后、被 SIGKILL 强制结束前的宽限秒数（默认 120，Fargate 上限 120）\n"
        "  --refresh-context     丢弃本机缓存的 CDK 环境查询结果（VPC/子网/AZ，见 --vpc default|<id> 的 from_lookup）重新查询；默认复用缓存"
        "（CDK 标准做法，也避免每次为缺失查询预合成占位模板）\n"
        "  --allow-vpc-change    放行一次 VPC 取值变更/首次登记（默认拦：取值与后端记录不符即以退出码 2 结束，先 --diff 核对变更集）\n"
        "  --allow-data-version-change\n"
        "                        放行一次数据版本变更（默认拦：本次的数据版本与后端记下的不同，而后端里读到未结束的 run、或无法确认有几个时，"
        "以退出码 2 结束、不改动账户；--diff 列出两边的值与读到的个数）。部署之后，后端遇到记录格式版本或 worker 协议版本与它不同、尚未结束的 "
        "run 时把这个 run 结束；数据版本与后端不同的 gherkai 不能向它提交，云端后端接口版本不同的执行云端命令时即结束；镜像的 worker 协议版本"
        "与后端不同的变体不能用于提交。读取数据版本或数未结束的 run 失败时本选项不起作用。本次的 worker 协议版本与后端记下的不同（含后端没有"
        "记下或读不懂数据版本）时，调用 cdk 之前要确认容器引擎可用、两个引擎的基础镜像拉得到并且镜像标注合约定，确认不了即以退出码 2 结束、"
        "不改动账户，本选项同样不起作用\n"
        "  --require-approval {never,any-change,broadening}\n"
        "                        透传 cdk 的 IAM 变更审批级别（不给则用 cdk 自己的默认值）\n"
        "  --region R            AWS region（默认走 AWS_REGION/profile 配置）\n"
        "  --profile P           AWS profile（默认 AWS_PROFILE）\n"
        "  --container-engine 名  用哪个容器引擎（默认 docker，或 env GHERKAI_CONTAINER_ENGINE）；目前只支持 docker\n"
        "\n"
        "worker 镜像子命令（不给则本命令是部署/更新后端）:\n"
        "  [子命令]\n"
        "    push-worker         [部署方] 推一个本地镜像并注册为某引擎的一个 variant\n"
        "    list-workers        [部署方] 列各引擎的全部 variant（digest、worker 协议版本与能力）、默认指针与待清理 revision\n"
        "    delete-worker       [部署方] （尚未提供）删一个 variant 及其 ECR/SSM 残留\n"), "")


def test_destroy_hands_cdk_destroy_the_same_context(monkeypatch):
    """示范：从命令行入口执行 `gherkai destroy --vpc default --region us-east-1`（前缀取缺省的 gherkai-），后端没有 Device Farm 项目记录。
    destroy 不读 stack、不做 VPC 取值比对与数据版本检查，只读项目记录、不核对它，交给 cdk destroy 的 context 与 deploy 同一套（`--vpc
    default` 摊成 use_default_vpc，没有项目记录即「待建立」占位）；没有给 `--yes` 即不带 `--force`。出口整份比对：退出码是 cdk 的 0、两条流
    都为空；cdk 的整份调用；整份请求序列只有读项目记录；容器引擎、Device Farm 与 cdk 之后的镜像步骤都没有碰。"""
    _production_backend(monkeypatch)
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME, cdk=Cdk(0))
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["destroy", "--vpc", "default", "--region", "us-east-1"])
        seen = list(requests)
    assert got == Exit(0, "", "")
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "destroy", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=gherkai-",
         "-c", f"version={VERSION}", "-c", "use_default_vpc=true", "-c", "device_farm_project=pending"],
        {"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert seen == [AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/device-farm-project"})]
    assert (rig.engines_built, rig.aws_built, rig.device_farm.calls) == ([], [], [])


def test_synth_only_pins_a_relative_dir_to_the_callers_cwd(cdk, tmp_path, monkeypatch):
    """用户给**相对** DIR：必须钉成绝对路径再交 cdk——cdk 子进程 cwd 是随后被删的临时工作目录，相对路径
    原样传会让导出物落进那里、随之消失而命令以退出码 0 结束（实际运行中遇到过的假成功；早先的测试用绝对 tmp_path、照不出来）。"""
    monkeypatch.chdir(tmp_path)
    # DIR 相对用户 cwd
    assert _run("deploy", "--synth-only", "exported", "--vpc", "new", "--region", "us-east-1") == Exit(0, "", "")
    argv = _argv(cdk)
    assert argv == ["cdk-stub", "synth", "--app", APP, "--output", str((tmp_path / "exported").resolve()), "-c", "prefix=gherkai-",
                    "-c", f"version={VERSION}", "-c", "device_farm_project=pending"]


def test_synth_only_without_dir_is_a_contract_error(cdk):
    assert outcome(Provider().synth_only, _parse("--vpc", "new", "--region", "us-east-1")) == Raised(
        ValueError, "synth_only 需要 args.synth_only（--synth-only DIR）")


def test_cdk_returncode_is_passed_through(monkeypatch):
    rec = _Recorder(returncode=7)
    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: ["cdk-stub"])
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    # cdk 自己的失败码原样透传（别压成自己的 1/2——排障要能分辨是谁失败）
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1") == Exit(7, "", _no_project_record_hint("gherkai-"))


# ---------------------------------------------------------------- Device Farm 项目：deploy 找回或建立（ADR 0051 决策 10）

def _deploy(*extra: str) -> Exit:
    return _run("deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-", *extra)


def test_deploy_resolves_the_project_after_the_vpc_guard_and_before_cdk(cdk, df, monkeypatch):
    """编排顺序：VPC 取值三态 → 读项目记录并找回或建立 → cdk。SSM 现值作为 `stored_arn` 交给找回或建立，profile 沿用部署的；
    得到的 ARN 经 `-c device_farm_project=` 交给 stack。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = STORED_ARN
    events: list[str] = []
    df.events = events
    guard = Provider._guard_vpc_spec
    monkeypatch.setattr(Provider, "_guard_vpc_spec",
                        staticmethod(lambda a, t, **kw: (events.append("vpc"), guard(a, t, **kw))[1]))

    def _cdk_run(argv, **kw):
        events.append("cdk")
        return cdk(argv, **kw)

    monkeypatch.setattr(provider_cli.subprocess, "run", _cdk_run)
    assert _deploy("--profile", "acme") == Exit(0, "", _created_project("vfy-"))
    assert events == ["vpc", "devicefarm", "cdk"]
    assert df.reads == ["vfy-"]
    assert df.resolves == [{"prefix": "vfy-", "profile": "acme", "stored_arn": STORED_ARN}]
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN), "--profile", "acme")


# 重新运行部署的命令（带前端交来的 provider 名与 `_deploy` 的定位的一段）
_RERUN_DEPLOY = "`gherkai deploy --provider aws-front --prefix vfy- --region us-east-1 …`"


def _resolve_failed(said: str) -> str:
    """找回或建立 Device Farm 项目遇到权限以外的错误时的说明（`_deploy` 的定位）。"""
    return (f"没能在 Device Farm 找回或建立项目 vfy-devices：{said}\n"
            "这类错误不按权限不足处理（多为限流、网络或服务端故障），为免误改设备授权，本次没有部署 stack。稍后重新运行 "
            f"{_RERUN_DEPLOY} 即可；项目若已建立，会按名称找回、不会重复建立。\n")


def test_deploy_reports_a_created_project_and_relays_the_resolution_warning(cdk, df, monkeypatch):
    """新建了项目要说一声（账户里多了一个资源）；部署记录的项目已被删除、转按名称查找时的那句警告经回调原样打到 stderr。"""
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    df.stored = STORED_ARN
    df.resolution = devicefarm.ProjectResolution(arn=CREATED_ARN, source="created")
    df.warn_text = "部署记录的项目已不存在"
    assert _deploy() == Exit(0, "", f"警告：部署记录的项目已不存在\n{_created_project('vfy-')}")
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))


def test_deploy_reports_a_found_same_named_project(cdk, df, monkeypatch):
    """SSM 没有记录、Device Farm 里已有同名项目 → 按名称找回并说明沿用的是哪一个，ARN 经 context 交给 stack。"""
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    df.resolution = devicefarm.ProjectResolution(arn=CREATED_ARN, source="found")
    assert _deploy() == Exit(0, "", f"沿用 Device Farm 里已有的同名项目 vfy-devices：{CREATED_ARN}\n")
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))


def test_deploy_relays_the_not_found_warning_even_when_resolution_then_fails(cdk, df, monkeypatch):
    """记录的项目已不存在、随后列举被限流：那句警告仍到达 stderr（事实在核对出来时已发出），命令以退出码 1 结束、不调 cdk。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = STORED_ARN
    df.warn_text = "部署记录的项目已不存在"
    df.resolve_error = _ClientError("ThrottlingException", "Rate exceeded")
    assert _deploy() == Exit(1, "", "警告：部署记录的项目已不存在\n"
                                    f"{_resolve_failed('An error occurred (ThrottlingException): Rate exceeded')}")
    assert cdk.calls == []


@pytest.mark.parametrize("options, env, shown", _DEPLOY_SIDE_PROFILES)
def test_deploy_with_several_same_named_projects_exits_2_without_cdk(cdk, df, monkeypatch, options, env, shown):
    """同名项目不止一个 → 以退出码 2 结束、点名命中的 ARN，不替部署方挑选，cdk 与镜像步骤一个都不执行。说明里删除项目的命令与 doctor 的
    停止会话命令同一条规则（ADR 0041 决策六「照抄的云端命令」一条）：部署命令解析出了 profile（命令行选项或环境变量 AWS_PROFILE）就带上
    同一个名字，以连字符开头的写成 `--profile=值`；交给 SDK 缺省时不带。找回或建立是真实现，只替换 Device Farm 客户端：按名称列举的
    两页里有两个同名项目，客户端按部署命令解析出的 profile 建立。"""
    import boto3
    from botocore.stub import Stubber

    # 客户端在设环境变量之前建好：它的 profile 由替换的工厂记下，不随这里的环境变量去读本机的 AWS 配置
    client = boto3.client("devicefarm", region_name=names.DEVICE_FARM_REGION, aws_access_key_id="t", aws_secret_access_key="t")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    monkeypatch.setattr(devicefarm, "resolve_or_create_project", _REAL_RESOLVE_OR_CREATE_PROJECT)
    stubber = Stubber(client)
    stubber.add_response("list_projects", {"projects": [{"arn": STORED_ARN, "name": "vfy-devices"}], "nextToken": "page-2"}, {})
    stubber.add_response("list_projects", {"projects": [{"arn": CREATED_ARN, "name": "vfy-devices"}]}, {"nextToken": "page-2"})
    built: list = []
    monkeypatch.setattr(devicefarm, "_make_devicefarm_client", lambda *, profile: (built.append(profile), client)[1])
    with stubber:
        got = _deploy(*options)
        stubber.assert_no_pending_responses()
    assert got == Exit(2, "", (
        f"Device Farm（us-west-2）里有 2 个名为 vfy-devices 的项目，无法确定该用哪一个：{STORED_ARN}、{CREATED_ARN}。"
        "请只保留一个同名项目后重试；删除项目会一并删除其中的会话记录与录像，命令为 "
        f"aws devicefarm delete-project --region us-west-2{shown} --arn <项目 ARN>\n"
        "本次没有改动后端。\n"))
    assert built == [shown.removeprefix(" --profile").lstrip(" =") or None]
    assert cdk.calls == [] and cdk.worker_steps == []


def test_deploy_without_device_farm_permission_keeps_the_recorded_project_and_warns(cdk, df, monkeypatch):
    """部署方没有 Device Farm 权限、SSM 记着 ARN → 沿用它并警告：已部署的设备支持不因这次部署被撤掉；不说「未启用设备支持」，
    要补的权限点名、写明 Device Farm 所在的区域。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = STORED_ARN
    df.resolve_error = devicefarm.DeviceFarmAccessDenied("GetProject", "AccessDeniedException")
    assert _deploy() == Exit(0, "", (
        "警告：当前凭证没有 Device Farm 的 devicefarm:GetProject 权限（AccessDeniedException），无法核对部署记录的 Device Farm 项目。"
        f"本次沿用记录里的项目 {STORED_ARN}，设备支持保持不变。\n"
        "     要让部署能核对、找回或建立项目，请给部署用的凭证加上 us-west-2 上的 devicefarm:GetProject、devicefarm:ListProjects 与 "
        "devicefarm:CreateProject 权限。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(STORED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]  # 降级不影响 cdk 之后的镜像步骤


def test_deploy_without_permission_after_the_recorded_project_vanished_skips_device_support(cdk, df, monkeypatch):
    """记录的项目已被删除（GetProject 回 NotFound）、按名称找回或新建又没有权限 → 视同没有记录：context 传「待建立」占位
    （stack 不把已不存在的 ARN 写回 SSM、撤掉设备授权），警告说清项目已不存在、本次按未启用设备支持部署、怎么恢复，
    不说「设备支持保持不变」。沿用已不存在的 ARN 会让设备 run 到执行时才失败。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = STORED_ARN
    df.warn_text = f"部署记录的 Device Farm 项目 {STORED_ARN} 已不存在"   # 真实路径上找回或建立时先发出的那条警告
    df.resolve_error = devicefarm.DeviceFarmAccessDenied("ListProjects", "AccessDeniedException", stored_project_missing=True)
    # 同一事实只说一遍：前一条警告已说明项目没了，无权限那条只说授权撤了、怎么恢复；重新运行的命令带 provider 名与这次部署的定位的一段
    assert _deploy() == Exit(0, "", (
        f"警告：部署记录的 Device Farm 项目 {STORED_ARN} 已不存在\n"
        "警告：当前凭证没有 Device Farm 的 devicefarm:ListProjects 权限（AccessDeniedException），无法按名称找回或新建 Device Farm 项目。"
        f"本次按未启用设备支持部署：后端不再记录项目 {STORED_ARN}、Midscene worker 的设备授权随之撤掉，提交带设备目标的云端 run 会被拒绝。\n"
        "     要恢复，请给部署用的凭证加上 us-west-2 上的 devicefarm:GetProject、devicefarm:ListProjects 与 devicefarm:CreateProject 权限，"
        f"再重新运行 {_RERUN_DEPLOY}。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(PENDING))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]  # 降级不影响 cdk 之后的镜像步骤


def test_deploy_without_permission_and_without_record_skips_device_support_and_warns(cdk, df, monkeypatch):
    """没有权限、SSM 也没有记录 → 警告后跳过：context 不带 ARN（传「待建立」占位），stack 照常部署、不启用设备支持。"""
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    df.resolve_error = devicefarm.DeviceFarmAccessDenied("ListProjects", "AccessDeniedException")
    # 怎么办：要补的权限点名；重新运行的命令带 provider 名与这次部署的定位的一段
    assert _deploy() == Exit(0, "", (
        "警告：当前凭证没有 Device Farm 的 devicefarm:ListProjects 权限（AccessDeniedException），无法找回或建立 Device Farm 项目。"
        "本次部署不启用设备支持，提交带设备目标的云端 run 会被拒绝。\n"
        "     要启用，请给部署用的凭证加上 us-west-2 上的 devicefarm:GetProject、devicefarm:ListProjects 与 devicefarm:CreateProject 权限，"
        f"再重新运行 {_RERUN_DEPLOY}。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(PENDING))


@pytest.mark.parametrize("error, said", [
    (_ClientError("ThrottlingException", "Rate exceeded"), "An error occurred (ThrottlingException): Rate exceeded"),
    (_ClientError("ServiceAccountException", "internal"), "An error occurred (ServiceAccountException): internal"),
    (ConnectionError("Could not connect to the endpoint URL"), "Could not connect to the endpoint URL"),
], ids=["throttling", "service", "network"])
def test_deploy_other_device_farm_errors_exit_1_without_guessing(cdk, df, monkeypatch, error, said):
    """权限以外的错误（限流、服务端、网络）以退出码 1 结束、不调 cdk：当成「没有项目」会多建一个，当成无权限降级会让
    stack 撤掉设备授权，而这只有到设备 run 执行时才暴露。重新运行的命令带 provider 名与这次部署的定位的一段。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = STORED_ARN
    df.resolve_error = error
    assert _deploy() == Exit(1, "", _resolve_failed(said))
    assert cdk.calls == [] and cdk.worker_steps == []


@pytest.mark.parametrize(("error", "kind", "said"), _RECORD_READ_ERRORS, ids=_RECORD_READ_ERROR_IDS)
def test_deploy_unreadable_project_record_exits_2_without_resolving(cdk, df, monkeypatch, error, kind, said):
    """读不到 SSM 里的项目记录（无权限、无凭证、网络、限流）→ 以退出码 2 结束，不找回不建立、不调 cdk：不知道记录在不在，就无从
    判断该沿用还是该建立；当作「没有记录」继续，无权限降级会撤掉已部署的设备授权。消息写明读的是哪个 SSM 路径与原异常；处置半句按错误
    类别：只有无权限才列权限，无凭证提示配凭证与 region，其余不猜原因。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.read_error = error
    assert _deploy() == Exit(2, "", _record_unreadable(said, kind, "本次没有改动后端。"))
    assert df.resolves == [] and cdk.calls == []


def _malformed_record(shown: str, profile: str = "") -> str:
    """后端记录的 Device Farm 项目 ARN 不合法时的说明（前缀 vfy-）：`shown` 是说明里引出的原值，`profile` 是查项目的命令里 region 之后
    的那一段。"""
    return (f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /vfy-backend/device-farm-project）：{_malformed_arn(shown)}\n"
            "这个参数由 `gherkai deploy` 写入，通常是被手工改过。请查到名为 vfy-devices 的项目 ARN：\n"
            f"  aws devicefarm list-projects --region us-west-2{profile}\n"
            "把参数改回这个值后重新执行原命令；本次没有改动后端。\n")


def _malformed_arn(shown: str) -> str:
    """项目 ARN 的形态校验拒绝一个值时的那一句：`shown` 是句中引出的原值。"""
    return f"Device Farm 项目 ARN 形态不对：须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 {shown}"


@pytest.mark.parametrize("verb", ["deploy", "diff", "synth", "destroy"])
def test_malformed_project_record_exits_2_and_names_the_parameter(cdk, df, verb, tmp_path, monkeypatch):
    """SSM 记录不是合法的项目 ARN（只会因手工改动出现）→ deploy、diff、--synth-only、destroy 都以退出码 2 结束、不调 cdk、不找回
    不核对，消息点名 SSM 路径并给出查项目 ARN 的命令；不当作「没有记录」继续（无权限降级会撤掉已部署的授权），也不建议删参数、
    不给写回参数的命令；没用 profile 时命令不带 --profile。"""
    monkeypatch.chdir(tmp_path)
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = "arn:aws:devicefarm:us-east-1:111122223333:project:wrong-region"
    if verb == "deploy":
        got = _deploy()
    else:
        method, args = _verb_call(verb, "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-")
        got = method(args)
    assert got == Exit(2, "", _malformed_record("'arn:aws:devicefarm:us-east-1:111122223333:project:wrong-region'"))
    assert cdk.calls == [] and df.resolves == [] and df.verifies == []


@pytest.mark.parametrize("value, shown", [
    (STORED_ARN + "\n", f"'{STORED_ARN}\\n'"),
    (f" {STORED_ARN} ", f"' {STORED_ARN} '"),
    ("   ", "'   '"),
])
def test_malformed_project_record_is_judged_by_the_check_shared_with_submit_and_doctor(cdk, df, monkeypatch, value, shown):
    """部署命令与云端提交、doctor 经同一个校验判这条记录（`compose.check_device_farm_project`）：带首尾空白或只含空白的值同样以
    退出码 2 结束、不找回不建立，说明的第一句与提交、doctor 拒绝它时相同，之后才是查回项目 ARN 的处置。"""
    from gherkai_runtime import compose

    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = value
    assert _deploy() == Exit(2, "", _malformed_record(shown))
    assert outcome(compose.check_device_farm_project, "vfy-", value) == Raised(
        compose.DeviceFarmProjectInvalid,
        f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /vfy-backend/device-farm-project）：{_malformed_arn(shown)}")
    assert cdk.calls == [] and df.resolves == []


def test_malformed_project_record_broken_output_is_verbatim(cdk, df, monkeypatch):
    """原值为 `broken` 时 deploy 的整段输出逐字不变：事实句、请查回的项目名（按这次部署的前缀）、查项目的命令与末句各一行。"""
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = "broken"
    assert _deploy() == Exit(2, "", (
        "后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /vfy-backend/device-farm-project）：Device Farm 项目 ARN 形态不对："
        "须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 'broken'\n"
        "这个参数由 `gherkai deploy` 写入，通常是被手工改过。请查到名为 vfy-devices 的项目 ARN：\n"
        "  aws devicefarm list-projects --region us-west-2\n"
        "把参数改回这个值后重新执行原命令；本次没有改动后端。\n"))
    assert cdk.calls == [] and df.resolves == []


@pytest.mark.parametrize("options, env, shown", _DEPLOY_SIDE_PROFILES)
def test_malformed_project_record_command_carries_the_profile_the_command_resolved(cdk, df, monkeypatch, options, env, shown):
    """查项目 ARN 的命令里的 --profile 与 doctor 的停止会话命令同一条规则（ADR 0041 决策六「照抄的云端命令」一条）：部署命令解析出了
    profile（命令行选项或环境变量 AWS_PROFILE）就带上同一个名字；值以连字符开头时写成 `--profile=值`，aws 才把它当作这个选项的值；
    profile 交给 SDK 缺省时（只设了 AWS_DEFAULT_PROFILE）不带。"""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _stub_backend(monkeypatch, stack_exists=True, stored="default")
    df.stored = "not-an-arn"
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-", *options) == Exit(2, "", (
        "后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /vfy-backend/device-farm-project）：Device Farm 项目 ARN 形态不对："
        "须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 'not-an-arn'\n"
        "这个参数由 `gherkai deploy` 写入，通常是被手工改过。请查到名为 vfy-devices 的项目 ARN：\n"
        f"  aws devicefarm list-projects --region us-west-2{shown}\n"
        "把参数改回这个值后重新执行原命令；本次没有改动后端。\n"))
    assert cdk.calls == []


# ---------------------------------------------------------------- Device Farm 项目：diff / --synth-only / destroy 只读

def _verb_call(verb: str, *argv: str):
    """按动作取从命令行入口执行它的函数与命令行（`method, args = _verb_call(...)` 之后 `method(args)`）：diff 是 `deploy --diff`，
    destroy 是 `gherkai destroy`，synth 是 `deploy --synth-only exported`（导出目录相对当前目录）。"""
    command = {"diff": ["deploy", "--diff"], "destroy": ["destroy"], "synth": ["deploy", "--synth-only", "exported"]}[verb]
    return (lambda argv: _run(*argv)), [*command, *argv]


def _provider_call(verb: str, *argv: str):
    """按动作取 Provider 方法与 args（destroy 走真 destroy parser；synth 给导出目录）：只给命令行入口给不出的输入用（别的前端交来的
    args 少了某一项）。"""
    if verb == "destroy":
        return Provider().destroy, _parse_destroy(*argv)
    args = _parse(*argv)
    if verb == "synth":
        args.synth_only = "exported"
        return Provider().synth_only, args
    return Provider().diff, args


READ_ONLY_VERBS = ("diff", "synth", "destroy")


def _record_target_resolutions(monkeypatch) -> list:
    """把目标解析换成带记录的真实解析：每解析一次记下得到的 target。"""
    real = Provider._resolve_target
    resolved: list = []

    def _recording(args):
        target = real(args)
        resolved.append(target)
        return target

    monkeypatch.setattr(Provider, "_resolve_target", staticmethod(_recording))
    return resolved


def test_deploy_resolves_the_target_once_and_hands_the_same_values_to_every_step(cdk, df, monkeypatch):
    """deploy 只在本地前置之后解析一次目标：VPC 取值比对、项目找回或建立、cdk 与 worker 镜像步骤拿到的是同一个 target
    （cdk 与 worker 镜像步骤还拿到同一个 CLI 版本），不各自重新解析（未给 region 时每次解析都会为读 profile 配置
    再构造一次 boto3 Session）。"""
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    resolved = _record_target_resolutions(monkeypatch)
    guarded: list = []
    guard = Provider._guard_vpc_spec
    monkeypatch.setattr(Provider, "_guard_vpc_spec",
                        staticmethod(lambda a, t, **kw: (guarded.append(t), guard(a, t, **kw))[1]))
    assert _deploy() == Exit(0, "", _created_project("vfy-"))
    assert typed(resolved) == [_cloud_target("vfy-")]
    assert typed(guarded) == [_cloud_target("vfy-")]
    assert df.resolves == [{"prefix": "vfy-", "profile": None, "stored_arn": None}]
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))


@pytest.mark.parametrize("verb", READ_ONLY_VERBS)
def test_read_only_verbs_resolve_the_target_once(cdk, df, verb, tmp_path, monkeypatch):
    """diff / --synth-only / destroy 各解析一次目标（diff 自己解析、再读 stack 与做数据版本检查，--synth-only 与 destroy 经
    `_run_cdk`），拼 context 时沿用它、不再解析。（提供了 `--vpc`，「缺 --vpc」提示那次 best-effort 解析不发生。）"""
    monkeypatch.chdir(tmp_path)
    resolved = _record_target_resolutions(monkeypatch)
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-")
    assert method(args) == Exit(0, "", _no_project_record_hint("vfy-") if verb == "diff" else "")
    assert typed(resolved) == [_cloud_target("vfy-")]
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, _vfy_context(PENDING, vpc=None),
                                         exported=tmp_path / "exported" if verb == "synth" else None)


@pytest.mark.parametrize("verb", READ_ONLY_VERBS)
def test_read_only_verbs_use_the_recorded_project_and_never_create_one(cdk, df, verb, tmp_path, monkeypatch):
    """diff / --synth-only / destroy 不建立项目：SSM 有值即沿用（diff 先用 GetProject 核对、项目还在），交给 stack 的是那个 ARN；
    找回或建立一次都不调。"""
    monkeypatch.chdir(tmp_path)
    df.stored = STORED_ARN
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-")
    assert method(args) == Exit(0, "", "")
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, _vfy_context(STORED_ARN, vpc=None),
                                         exported=tmp_path / "exported" if verb == "synth" else None)
    assert df.reads == ["vfy-"] and df.resolves == []
    assert df.verifies == ([{"arn": STORED_ARN, "profile": None}] if verb == "diff" else [])


@pytest.mark.parametrize("verb", READ_ONLY_VERBS)
def test_read_only_verbs_use_pending_when_nothing_is_recorded(cdk, df, verb, tmp_path, monkeypatch):
    """参数不存在（含 stack 还不存在）→「待建立」占位，仍不建立项目；没有记录也就没有可核对的项目。diff 另提示用于计算变更集的模板不含
    设备支持相关授权与项目 ARN 参数、实际部署会多出这两部分（首次启用设备支持的那次 deploy 会比 diff 多出这两部分）；synth 与 destroy
    不提示、不警告。"""
    monkeypatch.chdir(tmp_path)
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1")
    assert method(args) == Exit(0, "", _no_project_record_hint("gherkai-") if verb == "diff" else "")
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, ["prefix=gherkai-", f"version={VERSION}", "device_farm_project=pending"],
                                         exported=tmp_path / "exported" if verb == "synth" else None)
    assert df.resolves == [] and df.verifies == []


@pytest.mark.parametrize("verb", READ_ONLY_VERBS)
@pytest.mark.parametrize(("error", "kind", "said"), _RECORD_READ_ERRORS, ids=_RECORD_READ_ERROR_IDS)
def test_read_only_verbs_exit_2_when_the_record_is_unreadable(cdk, df, verb, error, kind, said, tmp_path, monkeypatch):
    """读不到项目记录 → 以退出码 2 结束、不调 cdk，消息写明读的是哪个 SSM 路径与原异常；处置半句按错误类别：只有无权限才列权限，
    无凭证提示配凭证与 region，限流与网络不说成权限问题。不回落占位：那会让 diff 把已部署的设备授权显示成删除，误导依据它
    核对变更的人。"""
    monkeypatch.chdir(tmp_path)
    df.read_error = error
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-")
    assert method(args) == Exit(2, "", _record_unreadable(said, kind, _READ_ONLY_RECORD_TAIL))
    assert cdk.calls == [] and df.resolves == [] and df.verifies == []


def test_diff_shows_pending_and_warns_when_the_recorded_project_is_gone(cdk, df):
    """SSM 有记录、GetProject 回 NotFound（项目被手动删除）→ diff 以「待建立」占位并警告：用有权限的凭证 deploy 时会按名称找回或新建、
    换成别的 ARN，沿用旧 ARN 的变更集会与真实部署不一致。仍不找回、不建立：CreateProject 只经找回或建立这一入口，
    它一次都没被调用（Device Farm 客户端的构造点也已换成直接失败）。"""
    df.stored = STORED_ARN
    df.project_exists = False
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-") == Exit(0, "", (
        f"警告：部署记录的 Device Farm 项目 {STORED_ARN} 已不存在（可能已被手动删除），用不含设备支持相关授权与项目 ARN 参数的模板计算"
        "变更集，已部署的模板含这些授权与参数时变更集会显示移除它们；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会按名称 "
        "vfy-devices 找回或新建项目。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "diff", _vfy_context(PENDING, vpc=None))
    assert df.verifies == [{"arn": STORED_ARN, "profile": None}] and df.resolves == []


@pytest.mark.parametrize("verb", ("synth", "destroy"))
def test_synth_only_and_destroy_take_the_record_without_verifying_it(cdk, df, verb, tmp_path, monkeypatch):
    """只有 diff 核对：--synth-only 与 destroy 直接沿用 SSM 现值，即使记录的项目其实已不存在也不调 GetProject、不警告。"""
    monkeypatch.chdir(tmp_path)
    df.stored = STORED_ARN
    df.project_exists = False
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1")
    assert method(args) == Exit(0, "", "")
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, ["prefix=gherkai-", f"version={VERSION}", f"device_farm_project={STORED_ARN}"],
                                         exported=tmp_path / "exported" if verb == "synth" else None)
    assert df.verifies == [] and df.resolves == []


def test_diff_without_get_project_permission_keeps_the_record_and_warns(cdk, df):
    """GetProject 无权限 → diff 与 deploy 同一降级：按记录里的项目计算变更集（cdk context 带该 ARN）并警告没能核对、点名所需的
    devicefarm:GetProject 权限，不以退出码 2 结束（允许无权限部署方降级部署，就不能让他不能预览变更集）。仍不找回、不建立。"""
    df.stored = STORED_ARN
    df.verify_error = devicefarm.DeviceFarmAccessDenied("GetProject", "AccessDeniedException")
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-") == Exit(0, "", (
        "警告：当前凭证没有 Device Farm 的 devicefarm:GetProject 权限（AccessDeniedException），无法核对部署记录的 Device Farm 项目是否"
        f"还在。变更集按记录里的项目 {STORED_ARN} 计算，设备支持保持不变；项目若已被手动删除，用有 Device Farm 权限的凭证执行 "
        "`gherkai deploy` 时会按名称找回或新建，变更集会与这里显示的不同。\n"
        "     要让 `gherkai deploy --diff` 能核对，请给所用凭证加上该项目的 devicefarm:GetProject 权限（Device Farm 位于 us-west-2）。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "diff", _vfy_context(STORED_ARN, vpc=None))
    assert df.verifies == [{"arn": STORED_ARN, "profile": None}] and df.resolves == []


@pytest.mark.parametrize("error, said", [
    (_ClientError("ThrottlingException", "Rate exceeded"), "An error occurred (ThrottlingException): Rate exceeded"),
    (_ClientError("ServiceAccountException", "internal"), "An error occurred (ServiceAccountException): internal"),
    (ConnectionError("Could not connect to the endpoint URL"), "Could not connect to the endpoint URL"),
], ids=["throttling", "service", "network"])
def test_diff_exits_2_when_verifying_the_recorded_project_fails_otherwise(cdk, df, error, said):
    """GetProject 的其他失败（限流、服务端、网络）→ diff 以退出码 2 结束、不调 cdk，消息点名 SSM 路径、记录的 ARN 与原异常，
    不把它说成缺权限。不回落占位，也不沿用未核对的记录：两者都可能与下一次部署不一致。"""
    df.stored = STORED_ARN
    df.verify_error = error
    assert _run("deploy", "--diff", "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-") == Exit(2, "", (
        f"无法核对 Device Farm 项目记录（SSM 参数 /vfy-backend/device-farm-project 记的是 {STORED_ARN}），GetProject 调用出错：{said}\n"
        "这类错误多为限流、网络或服务端故障，稍后重试即可。核对不了就无法判断变更集应按记录里的项目还是按尚未建立项目来显示，所以本次不"
        "输出变更集。\n"))
    assert cdk.calls == [] and df.resolves == []


@pytest.mark.parametrize("verb", ("diff", "destroy"))
def test_no_credentials_is_not_an_exception_for_diff_or_destroy(cdk, df, verb):
    """完全没有凭证时只有 --synth-only 可回落占位；diff 与 destroy 照常去读、读失败以退出码 2 结束。"""
    df.has_credentials = False
    df.read_error = type("NoCredentialsError", (Exception,), {})("Unable to locate credentials")
    method, args = _verb_call(verb, "--vpc", "new", "--region", "us-east-1")
    assert method(args) == Exit(2, "", _record_unreadable("Unable to locate credentials", "credentials", _READ_ONLY_RECORD_TAIL,
                                                          prefix="gherkai-"))
    assert cdk.calls == []


def test_synth_only_without_any_credentials_exports_offline_with_pending_and_warns(cdk, df, tmp_path, monkeypatch):
    """完全没有凭证（也没有 region）时 --synth-only 照样离线导出：项目取「待建立」占位，并在 stderr 警告导出的模板不含远程
    访问会话的授权、可能与已部署的 stack 不一致。这时不建 SSM 句柄——没有 region 时建句柄本身就会失败。"""
    monkeypatch.chdir(tmp_path)
    df.has_credentials = False

    def _no_ssm(**kw):
        raise AssertionError("没有凭证时不该去读 SSM")

    monkeypatch.setattr(provider_cli, "_make_ssm_client", _no_ssm)
    method, args = _verb_call("synth", "--vpc", "new")
    assert method(args) == Exit(0, "", (
        "警告：没有可用的 AWS 凭证，读不到已部署后端的 Device Farm 项目记录。导出的模板按未启用设备支持生成，不含远程访问会话的授权，"
        "可能与已部署的 stack 不一致；需要与已部署一致的模板时，配好凭证后重新导出。\n"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "synth", ["prefix=gherkai-", f"version={VERSION}", "device_farm_project=pending"],
                                         exported=tmp_path / "exported")
    assert df.reads == [] and df.resolves == []


def test_synth_only_treats_a_credential_lookup_error_as_having_credentials(cdk, df, tmp_path, monkeypatch):
    """解析凭证链本身出错（如 profile 名不存在）不算「完全没有凭证」：不回落占位，照常去读 SSM，读失败按退出码 2 结束，处置半句
    提示配凭证与 region、不说成限流或网络问题。真实的 boto3 在两处都于 Session 构造期抛 ProfileNotFound。"""
    monkeypatch.chdir(tmp_path)
    profile_not_found = _botocore_like("ProfileNotFound", "The config profile (nope) could not be found")

    def _lookup_fails(**kw):
        raise profile_not_found

    monkeypatch.setattr(provider_cli, "_has_aws_credentials", _lookup_fails)
    df.read_error = profile_not_found
    method, args = _verb_call("synth", "--vpc", "new", "--region", "us-east-1", "--prefix", "vfy-")
    assert method(args) == Exit(2, "", _record_unreadable("The config profile (nope) could not be found", "credentials",
                                                          _READ_ONLY_RECORD_TAIL))
    assert df.reads == ["vfy-"] and cdk.calls == []


def test_has_aws_credentials_follows_the_credential_chain(monkeypatch):
    """「完全没有凭证」的判据走 boto3 真实的凭证链（不调用 AWS 服务的 API）：链上什么都没有时为 False，给了环境变量凭证即 True。
    共享配置、boto 旧配置与凭证的环境变量由各包共用的测试环境去掉或指向空文件，实例元数据端点的请求也由它关闭，开发机上已有的凭证
    不会让结果飘。"""
    assert _REAL_HAS_AWS_CREDENTIALS(profile=None) is False
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example-secret")
    assert _REAL_HAS_AWS_CREDENTIALS(profile=None) is True


# ---------------------------------------------------------------- Node / cdk CLI 前置

# 找不到 node 时的那一句：点名 Node 与下限，不是一段 jsii 堆栈
_NODE_MISSING = ("找不到 node：`gherkai deploy` 需要 Node ≥ 22 在 PATH——CDK 的 Python 绑定是 jsii（import 即起 node 子进程），"
                 "cdk CLI 本身也以 npm 包发布。装好 Node 后重试。\n")


def test_missing_node_reports_cleanly_and_skips_cdk(monkeypatch):
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: None)
    ran = _Recorder()
    monkeypatch.setattr(provider_cli.subprocess, "run", ran)
    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _run("deploy", "--vpc", "new", "--region", "us-east-1") == Exit(2, "", _NODE_MISSING)
    assert ran.calls == []


def test_missing_cdk_stops_deploy_before_any_aws_read(df, monkeypatch):
    """有 node、`cdk` 与 `npx` 都定位不到（如装了 nodejs 没装 npm）：`deploy` 在读后端之前以退出码 2 结束。

    **不能落到 cdk 调用那一层再退**：那时会多打一条「失败原因见上方 cdk 输出……最常见的是未 bootstrap」，
    而这条路径上 cdk 一行输出都没有，且它建议的 `gherkai deploy --bootstrap` 会以同样的「找不到 cdk」失败。
    """
    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: [])
    monkeypatch.setattr(Provider, "_container_engine", staticmethod(lambda args: _FakeEngine()))
    ran = _Recorder()
    monkeypatch.setattr(provider_cli.subprocess, "run", ran)

    aws_reads: list[str] = []

    def _no_aws(**kw):
        aws_reads.append("read")
        raise AssertionError("工具链前置不该先读 AWS")  # 会被 _guard_vpc_spec 的宽 except 吞掉，故另立账

    monkeypatch.setattr(provider_cli, "_make_cfn_client", _no_aws)
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _no_aws)
    monkeypatch.setattr(provider_cli, "_make_hint_clients", _no_aws)  # 建句柄的入口有四个，漏一个就留洞
    monkeypatch.setattr(provider_cli, "_make_ddb_client", _no_aws)

    assert _run("deploy", "--vpc", "default", "--region", "us-east-1") == Exit(
        2, "", "找不到 cdk 也找不到 npx：cdk CLI 以 npm 包发布，需要 Node（≥ 22），装好后重试。\n")
    assert ran.calls == []   # 一个子进程都没起
    assert aws_reads == []   # 一次 AWS 句柄都没建
    assert df.reads == [] and df.resolves == []  # 也没碰 Device Farm


@pytest.mark.parametrize("verb", READ_ONLY_VERBS)
def test_missing_node_stops_read_only_verbs_before_the_vpc_hint_reads_aws(df, verb, monkeypatch):
    """node 缺失且漏给 `--vpc`：diff / destroy / --synth-only 与 deploy 同序，先报工具链、以退出码 2 结束。

    「缺 --vpc」的提示要读后端（DescribeStacks、GetParameter）补上次的取值；工具链闸若排在它后面，缺 node 的人要先等
    几秒网络、补上 `--vpc` 之后才看到「找不到 node」（ADR 0037 决策 6：工具链闸排在任何 AWS 读之前）。
    """
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: None)
    ran = _Recorder()
    monkeypatch.setattr(provider_cli.subprocess, "run", ran)

    aws_reads: list[str] = []

    def _no_aws(**kw):
        aws_reads.append("read")
        raise AssertionError("工具链前置不该先读 AWS")  # 会被提示那一层的宽 except 吞掉，故另立账

    monkeypatch.setattr(provider_cli, "_make_cfn_client", _no_aws)
    monkeypatch.setattr(provider_cli, "_make_ssm_client", _no_aws)
    monkeypatch.setattr(provider_cli, "_make_hint_clients", _no_aws)
    monkeypatch.setattr(provider_cli, "_make_ddb_client", _no_aws)

    method, args = _verb_call(verb, "--region", "us-east-1")
    assert "--vpc" not in args
    assert method(args) == Exit(2, "", _NODE_MISSING)
    assert ran.calls == []
    assert aws_reads == []
    assert df.reads == [] and df.resolves == []


def test_node_too_old_is_rejected(monkeypatch):
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(provider_cli, "_node_major", lambda node: 18)
    assert outcome(provider_cli.check_node) == "node 版本过低：/usr/bin/node 是 v18，需要 ≥ 22。"


def test_unparseable_node_version_does_not_block(monkeypatch):
    # 版本探测失败不该挡住部署（探测是善意提示、不是闸门）
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(provider_cli, "_node_major", lambda node: None)
    assert provider_cli.check_node() is None


def test_cdk_command_prefers_path_cdk_then_npx(monkeypatch):
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: "/opt/bin/cdk" if name == "cdk" else None)
    assert provider_cli.cdk_command() == ["/opt/bin/cdk"]
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: "/opt/bin/npx" if name == "npx" else None)
    assert provider_cli.cdk_command() == ["/opt/bin/npx", "-y", "aws-cdk@2"]
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: None)
    assert provider_cli.cdk_command() == []


# ---------------------------------------------------------------- 接缝：CLI 不该付 aws_cdk 的代价

def test_provider_module_does_not_import_aws_cdk():
    """CLI 经 entry point import 本模块拿 `Provider`；`aws_cdk` 是 jsii 绑定、**import 即起 node 子进程**
    （ADR 0037 决策 6）。故本模块（及其 import 闭环里 CLI 会走到的部分）不得把 aws_cdk 拉进来——
    否则 `gherkai deploy --help` 也要付一次 node 启动。"""
    code = (
        "import sys;"
        "import gherkai_deploy_aws.cli as m;"
        "m.Provider();"
        "print(any(k == 'aws_cdk' or k.startswith('aws_cdk.') for k in sys.modules))"
    )
    assert process_exit([sys.executable, "-c", code]) == WorkerExit(0, "False\n", ""), "cli 模块把 aws_cdk 拉进来了"


def test_help_does_not_pull_boto3_or_the_device_farm_module():
    """`gherkai deploy --help` / `destroy --help` 只需本模块与 flag 面：boto3 与 `gherkai_runtime.devicefarm` 都在函数内延迟导入。

    子进程里往 `sys.modules` 放毒化条目（值为 None 时 import 立即失败），再贴两个 parser、生成帮助文本；同时断言 Device Farm 模块
    没被提前导入。放在子进程里，免得本会话其他测试早已 import 过的模块让断言恒绿。
    """
    code = (
        "import argparse, sys\n"
        "for m in ('boto3', 'botocore'):\n"
        "    sys.modules[m] = None\n"
        "from gherkai_deploy_aws.cli import Provider\n"
        "for prog in ('gherkai deploy', 'gherkai destroy'):\n"
        "    p = argparse.ArgumentParser(prog=prog, conflict_handler='resolve')\n"
        "    Provider().add_arguments(p)\n"
        "    p.format_help()\n"
        "print('gherkai_runtime.devicefarm' in sys.modules)\n"
    )
    assert process_exit([sys.executable, "-c", code]) == WorkerExit(0, "False\n", ""), "帮助路径提前导入了 Device Farm 模块"


def test_tolerates_a_shell_that_declares_neither_command_face_flag(cdk, df, monkeypatch):
    """别的前端（或编程式调用）没有声明 `--allow-vpc-change` 与 `--require-approval` 时照常执行。缺 `--allow-vpc-change` 按没给处理
    （**fail-closed**）：取值不符照拦、不因缺 flag 就放行，不调 cdk。VPC 取值比对放行的部署（第一次部署）走到 cdk：缺
    `--require-approval` 即不带这个选项，交给 cdk 自己决定。"""
    def shell_args() -> argparse.Namespace:
        parser = argparse.ArgumentParser(prog="other-shell")
        Provider().add_arguments(parser)
        args = parser.parse_args(["--vpc", "default", "--region", "us-east-1"])
        args.version, args.provider = VERSION, FRONT_NAME  # 接缝契约里前端必交的两项
        del args.allow_vpc_change, args.require_approval  # 模拟「前端压根没这两个 flag」
        return args

    _stub_backend(monkeypatch, stack_exists=True, stored="vpc-0abc")
    assert call_exit(Provider().deploy, shell_args()) == CallExit(2, "", _vpc_mismatch("gherkai-", "vpc-0abc"))
    assert cdk.calls == [] and df.resolves == []

    _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert call_exit(Provider().deploy, shell_args()) == CallExit(0, "", _created_project("gherkai-"))
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=gherkai-", f"version={VERSION}", "use_default_vpc=true", f"device_farm_project={CREATED_ARN}"])
    assert df.resolves == [{"prefix": "gherkai-", "profile": None, "stored_arn": None}]
    assert typed(cdk.worker_steps) == [_worker_step("gherkai-")]


# ---------------------------------------------------------------- CDK 环境查询缓存（cdk.context.json 跨调用持久化）

class _CdkWritingContext(_Recorder):
    """`subprocess.run` 替身：像真 cdk 做过 from_lookup 那样，在 cwd 写下 `cdk.context.json`；并记下进 cwd 时那文件是否已在。"""

    def __init__(self, content: str = '{"vpc-provider:account=1:region=us-east-1": {"vpcId": "vpc-cached"}}') -> None:
        super().__init__()
        self.content = content
        self.seeded_with: list = []

    def __call__(self, argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        existing = cwd / "cdk.context.json"
        self.seeded_with.append(existing.read_bytes().decode("utf-8") if existing.exists() else None)
        existing.write_text(self.content, encoding="utf-8")
        return super().__call__(argv, **kwargs)


def _cache_env(monkeypatch, tmp_path) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: ["cdk-stub"])
    return provider_cli.context_cache_path("gherkai-")


def test_context_cache_is_saved_after_the_run_and_seeded_into_the_next_fresh_work_dir(monkeypatch, tmp_path):
    """工作目录一次性 → 若每次空着进去，cdk 会对缺失的 lookup 值先用占位 VPC 预合成一遍（触发模板校验 warning、
    多一轮查询）。缓存按 prefix 持久化在用户缓存目录：第一次运行结束存回；第二次进全新工作目录前先放进去。"""
    cache = _cache_env(monkeypatch, tmp_path)
    rec = _CdkWritingContext()
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    assert not cache.exists()
    assert _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1") == Exit(0, "", _no_project_record_hint("gherkai-"))
    assert rec.seeded_with == [None]                      # 首次：无缓存可放
    assert cache.read_bytes().decode("utf-8") == rec.content  # 运行结束存回
    assert _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1") == Exit(0, "", _no_project_record_hint("gherkai-"))
    assert rec.seeded_with == [None, rec.content]         # 第二次：全新工作目录里已被放进缓存


def test_context_cache_survives_a_failed_cdk_run(monkeypatch, tmp_path):
    """cdk 退非零也存回：查到的 lookup 值本身是对的，deploy 因别的原因失败不该让下次重查一遍。"""
    cache = _cache_env(monkeypatch, tmp_path)
    rec = _CdkWritingContext(); rec.returncode = 1
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    assert _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1") == Exit(1, "", _no_project_record_hint("gherkai-"))
    assert cache.read_bytes().decode("utf-8") == rec.content


def test_refresh_context_discards_the_cache_before_running(monkeypatch, tmp_path):
    cache = _cache_env(monkeypatch, tmp_path)
    cache.parent.mkdir(parents=True)
    cache.write_text("stale", encoding="utf-8")
    rec = _CdkWritingContext()
    monkeypatch.setattr(provider_cli.subprocess, "run", rec)
    assert _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1", "--refresh-context") == Exit(0, "", (
        f"{_no_project_record_hint('gherkai-')}"
        f"已丢弃 CDK 环境查询缓存 {tmp_path / 'xdg' / 'gherkai' / 'cdk-context' / 'gherkai-cdk.context.json'}，本次重新查询。\n"))
    assert rec.seeded_with == [None]                      # 旧缓存没被放进工作目录
    assert cache.read_bytes().decode("utf-8") == rec.content               # 新查到的存回


def test_context_cache_is_per_prefix(monkeypatch, tmp_path):
    _cache_env(monkeypatch, tmp_path)
    assert provider_cli.context_cache_path("a-") == tmp_path / "xdg" / "gherkai" / "cdk-context" / "a-cdk.context.json"
    assert provider_cli.context_cache_path("b-") == tmp_path / "xdg" / "gherkai" / "cdk-context" / "b-cdk.context.json"


# ---------------------------------------------------------------- destroy --yes（非交互销毁）

def _parse_destroy(*argv: str) -> argparse.Namespace:
    # 前端在 destroy parser 上**只**贴 provider 选择那一个 flag：`--allow-vpc-change` / `--allow-data-version-change` /
    # `--require-approval` 的中立版只在 deploy 上（见 `_parse` 与 cli 模块头「两层声明」），故这里不能手工补——补了就掩盖
    # 「destroy 侧根本没有这三个选项」这条接线事实。
    parser = argparse.ArgumentParser(prog="gherkai destroy", conflict_handler="resolve")
    Provider().add_arguments(parser)
    args = parser.parse_args(argv)
    args.version = VERSION
    return args


def test_destroy_yes_passes_force_to_cdk_and_is_off_by_default(cdk):
    """cdk destroy 在非 TTY 下拒绝无确认的销毁（实际运行撞到）；`--yes` 等同于 `--force`，不给则让 cdk 自己问。"""
    context = ["prefix=gherkai-", f"version={VERSION}", "use_default_vpc=true", "device_farm_project=pending"]
    assert _run("destroy", "--vpc", "default", "--region", "us-east-1") == Exit(0, "", "")
    assert _argv(cdk) == _first_cdk_argv(cdk, "destroy", context)
    cdk.calls.clear()
    assert _run("destroy", "--vpc", "default", "--region", "us-east-1", "--yes") == Exit(0, "", "")
    assert _argv(cdk) == _first_cdk_argv(cdk, "destroy", context, "--force")


def test_yes_is_destroy_only():
    deploy = argparse.ArgumentParser(prog="gherkai deploy", conflict_handler="resolve")
    Provider().add_arguments(deploy)
    assert "--yes" not in {o for a in deploy._actions for o in a.option_strings}


_ENGINE_ABSENT = "docker 未安装或 daemon 未起"   # 替身探活报不可用时的那一句
_CREATED_PROJECT = f"已在 Device Farm（us-west-2）建立项目 vfy-devices：{CREATED_ARN}"


def _dv_table(run_record_format, worker_protocol, backend_interface) -> Table:
    """数据版本表的内容：三行的后端一格依次是这三个值（后端没有值时是那一格的写法），本次一格是本命令行工具的三个号——run 记录格式
    版本 2、worker 协议版本 2、云端后端接口版本 1（写出的字面量，不取自被测的常量）。"""
    return Table(["数据版本", "后端", "本次"], [["run 记录格式版本", str(run_record_format), "2"],
                                          ["worker 协议版本", str(worker_protocol), "2"],
                                          ["云端后端接口版本", str(backend_interface), "1"]])


def _dv_check(table: Table, *after: str, different: bool = True, backend: str = "后端记下的发行版本：1.5.2",
              cli: str = f"gherkai {VERSION}") -> list:
    """数据版本检查那部分输出经 `parse_output` 读出的各段：表头一行、数据版本表与表后的各句 `after`。`different` 为假时表头只作表的
    标题（后端没有记下或读不懂数据版本）；`backend` 是表头里后端一侧的发行版本，`cli` 是本次一侧的。"""
    lead = "后端记下的数据版本与本次的不同" if different else "后端与本次的数据版本"
    return [f"{lead}（{backend}，本次是 {cli}）：", table, *after]


@pytest.mark.parametrize("data_versions, check", [
    pytest.param("first-deploy", [], id="first-deploy"),
    pytest.param(_dv_json(**{names.RUN_RECORD_FORMAT_FIELD: _LOCAL_DV[names.RUN_RECORD_FORMAT_FIELD] + 1}),
                 _dv_check(_dv_table(3, 2, 1), "后端里读到 0 个未结束的 run。"), id="protocol-unchanged"),
])
def test_engine_unavailable_only_warns_when_the_protocol_version_does_not_change(cdk, df, monkeypatch, data_versions, check):
    """第一次部署、或已有后端的 worker 协议版本这次不变（这里只有记录格式版本要变、读到 0 个未结束的 run）：容器引擎不可用只警告，
    照常找回或建立项目、调 cdk、执行后三步（ADR 0038「容器引擎口子」）。警告只陈述事实，不给重新执行的命令、不预告重新执行的结果：
    数据版本检查之后的输出与写出的样例逐字相等。不拉基础镜像。"""
    if data_versions == "first-deploy":
        _stub_backend(monkeypatch, stack_exists=False, stored=None)
    else:
        _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=data_versions, stamp="1.5.2",
                      ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    cdk.engine.probe_error = _ENGINE_ABSENT
    got = _deploy()
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *check, f"警告：{_ENGINE_ABSENT}", "     stack 照常部署；部署之后同步基础镜像要用容器引擎。", _CREATED_PROJECT])
    assert cdk.engine.calls == [("probe",)]
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]
    assert df.resolves == [{"prefix": "vfy-", "profile": None, "stored_arn": None}]


# （本机发行版本，表头里本次一侧的写法，交给 stack 与镜像步骤的版本）
@pytest.mark.parametrize("version, shown, stamped", [
    ("1.4.0.dev3+g0123abc", "gherkai 1.4.0.dev3+g0123abc", "1.4.0.dev3+g0123abc"), (None, "gherkai 未知", "unknown"),
], ids=["dev", "unknown"])
@pytest.mark.parametrize("data_versions", [None, _dv_json(**{names.WORKER_PROTOCOL_FIELD: _LOCAL_DV[names.WORKER_PROTOCOL_FIELD] + 1})],
                         ids=["first-deploy", "protocol-changes"])
def test_non_pure_release_versions_never_touch_the_container_engine_before_cdk(cdk, df, monkeypatch, version, shown, stamped,
                                                                              data_versions):
    """非纯发行版本（dev/post/本地段）与取不到的版本不同步基础镜像（ADR 0038「`gherkai deploy` 的 worker 镜像四步」第 2 步跳过
    本步），cdk 之前不探活、不拉、不警告，协议版本要变时也不核基础镜像同步的前提：照常部署。取不到发行版本时按非纯发行版本处理。"""
    if data_versions is None:
        _stub_backend(monkeypatch, stack_exists=False, stored=None)
        check = []
    else:
        _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=data_versions, stamp="1.5.2",
                      ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
        check = _dv_check(_dv_table(2, 3, 1), "后端里读到 0 个未结束的 run。", cli=shown)
    cdk.engine.probe_error = _ENGINE_ABSENT
    got = _run("deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-", release=version)
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [*check, _CREATED_PROJECT])
    assert cdk.engine.calls == []
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", [
        "prefix=vfy-", f"version={stamped}", "use_default_vpc=true", f"device_farm_project={CREATED_ARN}"])
    assert typed(cdk.worker_steps) == [_worker_step("vfy-", version=stamped)]


def test_provider_doctor_reports_toolchain(monkeypatch):
    """`gherkai doctor` 的 provider 段（ADR 0041 决策四）：node、cdk、容器引擎三项均为可选（required=False）；全部只读，不访问 AWS。"""
    from types import SimpleNamespace

    from gherkai_deploy_aws import container as container_mod

    class _Engine:
        name = "docker"
        def probe(self):
            return None

    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: ["cdk-stub"])
    # node 一项的说明带 PATH 上查到的 node：查找固定在这里，不随执行测试的机器装在哪里而变
    monkeypatch.setattr(provider_cli.shutil, "which", lambda name: f"/opt/bin/{name}")
    monkeypatch.setattr(container_mod, "resolve_container_engine", lambda requested=None: _Engine())
    # provider 段是部署能力清单：三项都 required=False（doctor 不知道这台机器要不要部署；硬拦在 gherkai deploy 自身）
    assert typed(outcome(Provider().doctor, SimpleNamespace())) == [
        {"name": "node", "ok": True, "required": False, "detail": "node /opt/bin/node"},
        {"name": "cdk", "ok": True, "required": False, "detail": "cdk-stub"},
        {"name": "container-engine", "ok": True, "required": False, "detail": "docker 可用（同步基础镜像 / push-worker 用）"}]

    monkeypatch.setattr(provider_cli, "check_node", lambda: "找不到 node：需要 Node ≥ 22")
    monkeypatch.setattr(provider_cli, "cdk_command", lambda: [])
    assert typed(outcome(Provider().doctor, SimpleNamespace())) == [
        {"name": "node", "ok": False, "required": False, "detail": "找不到 node：需要 Node ≥ 22"},
        {"name": "cdk", "ok": False, "required": False, "detail": "找不到 cdk 也找不到 npx：装 Node（自带 npx）或 npm i -g aws-cdk"},
        {"name": "container-engine", "ok": True, "required": False, "detail": "docker 可用（同步基础镜像 / push-worker 用）"}]


# ---------------------------------------------------------------- 数据版本检查（ADR 0037 决策 7「`deploy` 入口的检查」）

_RF, _WP, _BI = names.RUN_RECORD_FORMAT_FIELD, names.WORKER_PROTOCOL_FIELD, names.BACKEND_INTERFACE_FIELD
_HOLD = "本次没有改动账户。要继续部署，带 --allow-data-version-change 再执行。"   # 入口检查默认不继续时的结尾
_UNCOUNTED = "无法确认后端里有几个未结束的 run。"
# deploy 在 stack 已在、VPC 取值相同的后端上依次发出的读（`_stub_backend` 的替身记下的调用）：读 stack、VPC 取值、数据版本参数与版本戳，
# 再核索引并逐页计数
_STACK_READ = ("describe_stacks", "BackendStack-vfy")
_VPC_READ = ("get_parameter", "vpc")
_DV_READ = ("get_parameter", "data-versions")
_STAMP_READ = ("get_parameter", "version")
_TABLE_READ = ("describe_table", "vfy-runs")
_CHECK_READS = [_STACK_READ, _VPC_READ, _DV_READ, _STAMP_READ]
_DIFF_READS = [_STACK_READ, _DV_READ, _STAMP_READ]   # deploy --diff 不做 VPC 取值比对，不读 VPC 取值


def _count_query(start: str | None = None) -> tuple:
    """数未结束的 run 的一页 Query：状态分组索引里 `live` 分组的计数，不加过滤；`start` 给出时从替身上一页给的 LastEvaluatedKey 接着读。"""
    query = {"TableName": "vfy-runs", "IndexName": "status_group-run_id-index", "Select": "COUNT",
             "KeyConditionExpression": "#g = :g", "ExpressionAttributeNames": {"#g": "status_group"},
             "ExpressionAttributeValues": {":g": {"S": "live"}}}
    return ("query", query if start is None else {**query, "ExclusiveStartKey": {"run_id": {"S": start}}})


def _heading_lines(engine: str) -> list[str]:
    """拉一个引擎的基础镜像之前的那一行标题经 `parse_output` 读出的两行（标题前面空一行）。"""
    return ["", f"== 核对基础镜像 {engine}：{_base_ref(engine)} =="]


_BOTH_HEADINGS = [*_heading_lines("novaact"), *_heading_lines("midscene")]   # 两个引擎的基础镜像都拉到并核过时的输出


def _deploy_with(monkeypatch, cdk, df, *extra, data_versions=_dv_json(**{_RF: _bumped(_RF)}), stamp="1.5.2",
                 ddb: _Ddb | None = None) -> tuple[Exit, list]:
    """stack 已在、VPC 取值相同的后端上执行一次 deploy：返回 (整份出口, 调用记录)。调用记录里另按先后记下 Device Farm 的找回或建立与
    cdk 的调用（`devicefarm`、`("cdk",)`）。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=data_versions, stamp=stamp, ddb=ddb)
    df.events = calls

    def _cdk_run(argv, **kw):
        calls.append(("cdk",))
        return cdk(argv, **kw)

    monkeypatch.setattr(provider_cli.subprocess, "run", _cdk_run)
    return _deploy(*extra), calls


def _assert_untouched(cdk, df) -> None:
    """没有改动账户的另一半（AWS 一侧由各用例整份比对只读的调用记录）：没有找回或建立 Device Farm 项目，没有调 cdk，也没有执行 worker
    镜像步骤。"""
    assert (df.resolves, cdk.calls, cdk.worker_steps) == ([], [], [])


def test_first_deploy_and_its_diff_read_no_data_versions_and_print_nothing_about_them(cdk, df, monkeypatch):
    """stack 不在即第一次部署：deploy 与 --diff 都只读一次 stack，不读数据版本参数、不数 run、不输出这一项，照常调 cdk。"""
    calls = _stub_backend(monkeypatch, stack_exists=False, stored=None)
    assert _deploy() == Exit(0, "", _created_project("vfy-"))
    assert calls == [_STACK_READ]
    assert _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-") == Exit(
        0, "", _no_project_record_hint("vfy-"))
    assert calls == [_STACK_READ] * 2
    # 两次各在自己新建的工作目录里调用 cdk
    assert [call["argv"] for call in cdk.calls] == [_cdk_argv("deploy", cdk.calls[0]["cwd"], _vfy_context(CREATED_ARN)),
                                                    _cdk_argv("diff", cdk.calls[1]["cwd"], _vfy_context(PENDING))]


def test_the_check_runs_after_the_vpc_guard_and_before_the_project_and_cdk(cdk, df, monkeypatch):
    """先后：读 stack → VPC 取值比对 → 读数据版本参数、另读版本戳、核索引并计数 → 找回或建立 Device Farm 项目 → cdk。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(3, 2, 1), "后端里读到 0 个未结束的 run。"), _CREATED_PROJECT])
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query(), "devicefarm", ("cdk",)]


def test_the_vpc_guard_blocking_first_reads_no_data_versions(cdk, df, monkeypatch):
    """VPC 取值三态拦下的部署不读数据版本参数：检查排在三态之后。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="vpc-0abc", data_versions=_dv_json(**{_RF: _bumped(_RF)}))
    assert _deploy() == Exit(2, "", _vpc_mismatch("vfy-", "vpc-0abc"))
    assert calls == [_STACK_READ, _VPC_READ]
    assert cdk.calls == [] and df.resolves == []


def test_reading_the_stack_fails_exits_2_before_any_other_read(cdk, df, monkeypatch):
    """读 stack 失败（权限、凭证、网络）以退出码 2 结束：VPC 取值与数据版本都不读、不调 cdk，说明自己点名 DescribeStacks 权限（注入的
    错误文字不含动作名，看到的不是回显的原错误）。建读 stack 的句柄时就失败；句柄取的是这次命令的区域与 profile。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default")

    def denied(**kw):
        calls.append(("cloudformation", kw))
        raise _ClientError("AccessDenied", "User is not authorized")

    monkeypatch.setattr(provider_cli, "_make_cfn_client", denied)
    for run in (_deploy, lambda: _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-")):
        assert run() == Exit(2, "", "读不到后端 stack BackendStack-vfy：An error occurred (AccessDenied): User is not authorized\n"
                                    "需要 cloudformation:DescribeStacks 权限，以及可用的凭证与 region。\n")
    assert (calls, cdk.calls, df.reads, df.resolves) == ([("cloudformation", {"region": "us-east-1", "profile": None})] * 2, [], [], [])


class _FailingCfn:
    """CloudFormation 替身：`describe_stacks` 记进 `calls` 之后抛出给定的异常。"""

    def __init__(self, error: Exception, calls: list) -> None:
        self._error, self.calls = error, calls

    def describe_stacks(self, StackName):  # noqa: N803（boto3 参数名）
        self.calls.append(("describe_stacks", StackName))
        raise self._error


def _stack_read_failures():
    """读 stack 失败的几种错误（真的 botocore 异常）、它在说明里的原话与有没有那句处置提示：认得出是凭证、权限或网络一类的给提示，其余
    只照录原话。"""
    from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError, ReadTimeoutError

    def client_error(code: str, message: str) -> ClientError:
        return ClientError({"Error": {"Code": code, "Message": message}}, "DescribeStacks")

    endpoint = "https://cloudformation.us-east-1.amazonaws.com/"
    return [
        # 参数校验一类：错误码与「不存在」相同、文案里没有 does not exist，不说成缺权限或凭证
        pytest.param(client_error("ValidationError", "1 validation error detected: value at 'stackName' failed"), False,
                     "An error occurred (ValidationError) when calling the DescribeStacks operation: 1 validation error detected: "
                     "value at 'stackName' failed", id="validation"),
        pytest.param(client_error("Throttling", "Rate exceeded"), False,
                     "An error occurred (Throttling) when calling the DescribeStacks operation: Rate exceeded", id="throttling"),
        pytest.param(EndpointConnectionError(endpoint_url=endpoint), True,
                     f'Could not connect to the endpoint URL: "{endpoint}"', id="endpoint-connection"),
        pytest.param(ReadTimeoutError(endpoint_url=endpoint), True,
                     f'Read timeout on endpoint URL: "{endpoint}"', id="read-timeout"),
        pytest.param(client_error("ExpiredToken", "The security token included in the request is expired"), True,
                     "An error occurred (ExpiredToken) when calling the DescribeStacks operation: The security token included in the "
                     "request is expired", id="expired-token"),
        pytest.param(client_error("AccessDenied", "User is not authorized to perform: cloudformation:DescribeStacks"), True,
                     "An error occurred (AccessDenied) when calling the DescribeStacks operation: User is not authorized to perform: "
                     "cloudformation:DescribeStacks", id="access-denied"),
        pytest.param(NoCredentialsError(), True, "Unable to locate credentials", id="no-credentials"),
    ]


@pytest.mark.parametrize("verb", [pytest.param([], id="deploy"), pytest.param(["--diff"], id="diff")])
@pytest.mark.parametrize("error, remedy, said", _stack_read_failures())
def test_reading_the_stack_gives_the_remedy_only_for_credential_permission_or_network_errors(cdk, df, monkeypatch, verb, error,
                                                                                           remedy, said):
    """deploy 与 --diff 开头读 stack 失败：以退出码 2 结束，说明点名读的是哪个 stack、照录原话；只有认得出是凭证、权限或网络一类的错误
    （过期的令牌、没有权限、没有凭证、连不上端点、读超时）另给「需要 DescribeStacks 权限，以及可用的凭证与 region」那一句，参数校验与限流
    一类只照录原话，不猜原因、不给建议。两条命令给同一句；读 stack 的句柄取的是这次命令的区域与 profile，只读这一次，VPC 取值与数据版本
    都不读、不找回或建立项目、不调 cdk。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default")

    def _open(**kw):
        calls.append(("cloudformation", kw))
        return _FailingCfn(error, calls)

    monkeypatch.setattr(provider_cli, "_make_cfn_client", _open)
    tail = "\n需要 cloudformation:DescribeStacks 权限，以及可用的凭证与 region。" if remedy else ""
    assert _run("deploy", *verb, "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-") == Exit(
        2, "", f"读不到后端 stack BackendStack-vfy：{said}{tail}\n")
    assert (calls, cdk.calls, df.reads, df.resolves) == (
        [("cloudformation", {"region": "us-east-1", "profile": None}), _STACK_READ], [], [], [])


def test_network_error_names_exist_in_botocore_and_cover_its_connection_failures():
    """读 stack 失败时按 MRO 类名认网络一类：两族基类名都是 botocore 里真实存在的异常类，连不上端点、连接超时、SSL、代理连不上、读超时与
    连接被关闭都在这两族里（防 botocore 改名或改类层次之后静默失效）。"""
    import botocore.exceptions as be

    assert {n for n in provider_cli._NETWORK_ERROR_NAMES if not hasattr(be, n)} == set()
    families = {name: {c.__name__ for c in getattr(be, name).__mro__} & provider_cli._NETWORK_ERROR_NAMES
                for name in ("EndpointConnectionError", "ConnectTimeoutError", "SSLError", "ProxyConnectionError",
                             "ReadTimeoutError", "ConnectionClosedError")}
    assert families == {"EndpointConnectionError": {"ConnectionError"}, "ConnectTimeoutError": {"ConnectionError"},
                        "SSLError": {"ConnectionError"}, "ProxyConnectionError": {"ConnectionError"},
                        "ReadTimeoutError": {"HTTPClientError"}, "ConnectionClosedError": {"HTTPClientError"}}


def test_reading_the_vpc_spec_fails_exits_2_without_reading_the_data_versions(cdk, df, monkeypatch):
    """stack 在而读 VPC 取值参数失败（权限、凭证、网络）：以退出码 2 结束、不抛 traceback，说明点名参数路径与 ssm:GetParameter 权限；
    不读数据版本参数、不找回或建立项目、不调 cdk。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored=_ClientError("AccessDenied", "User is not authorized"))
    assert _deploy() == Exit(2, "", "读不到后端 VPC 取值（SSM /vfy-backend/vpc）：An error occurred (AccessDenied): User is not authorized\n"
                                    "需要 ssm:GetParameter 权限，以及可用的凭证/region。\n")
    assert calls == [_STACK_READ, _VPC_READ]
    assert cdk.calls == [] and df.resolves == []


def test_differences_with_zero_live_runs_list_the_three_rows_and_deploy(cdk, df, monkeypatch):
    """有不同、接口版本相同、读到 0 个：列出表头、三行（相同的号也列）与「读到 0 个」，照常部署（cdk 与后三步都执行），不带结尾。"""
    got, _ = _deploy_with(monkeypatch, cdk, df, ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(3, 2, 1), "后端里读到 0 个未结束的 run。"), _CREATED_PROJECT])
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]


def test_live_runs_hold_the_deploy_without_touching_the_account(cdk, df, monkeypatch):
    """有不同、读到的未结束 run 多于 0、没带旗标：以退出码 2 结束，输出与 ADR 的样例同构（表头、三行、个数、固定的结尾；表与事实句是
    照常往下的信息，不加「数据版本相同的两方才能一起使用」一类固定话），只发出读的调用，不找回或建立项目、不调 cdk。计数按页累加（两页共
    3 个）。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, ddb=_Ddb(table=_index("ACTIVE"), pages=[2, 1]))
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(3, 2, 1), "后端里读到 3 个未结束的 run。", _HOLD))
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query(), _count_query("page-1")]
    _assert_untouched(cdk, df)


def test_the_flag_lets_live_runs_through_and_the_output_drops_the_closing_sentence(cdk, df, monkeypatch):
    """带 `--allow-data-version-change`：同样列出三行与个数，不带结尾，接着找回或建立项目、调 cdk、执行后三步。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, "--allow-data-version-change", ddb=_Ddb(table=_index("ACTIVE"), pages=[3]))
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(3, 2, 1), "后端里读到 3 个未结束的 run。"), _CREATED_PROJECT])
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query(), "devicefarm", ("cdk",)]
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]


def test_a_shell_without_the_flag_is_treated_as_not_giving_it(cdk, df, monkeypatch):
    """别的前端没有声明 `--allow-data-version-change` 时按没给处理（fail-closed）：读到未结束的 run 即拦下。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_dv_json(**{_RF: _bumped(_RF)}),
                          ddb=_Ddb(table=_index("ACTIVE"), pages=[1]))
    args = _parse("--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-")
    del args.allow_data_version_change
    got = call_exit(Provider().deploy, args)
    assert (got.value, got.out, parse_output(got.err)) == (2, "", _dv_check(
        _dv_table(3, 2, 1), "后端里读到 1 个未结束的 run。", _HOLD, backend="后端没有记下发行版本"))
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query()]
    _assert_untouched(cdk, df)


def test_the_count_queries_the_live_group_of_the_status_group_index_and_follows_every_page(cdk, df, monkeypatch):
    """计数先以 DescribeTable 核索引，再对状态分组索引的 `live` 分组做 `Select=COUNT` 的 Query，按 LastEvaluatedKey 翻页读完、不加过滤，
    表名由前缀推出；三页共 6 个。"""
    ddb = _Ddb(table=_index("UPDATING"), pages=[4, 0, 2])   # UPDATING 与 list-runs 同样放行
    got, calls = _deploy_with(monkeypatch, cdk, df, ddb=ddb)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(3, 2, 1), "后端里读到 6 个未结束的 run。", _HOLD))
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query(), _count_query("page-2"), _count_query("page-1")]


@pytest.mark.parametrize("verb", ("deploy", "diff"))
def test_the_check_opens_every_client_in_the_region_and_profile_of_the_resolved_target(cdk, df, monkeypatch, verb):
    """读 stack、读参数与数未结束的 run 的句柄都按解析出的目标取区域与 profile，带 `--region` 与 `--profile` 时就是这两个值：计数的
    句柄若取了缺省的凭证或区域，数的就是别处的同名表，读到的个数与这个后端无关。"""
    opened: list = []
    _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_dv_json(**{_RF: _bumped(_RF)}),
                  stamp="1.5.2", ddb=_Ddb(table=_index("ACTIVE"), pages=[0]), opened=opened)
    got = _run("deploy", *(["--diff"] if verb == "diff" else []),
               "--vpc", "default", "--region", "eu-west-1", "--profile", "acme", "--prefix", "vfy-")
    after = _CREATED_PROJECT if verb == "deploy" else _no_project_record_hint("vfy-").removesuffix("\n")
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(3, 2, 1), "后端里读到 0 个未结束的 run。"), after])
    assert opened == [(service, {"region": "eu-west-1", "profile": "acme"})
                      for service in (["cloudformation", "ssm", "ssm", "dynamodb", "ssm"] if verb == "deploy"
                                      else ["cloudformation", "ssm", "dynamodb", "ssm"])]


_UNCOUNTABLE = [
    pytest.param(None, "运行状态表 vfy-runs 不存在，", id="table-missing"),
    pytest.param(_index("ACTIVE", name="other-index"), "运行状态表 vfy-runs 上没有索引 status_group-run_id-index，", id="index-missing"),
    pytest.param({"TableName": "t"}, "运行状态表 vfy-runs 上没有索引 status_group-run_id-index，", id="no-index-list"),
    pytest.param(_index("DELETING"), "运行状态表 vfy-runs 上的索引 status_group-run_id-index 正在删除，", id="deleting"),
]


@pytest.mark.parametrize("table, reason", _UNCOUNTABLE)
def test_three_confirmed_backend_shapes_are_uncountable_and_the_flag_lets_them_through(cdk, df, monkeypatch, table, reason):
    """核索引的结果里数不出的只有三种：表不存在、表在而状态分组索引不存在（表上另一个 ACTIVE 的索引顶替不了它）、索引正在删除。
    说明写出所见的事实与无法确认，默认不继续（退出码 2、固定的结尾、只读）；带旗标即部署。不发计数的 Query。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, ddb=_Ddb(table=table))
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(3, 2, 1), f"{reason}{_UNCOUNTED}", _HOLD))
    assert calls == [*_CHECK_READS, _TABLE_READ]
    _assert_untouched(cdk, df)

    got, calls = _deploy_with(monkeypatch, cdk, df, "--allow-data-version-change", ddb=_Ddb(table=table))
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(3, 2, 1), f"{reason}{_UNCOUNTED}"), _CREATED_PROJECT])
    assert calls == [*_CHECK_READS, _TABLE_READ, "devicefarm", ("cdk",)]
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]


_COUNT_FAILURES = [
    pytest.param(_Ddb(table=_index("CREATING")),
                 "运行状态表 vfy-runs 上的索引 status_group-run_id-index 正在建立（状态 CREATING），现在数不了未结束的 run。"
                 "请等它就绪之后再执行。", [_TABLE_READ], id="creating"),
    pytest.param(_Ddb(table=_index("ARCHIVING")),
                 "运行状态表 vfy-runs 上的索引 status_group-run_id-index 的状态是 ARCHIVING，不是可以查询的状态，没有数未结束的 run。",
                 [_TABLE_READ], id="unknown-status"),
    pytest.param(_Ddb(table=_index(None)),
                 "运行状态表 vfy-runs 上的索引 status_group-run_id-index 没有给出状态，没有数未结束的 run。", [_TABLE_READ], id="no-status"),
    pytest.param(_Ddb(table=_botocore_error("AccessDeniedException", "DescribeTable")),
                 "读取运行状态表 vfy-runs（数未结束的 run）失败：An error occurred (AccessDeniedException) when calling the DescribeTable "
                 "operation: AccessDeniedException message。请核对凭证、权限与区域后重新执行。", [_TABLE_READ], id="describe-denied"),
    pytest.param(_Ddb(table=_index("ACTIVE"), pages=[1, _botocore_error("ThrottlingException", "Query")]),
                 "读取运行状态表 vfy-runs（数未结束的 run）失败：An error occurred (ThrottlingException) when calling the Query "
                 "operation: ThrottlingException message。请核对凭证、权限与区域后重新执行。",
                 [_TABLE_READ, _count_query(), _count_query("page-1")], id="query-throttled"),
]


@pytest.mark.parametrize("ddb, said, reads", _COUNT_FAILURES)
@pytest.mark.parametrize("flag", [(), ("--allow-data-version-change",)], ids=["no-flag", "flag"])
def test_count_failures_exit_2_with_or_without_the_flag(cdk, df, monkeypatch, ddb, said, reads, flag):
    """计数失败：索引正在建立（写出状态、请等它就绪之后再执行）、状态认不出、没有给出状态、DescribeTable 或 Query 出错。三行照样列出，
    以退出码 2 结束，带不带旗标都一样，不给默认不继续的结尾、不说无法确认，末句陈述没有改动账户；只读。"""
    import copy

    got, calls = _deploy_with(monkeypatch, cdk, df, *flag, ddb=copy.deepcopy(ddb))
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(3, 2, 1), said, "本次没有改动账户。"))
    assert calls == [*_CHECK_READS, *reads]
    _assert_untouched(cdk, df)


_EXTRA_KEY = json.dumps({**_LOCAL_DV, "extra": 1})   # 多出一个键的数据版本参数
_NO_VALUE = [
    pytest.param(None, "未记下", "这个后端没有记下数据版本。", id="not-recorded"),
    pytest.param("not json", "读不懂", "这个后端记下的数据版本读不懂：not json", id="unreadable"),
    pytest.param(_EXTRA_KEY, "读不懂", f"这个后端记下的数据版本读不懂：{_EXTRA_KEY}", id="unreadable-key-set"),
]


@pytest.mark.parametrize("value, cell, sentence", _NO_VALUE)
def test_backend_without_values_is_uncountable_without_reading_the_runs_table(cdk, df, monkeypatch, value, cell, sentence):
    """后端没有记下数据版本或读不懂：表头只作表的标题、不说后端记下的与本次的不同，三行的后端一格写「未记下」或「读不懂」，随后那一句
    （读不懂的带原值），记为数不出、不读 runs 表（数未结束的 run 的句柄一建即失败），默认不继续；带旗标即部署（后端一侧没有协议版本，
    这次部署要写下它，cdk 之前核过两个引擎的基础镜像）。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, data_versions=value)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(
        _dv_table(cell, cell, cell), sentence, _UNCOUNTED, _HOLD, different=False))
    assert calls == _CHECK_READS
    _assert_untouched(cdk, df)
    got, _ = _deploy_with(monkeypatch, cdk, df, "--allow-data-version-change", data_versions=value)
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(cell, cell, cell), sentence, _UNCOUNTED, different=False), *_BOTH_HEADINGS, _CREATED_PROJECT])
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]


def test_an_interface_version_change_is_uncountable_without_reading_the_runs_table(cdk, df, monkeypatch):
    """接口版本也要变：本次不认识后端表的形态，不去读它，记为数不出，默认不继续；三行里接口版本一行两边的值不同。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, data_versions=_dv_json(**{_BI: _bumped(_BI)}))
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(2, 2, 2), _UNCOUNTED, _HOLD))
    assert calls == _CHECK_READS
    _assert_untouched(cdk, df)


@pytest.mark.parametrize("flag", [(), ("--allow-data-version-change",)], ids=["no-flag", "flag"])
def test_reading_the_data_versions_fails_exits_2_with_or_without_the_flag(cdk, df, monkeypatch, flag):
    """读数据版本参数本身失败（凭证、权限、网络）：以退出码 2 结束、旗标不起作用，说明点名参数与区域、带原错误，末句陈述没有改动账户；
    不另读版本戳、不数 run、不输出表。"""
    got, calls = _deploy_with(monkeypatch, cdk, df, *flag, data_versions=_botocore_error("AccessDeniedException"))
    assert got == Exit(2, "", (
        "在区域 us-east-1 读取 /vfy-backend/data-versions（这个后端记下的数据版本）失败：An error occurred (AccessDeniedException) when "
        "calling the GetParameter operation: AccessDeniedException message。请核对前缀、凭证、权限与区域后重新执行。\n"
        "本次没有改动账户。\n"))
    assert calls == [_STACK_READ, _VPC_READ, _DV_READ]
    _assert_untouched(cdk, df)


@pytest.mark.parametrize("stamp, backend", [
    ("1.5.2", "后端记下的发行版本：1.5.2"),
    (names.UNKNOWN_RELEASE_VERSION, "后端记下的发行版本：未知"),
    (None, "后端没有记下发行版本"),
    (_botocore_error("ThrottlingException"),
     "未能读取后端记下的发行版本：An error occurred (ThrottlingException) when calling the GetParameter operation: ThrottlingException "
     "message"),
], ids=["recorded", "unknown", "not-recorded", "read-failed"])
# 纯发行版本在协议版本要变时核两个引擎的基础镜像（核过即放行），取不到发行版本时不核
@pytest.mark.parametrize("version, shown, synced", [(VERSION, f"gherkai {VERSION}", _BOTH_HEADINGS), (None, "gherkai 未知", [])],
                         ids=["cli", "cli-unknown"])
def test_the_header_states_both_release_versions_and_the_conclusion_does_not_follow_them(cdk, df, monkeypatch, stamp, backend,
                                                                                       version, shown, synced):
    """表头写两边的发行版本：版本戳的三种读取结果各写各的（读取出错带原错误），本次一侧取不到写「未知」；结论与退出码不随它们变
    （这里读到 0 个，照常部署）。版本戳只读一次。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_dv_json(**{_WP: _bumped(_WP)}),
                          stamp=stamp, ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    got = _run("deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-", release=version)
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [
        *_dv_check(_dv_table(2, 3, 1), "后端里读到 0 个未结束的 run。", backend=backend, cli=shown), *synced, _CREATED_PROJECT])
    assert calls == [*_CHECK_READS, _TABLE_READ, _count_query()]


def _diff_with(monkeypatch, cdk, df, *, data_versions=_dv_json(**{_RF: _bumped(_RF)}), ddb=None, returncode=0):
    """stack 已在的后端上执行一次 deploy --diff：返回 (整份出口, 调用记录)。调用记录里另按先后记下读项目记录与 cdk。"""
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=data_versions, stamp="1.5.2", ddb=ddb)
    read = devicefarm.read_project_arn
    monkeypatch.setattr(devicefarm, "read_project_arn", lambda ssm, prefix: (calls.append("project"), read(ssm, prefix))[1])
    cdk.returncode = returncode

    def _cdk_run(argv, **kw):
        calls.append(("cdk",))
        return cdk(argv, **kw)

    monkeypatch.setattr(provider_cli.subprocess, "run", _cdk_run)
    return _run("deploy", "--diff", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-"), calls


@pytest.mark.parametrize("ddb, data_versions, check, reads", [
    pytest.param(_Ddb(table=_index("ACTIVE"), pages=[3]), _dv_json(**{_RF: _bumped(_RF)}),
                 _dv_check(_dv_table(3, 2, 1), "后端里读到 3 个未结束的 run。"), [_TABLE_READ, _count_query()], id="live-runs"),
    pytest.param(None, None, _dv_check(_dv_table("未记下", "未记下", "未记下"), "这个后端没有记下数据版本。", _UNCOUNTED, different=False),
                 [], id="not-recorded"),
    pytest.param(_Ddb(table=_index("DELETING")), _dv_json(**{_RF: _bumped(_RF)}),
                 _dv_check(_dv_table(3, 2, 1), f"运行状态表 vfy-runs 上的索引 status_group-run_id-index 正在删除，{_UNCOUNTED}"),
                 [_TABLE_READ], id="index-deleting"),
])
@pytest.mark.parametrize("returncode", [0, 7])
def test_diff_shows_the_same_rows_and_facts_without_the_closing_sentence_and_exits_as_cdk_diff(
        cdk, df, monkeypatch, ddb, data_versions, check, reads, returncode):
    """deploy --diff 做与 deploy 相同的读取与计数，把三行与事实句作为信息输出，不带结尾、不拦、不要旗标，也不说没有改动账户，退出码按
    cdk diff；读取排在项目记录与 cdk 之前，不找回或建立项目。"""
    import copy

    got, calls = _diff_with(monkeypatch, cdk, df, data_versions=data_versions, ddb=copy.deepcopy(ddb), returncode=returncode)
    assert (got.code, got.out, parse_output(got.err)) == (returncode, "", [
        *check, _no_project_record_hint("vfy-").removesuffix("\n")])
    assert calls == [*_DIFF_READS, *reads, "project", ("cdk",)]
    assert _argv(cdk) == _first_cdk_argv(cdk, "diff", _vfy_context(PENDING)) and df.resolves == []


@pytest.mark.parametrize("data_versions, ddb, said, reads", [
    pytest.param(_botocore_error("AccessDeniedException"), None,
                 ["在区域 us-east-1 读取 /vfy-backend/data-versions（这个后端记下的数据版本）失败：An error occurred (AccessDeniedException) "
                  "when calling the GetParameter operation: AccessDeniedException message。请核对前缀、凭证、权限与区域后重新执行。"],
                 [_STACK_READ, _DV_READ], id="read-failed"),
    pytest.param(_dv_json(**{_RF: _bumped(_RF)}), _Ddb(table=_index("CREATING")),
                 _dv_check(_dv_table(3, 2, 1), "运行状态表 vfy-runs 上的索引 status_group-run_id-index 正在建立（状态 CREATING），现在数不了"
                                               "未结束的 run。请等它就绪之后再执行。"),
                 [*_DIFF_READS, _TABLE_READ], id="creating"),
    # 替身的 Query 抛出的错误带的操作名是构造它时给的缺省值
    pytest.param(_dv_json(**{_RF: _bumped(_RF)}), _Ddb(table=_index("ACTIVE"), pages=[_botocore_error("ThrottlingException")]),
                 _dv_check(_dv_table(3, 2, 1), "读取运行状态表 vfy-runs（数未结束的 run）失败：An error occurred (ThrottlingException) when "
                                               "calling the GetParameter operation: ThrottlingException message。请核对凭证、权限与区域后重新执行。"),
                 [*_DIFF_READS, _TABLE_READ, _count_query()], id="query-failed"),
])
def test_diff_exits_2_before_cdk_when_reading_or_counting_fails(cdk, df, monkeypatch, data_versions, ddb, said, reads):
    """--diff 读数据版本参数失败与计数失败属于调用 cdk 之前的阶段：以退出码 2 结束，不读项目记录、不调 cdk；diff 本来不改动账户，
    说明不补「没有改动账户」那一句，也不给默认不继续的结尾。"""
    import copy

    got, calls = _diff_with(monkeypatch, cdk, df, data_versions=data_versions, ddb=copy.deepcopy(ddb))
    assert (got.code, got.out, parse_output(got.err)) == (2, "", said)
    assert calls == reads
    assert cdk.calls == []


@pytest.mark.parametrize("verb", ("synth", "destroy"))
def test_synth_only_and_destroy_neither_read_the_stack_nor_the_data_versions(cdk, df, verb, tmp_path, monkeypatch):
    """--synth-only 与 destroy 不做这项检查：不读 stack、不读数据版本参数，不输出这一项，照常调 cdk。"""
    monkeypatch.chdir(tmp_path)
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_dv_json(**{_RF: _bumped(_RF)}))
    method, args = _verb_call(verb, "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-")
    assert method(args) == Exit(0, "", "")
    assert calls == []
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, _vfy_context(PENDING),
                                         exported=tmp_path / "exported" if verb == "synth" else None)


def test_the_count_against_a_real_runs_table_shape_counts_only_the_live_group(monkeypatch):
    """计数的请求形态经 botocore 与 moto 核一遍：从命令行入口执行 `gherkai deploy --vpc default --region us-east-1 --prefix vfy-`，后端
    （moto）的 stack 已在、VPC 取值相同、记下的 run 记录格式版本与本次不同、没有记下发行版本。runs 表带状态分组索引（键与投影同
    stack），三个 `live` 分组的 run、两个已结束的 run：读到 3 个，默认不继续；表没有这个索引时归数不出，同样默认不继续。出口整份比对，
    另比整份请求序列（核索引的 DescribeTable，对 `live` 分组计数的 Query）；cdk、容器引擎与 Device Farm 都没有碰。真实表上的读量与
    最终一致的滞后要部署之后核，这里不证。"""
    _production_backend(monkeypatch)
    engine = _FakeEngine()
    rig = DeployRig(release=VERSION, entry_point=FRONT_NAME, container=engine, stacks={"us-east-1": ["BackendStack-vfy"]})
    argv = ["deploy", "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-"]

    def create(ddb, *, with_index: bool) -> None:
        attrs = [{"AttributeName": "run_id", "AttributeType": "S"}, {"AttributeName": "item_type", "AttributeType": "S"}]
        extra = {}
        if with_index:
            attrs.append({"AttributeName": names.STATE_STATUS_GROUP_ATTR, "AttributeType": "S"})
            extra["GlobalSecondaryIndexes"] = [{
                "IndexName": names.RUNS_STATUS_GROUP_GSI,
                "KeySchema": [{"AttributeName": names.STATE_STATUS_GROUP_ATTR, "KeyType": "HASH"},
                              {"AttributeName": "run_id", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": [names.STATE_WORKER_TASK_DEF_ARNS_ATTR]}}]
        ddb.create_table(TableName="vfy-runs", KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"},
                                                          {"AttributeName": "item_type", "KeyType": "RANGE"}],
                         AttributeDefinitions=attrs, BillingMode="PAY_PER_REQUEST", **extra)

    with mock_aws():
        ssm = boto3.client("ssm", region_name="us-east-1")
        ssm.put_parameter(Name="/vfy-backend/vpc", Value="default", Type="String")
        ssm.put_parameter(Name="/vfy-backend/data-versions", Value=_dv_json(**{_RF: _bumped(_RF)}), Type="String")
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        create(ddb, with_index=True)
        for run_id, group in (("r1", "live"), ("r2", "live"), ("r3", "live"), ("r4", "passed"), ("r5", "error")):
            ddb.put_item(TableName="vfy-runs", Item={
                "run_id": {"S": run_id}, "item_type": {"S": names.RUNS_STATE_ITEM},
                names.STATE_STATUS_GROUP_ATTR: {"S": group}})
        requests = aws_requests(monkeypatch)
        counted = rig.run(argv)
        counted_requests = list(requests)
        ddb.delete_table(TableName="vfy-runs")
        create(ddb, with_index=False)
        requests = aws_requests(monkeypatch)   # 第二次执行另起一份记录：不含上面换表的两次请求
        uncounted = rig.run(argv)
        uncounted_requests = list(requests)
    check_reads = [AwsRequest("cloudformation", "DescribeStacks", {"StackName": "BackendStack-vfy"}),
                   AwsRequest("ssm", "GetParameter", {"Name": "/vfy-backend/vpc"}),
                   AwsRequest("ssm", "GetParameter", {"Name": "/vfy-backend/data-versions"}),
                   AwsRequest("ssm", "GetParameter", {"Name": "/vfy-backend/version"}),
                   AwsRequest("dynamodb", "DescribeTable", {"TableName": "vfy-runs"})]
    assert (counted.code, counted.out, parse_output(counted.err)) == (2, "", _dv_check(
        _dv_table(3, 2, 1), "后端里读到 3 个未结束的 run。", _HOLD, backend="后端没有记下发行版本"))
    assert counted_requests == [*check_reads, AwsRequest("dynamodb", "Query", {
        "TableName": "vfy-runs", "IndexName": "status_group-run_id-index", "Select": "COUNT", "KeyConditionExpression": "#g = :g",
        "ExpressionAttributeNames": {"#g": "status_group"}, "ExpressionAttributeValues": {":g": {"S": "live"}}})]
    assert (uncounted.code, uncounted.out, parse_output(uncounted.err)) == (2, "", _dv_check(
        _dv_table(3, 2, 1), "运行状态表 vfy-runs 上没有索引 status_group-run_id-index，无法确认后端里有几个未结束的 run。", _HOLD,
        backend="后端没有记下发行版本"))
    assert uncounted_requests == check_reads
    assert (rig.cdk.calls, engine.calls, rig.engines_built, rig.aws_built, rig.device_farm.calls) == ([], [], ["docker"] * 2, [], [])


# ---------------------------------------------------------------- 基础镜像同步的前提（ADR 0037 决策 7「`deploy` 入口的检查」里
# 「基础镜像同步的前提」一条，ADR 0038「`gherkai deploy` 的 worker 镜像四步」第 2 步）

_WP_BUMPED = _dv_json(**{_WP: _bumped(_WP)})   # 后端记下的 worker 协议版本与本次的不同，另两个号相同
# 前提不成时接在那一项的说明之后的两句（写出样例，不取自被测的常量）：后端记下了协议版本时说改变它；没有记下或读不懂时后端一侧没有值，
# 说写下它
_UNMET = ("这次部署要改变后端的 worker 协议版本，调用 cdk 之前要确认容器引擎可用、两个引擎的基础镜像拉得到并且镜像标注合约定。"
          "本次没有改动账户。")
_UNMET_NO_VALUE = ("这次部署要写下后端的 worker 协议版本，调用 cdk 之前要确认容器引擎可用、两个引擎的基础镜像拉得到并且镜像标注合"
                   "约定。本次没有改动账户。")
_FLAG = "--allow-data-version-change"
# 协议版本要变的三种后端的数据版本检查那部分输出，与检查发出的读
_CHECK_RECORDED = _dv_check(_dv_table(2, 3, 1), "后端里读到 0 个未结束的 run。")
_CHECK_NOT_RECORDED = _dv_check(_dv_table("未记下", "未记下", "未记下"), "这个后端没有记下数据版本。", _UNCOUNTED, different=False)
_CHECK_UNREADABLE = _dv_check(_dv_table("读不懂", "读不懂", "读不懂"), "这个后端记下的数据版本读不懂：not json", _UNCOUNTED, different=False)
_COUNTED_READS = [*_CHECK_READS, _TABLE_READ, _count_query()]
# 协议版本要变的三种后端：（数据版本参数，数据版本检查那部分输出，检查发出的读，放行要不要带旗标，前提不成时的那两句）。后端有值、读到
# 0 个未结束的 run 时不带旗标即放行；没有记下与读不懂时数不出，带旗标才放行
_PROTOCOL_CHANGES = [
    pytest.param(_WP_BUMPED, _CHECK_RECORDED, _COUNTED_READS, (), _UNMET, id="recorded"),
    pytest.param(None, _CHECK_NOT_RECORDED, _CHECK_READS, (_FLAG,), _UNMET_NO_VALUE, id="not-recorded"),
    pytest.param("not json", _CHECK_UNREADABLE, _CHECK_READS, (_FLAG,), _UNMET_NO_VALUE, id="unreadable"),
]


def _pulled(*engines: str) -> list[tuple]:
    """容器引擎替身上依次拉取并读过标注的各引擎的基础镜像（linux/amd64）。"""
    return [op for engine in engines for op in (("pull", _base_ref(engine), "linux/amd64"), ("inspect", _base_ref(engine)))]


def _timeline(engine_calls: list[tuple]) -> list[str]:
    """容器引擎替身的调用记进共用调用记录时的写法：动作与它的第一个参数，以空格连接。"""
    return [" ".join(str(part) for part in call[:2]) for call in engine_calls]


def _deploy_over(monkeypatch, cdk, df, *extra, data_versions=_WP_BUMPED) -> tuple[Exit, list, dict]:
    """stack 已在、VPC 取值相同的后端上执行一次纯发行版本的 deploy：返回 (整份出口, 调用记录, 两个时刻看到的调用记录)。调用记录里按先后
    记下 AWS 读、容器引擎替身的调用（字符串，如 `pull <引用>`）、Device Farm 的找回或建立与 cdk；找回或建立与调用 cdk 那一刻各留一份
    当时的调用记录（键 `devicefarm`、`cdk`），先后在后一步发生的那一刻看。建 ECS、ECR 客户端（`workers.make_aws`）即用例失败。"""
    from gherkai_deploy_aws import workers

    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=data_versions, stamp="1.5.2",
                          ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    cdk.engine.timeline = calls
    seen: dict[str, list] = {}
    resolve = devicefarm.resolve_or_create_project

    def _resolve(*a, **kw):
        seen["devicefarm"] = list(calls)
        calls.append("devicefarm")
        return resolve(*a, **kw)

    def _cdk_run(argv, **kw):
        seen["cdk"] = list(calls)
        calls.append(("cdk",))
        return cdk(argv, **kw)

    def _no_aws(**kw):
        pytest.fail("cdk 之前不该建 ECS、ECR 客户端")

    monkeypatch.setattr(devicefarm, "resolve_or_create_project", _resolve)
    monkeypatch.setattr(provider_cli.subprocess, "run", _cdk_run)
    monkeypatch.setattr(workers, "make_aws", _no_aws)
    return _deploy(*extra), calls, seen


def _assert_engine_only_read(cdk, engine_calls: list[tuple], calls: list, reads: list, df) -> None:
    """没有改动账户：容器引擎替身上恰是 `engine_calls` 这几次调用（探活、拉取与读标注，没有打 tag、登录或推送），整份调用记录只有检查的读
    `reads` 与这几次（SSM 替身只有读方法，写即失败），没有找回或建立 Device Farm 项目、没有调 cdk、没有执行 worker 镜像步骤（ECS 注册
    与 SSM 记录都在那里）。"""
    assert cdk.engine.calls == engine_calls
    assert calls == [*reads, *_timeline(engine_calls)]
    _assert_untouched(cdk, df)


@pytest.mark.parametrize("data_versions, check, reads, flag, unmet", _PROTOCOL_CHANGES)
def test_a_protocol_change_pulls_and_checks_both_base_images_after_the_check_and_before_the_project_and_cdk(
        cdk, df, monkeypatch, data_versions, check, reads, flag, unmet):
    """worker 协议版本要变（含后端没有记下与读不懂）、纯发行版本：数据版本检查放行之后（不带旗标放行或带了旗标），探活，再对两个引擎
    依次拉 GHCR 上这个发行版本的 linux/amd64 基础镜像、对拉下来的引用读标注；都成立才找回或建立 Device Farm 项目、调 cdk、执行后三步。
    先后在后一步发生的那一刻看：第一次拉取时检查的读已经做完，找回或建立项目与调 cdk 时两个引擎都已拉取并读过标注。只拉取与读取，
    不打 tag、不登录、不推送（推送留在 cdk 之后的同步）。检查之后的输出只有两行标题。"""
    got, calls, seen = _deploy_over(monkeypatch, cdk, df, *flag, data_versions=data_versions)
    assert (got.code, got.out, parse_output(got.err)) == (0, "", [*check, *_BOTH_HEADINGS, _CREATED_PROJECT])
    checked = [("probe",), *_pulled("novaact", "midscene")]
    assert cdk.engine.calls == checked
    assert calls == [*reads, *_timeline(checked), "devicefarm", ("cdk",)]
    assert seen == {"devicefarm": [*reads, *_timeline(checked)], "cdk": [*reads, *_timeline(checked), "devicefarm"]}
    assert _argv(cdk) == _first_cdk_argv(cdk, "deploy", _vfy_context(CREATED_ARN))
    assert typed(cdk.worker_steps) == [_worker_step("vfy-")]


@pytest.mark.parametrize("data_versions, check, reads, flag, unmet", _PROTOCOL_CHANGES)
@pytest.mark.parametrize("extra_flag", [(), (_FLAG,)], ids=["as-needed", "flag"])
def test_an_unavailable_engine_ends_a_protocol_change_with_exit_2_before_touching_the_account(
        cdk, df, monkeypatch, data_versions, check, reads, flag, unmet, extra_flag):
    """协议版本要变时容器引擎不可用：以退出码 2 结束，不拉取，不找回或建立项目、不调 cdk，账户没有改动；`--allow-data-version-change`
    不放行。检查之后的整份输出与样例逐字相等：容器引擎的原话与末尾两句，不是警告、不给出路、不预告重新执行的结果；后端没有记下或读不懂
    时末尾那句说写下协议版本、不说改变它。"""
    cdk.engine.probe_error = _ENGINE_ABSENT
    got, calls, _ = _deploy_over(monkeypatch, cdk, df, *sorted(set(flag + extra_flag)), data_versions=data_versions)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [*check, _ENGINE_ABSENT, unmet])
    _assert_engine_only_read(cdk, [("probe",)], calls, reads, df)


_ENGINE_WORDS = "Error response from daemon: manifest unknown"   # 替身拉取失败时容器引擎的原话


@pytest.mark.parametrize("failing", ["novaact", "midscene"])
@pytest.mark.parametrize("data_versions, check, reads, flag, unmet", _PROTOCOL_CHANGES)
@pytest.mark.parametrize("extra_flag", [(), (_FLAG,)], ids=["as-needed", "flag"])
def test_a_base_image_that_cannot_be_pulled_ends_with_exit_2_and_the_engines_words(
        cdk, df, monkeypatch, failing, data_versions, check, reads, flag, unmet, extra_flag):
    """协议版本要变时有一个引擎的基础镜像拉不到：以退出码 2 结束，说明给出拉的是哪一份与容器引擎的原话，不断定原因；排在它之后的引擎
    不再拉，旗标不放行，账户没有改动。检查之后的整份输出与样例逐字相等。"""
    ref = _base_ref(failing)
    cdk.engine.pull_errors[ref] = f"`docker pull --platform linux/amd64 {ref}` 失败（退出码 1）：{_ENGINE_WORDS}"
    got, calls, _ = _deploy_over(monkeypatch, cdk, df, *sorted(set(flag + extra_flag)), data_versions=data_versions)
    before = [] if failing == "novaact" else ["novaact"]
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [
        *check, *[line for engine in before for line in _heading_lines(engine)], *_heading_lines(failing),
        f"拉不到 {failing} 的基础镜像 {ref}：`docker pull --platform linux/amd64 {ref}` 失败（退出码 1）：{_ENGINE_WORDS}", unmet])
    _assert_engine_only_read(cdk, [("probe",), *_pulled(*before), ("pull", ref, "linux/amd64")], calls, reads, df)


_INHERIT = "gherkai 发布的基础镜像带这个标注，以它为 FROM 构建的镜像会继承。没有推送这个镜像。"


def _without(labels: dict, key: str) -> dict:
    return {k: v for k, v in labels.items() if k != key}


def _with_capabilities_text(engine: str, extra: str) -> dict:
    """发布的基础镜像带的两个标注，能力标注的 JSON 文本在末尾的 `}` 之前接上 `extra`（原样的一段 JSON 文本）。"""
    labels = _base_labels(engine)
    return {**labels, "gherkai.worker-capabilities": labels["gherkai.worker-capabilities"][:-1] + extra + "}"}


@pytest.mark.parametrize("data_versions, check, reads, flag, unmet", _PROTOCOL_CHANGES[:2])
@pytest.mark.parametrize("engine, labels, said", [
    pytest.param("novaact", _without(_base_labels("novaact"), "gherkai.worker-protocol-version"),
                 f"镜像 {_base_ref('novaact')} 的元数据里没有 worker 协议版本标注（gherkai.worker-protocol-version），读不出镜像的 "
                 f"worker 协议版本。{_INHERIT}", id="no-protocol-label"),
    pytest.param("midscene", {**_base_labels("midscene"), "gherkai.worker-capabilities": json.dumps(
        {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]})},
                 f"镜像 {_base_ref('midscene')} 的能力标注写的引擎是 novaact，这次推送给的是 midscene。没有推送这个镜像。",
                 id="capabilities-of-another-engine"),
    pytest.param("midscene", _without(_base_labels("midscene"), "gherkai.worker-capabilities"),
                 f"镜像 {_base_ref('midscene')} 的元数据里没有能力标注（gherkai.worker-capabilities），读不出镜像的能力。"
                 f"gherkai 发布的基础镜像带这个标注，以它为 FROM 构建的镜像会继承。没有推送这个镜像。", id="no-capability-label"),
    # 能力标注按标准 JSON 读，读出的对象须写得回标准 JSON 的 UTF-8 文本（与推送同一处规则）：在 cdk 之前就拒绝
    pytest.param("novaact", _with_capabilities_text("novaact", ', "later_key": NaN'),
                 f"镜像 {_base_ref('novaact')} 的能力标注（gherkai.worker-capabilities）不是 JSON 对象。没有推送这个镜像。",
                 id="capabilities-with-nan"),
    pytest.param("novaact", _with_capabilities_text("novaact", ', "later_key": 1e400'),
                 f"镜像 {_base_ref('novaact')} 的能力标注（gherkai.worker-capabilities）里有超出双精度浮点数范围的数字。没有推送这个镜像。",
                 id="capabilities-with-an-overflowing-number"),
    pytest.param("midscene", _with_capabilities_text("midscene", ', "note": "\\ud800"'),
                 f"镜像 {_base_ref('midscene')} 的能力标注（gherkai.worker-capabilities）里有不成对的代理项。没有推送这个镜像。",
                 id="capabilities-with-a-lone-surrogate"),
    # 超出可读范围的整数字面量：文法合法，照实说是哪一种，不说成不是 JSON 对象
    pytest.param("novaact", _with_capabilities_text("novaact", ', "later_key": ' + "1" * 4301),
                 f"镜像 {_base_ref('novaact')} 的能力标注（gherkai.worker-capabilities）里有位数超出可读范围的整数。没有推送这个镜像。",
                 id="capabilities-with-a-long-integer"),
])
def test_a_base_image_with_labels_out_of_contract_ends_with_exit_2_and_says_where(
        cdk, df, monkeypatch, data_versions, check, reads, flag, unmet, engine, labels, said):
    """协议版本要变时拉下来的基础镜像的标注不合约定（与推送同一处规则）：以退出码 2 结束，说明陈述哪个标注缺失或不合哪一条，账户没有
    改动、不推送。检查之后的整份输出与样例逐字相等。"""
    cdk.engine.labels[_base_ref(engine)] = labels
    got, calls, _ = _deploy_over(monkeypatch, cdk, df, *flag, data_versions=data_versions)
    before = [] if engine == "novaact" else ["novaact"]
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [
        *check, *[line for e in before for line in _heading_lines(e)], *_heading_lines(engine), said, unmet])
    _assert_engine_only_read(cdk, [("probe",), *_pulled(*before, engine)], calls, reads, df)


@pytest.mark.parametrize("data_versions, check, reads, flag, unmet, backend_side", [
    pytest.param(_WP_BUMPED, _CHECK_RECORDED, _COUNTED_READS, (), _UNMET, "，这个后端记下的是 3", id="recorded"),
    pytest.param(None, _CHECK_NOT_RECORDED, _CHECK_READS, (_FLAG,), _UNMET_NO_VALUE, "", id="not-recorded"),
    pytest.param("not json", _CHECK_UNREADABLE, _CHECK_READS, (_FLAG,), _UNMET_NO_VALUE, "", id="unreadable"),
])
@pytest.mark.parametrize("label, shown", [
    (str(_LOCAL_DV[_WP] + 5), str(_LOCAL_DV[_WP] + 5)),
    # 位数超过解释器整数位数的上限：同样是一个不同的协议版本，镜像一侧引出原值的前 200 个字节、不做整数转换，不以回溯结束
    ("1" * 4301, "1" * 200),
], ids=["higher", "more-digits-than-the-interpreter-converts"])
def test_a_base_image_whose_protocol_label_differs_from_the_cli_states_the_values_it_has(
        cdk, df, monkeypatch, data_versions, check, reads, flag, unmet, backend_side, label, shown):
    """拉下来的基础镜像的协议版本标注与本命令行工具的不同：写镜像与本机的值（本机是 2），后端有值时照写后端的值，后端没有记下或读不懂时
    不写后端一侧（后端的情形已由上面的数据版本表陈述），末尾是固定话与两句，以退出码 2 结束、账户没有改动。"""
    cdk.engine.labels[_base_ref("novaact")] = {**_base_labels("novaact"), "gherkai.worker-protocol-version": label}
    got, calls, _ = _deploy_over(monkeypatch, cdk, df, *flag, data_versions=data_versions)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [
        *check, *_heading_lines("novaact"),
        f"镜像 {_base_ref('novaact')} 的 worker 协议版本是 {shown}，本机 gherkai {VERSION} 是 2{backend_side}。没有推送这个镜像。"
        "数据版本相同的两方才能一起使用。", unmet])
    _assert_engine_only_read(cdk, [("probe",), *_pulled("novaact")], calls, reads, df)


@pytest.mark.parametrize("case, said", [
    ("missing", f"拉下 novaact 的基础镜像 {_base_ref('novaact')} 之后，本机读不到这个镜像。"),
    ("inspect-fails", f"`docker image inspect {_base_ref('novaact')}` 失败（退出码 1）：Cannot connect to the Docker daemon"),
])
def test_reading_a_pulled_base_image_that_fails_ends_with_exit_2(cdk, df, monkeypatch, case, said):
    """拉下之后读不到这个镜像、或读的时候容器引擎出错：同样以退出码 2 结束，说明陈述所见的事实或容器引擎的原话，账户没有改动。"""
    from gherkai_deploy_aws.container import ContainerError

    if case == "missing":
        cdk.engine.missing.add(_base_ref("novaact"))
    else:
        cdk.engine.inspect_error = ContainerError(said)
    got, calls, _ = _deploy_over(monkeypatch, cdk, df)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [*_CHECK_RECORDED, *_heading_lines("novaact"), said, _UNMET])
    _assert_engine_only_read(cdk, [("probe",), *_pulled("novaact")], calls, _COUNTED_READS, df)


def test_a_deploy_held_by_the_entry_check_never_touches_the_container_engine(cdk, df, monkeypatch):
    """前提核对排在入口检查放行之后：协议版本要变而读到未结束的 run、没带旗标时，检查以退出码 2 与它固定的结尾结束，不探活、不拉取，
    输出里没有基础镜像的内容；带上旗标再执行，检查放行，才探活与拉取。"""
    cdk.engine.probe_error = _ENGINE_ABSENT
    calls = _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_WP_BUMPED, stamp="1.5.2",
                          ddb=_Ddb(table=_index("ACTIVE"), pages=[2]))
    got = _deploy()
    assert (got.code, got.out, parse_output(got.err)) == (2, "", _dv_check(_dv_table(2, 3, 1), "后端里读到 2 个未结束的 run。", _HOLD))
    assert cdk.engine.calls == []
    assert calls == _COUNTED_READS
    _assert_untouched(cdk, df)

    _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_WP_BUMPED, stamp="1.5.2",
                  ddb=_Ddb(table=_index("ACTIVE"), pages=[2]))
    got = _deploy(_FLAG)
    assert (got.code, got.out, parse_output(got.err)) == (2, "", [
        *_dv_check(_dv_table(2, 3, 1), "后端里读到 2 个未结束的 run。"), _ENGINE_ABSENT, _UNMET])
    assert cdk.engine.calls == [("probe",)]


@pytest.mark.parametrize("verb", ("diff", "synth", "destroy"))
def test_diff_synth_only_and_destroy_never_check_the_base_image_precondition(cdk, df, verb, tmp_path, monkeypatch):
    """--diff、--synth-only 与 destroy 不同步基础镜像，也不核这项前提：协议版本要变、容器引擎不可用时照常调 cdk，不探活、不拉取，
    输出里没有基础镜像的内容（ADR 0037 决策 7「`deploy --diff`」一项）。"""
    monkeypatch.chdir(tmp_path)
    cdk.engine.probe_error = _ENGINE_ABSENT
    _stub_backend(monkeypatch, stack_exists=True, stored="default", data_versions=_WP_BUMPED, stamp="1.5.2",
                  ddb=_Ddb(table=_index("ACTIVE"), pages=[0]))
    method, args = _verb_call(verb, "--vpc", "default", "--region", "us-east-1", "--prefix", "vfy-")
    got = method(args)
    said = [*_CHECK_RECORDED, _no_project_record_hint("vfy-").removesuffix("\n")] if verb == "diff" else []
    assert (got.code, got.out, parse_output(got.err)) == (0, "", said)
    assert cdk.engine.calls == []
    assert _argv(cdk) == _first_cdk_argv(cdk, verb, _vfy_context(PENDING),
                                         exported=tmp_path / "exported" if verb == "synth" else None)
    assert cdk.worker_steps == []

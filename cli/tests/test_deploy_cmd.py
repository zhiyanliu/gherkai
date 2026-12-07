"""`gherkai deploy` / `gherkai destroy` 的命令行前端测试（ADR 0037 决策 6）：provider 发现三分叉 + flag 贡献 + 分派。

**全程 stub entry point 与 provider**：前端的契约只有「按 entry point group 发现 → 调 `add_arguments` 贴 flag →
按自己的命令面 flag 选调方法 → 透传退出码」，真 provider（`gherkai-deploy-aws`，带 CDK + Node）不该是前端的
测试依赖——它的 IaC 行为、VPC 取值比对、cdk 调用都在它自己那边验。前端的硬不变量「**前端不 import `aws_cdk`**」
与「非 deploy 子命令**不加载** provider」也在此断言（后者是「别让 `gherkai run` 付 jsii 起 node 的代价」）。

命令都从命令行入口执行，整份出口（退出码、标准输出、标准错误）与写出的期望相比；用例里装上的 provider 记下的调用（动作或自检，连同
收到的 Namespace 的全部属性）整份比，没有被调用的比空的记录。本机发行版本固定为 1.5.0；比帮助与用法错误的用例把终端宽度定为 200 列。
"""
from __future__ import annotations

import platform
import shlex
import sys

import pytest

from gherkai_cli import deploy as dp
from gherkai_cli.config import ProjectConfig
from gherkai_runtime import compose, names

from _doctor_rows import doc as _doc
from _exits import Exit, Table, cli_exit, installed_as, json_doc, parse_output, typed


class _StubProvider:
    """按 deploy.py 契约块实现的假 provider：贴三个选项、记录被调的动作与拿到的 args。"""

    name = "stub"

    def __init__(self, rc: int = 0):
        self.rc = rc
        self.calls: list[tuple[str, object]] = []

    def add_arguments(self, parser):  # 模仿 AWS provider 的三 flag（ADR 0037 决策 6 的四个 context 配置项）
        parser.add_argument("--prefix", default=None)
        parser.add_argument("--vpc", default=None)
        parser.add_argument("--stop-timeout", type=int, default=None)

    def _record(self, verb, args):
        self.calls.append((verb, args))
        return self.rc

    def deploy(self, args): return self._record("deploy", args)
    def destroy(self, args): return self._record("destroy", args)
    def diff(self, args): return self._record("diff", args)
    def synth_only(self, args): return self._record("synth_only", args)
    def bootstrap(self, args): return self._record("bootstrap", args)


class _FakeEP:
    """假 entry point：`.name`/`.value` 供发现与诊断，`.load()` 给出 provider（或抛，模拟半装）。"""

    def __init__(self, name, obj=None, *, load_error=None):
        self.name = name
        self.value = f"stub_{name}.cli:Provider"
        self._obj = obj
        self._err = load_error

    def load(self):
        if self._err is not None:
            raise self._err
        return self._obj


def _patch_eps(monkeypatch, *eps):
    """把 provider 发现面换成给定的假 entry point（不碰本机真装的 provider）。"""
    monkeypatch.setattr(dp, "entry_points", lambda group: list(eps) if group == dp.PROVIDER_GROUP else [])


@pytest.fixture(autouse=True)
def _release(monkeypatch):
    """本机 gherkai 的发行版本固定为 1.5.0：前端把它放进交给 provider 的 `args.version`。"""
    installed_as(monkeypatch, "1.5.0")


def _given(prov) -> list[tuple[str, dict]]:
    """provider 记下的每一次调用：(动作, 收到的 Namespace 的全部属性)。"""
    return [(verb, vars(args)) for verb, args in prov.calls]


def _deploy_args(prov, **given) -> dict:
    """`gherkai deploy` 交给 provider 的整份 Namespace 的属性：选中的是名为 aws 的 provider，本机发行版本 1.5.0，命令面的选项取缺省、
    provider 贴的三个选项没有给；`given` 是这条命令另给出的各项。"""
    return {"command": "deploy", "provider": "aws", "diff": False, "synth_only": None, "bootstrap": False, "require_approval": None,
            "allow_vpc_change": False, "allow_data_version_change": False, "prefix": None, "vpc": None, "stop_timeout": None,
            "_provider_obj": prov, "_provider_name": "aws", "version": "1.5.0", **given}


def _destroy_args(prov, **given) -> dict:
    """`gherkai destroy` 交给 provider 的整份 Namespace 的属性：只带前端的 `--provider` 与 provider 贴的三个选项，没有 deploy 的命令面
    选项；其余同 `_deploy_args`。"""
    return {"command": "destroy", "provider": "aws", "prefix": None, "vpc": None, "stop_timeout": None, "_provider_obj": prov,
            "_provider_name": "aws", "version": "1.5.0", **given}


# 没有可用的部署 provider 时的那一句（deploy 的标准错误；帮助末尾的注意里同一句）
_NO_PROVIDER = ("没有可用的部署 provider：装 `gherkai[deploy-aws]`（AWS 后端；带 Python CDK，另需 Node ≥22 在 PATH）。只有部署方需要装它"
                "——只提交 run 的人不必。")

# `deploy --help` 用法行之后的说明与前端自己的各选项（终端宽度 200 列），装没装 provider 都是这一段
_DEPLOY_HELP_BODY = (
    "\n"
    "部署/更新云端后端（表/桶/cluster/task-def/Lambda 链/VPC 等）。IaC 由 provider 包供给（装 `gherkai[deploy-aws]`；需 Node ≥22 在 PATH）。"
    "默认动作是真部署；下面三个 flag 各自换成一个只读/准备动作。\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --provider NAME       用哪个部署 provider（entry point 名，如 aws）；装了一个时不必给、装了多个时必给\n"
    "  --diff                只呈变更集、不部署（先看清这次会改什么，尤其网络/IAM；数据版本与后端记下的不同时，一并列出两边的值）\n"
    "  --synth-only DIR      只把 IaC 合成的模板导出到 DIR、不连账户改动（交给自己的审批 / 发布流水线去 apply）\n"
    "  --bootstrap           只做 provider 的账户初始化（在 AWS 上即 cdk bootstrap，每账户 + region 一次）；未初始化就 deploy 会报错指回本 flag\n"
    "  --require-approval MODE\n"
    "                        权限/IAM 变更的审批级别，原样透传给 provider（AWS provider 上的取值是 cdk 的 never / any-change / broadening）；"
    "不给则用 provider 自己的默认\n"
    "  --allow-vpc-change    放行 VPC 取值变更：本次的取值与后端记录的上次生效取值不一致、或 stack 已存在但后端还没有取值记录时，deploy 以退出码 "
    "2 结束，提示先用 `--diff` 核对变更集；核对变更集后可带本选项放行一次。更改 VPC 取值可能触发网络与安全组的替换\n"
    "  --allow-data-version-change\n"
    "                        放行数据版本变更：本次部署的数据版本与后端记下的不同，而后端里读到未结束的 run、或无法确认有几个时，deploy 以退出码 2 "
    "结束、不改动账户；带本选项放行这一种情形。另有本选项不起作用的情形，见装上部署 provider 之后这一项的帮助\n")

# 没装 provider 时帮助末尾的注意
_PROVIDER_OPTIONS_NOT_LISTED = f"\n注意：provider 的选项（如 --prefix / --vpc / --stop-timeout）未列在上面——{_NO_PROVIDER}\n"

# 没装 provider 时 `deploy --help` 的整份标准输出
_DEPLOY_HELP_WITHOUT_PROVIDER = (
    "usage: gherkai deploy [-h] [--provider NAME] [--diff | --synth-only DIR | --bootstrap] [--require-approval MODE] [--allow-vpc-change] "
    "[--allow-data-version-change]\n"
    f"{_DEPLOY_HELP_BODY}{_PROVIDER_OPTIONS_NOT_LISTED}")

# 装着 `_StubProvider` 时 deploy 的用法行：provider 贴的三个选项接在前端的选项之后
_DEPLOY_USAGE_WITH_STUB = (
    "usage: gherkai deploy [-h] [--provider NAME] [--diff | --synth-only DIR | --bootstrap] [--require-approval MODE] [--allow-vpc-change] "
    "[--allow-data-version-change] [--prefix PREFIX] [--vpc VPC]\n"
    "                      [--stop-timeout STOP_TIMEOUT]\n")


# ---- provider 发现：零个 / 一个 / 多个（ADR 0037 决策 6）----
# 装了一个时直接用它、不必给 `--provider`：见 test_dispatch_maps_command_face_to_provider_method（各动作都只装了一个 provider）

def test_zero_providers_points_at_the_extra(monkeypatch):
    """没装 provider → 以退出码 2 结束且提示装 `gherkai[deploy-aws]`（不是「未知命令」也不是 traceback）。"""
    _patch_eps(monkeypatch)
    assert cli_exit(["deploy"]) == Exit(2, "", f"{_NO_PROVIDER}\n")


def test_multiple_providers_require_provider_flag(monkeypatch):
    """装多个 + 不给 `--provider` → 以退出码 2 结束并列出名字（前端不替用户猜「往哪个云部署」），两个 provider 都没有被调用。"""
    a, b = _StubProvider(), _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    assert (cli_exit(["deploy"]), a.calls, b.calls) == (
        Exit(2, "", "装了多个部署 provider（aws, zzz）：用 --provider <名> 指定其一。\n"), [], [])


def test_multiple_providers_selected_by_name(monkeypatch):
    """装多个 + `--provider <名>` → 用点名的那个（名即 entry point 名），另一个没有被调用。"""
    a, b = _StubProvider(), _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    got = cli_exit(["deploy", "--provider", "zzz"])
    assert typed((got, _given(a), _given(b))) == (
        Exit(0, "", ""), [], [("deploy", _deploy_args(b, provider="zzz", _provider_name="zzz"))])


def test_unknown_provider_name_lists_installed(monkeypatch):
    """`--provider` 点名一个没装的 → 以退出码 2 结束并列出已装的名字，装着的那一个没有被调用。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert (cli_exit(["deploy", "--provider", "gcp"]), prov.calls) == (Exit(2, "", "未知 provider 'gcp'（已装：aws）。\n"), [])


def test_provider_load_failure_is_named_not_traceback(monkeypatch):
    """provider 装了但加载失败（半装/版本不匹配）→ 以退出码 2 结束并点名 entry point，不直接输出 traceback。

    「装了但不可用」与「没装」是两种处境、措辞必须分开（前者不该被劝去 `pip install`）。
    """
    _patch_eps(monkeypatch, _FakeEP("aws", load_error=ImportError("No module named 'x'")))
    assert cli_exit(["deploy"]) == Exit(2, "", (
        "部署 provider 'aws' 加载失败（entry point stub_aws.cli:Provider）：ImportError: No module named 'x'——装了但不可用（版本不匹配？半装？），"
        "重装 `gherkai[deploy-aws]` 或 --provider 换一个。\n"))


def test_deploy_gives_both_ways_out_when_the_provider_fails_to_load(monkeypatch):
    """`gherkai deploy --prefix … --region …`、部署 provider 装了而加载失败（发现结果里只有一个真实的 entry point，它指向不存在的模块，
    加载经真实的 import 失败）：deploy 接受 `--provider`，说明给重装与换一个两条出路；其余部分与 doctor 上的同一句逐字相同（doctor 那一
    格见 test_doctor_sides.py）。整份出口比：退出码 2，标准输出为空。"""
    from importlib.metadata import EntryPoint

    broken = EntryPoint(name="aws", value="gherkai_missing_provider.cli:Provider", group=dp.PROVIDER_GROUP)
    _patch_eps(monkeypatch, broken)
    assert cli_exit(["deploy", "--prefix", "vfy-", "--region", "us-east-1"]) == Exit(2, "", (
        "部署 provider 'aws' 加载失败（entry point gherkai_missing_provider.cli:Provider）：ModuleNotFoundError: "
        "No module named 'gherkai_missing_provider'——装了但不可用（版本不匹配？半装？），重装 `gherkai[deploy-aws]` 或 --provider 换一个。\n"))


def test_deploy_asks_for_the_provider_option_when_several_providers_are_installed(monkeypatch):
    """`gherkai deploy --prefix … --region …`、装着两个部署 provider（发现结果里是两个真实的 entry point，都没有被加载）、没有给
    `--provider`：deploy 接受这个选项，说明请人用它指名（doctor 上的同一句只讲部署时怎样指名，见 test_doctor_sides.py）。整份出口比。"""
    from importlib.metadata import EntryPoint

    _patch_eps(monkeypatch, *(EntryPoint(name=name, value=f"gherkai_missing_provider_{name}.cli:Provider", group=dp.PROVIDER_GROUP)
                              for name in ("aws", "gcp")))
    assert cli_exit(["deploy", "--prefix", "vfy-", "--region", "us-east-1"]) == Exit(
        2, "", "装了多个部署 provider（aws, gcp）：用 --provider <名> 指定其一。\n")


def test_entry_point_class_gets_instantiated(monkeypatch):
    """entry point 指向**类**（真 provider 就是 `…cli:Provider`）时，`gherkai deploy` 把它实例化恰好一次，动作交给的就是这个实例；指向
    现成对象时原样使用。两种交出的 Namespace 都带选中的 entry point 名。实例只能按身份认出：期望里的 `_provider_obj` 取替身类记下的那一个。"""
    made: list[_StubProvider] = []

    class _Counted(_StubProvider):
        def __init__(self):
            super().__init__()
            made.append(self)

    _patch_eps(monkeypatch, _FakeEP("aws", _Counted))
    got = cli_exit(["deploy"])
    assert typed((got, [_given(p) for p in made])) == (Exit(0, "", ""), [[("deploy", _deploy_args(made[0]))]])

    ready = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", ready))
    assert typed((cli_exit(["deploy"]), _given(ready))) == (Exit(0, "", ""), [("deploy", _deploy_args(ready))])


# ---- 交给 provider 的 Namespace 带选中它的 entry point 名（ADR 0037 决策 6 的 provider 契约）----

class _NamedVerbs(_StubProvider):
    """自述名（`name = "stub"`）与登记的 entry point 名不同的 provider：贴 push-worker 子命令，带 doctor 自检；每个动作、子命令与自检
    都记进 `calls`（连同拿到的 Namespace）。"""

    def add_arguments(self, parser):
        super().add_arguments(parser)
        verbs = parser.add_subparsers(dest="worker_verb")
        pw = verbs.add_parser("push-worker")
        pw.add_argument("image")
        pw.set_defaults(_deploy_verb=self.push_worker)

    def push_worker(self, args):
        return self._record("push-worker", args)

    def doctor(self, args):
        self._record("doctor", args)
        return []


# `_NamedVerbs` 登记为 solo、命令里没有给 `--provider` 时 Namespace 里的三项：两处名字都是 entry point 名，子命令一项缺省为 None
_SOLO = {"provider": "solo", "_provider_name": "solo", "worker_verb": None}


@pytest.mark.parametrize("argv, verb, received", [
    (["deploy"], "deploy", lambda prov: _deploy_args(prov, **_SOLO)),
    (["deploy", "--diff"], "diff", lambda prov: _deploy_args(prov, **_SOLO, diff=True)),
    (["deploy", "--synth-only", "/tmp/out"], "synth_only", lambda prov: _deploy_args(prov, **_SOLO, synth_only="/tmp/out")),
    (["deploy", "--bootstrap"], "bootstrap", lambda prov: _deploy_args(prov, **_SOLO, bootstrap=True)),
    (["destroy"], "destroy", lambda prov: _destroy_args(prov, **_SOLO)),
    (["deploy", "push-worker", "img:tag"], "push-worker",
     lambda prov: _deploy_args(prov, **{**_SOLO, "worker_verb": "push-worker"}, image="img:tag", _deploy_verb=prov.push_worker)),
], ids=["deploy", "diff", "synth_only", "bootstrap", "destroy", "push-worker"])
def test_the_only_provider_receives_its_entry_point_name_without_the_provider_option(monkeypatch, argv, verb, received):
    """只装了一个 provider、命令里没有给 `--provider`：每个动作（含 provider 的子命令）收到的 `args.provider` 都是选中它的 entry point
    名，不是 provider 自述的 `name`；Namespace 的其余各项与登记名为 aws 时相同。received 按这个 provider 拼出它收到的整份 Namespace 的
    属性（子命令一格里 `_deploy_verb` 是它自己挂上的那个方法）。"""
    prov = _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("solo", prov))
    assert typed((cli_exit(argv), _given(prov))) == (Exit(0, "", ""), [(verb, received(prov))])


def test_the_named_provider_receives_the_name_given_with_the_provider_option(monkeypatch):
    """装了多个、用 `--provider` 选中其中一个：它收到的 `args.provider` 就是这个名字，另一个没有被调用。"""
    a, b = _NamedVerbs(), _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    got = cli_exit(["deploy", "--provider", "zzz", "push-worker", "img:tag"])
    assert typed((got, _given(a), _given(b))) == (Exit(0, "", ""), [], [
        ("push-worker", _deploy_args(b, provider="zzz", _provider_name="zzz", worker_verb="push-worker", image="img:tag",
                                     _deploy_verb=b.push_worker))])


def test_doctor_hands_the_only_provider_its_entry_point_name(tmp_path, monkeypatch):
    """`gherkai doctor` 没有 `--provider` 选项：查云端、调唯一装上的 provider 的自检时，交出的 Namespace 同样带选中它的 entry point 名。
    取不到 AWS 凭证（身份一行失败、后端各行不查）时 doctor 照常调 provider 的自检；provider 的自检没有给出行，--json 文档里是前端自己的
    各行，必修的身份一行失败，以退出码 2 结束。当前目录是一个空目录，没有项目配置文件。自检收到的是 doctor 自己的整份 Namespace：命令行
    上的各项、没有用配置文件时项目配置的几项，加上前端填的 `provider`；没有 deploy 的命令面选项、发行版本与 `_provider_obj` 这几项。"""
    def no_credentials(**kw):
        raise RuntimeError("Unable to locate credentials")

    monkeypatch.setattr(compose, "probe_aws_identity", no_credentials)
    monkeypatch.chdir(tmp_path)
    prov = _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("solo", prov))
    got = cli_exit(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    assert typed((got.code, json_doc(got.out), got.err, _given(prov))) == (2, _doc([
        ("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"),
        ("✓", "config.file", False, "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）"),
        ("✓", "aws.region", True, "us-east-1（取自 --region）"),
        ("✗", "aws.identity", True,
         "AWS 凭证不可用：Unable to locate credentials（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 [common] profile 指定的 profile，"
         "都没有给时取 AWS SDK 缺省的凭证来源）。请在这一来源配置可用的凭证（已过期的先刷新），再重新运行 doctor"),
        ("·", "backend.reachability", False, "未查：AWS 身份检查未通过")], False), "", [
        ("doctor", {"command": "doctor", "backend": "cloud", "prefix": "vfy-", "region": "us-east-1", "profile": None, "report_dir": "reports",
                    "steps_dir": None, "json": True, "config": None,
                    "project_config": ProjectConfig(path=None, common={}, cloud={}, devices=None, apps={}),
                    "config_origin": "未使用配置文件", "config_values": {}, "config_filled": set(), "provider": "solo"})])


# ---- flag 贡献与分派 ----

def test_provider_flags_contributed_and_reach_provider(monkeypatch):
    """provider 的选项由它自己贴（前端不认识 `--vpc`），解析结果原样进 provider 拿到的 args。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    got = cli_exit(["deploy", "--vpc", "default", "--prefix", "p-", "--stop-timeout", "30"])
    assert typed((got, _given(prov))) == (
        Exit(0, "", ""), [("deploy", _deploy_args(prov, vpc="default", prefix="p-", stop_timeout=30))])


def test_command_face_flags_reach_provider(monkeypatch):
    """前端自己的命令面 flag（`--require-approval` / `--allow-vpc-change` / `--allow-data-version-change`）也落在同一个 args 上给
    provider 取；不给时两个放行旗标都是 False（provider 按没给处理）。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    given = cli_exit(["deploy", "--require-approval", "never", "--allow-vpc-change", "--allow-data-version-change"])
    bare = cli_exit(["deploy"])
    assert typed((given, bare, _given(prov))) == (Exit(0, "", ""), Exit(0, "", ""), [
        ("deploy", _deploy_args(prov, require_approval="never", allow_vpc_change=True, allow_data_version_change=True)),
        ("deploy", _deploy_args(prov))])


def test_the_neutral_action_flags_are_only_on_deploy(monkeypatch):
    """前端的中立版只声明在 deploy 上：没装 provider 时 `deploy --help` 照样列出三个命令面选项；destroy 上给其中任一个（`--require-approval`
    连同它的取值）是 argparse 的用法错误（退出码 2，标准错误是顶层的用法行与那一句），不静默忽略（ADR 0037 决策 6「两层都只贴 deploy」）。"""
    monkeypatch.setenv("COLUMNS", "200")
    _patch_eps(monkeypatch)
    assert cli_exit(["deploy", "--help"]) == Exit(0, _DEPLOY_HELP_WITHOUT_PROVIDER, "")
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    for flags in (["--require-approval", "never"], ["--allow-vpc-change"], ["--allow-data-version-change"]):
        assert cli_exit(["destroy", *flags]) == Exit(2, "", (
            "usage: gherkai [-h] [--version] "
            "{run,plan,submit,status,explain,list-runs,settle-runs,list-engines,doctor,list-deterministic,skill,deploy,destroy} ...\n"
            f"gherkai: error: unrecognized arguments: {' '.join(flags)}\n")), flags
    assert prov.calls == []


@pytest.mark.parametrize("argv, verb, given", [
    (["deploy"], "deploy", {}),
    (["deploy", "--diff"], "diff", {"diff": True}),
    (["deploy", "--synth-only", "/tmp/out"], "synth_only", {"synth_only": "/tmp/out"}),
    (["deploy", "--bootstrap"], "bootstrap", {"bootstrap": True}),
    (["destroy"], "destroy", None),
])
def test_dispatch_maps_command_face_to_provider_method(monkeypatch, argv, verb, given):
    """命令面到 provider 方法的映射（决策 6 的四路与 destroy）。前端只做这一件事、零 IaC 知识。只装了一个 provider，命令里不给
    `--provider` 即用它（决策 6：只装了一个 provider 时不要求多给这个选项）；`--synth-only DIR` 的 DIR 经 `args.synth_only` 原样交给 provider。
    destroy 的 Namespace 只带 provider 贴的选项，没有 deploy 的命令面选项。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    args = _deploy_args(prov, **given) if given is not None else _destroy_args(prov)
    assert typed((cli_exit(argv), _given(prov))) == (Exit(0, "", ""), [(verb, args)])


@pytest.mark.parametrize("flags, said", [
    (["--diff", "--bootstrap"], "argument --bootstrap: not allowed with argument --diff"),
    (["--diff", "--synth-only", "/tmp/out"], "argument --synth-only: not allowed with argument --diff"),
    (["--synth-only", "/tmp/out", "--bootstrap"], "argument --bootstrap: not allowed with argument --synth-only"),
])
def test_three_actions_are_mutually_exclusive(monkeypatch, flags, said):
    """`--diff` / `--synth-only` / `--bootstrap` 三个动作两两互斥：任两个同时给都是 argparse 的用法错误，以退出码 2 结束，标准错误是
    deploy 的用法行与那一句（点名后给的与先给的两个选项），不猜意图、不调用 provider。"""
    monkeypatch.setenv("COLUMNS", "200")
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert (cli_exit(["deploy", *flags]), prov.calls) == (
        Exit(2, "", f"{_DEPLOY_USAGE_WITH_STUB}gherkai deploy: error: {said}\n"), [])


def test_provider_exit_code_is_passed_through(monkeypatch):
    """退出码原样透传（provider 里 cdk 的失败码不被压成前端自己的码）。"""
    prov = _StubProvider(rc=7)
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert typed((cli_exit(["deploy"]), _given(prov))) == (Exit(7, "", ""), [("deploy", _deploy_args(prov))])


def test_cli_version_is_handed_to_provider(monkeypatch):
    """CLI 把**自己的**发行版本放进 `args.version` 供 provider 写后端的版本戳（ADR 0037 决策 6「版本戳」），只作事实。本机发行版本取
    1.6.0（与本文件其余用例的 1.5.0 不同）。"""
    installed_as(monkeypatch, "1.6.0")
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert typed((cli_exit(["deploy"]), _given(prov))) == (Exit(0, "", ""), [("deploy", _deploy_args(prov, version="1.6.0"))])


def test_cli_version_is_none_when_gherkai_is_not_installed(monkeypatch):
    """未装成包时前端交给 provider 的是 None，不是 `--version` 显示用的占位串：provider 据此写下 unknown（ADR 0037 决策 6
    「版本戳」）。占位串本身是合法的 PEP 440 版本，交过去就会被当作一个真实的发行版本记进后端。"""
    installed_as(monkeypatch, None)
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert typed((cli_exit(["deploy"]), _given(prov))) == (Exit(0, "", ""), [("deploy", _deploy_args(prov, version=None))])


def test_provider_subverb_seam_takes_precedence(monkeypatch):
    """0038 的子动词接缝：provider 在 `add_arguments` 里挂 subparser + `set_defaults(_deploy_verb=…)`，
    前端先看它、不再走默认的真部署（`gherkai deploy push-worker …` 那族命令的实现全在 provider 一侧、前端没有对应代码）。子动词与四路
    动作记进同一份调用记录，各带收到的整份 Namespace：子动词收到的 Namespace 带它的位置参数与它自己挂上的 `_deploy_verb`。"""

    class _WithVerb(_StubProvider):
        def add_arguments(self, parser):
            super().add_arguments(parser)
            verbs = parser.add_subparsers(dest="worker_verb")  # 不设 required：裸 deploy 仍走真部署
            pw = verbs.add_parser("push-worker")
            pw.add_argument("image")
            pw.set_defaults(_deploy_verb=self.push_worker)

        def push_worker(self, args):
            return self._record("push-worker", args)

    prov = _WithVerb()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    pushed = cli_exit(["deploy", "push-worker", "img:tag"])
    bare = cli_exit(["deploy"])
    # 走了子动词、没走 provider.deploy；裸 deploy 仍是真部署：子命令一项为 None
    assert typed((pushed, bare, _given(prov))) == (Exit(0, "", ""), Exit(0, "", ""), [
        ("push-worker", _deploy_args(prov, worker_verb="push-worker", image="img:tag", _deploy_verb=prov.push_worker)),
        ("deploy", _deploy_args(prov, worker_verb=None))])


# ---- 不变量 ----

def test_help_works_without_provider_and_explains_why(monkeypatch):
    """`deploy --help` **恒可用**（帮助不该因没装 provider 而失败），且 epilog 自陈「选项为何没列出来」。"""
    monkeypatch.setenv("COLUMNS", "200")
    _patch_eps(monkeypatch)
    assert cli_exit(["deploy", "--help"]) == Exit(0, _DEPLOY_HELP_WITHOUT_PROVIDER, "")


def test_destroy_description_lists_what_survives_and_how_to_remove_the_device_farm_project(monkeypatch):
    """`destroy --help`（没装 provider）的说明列齐不随 stack 删除的东西：数据类资源，以及部署时建立的 Device Farm 项目（含会话记录与
    录像）和它的手动删除命令。

    项目由 deploy 在 cdk 之前建立、不归 stack 管理（ADR 0033 RETAIN 段、ADR 0051 决策 10）；说明里漏了它，拆完以为已清干净的部署方
    会留下一个仍保存录像的项目。删除命令的区域是 Device Farm 唯一的区域（us-west-2），与后端所在区域无关。说明是手工分行的，两条命令
    各自独占：拆除后 SSM 里的 ARN 已随 stack 删除，所以先给查 ARN 的命令，它分两行、靠续行反斜杠连成一条；删除命令独占一行。照抄即可
    执行。

    说明里的区域是手写的，部署时建项目用的区域是 `names.DEVICE_FARM_REGION`：同一句比较里一并核对这个常量也是 us-west-2，常量变了而
    说明没有跟上时照得出。
    """
    monkeypatch.setenv("COLUMNS", "200")
    _patch_eps(monkeypatch)
    assert (cli_exit(["destroy", "--help"]), names.DEVICE_FARM_REGION) == (Exit(0, (
        "usage: gherkai destroy [-h] [--provider NAME]\n"
        "\n"
        "拆掉云端后端 stack。数据类资源（runs 表 / 事件表 / 产物桶 / ECR 仓库）\n"
        "按 IaC 的 RETAIN 标记保留、不随 stack 删除；版本戳等 stack 自己的参数随删。\n"
        "部署时建立的 Device Farm 项目不归 stack 管理，连同其中的远程访问会话记录\n"
        "与录像一起保留，不再需要时手动删除。项目 ARN 记在 stack 的 SSM 参数里、\n"
        "随 stack 删除，拆除后先列出项目查到 ARN（项目名为部署前缀加 devices）：\n"
        "  aws devicefarm list-projects --region us-west-2 \\\n"
        "    --query 'projects[].[name,arn]' --output text\n"
        "  aws devicefarm delete-project --region us-west-2 --arn <项目 ARN>\n"
        "\n"
        "options:\n"
        "  -h, --help       show this help message and exit\n"
        "  --provider NAME  用哪个部署 provider（entry point 名，如 aws）；装了一个时不必给、装了多个时必给\n"
        f"{_PROVIDER_OPTIONS_NOT_LISTED}"), ""), "us-west-2")


def test_cli_does_not_import_aws_cdk(monkeypatch):
    """**前端不 import `aws_cdk`**（jsii 绑定，import 即起 node 子进程，ADR 0037 决策 6）。

    做法是往 `sys.modules` 放一个毒化条目（值为 `None` 时 `import aws_cdk` 立即 ImportError），**不是**事后断言
    `"aws_cdk" not in sys.modules`——后者依赖「本 session 没有别的测试 import 过它」，而 provider 包自己的
    CDK 合成测试就会 import 它，运行全量时那种断言会因执行顺序假失败。毒化条目与执行顺序无关：前端一旦真的 import 它就失败。
    只测前端这半边（provider 被 stub）：真 provider 的 import 面由它自己守（其模块头写明了同一条）。
    """
    monkeypatch.setitem(sys.modules, "aws_cdk", None)
    monkeypatch.setenv("COLUMNS", "200")
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    # --help 路径（贴 flag 与打帮助）：provider 贴的三个选项接在前端的选项之后
    assert (cli_exit(["deploy", "--help"]), prov.calls) == (Exit(0, (
        f"{_DEPLOY_USAGE_WITH_STUB}{_DEPLOY_HELP_BODY}"
        "  --prefix PREFIX\n"
        "  --vpc VPC\n"
        "  --stop-timeout STOP_TIMEOUT\n"), ""), [])
    # 真分派路径同样不碰它
    assert typed((cli_exit(["deploy"]), _given(prov))) == (Exit(0, "", ""), [("deploy", _deploy_args(prov))])


# 显式覆写把 novaact 定位到同一个 venv 里的 worker（与同 venv 那一级给出的拉起命令相同）
_NOVAACT_IN_THIS_VENV = [sys.executable, "-m", "gherkai_worker_novaact"]

_MIDSCENE_NOT_FOUND = [
    "midscene", "未定位到", "-", "-",
    "引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；或用 env "
    "GHERKAI_WORKER_MIDSCENE_CMD（+ 可选 GHERKAI_WORKER_MIDSCENE_CWD）显式指向自建/仓库内 worker"]


@pytest.mark.parametrize("novaact_cmd, novaact_row", [
    (None, ["novaact", "未定位到", "-", "-",
            "引擎 novaact 的 worker 运行时未找到。装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）；或用 env "
            "GHERKAI_WORKER_NOVAACT_CMD（+ 可选 GHERKAI_WORKER_NOVAACT_CWD）显式指向自建/仓库内 worker"]),
    (_NOVAACT_IN_THIS_VENV, ["novaact", "可用", " ".join(_NOVAACT_IN_THIS_VENV), "env GHERKAI_WORKER_NOVAACT_CMD", "-"]),
], ids=["none-located", "novaact-located"])
def test_non_deploy_command_does_not_load_any_provider(tmp_path, monkeypatch, novaact_cmd, novaact_row):
    """非 deploy/destroy 的子命令**不碰 provider 发现面**——否则每次 `gherkai run` 都付一次 provider import。发现面换成记下每次调用、
    随即抛出异常的函数：异常被生产代码接住时记录里照样留着这次调用。list-engines 照常列出两个引擎、以退出码 0 结束，发现面一次也没有被调用。

    引擎的定位只剩显式覆写一级（同 venv 的模块与 PATH 上的命令都查不到），列表与执行测试的机器上装了什么无关：两个引擎都没有定位到；
    或 novaact 经显式覆写定位到同一个 venv 里的 worker，于是还要问它一次能力自述（这一步由本目录的测试环境换成确定性的假自述），
    定位到之后的那一段同样不碰发现面。当前目录是一个空目录。"""
    discovered: list[dict] = []

    def _boom(**kwargs):
        discovered.append(kwargs)
        raise AssertionError("非部署子命令不该去发现 provider")

    monkeypatch.setattr(dp, "entry_points", _boom)
    monkeypatch.setattr(compose, "_find_worker_spec", lambda module: False)
    monkeypatch.setattr(compose.shutil, "which", lambda name: None)
    monkeypatch.chdir(tmp_path)
    if novaact_cmd is not None:
        monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.join(novaact_cmd))
    got = cli_exit(["list-engines"])
    assert (got.code, parse_output(got.out), got.err, discovered) == (0, [
        "本机各引擎能否使用（找到 worker 之后各问一次能力自述）：",
        Table(["引擎", "状态", "拉起命令", "来源", "说明"], [_MIDSCENE_NOT_FOUND, novaact_row])], "", [])


def test_readonly_flags_cannot_be_combined_with_a_provider_subverb(monkeypatch):
    """`--diff/--synth-only/--bootstrap` 与写账户的子动词同给 → 以退出码 2 结束、子动词不执行（ADR 0037 决策 6：三 flag 是
    reviewer 的只读靶点；子动词的分派优先级不得把它们静默吞成真推镜像）。"""
    seen: list[str] = []

    class _WithVerb(_StubProvider):
        def add_arguments(self, parser):
            super().add_arguments(parser)
            verbs = parser.add_subparsers(dest="worker_verb")
            pw = verbs.add_parser("push-worker")
            pw.add_argument("image")
            pw.set_defaults(_deploy_verb=lambda args: (seen.append(args.image), 0)[1])

    prov = _WithVerb()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    for flags in (["--diff"], ["--synth-only", "/tmp/out"], ["--bootstrap"]):
        # 两条出路都说出来（去掉 flag 走子命令、不带子命令单独执行这个只读动作），否则诊断退化成只回显 flag 名。诊断只指代、不自造
        # 命令：--synth-only 还要带输出目录、--bootstrap 也不产出变更集，把 flag 套进 `gherkai deploy <flag>` 模板会给出照抄即失败或
        # 答非所问的指令。
        assert cli_exit(["deploy", *flags, "push-worker", "img:tag"]) == Exit(2, "", (
            f"{flags[0]} 是只读/准备动作，不能与 worker 镜像子命令同用（子命令会真推镜像、改账户）：去掉它再运行子命令；要先做这个只读/准备动作，"
            "就不带子命令单独执行它。\n")), flags
    assert (seen, prov.calls) == ([], [])  # 子动词与 provider 的四路都没被调


def test_provider_init_failure_is_named_not_traceback(monkeypatch):
    """entry point 指向类、但实例化失败（provider 的 __init__ 依赖缺失）→ 同「装了但不可用」的诊断，不直接输出 traceback。"""

    class _Broken(_StubProvider):
        def __init__(self):
            raise RuntimeError("provider 初始化失败：缺 X")

    _patch_eps(monkeypatch, _FakeEP("aws", _Broken))
    assert cli_exit(["deploy"]) == Exit(2, "", (
        "部署 provider 'aws' 加载失败（entry point stub_aws.cli:Provider）：RuntimeError: provider 初始化失败：缺 X——装了但不可用（版本不匹配？"
        "半装？），重装 `gherkai[deploy-aws]` 或 --provider 换一个。\n"))

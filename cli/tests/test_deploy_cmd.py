"""`gherkai deploy` / `gherkai destroy` 的命令行前端测试（ADR 0037 决策 6）：provider 发现三分叉 + flag 贡献 + 分派。

**全程 stub entry point 与 provider**：前端的契约只有「按 entry point group 发现 → 调 `add_arguments` 贴 flag →
按自己的命令面 flag 选调方法 → 透传退出码」，真 provider（`gherkai-deploy-aws`，带 CDK + Node）不该是前端的
测试依赖——它的 IaC 行为、VPC 取值比对、cdk 调用都在它自己那边验。前端的硬不变量「**前端不 import `aws_cdk`**」
与「非 deploy 子命令**不加载** provider」也在此断言（后者是「别让 `gherkai run` 付 jsii 起 node 的代价」）。
"""
from __future__ import annotations

import argparse
import sys

import pytest

from gherkai_cli import __main__ as m
from gherkai_cli import deploy as dp
from gherkai_runtime import names

from _exits import Exit, cli_exit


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


# ---- provider 发现：零个 / 一个 / 多个（ADR 0037 决策 6）----

def test_zero_providers_points_at_the_extra(monkeypatch, capsys):
    """没装 provider → 以退出码 2 结束且提示装 `gherkai[deploy-aws]`（不是「未知命令」也不是 traceback）。"""
    _patch_eps(monkeypatch)
    assert m.main(["deploy"]) == 2
    err = capsys.readouterr().err
    assert "gherkai[deploy-aws]" in err and "部署方" in err


def test_single_provider_needs_no_provider_flag(monkeypatch):
    """装一个 → 直接用它、无需 `--provider`（决策 6：单 provider 时不让用户敲废话）。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(["deploy"]) == 0
    assert [c[0] for c in prov.calls] == ["deploy"]


def test_multiple_providers_require_provider_flag(monkeypatch, capsys):
    """装多个 + 不给 `--provider` → 以退出码 2 结束并列出名字（前端不替用户猜「往哪个云部署」）。"""
    a, b = _StubProvider(), _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    assert m.main(["deploy"]) == 2
    err = capsys.readouterr().err
    assert "--provider" in err and "aws" in err and "zzz" in err
    assert not a.calls and not b.calls


def test_multiple_providers_selected_by_name(monkeypatch):
    """装多个 + `--provider <名>` → 用点名的那个（名即 entry point 名）。"""
    a, b = _StubProvider(), _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    assert m.main(["deploy", "--provider", "zzz"]) == 0
    assert not a.calls and [c[0] for c in b.calls] == ["deploy"]


def test_unknown_provider_name_lists_installed(monkeypatch, capsys):
    _patch_eps(monkeypatch, _FakeEP("aws", _StubProvider()))
    assert m.main(["deploy", "--provider", "gcp"]) == 2
    err = capsys.readouterr().err
    assert "gcp" in err and "aws" in err


def test_provider_load_failure_is_named_not_traceback(monkeypatch, capsys):
    """provider 装了但加载失败（半装/版本不匹配）→ 以退出码 2 结束并点名 entry point，不直接输出 traceback。

    「装了但不可用」与「没装」是两种处境、措辞必须分开（前者不该被劝去 `pip install`）。
    """
    _patch_eps(monkeypatch, _FakeEP("aws", load_error=ImportError("No module named 'x'")))
    assert m.main(["deploy"]) == 2
    err = capsys.readouterr().err
    assert "stub_aws.cli:Provider" in err and "ImportError" in err


def test_deploy_gives_both_ways_out_when_the_provider_fails_to_load(monkeypatch, capsys):
    """`gherkai deploy --prefix … --region …`、部署 provider 装了而加载失败（发现结果里只有一个真实的 entry point，它指向不存在的模块，
    加载经真实的 import 失败）：deploy 接受 `--provider`，说明给重装与换一个两条出路；其余部分与 doctor 上的同一句逐字相同（doctor 那一
    格见 test_doctor_sides.py）。整份出口比：退出码 2，标准输出为空。"""
    from importlib.metadata import EntryPoint

    broken = EntryPoint(name="aws", value="gherkai_missing_provider.cli:Provider", group=dp.PROVIDER_GROUP)
    _patch_eps(monkeypatch, broken)
    assert cli_exit(capsys, ["deploy", "--prefix", "vfy-", "--region", "us-east-1"]) == Exit(2, "", (
        "部署 provider 'aws' 加载失败（entry point gherkai_missing_provider.cli:Provider）：ModuleNotFoundError: "
        "No module named 'gherkai_missing_provider'——装了但不可用（版本不匹配？半装？），重装 `gherkai[deploy-aws]` 或 --provider 换一个。\n"))


def test_deploy_asks_for_the_provider_option_when_several_providers_are_installed(monkeypatch, capsys):
    """`gherkai deploy --prefix … --region …`、装着两个部署 provider（发现结果里是两个真实的 entry point，都没有被加载）、没有给
    `--provider`：deploy 接受这个选项，说明请人用它指名（doctor 上的同一句只讲部署时怎样指名，见 test_doctor_sides.py）。整份出口比。"""
    from importlib.metadata import EntryPoint

    _patch_eps(monkeypatch, *(EntryPoint(name=name, value=f"gherkai_missing_provider_{name}.cli:Provider", group=dp.PROVIDER_GROUP)
                              for name in ("aws", "gcp")))
    assert cli_exit(capsys, ["deploy", "--prefix", "vfy-", "--region", "us-east-1"]) == Exit(
        2, "", "装了多个部署 provider（aws, gcp）：用 --provider <名> 指定其一。\n")


def test_entry_point_class_gets_instantiated(monkeypatch):
    """entry point 指向**类**（真 provider 就是 `…cli:Provider`）→ 前端实例化它；指向现成对象则原样用。两种都交回选中的 entry point
    名。"""
    _patch_eps(monkeypatch, _FakeEP("aws", _StubProvider))
    prov, name, err = dp.resolve_provider(None, accepts_provider_option=True)
    assert (type(prov), name, err) == (_StubProvider, "aws", None)

    ready = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", ready))
    assert dp.resolve_provider(None, accepts_provider_option=True) == (ready, "aws", None)


# ---- 交给 provider 的 Namespace 带选中它的 entry point 名（ADR 0037 决策 6 的 provider 契约）----

class _NamedVerbs(_StubProvider):
    """自述名（`name = "stub"`）与登记的 entry point 名不同的 provider：贴 push-worker 子命令，带 doctor 自检；每个动作与自检记下拿到的
    `args.provider`。"""

    def __init__(self):
        super().__init__()
        self.seen: list[tuple[str, object]] = []

    def add_arguments(self, parser):
        super().add_arguments(parser)
        verbs = parser.add_subparsers(dest="worker_verb")
        pw = verbs.add_parser("push-worker")
        pw.add_argument("image")
        pw.set_defaults(_deploy_verb=lambda args: (self.seen.append(("push-worker", args.provider)), 0)[1])

    def _record(self, verb, args):
        self.seen.append((verb, args.provider))
        return super()._record(verb, args)

    def doctor(self, args):
        self.seen.append(("doctor", args.provider))
        return []


@pytest.mark.parametrize("argv, verb", [
    (["deploy"], "deploy"),
    (["deploy", "--diff"], "diff"),
    (["deploy", "--synth-only", "/tmp/out"], "synth_only"),
    (["deploy", "--bootstrap"], "bootstrap"),
    (["destroy"], "destroy"),
    (["deploy", "push-worker", "img:tag"], "push-worker"),
])
def test_the_only_provider_receives_its_entry_point_name_without_the_provider_option(monkeypatch, argv, verb):
    """只装了一个 provider、命令里没有给 `--provider`：每个动作（含 provider 的子命令）收到的 `args.provider` 都是选中它的 entry point
    名，不是 provider 自述的 `name`。"""
    prov = _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("solo", prov))
    assert m.main(argv) == 0
    assert prov.seen == [(verb, "solo")]


def test_the_named_provider_receives_the_name_given_with_the_provider_option(monkeypatch):
    """装了多个、用 `--provider` 选中其中一个：它收到的 `args.provider` 就是这个名字，另一个没有被调用。"""
    a, b = _NamedVerbs(), _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("aws", a), _FakeEP("zzz", b))
    assert m.main(["deploy", "--provider", "zzz", "push-worker", "img:tag"]) == 0
    assert (a.seen, b.seen) == ([], [("push-worker", "zzz")])


def test_doctor_hands_the_only_provider_its_entry_point_name(monkeypatch, capsys):
    """`gherkai doctor` 没有 `--provider` 选项：查云端、调唯一装上的 provider 的自检时，交出的 Namespace 同样带选中它的 entry point 名。
    取不到 AWS 凭证（身份一行失败、后端各行不查）时 doctor 照常调 provider 的自检。"""
    from gherkai_runtime import compose

    def no_credentials(**kw):
        raise RuntimeError("Unable to locate credentials")

    monkeypatch.setattr(compose, "probe_aws_identity", no_credentials)
    prov = _NamedVerbs()
    _patch_eps(monkeypatch, _FakeEP("solo", prov))
    m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"])
    capsys.readouterr()
    assert prov.seen == [("doctor", "solo")]


# ---- flag 贡献与分派 ----

def test_provider_flags_contributed_and_reach_provider(monkeypatch):
    """provider 的选项由它自己贴（前端不认识 `--vpc`），解析结果原样进 provider 拿到的 args。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(["deploy", "--vpc", "default", "--prefix", "p-", "--stop-timeout", "30"]) == 0
    verb, args = prov.calls[0]
    assert verb == "deploy"
    assert (args.vpc, args.prefix, args.stop_timeout) == ("default", "p-", 30)


def test_command_face_flags_reach_provider(monkeypatch):
    """前端自己的命令面 flag（`--require-approval` / `--allow-vpc-change` / `--allow-data-version-change`）也落在同一个 args 上给
    provider 取；不给时两个放行旗标都是 False（provider 按没给处理）。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(["deploy", "--require-approval", "never", "--allow-vpc-change", "--allow-data-version-change"]) == 0
    _verb, args = prov.calls[0]
    assert args.require_approval == "never" and args.allow_vpc_change is True and args.allow_data_version_change is True
    assert m.main(["deploy"]) == 0
    _verb, args = prov.calls[1]
    assert args.allow_vpc_change is False and args.allow_data_version_change is False


def test_the_neutral_action_flags_are_only_on_deploy(monkeypatch, capsys):
    """前端的中立版只声明在 deploy 上：没装 provider 时 `deploy --help` 照样列出三个动作选项；destroy 上给其中任一个是 argparse 的
    用法错误（退出码 2），不静默忽略（ADR 0037 决策 6「两层都只贴 deploy」）。"""
    _patch_eps(monkeypatch)
    with pytest.raises(SystemExit) as e:
        m.main(["deploy", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--require-approval", "--allow-vpc-change", "--allow-data-version-change"):
        assert flag in out, flag
    _patch_eps(monkeypatch, _FakeEP("aws", _StubProvider()))
    for flag in ("--allow-vpc-change", "--allow-data-version-change"):
        with pytest.raises(SystemExit) as e:
            m.main(["destroy", flag])
        assert e.value.code == 2, flag


@pytest.mark.parametrize("argv,verb", [
    (["deploy"], "deploy"),
    (["deploy", "--diff"], "diff"),
    (["deploy", "--synth-only", "/tmp/out"], "synth_only"),
    (["deploy", "--bootstrap"], "bootstrap"),
    (["destroy"], "destroy"),
])
def test_dispatch_maps_command_face_to_provider_method(monkeypatch, argv, verb):
    """命令面 → provider 方法的映射（决策 6 的四路 + destroy）。前端只做这一件事、零 IaC 知识。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(argv) == 0
    assert [c[0] for c in prov.calls] == [verb]


def test_synth_only_dir_lands_on_args(monkeypatch):
    """`--synth-only DIR` 的 DIR 经 `args.synth_only` 交给 provider（前端不建目录、不碰模板）。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    m.main(["deploy", "--synth-only", "/tmp/out"])
    assert prov.calls[0][1].synth_only == "/tmp/out"


def test_three_actions_are_mutually_exclusive(monkeypatch):
    """`--diff` / `--synth-only` / `--bootstrap` 三个动作互斥（同时给 → argparse 以退出码 2 结束，不猜意图）。"""
    _patch_eps(monkeypatch, _FakeEP("aws", _StubProvider()))
    with pytest.raises(SystemExit) as e:
        m.main(["deploy", "--diff", "--bootstrap"])
    assert e.value.code == 2


def test_provider_exit_code_is_passed_through(monkeypatch):
    """退出码原样透传（provider 里 cdk 的失败码不被压成前端自己的码）。"""
    prov = _StubProvider(rc=7)
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(["deploy"]) == 7


def test_cli_version_is_handed_to_provider(monkeypatch):
    """CLI 把**自己的**发行版本放进 `args.version` 供 provider 写后端的版本戳（ADR 0037 决策 6「版本戳」），只作事实。"""
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    m.main(["deploy"])
    assert prov.calls[0][1].version == m._installed_version()


def test_cli_version_is_none_when_gherkai_is_not_installed(monkeypatch):
    """未装成包时前端交给 provider 的是 None，不是 `--version` 显示用的占位串：provider 据此写下 unknown（ADR 0037 决策 6
    「版本戳」）。占位串本身是合法的 PEP 440 版本，交过去就会被当作一个真实的发行版本记进后端。"""
    monkeypatch.setattr(m, "_installed_version", lambda: None)
    prov = _StubProvider()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    m.main(["deploy"])
    assert prov.calls[0][1].version is None


def test_provider_subverb_seam_takes_precedence(monkeypatch):
    """0038 的子动词接缝：provider 在 `add_arguments` 里挂 subparser + `set_defaults(_deploy_verb=…)`，
    前端先看它、不再走默认的真部署（`gherkai deploy push-worker …` 那族命令的实现全在 provider 一侧、前端没有对应代码）。"""
    seen: list[str] = []

    class _WithVerb(_StubProvider):
        def add_arguments(self, parser):
            super().add_arguments(parser)
            verbs = parser.add_subparsers(dest="worker_verb")  # 不设 required：裸 deploy 仍走真部署
            pw = verbs.add_parser("push-worker")
            pw.add_argument("image")
            pw.set_defaults(_deploy_verb=lambda args: (seen.append(args.image), 0)[1])

    prov = _WithVerb()
    _patch_eps(monkeypatch, _FakeEP("aws", prov))
    assert m.main(["deploy", "push-worker", "img:tag"]) == 0
    assert seen == ["img:tag"] and not prov.calls  # 走了子动词、没走 provider.deploy
    assert m.main(["deploy"]) == 0 and [c[0] for c in prov.calls] == ["deploy"]  # 裸 deploy 仍是真部署


# ---- 不变量 ----

def test_help_works_without_provider_and_explains_why(monkeypatch, capsys):
    """`deploy --help` **恒可用**（帮助不该因没装 provider 而失败），且 epilog 自陈「选项为何没列出来」。"""
    _patch_eps(monkeypatch)
    with pytest.raises(SystemExit) as e:
        m.main(["deploy", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "--diff" in out and "gherkai[deploy-aws]" in out


def test_destroy_description_lists_what_survives_and_how_to_remove_the_device_farm_project():
    """`destroy` 的说明列齐不随 stack 删除的东西：数据类资源，以及部署时建立的 Device Farm 项目（含会话记录与录像）和它的手动删除命令。

    项目由 deploy 在 cdk 之前建立、不归 stack 管理（ADR 0033 RETAIN 段、ADR 0051 决策 10）；说明里漏了它，拆完以为已清干净的部署方
    会留下一个仍保存录像的项目。删除命令的区域是 Device Farm 唯一的区域，与后端所在区域无关。
    """
    sub = argparse.ArgumentParser(prog="gherkai").add_subparsers(dest="cmd")
    dp.add_parsers(sub)
    desc = sub.choices["destroy"].description
    flat = desc.replace("\n", "")   # 说明是手工分行的，按词核对时去掉换行
    for item in ("runs 表", "事件表", "产物桶", "ECR 仓库", "Device Farm 项目", "会话记录", "录像"):
        assert item in flat, item
    # 命令独占一行：照抄即可执行
    command = f"aws devicefarm delete-project --region {names.DEVICE_FARM_REGION} --arn <项目 ARN>"
    assert command in [line.strip() for line in desc.splitlines()]
    # 拆除后 SSM 里的 ARN 已随 stack 删除，说明要先给出查 ARN 的命令；它分两行、靠续行反斜杠连成一条，照抄即可执行
    lines = [line.strip() for line in desc.splitlines()]
    head = f"aws devicefarm list-projects --region {names.DEVICE_FARM_REGION} \\"
    assert head in lines
    assert lines[lines.index(head) + 1] == "--query 'projects[].[name,arn]' --output text"


def test_cli_does_not_import_aws_cdk(monkeypatch):
    """**前端不 import `aws_cdk`**（jsii 绑定，import 即起 node 子进程，ADR 0037 决策 6）。

    做法是往 `sys.modules` 放一个毒化条目（值为 `None` 时 `import aws_cdk` 立即 ImportError），**不是**事后断言
    `"aws_cdk" not in sys.modules`——后者依赖「本 session 没有别的测试 import 过它」，而 provider 包自己的
    CDK 合成测试就会 import 它，运行全量时那种断言会因执行顺序假失败。毒化条目与执行顺序无关：前端一旦真的 import 它就失败。
    只测前端这半边（provider 被 stub）：真 provider 的 import 面由它自己守（其模块头写明了同一条）。
    """
    monkeypatch.setitem(sys.modules, "aws_cdk", None)
    _patch_eps(monkeypatch, _FakeEP("aws", _StubProvider()))
    with pytest.raises(SystemExit):  # --help 路径（贴 flag + 打帮助）
        m.main(["deploy", "--help"])
    assert m.main(["deploy"]) == 0   # 真分派路径同样不碰它


def test_non_deploy_command_does_not_load_any_provider(monkeypatch):
    """非 deploy/destroy 的子命令**不碰 provider 发现面**——否则每次 `gherkai run` 都付一次 provider import。"""
    def _boom(**kwargs):
        raise AssertionError("非部署子命令不该去发现 provider")

    monkeypatch.setattr(dp, "entry_points", _boom)
    assert m.main(["list-engines"]) == 0


def test_readonly_flags_cannot_be_combined_with_a_provider_subverb(monkeypatch, capsys):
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
        assert m.main(["deploy", *flags, "push-worker", "img:tag"]) == 2, flags
        err = capsys.readouterr().err
        assert flags[0] in err, flags
        # 两条出路都得说出来，否则诊断退化成只回显 flag 名：去掉 flag 走子命令 / 不带子命令单独执行这个只读动作。
        assert "去掉它再运行子命令" in err, flags
        assert "不带子命令单独执行" in err, flags
        # 诊断只许指代、不许自造命令：--synth-only 还要带输出目录、--bootstrap 也不产出变更集，
        # 把 flag 套进 `gherkai deploy <flag>` 模板会给出照抄即失败或答非所问的指令。
        assert "看变更集" not in err, flags
        assert f"gherkai deploy {flags[0]}" not in err, flags
    assert seen == [] and not prov.calls  # 子动词与 provider 的四路都没被调


def test_provider_init_failure_is_named_not_traceback(monkeypatch, capsys):
    """entry point 指向类、但实例化失败（provider 的 __init__ 依赖缺失）→ 同「装了但不可用」的诊断，不直接输出 traceback。"""

    class _Broken(_StubProvider):
        def __init__(self):
            raise RuntimeError("provider 初始化失败：缺 X")

    _patch_eps(monkeypatch, _FakeEP("aws", _Broken))
    assert m.main(["deploy"]) == 2
    err = capsys.readouterr().err
    assert "stub_aws.cli:Provider" in err and "RuntimeError" in err

"""部署命令入口装置（`_deploy_exits.py`）自己的用例：每一项替身换在模块头写的那一层，记下的调用与固定的输入是用例拿去比对的那些。

每条用例从命令行的 main 进入（经 `DeployRig.run`），比对整份出口与这一项替身记下的整份调用或读回的整份记录。AWS 在 moto 上。
"""
from __future__ import annotations

import json
import os
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import data_versions as dv
from gherkai_runtime import devicefarm, textui

from gherkai_deploy_aws.container import ImageInfo

import _deploy_exits
from _deploy_exits import (
    DEVICE_FARM_PROJECT,
    FIXED_NOW,
    WORK_DIR,
    Cdk,
    CdkCall,
    DeployRig,
    DeviceFarm,
    cdk_executable,
    fixed_clock,
    shells_of,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import AwsRequest, Dir, Exit, File, Table, aws_requests, file_ops, json_doc, parse_output, tree  # noqa: E402

REGION = "us-east-1"
ACCOUNT = "123456789012"   # moto 的固定账号
APP = f"{shlex.quote(sys.executable)} -m gherkai_deploy_aws.app"   # 生成的 cdk.json 里的 app：当前解释器执行本包的 CDK app
DIGEST = "sha256:" + "d" * 64
LOCAL_DV = json.dumps(dv.local_data_versions())
# 生成的 cdk.json 的整份内容：app 与本包固定的那一组 CDK 特性开关（逐字写出，取值见 cli.CDK_FEATURE_FLAGS 的注释）
CDK_JSON = json.dumps({"app": APP, "context": {
    "@aws-cdk/aws-lambda:recognizeLayerVersion": True,
    "@aws-cdk/core:checkSecretUsage": True,
    "@aws-cdk/aws-iam:minimizePolicies": True,
    "@aws-cdk/core:validateSnapshotRemovalPolicy": True,
    "@aws-cdk/aws-ecs:disableExplicitDeploymentControllerForCircuitBreaker": True,
    "@aws-cdk/core:target-partitions": ["aws", "aws-cn"],
}}, indent=2) + "\n"
WHERE = ["--prefix", "dx-", "--region", REGION]


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    for var, value in (("AWS_ACCESS_KEY_ID", "t"), ("AWS_SECRET_ACCESS_KEY", "t"), ("AWS_DEFAULT_REGION", REGION),
                       ("AWS_REGION", REGION)):
        monkeypatch.setenv(var, value)
    for var in ("AWS_PROFILE", "AWS_RESOURCE_PREFIX"):
        monkeypatch.delenv(var, raising=False)


class _Engine:
    """容器引擎替身：探活可用；打过 tag 的目标引用 inspect 得到 linux/amd64 与 novaact 的两个镜像标注；推送给出 DIGEST。调用按先后记进
    `calls`。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.tagged: set[str] = set()

    def probe(self):
        self.calls.append(("probe",))
        return None

    def tag(self, src, dst):
        self.calls.append(("tag", src, dst))
        self.tagged.add(dst)

    def inspect(self, ref):
        self.calls.append(("inspect", ref))
        caps = {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}
        return ImageInfo(exists=ref in self.tagged, os="linux", architecture="amd64",
                         labels={"gherkai.worker-protocol-version": str(WORKER_PROTOCOL_VERSION),
                                 "gherkai.worker-capabilities": json.dumps(caps)})

    def login(self, registry, username, password):
        self.calls.append(("login", registry, username))

    def push(self, ref):
        self.calls.append(("push", ref))
        return DIGEST

    def pull(self, ref, *, platform=None):
        self.calls.append(("pull", ref, platform))


def _seed(*, engines=("novaact",), data_versions: bool = True) -> dict[str, str]:
    """前缀 dx- 下各引擎的后端：ECR 仓库、模板 revision 与模板参数，`data_versions` 为真时另写与本机相同的数据版本 → {引擎: 模板 ARN}。"""
    ssm, ecs = boto3.client("ssm", region_name=REGION), boto3.client("ecs", region_name=REGION)
    if data_versions:
        ssm.put_parameter(Name="/dx-backend/data-versions", Value=LOCAL_DV, Type="String")
    templates = {}
    for engine in engines:
        boto3.client("ecr", region_name=REGION).create_repository(repositoryName=f"dx-{engine}-worker")
        templates[engine] = ecs.register_task_definition(
            family=f"dx-{engine}-worker", requiresCompatibilities=["FARGATE"], networkMode="awsvpc", cpu="1024", memory="2048",
            containerDefinitions=[{"name": f"{engine}-worker", "memory": 2048,
                                   "image": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/dx-{engine}-worker:latest"}],
        )["taskDefinition"]["taskDefinitionArn"]
        ssm.put_parameter(Name=f"/dx-backend/worker-template/{engine}", Value=templates[engine], Type="String")
    return templates


def _seed_novaact() -> str:
    return _seed()["novaact"]


def _pushed(revision: str) -> Exit:
    """push-worker 推送成功时的整份出口（没有设默认指针、也没有可清理的 revision）：标准输出是点名引擎、variant、tag、digest 与 revision
    的那一块，标准错误是给读者的下一步那一句。"""
    return Exit(0, f"\n✓ novaact / variant login\n  tag       login\n  digest    {DIGEST}\n  revision  {revision}\n",
                "提交时用 --worker-variant login\n")


PUSH = ["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "login", *WHERE]
TARGET = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/dx-novaact-worker:login"


# ---- cdk ----

def test_cdk_records_the_whole_argv_the_env_and_the_work_dir_files_and_its_returncode_is_the_exit_code():
    """`deploy --diff` 在第一次部署的前缀上：cdk 以 5 结束，命令以 5 退出；`Cdk` 记下的是整份 argv（工作目录写成 WORK_DIR）、交给它的
    区域与 Lambda asset 目录，以及调用那一刻工作目录里只有生成的 cdk.json。标准错误是没有项目记录时的那一句。"""
    rig = DeployRig(release="1.4.0", cdk=Cdk(5))
    with mock_aws():
        got = rig.run(["deploy", "--diff", "--vpc", "vpc-0abc", *WHERE])
    assert got == Exit(5, "", (
        "提示：后端没有 Device Farm 项目记录（SSM 参数 /dx-backend/device-farm-project），用于计算变更集的模板按未启用设备支持生成、不含设备"
        "支持相关的授权与项目 ARN 参数；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会先按名称 dx-devices 找回或建立项目，实际变更"
        "会比这里多出这两部分。\n"))
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "diff", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=dx-", "-c", "version=1.4.0",
         "-c", "vpc_id=vpc-0abc", "-c", "device_farm_project=pending"],
        {"AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert rig.cdk.files == [{"cdk.json": CDK_JSON}]


# 交给 cdk 的环境 → 记下的 (env, dropped)；测试进程的环境是 `_ENV_AT_THE_CALL`
_ENV_AT_THE_CALL = {"AWS_REGION": REGION, "HOME": "/home/u", "KEEP": "1", "GONE": "2"}
_HANDED_TO_CDK = {
    "inherited": (None, {"AWS_REGION": REGION}, ()),
    "empty": ({}, {}, ("AWS_REGION", "GONE", "HOME", "KEEP")),
    "one-dropped-two-changed-two-added": (
        {"AWS_REGION": "eu-west-1", "HOME": "/elsewhere", "KEEP": "1", "NEW": "n", "GHERKAI_LAMBDA_ASSET_DIR": "<cwd>"},
        {"AWS_REGION": "eu-west-1", "HOME": "/elsewhere", "NEW": "n", "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR}, ("GONE",)),
}


@pytest.mark.parametrize("case", list(_HANDED_TO_CDK))
def test_cdk_records_what_the_environment_handed_to_it_differs_by(monkeypatch, tmp_path, case):
    """测试进程的环境只有四项时调用 `Cdk`：不给 env（cdk 继承测试进程的环境）时记下其中交给 cdk 的 region、没有丢掉的变量；给出空映射时
    记成空、继承来的四项都记为丢掉，不回落到继承的环境；给出丢掉一项、改了 region 与 HOME、加了两项的环境时，记下改过与加上的各项（工作
    目录写成 WORK_DIR；HOME 不在 `CDK_ENV_KEYS` 里，改过值同样记下）与丢掉的那一项，没有变的 KEEP 不记。"""
    given, env, dropped = _HANDED_TO_CDK[case]
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name, value in _ENV_AT_THE_CALL.items():
        monkeypatch.setenv(name, value)
    if given is not None:
        given = {k: str(tmp_path) if v == "<cwd>" else v for k, v in given.items()}
    cdk = Cdk(3)
    done = cdk(["cdk", "deploy"], cwd=str(tmp_path), env=given)
    assert ((done.args, done.returncode), cdk.calls, cdk.files) == (
        (["cdk", "deploy"], 3), [CdkCall(["cdk", "deploy"], env, dropped)], [{}])


def test_a_cdk_that_is_not_expected_fails_the_test_when_the_command_invokes_it():
    """不给 `cdk` 时这条命令不该调用 cdk：destroy 调到它即让用例失败（pytest 的失败，被测代码宽泛的 except 接不住）。"""
    rig = DeployRig(release="1.4.0")
    with mock_aws(), pytest.raises(pytest.fail.Exception) as failed:
        rig.run(["destroy", "--vpc", "new", "--yes", *WHERE])
    assert str(failed.value) == "这条命令不该调用 cdk：" + repr([
        cdk_executable(), "destroy", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=dx-", "-c", "version=1.4.0",
        "-c", "device_farm_project=pending", "--force"])


_DEV = "1.6.0.dev2"
_DEV_SKIP = (f"警告：CLI 版本 {_DEV} 不是纯发行版（含 .dev/.post/本地段）——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
             "     dev 版要能运行：本地 build 一份镜像后 `gherkai deploy --provider aws push-worker --prefix dx- --region us-east-1 "
             "<镜像> --engine <e> --variant base`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 "
             "`--worker-variant base`，或推那个同名 variant）。\n")


@pytest.mark.parametrize("writes, code, out, said, params", [
    (True, 0, "已保留默认 worker 镜像 variant `base`（部署不改动已有的默认设置）\n各 variant 的 worker 运行配置已是最新，无需更新\n",
     _DEV_SKIP, {"/dx-backend/data-versions": json.dumps(dv.local_data_versions(), separators=(",", ":")), "/dx-backend/version": _DEV}),
    (False, 1, "", None, {}),
], ids=["writes_params", "no_writes"])
def test_writes_params_puts_the_stamp_and_the_data_versions_after_a_successful_deploy(writes, code, out, said, params):
    """`writes_params` 为真时，以 0 结束的 `deploy` 像 stack 那样写下版本戳与数据版本参数（数据版本按 stack 的写法：本机三个值、键按
    约定的次序、不带空白），cdk 之后的各步重读数据版本比得上、照常做完（开发版本跳过基础镜像同步，那一句警告在标准错误上）；为假时
    什么都不写，各步开头的重读读不到数据版本、以 1 结束，说明在标准错误上、标准输出为空。前缀下的参数读回整份。"""
    rig = DeployRig(release=_DEV, cdk=Cdk(0, writes_params=writes))
    with mock_aws():
        templates = _seed(engines=("novaact", "midscene"), data_versions=False)
        ssm = boto3.client("ssm", region_name=REGION)
        ssm.put_parameter(Name="/dx-backend/worker-default", Value="base", Type="String")
        got = rig.run(["deploy", "--vpc", "new", *WHERE])
        stored = ssm.get_parameters_by_path(Path="/dx-backend/", Recursive=True)["Parameters"]
    if said is None:
        local = dv.local_data_versions()
        said = ("本次部署的 stack 已生效，在区域 us-east-1 的 /dx-backend/data-versions 读不到后端现在记下的数据版本："
               f"run 记录格式版本 后端未记下 · 本次 {local['run_record_format']}；"
               f"worker 协议版本 后端未记下 · 本次 {local['worker_protocol']}；"
               f"云端后端接口版本 后端未记下 · 本次 {local['backend_interface']}"
               f"（后端没有记下发行版本，本次是 gherkai {_DEV}）。本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。"
               "数据版本相同的两方才能一起使用。\n")
    assert got == Exit(code, out, f"沿用 Device Farm 里已有的同名项目 dx-devices：{DEVICE_FARM_PROJECT}\n{said}")
    assert {p["Name"]: p["Value"] for p in stored} == {
        "/dx-backend/worker-default": "base", "/dx-backend/worker-template/novaact": templates["novaact"],
        "/dx-backend/worker-template/midscene": templates["midscene"], **params}


_BOOTSTRAP_HINT = ("提示：cdk deploy 失败原因见上方 cdk 输出。首次在某账户/region 部署最常见的一种是环境未 bootstrap——若报错提到 bootstrap，"
                   "先运行 `gherkai deploy --provider aws --prefix dx- --region us-east-1 --bootstrap`。\n")


@pytest.mark.parametrize("argv, rc, err, verb, project", [
    (["deploy", "--vpc", "new", *WHERE], 1,
     f"沿用 Device Farm 里已有的同名项目 dx-devices：{DEVICE_FARM_PROJECT}\n{_BOOTSTRAP_HINT}", "deploy", DEVICE_FARM_PROJECT),
    (["deploy", "--diff", "--vpc", "new", *WHERE], 0,
     "提示：后端没有 Device Farm 项目记录（SSM 参数 /dx-backend/device-farm-project），用于计算变更集的模板按未启用设备支持生成、不含设备"
     "支持相关的授权与项目 ARN 参数；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会先按名称 dx-devices 找回或建立项目，实际变更"
     "会比这里多出这两部分。\n", "diff", "pending"),
], ids=["deploy_ends_with_1", "diff_ends_with_0"])
def test_writes_params_writes_nothing_unless_a_deploy_ends_with_0(argv, rc, err, verb, project):
    """`writes_params` 只在以 0 结束的 `deploy` 之后写：cdk deploy 以 1 结束时、`deploy --diff` 以 0 结束时都不写，命令照常以 cdk 的
    退出码结束（cdk 之后的各步没有执行，标准输出为空）。cdk 的整份调用只有那一次；前缀下的参数读回整份，只有用例摆下的模板参数。"""
    rig = DeployRig(release=_DEV, cdk=Cdk(rc, writes_params=True))
    with mock_aws():
        templates = _seed(engines=("novaact",), data_versions=False)
        got = rig.run(argv)
        stored = boto3.client("ssm", region_name=REGION).get_parameters_by_path(Path="/dx-backend/", Recursive=True)["Parameters"]
    assert got == Exit(rc, "", err)
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), verb, "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=dx-", "-c", f"version={_DEV}",
         "-c", f"device_farm_project={project}"],
        {"AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert {p["Name"]: p["Value"] for p in stored} == {"/dx-backend/worker-template/novaact": templates["novaact"]}


# ---- 容器引擎 ----

@pytest.mark.parametrize("ambient", [None, "podman"], ids=["unset", "set_where_the_tests_run"])
def test_the_container_engine_object_is_the_given_one_and_the_name_it_was_built_with_is_recorded(monkeypatch, ambient):
    """push-worker 拿到的容器引擎就是给定的那一个（它记下整份调用序列），构造时收到的名字是选项、环境变量都没给时的缺省 docker。执行
    测试的环境里设了 GHERKAI_CONTAINER_ENGINE（这里是 podman）时结果相同：装置在执行期间去掉它。"""
    if ambient is not None:
        monkeypatch.setenv("GHERKAI_CONTAINER_ENGINE", ambient)
    engine = _Engine()
    rig = DeployRig(release="1.4.0", container=engine)
    with mock_aws():
        template = _seed_novaact()
        got = rig.run(PUSH)
    revision = template.rpartition(":")[0] + ":2"
    assert got == _pushed(revision)
    assert engine.calls == [("probe",), ("tag", "acme:img", TARGET), ("inspect", TARGET),
                            ("login", f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com", "AWS"), ("push", TARGET)]
    assert rig.engines_built == ["docker"]


def test_an_unimplemented_container_engine_is_still_refused_by_the_real_resolution():
    """名字的选取与拒绝不在替身之内：环境变量给 podman 时（`container_engine_env`）push-worker 照常以 2 结束、说明是解析那一处给的整句，
    引擎对象没有构造。"""
    engine = _Engine()
    rig = DeployRig(release="1.4.0", container=engine, container_engine_env="podman")
    with mock_aws():
        got = rig.run(PUSH)
    assert got == Exit(2, "", "容器引擎 `podman` 未实装，当前支持：docker。podman 等 docker 兼容引擎尚未支持；需要的话请提 issue。\n")
    assert (rig.engines_built, engine.calls) == ([], [])


def test_without_a_container_any_use_of_the_engine_fails_the_test():
    """不给 `container` 时用到容器引擎即让用例失败：push-worker 在数据版本比对之后探活。"""
    rig = DeployRig(release="1.4.0")
    with mock_aws(), pytest.raises(pytest.fail.Exception) as failed:
        _seed_novaact()
        rig.run(PUSH)
    assert str(failed.value) == "这条命令不该用到容器引擎（probe）"


# ---- 本机发行版本与时钟 ----

@pytest.mark.parametrize("release, stamp", [("1.4.0", "1.4.0"), ("1.6.0.dev2", "1.6.0.dev2"), (None, "unknown")])
def test_the_release_is_what_the_front_hands_to_the_provider(release, stamp):
    """本机发行版本取 `release`，经前端交给 provider：destroy 交给 cdk 的版本戳是它，取不到（None）时是 unknown。"""
    rig = DeployRig(release=release, cdk=Cdk(0))
    with mock_aws():
        assert rig.run(["destroy", "--vpc", "default", "--yes", *WHERE]) == Exit(0, "", "")
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "destroy", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=dx-", "-c", f"version={stamp}",
         "-c", "use_default_vpc=true", "-c", "device_farm_project=pending", "--force"],
        {"AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]


@pytest.mark.parametrize("clock, pushed_at", [
    (None, "2026-09-08T12:00:00+00:00"),
    (fixed_clock(datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)), "2027-01-02T03:04:05+00:00"),
], ids=["default", "given"])
def test_the_clock_is_the_given_one_or_stops_at_the_fixed_instant(clock, pushed_at):
    """时钟取 `clock`，不给时停在 FIXED_NOW：push-worker 写下的对应关系记录里推送时间是它，记录读回整份。"""
    assert FIXED_NOW.isoformat() == "2026-09-08T12:00:00+00:00"
    rig = DeployRig(release="1.4.0", container=_Engine(), clock=clock)
    with mock_aws():
        template = _seed_novaact()
        got = rig.run(PUSH)
        record = boto3.client("ssm", region_name=REGION).get_parameter(Name="/dx-backend/worker-variant/novaact/login")
    family = template.rpartition(":")[0]
    assert got == _pushed(f"{family}:2")
    assert json_doc(record["Parameter"]["Value"], end="") == {
        "template_arn": f"{family}:1", "revision_arn": f"{family}:2", "digest": DIGEST, "pushed_at": pushed_at,
        "worker_protocol_version": WORKER_PROTOCOL_VERSION,
        "capabilities": {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}}


# ---- moto 没有生效时 ----

def test_a_run_outside_mock_aws_fails_before_the_command_executes_unless_on_a_real_account(capsys, monkeypatch):
    """没有摆 mock_aws 时 `run` 让用例失败，命令没有执行：没有建任何 AWS 句柄，两条流为空。`REAL_ACCOUNT` 置真（在真实账户上执行
    这批用例的装置这样做）之后这项核对不做，命令照常执行；这里用一条不读 AWS 的命令核后一半。"""
    rig = DeployRig(release="1.4.0")
    with pytest.raises(pytest.fail.Exception) as failed:
        rig.run(["deploy", "delete-worker", *WHERE])
    assert str(failed.value) == ("这条用例没有摆 mock_aws：部署命令建的是真实的 boto3 句柄，请求会发往真实的 AWS 端点。请在 mock_aws 之内调用 "
                                 "DeployRig.run")
    assert (rig.aws_built, tuple(capsys.readouterr())) == ([], ("", ""))
    monkeypatch.setattr(_deploy_exits, "REAL_ACCOUNT", True)
    assert rig.run(["deploy", "delete-worker", *WHERE]) == _delete_worker_not_yet("aws")


# ---- 前端、CloudFormation、AWS 句柄与 Device Farm ----

def _delete_worker_not_yet(entry_point: str) -> Exit:
    """前缀 dx-、区域 us-east-1 上 `deploy delete-worker` 的整份出口：这条命令不读 AWS，说明里的 `--provider` 是前端交下的 entry point 名。"""
    return Exit(2, "", (
        "`delete-worker` 尚未提供。\n"
        "将来提供时会沿用 push-worker 的同一套清理规则（revision 退休满一段时间、且没有未结束的 run 仍在使用时才实际删除），"
        "并一并回收被删 variant 的 ECR 标签、重推时被替换下来的旧镜像层与 worker 镜像映射。\n"
        f"当前可用的命令：`gherkai deploy --provider {entry_point} list-workers --prefix dx- --region us-east-1` 查看现有 variant 与"
        "待清理的 revision；重推同名 variant 会直接覆盖，无需先删除。\n"))


@pytest.mark.parametrize("entry_point", ["aws", "aws-front"])
def test_the_entry_point_name_is_the_one_the_front_hands_over(entry_point):
    """部署 provider 经 entry point 发现与加载；给出别的名字时前端交下的是它：delete-worker 的出路里的 `--provider` 带这个名字。"""
    rig = DeployRig(release="1.4.0", entry_point=entry_point)
    with mock_aws():
        got = rig.run(["deploy", "delete-worker", *WHERE])
    assert got == _delete_worker_not_yet(entry_point)


def _rig_attributes() -> list:
    """`DeployRig.run` 与 `deploy_main` 在执行期间换的每一个模块属性：(所在的模块或类, 名字)。"""
    import botocore.handlers
    import botocore.session

    import gherkai_cli.__main__ as cli_main
    from gherkai_cli import deploy as front
    from gherkai_deploy_aws import cli as provider_cli
    from gherkai_deploy_aws import container, workers

    return [(botocore.session.Session, "_register_data_loader"), (provider_cli, "subprocess"), (container, "ContainerEngine"),
            (devicefarm, "resolve_or_create_project"), (devicefarm, "verify_project"), (devicefarm, "_make_devicefarm_client"),
            (botocore.handlers, "BUILTIN_HANDLERS"), (workers, "make_aws"), (workers, "_utc_now"), (textui, "output_width"),
            (cli_main, "_installed_version"), (front, "entry_points")]


class _Arranged:
    """布置输入：用例换进一个模块属性的值。只认它本身（不另定义相等），显示的是它换掉的那个名字。"""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"<用例换进 {self.name} 的值>"


def test_the_process_state_the_rig_changes_is_restored_after_the_run(tmp_path):
    """执行之后装置撤回它在执行期间改的全部状态：环境变量（PATH、CDK 环境查询缓存的位置、容器引擎、本机时区）、本机时区的设置，与它换过
    的每一个模块属性（cdk 的子进程层、容器引擎的构造、Device Farm 的三处、CloudFormation 的事件处理、AWS 句柄的构造、时钟、表格宽度、
    发行版本、entry point 的发现与服务模型的读取器）都回到执行之前用例布置的样子。执行之前把这几项布置成这条用例自己的值（整份环境变量
    换成写出的一组，各模块属性换成用例新建的对象，CloudFormation 的事件处理换成一份新的列表），执行之后与写出的这份比：前面的用例留下的
    状态混不进期望。这里给出 entry_point、container_engine_env、width 与 tz，各项替身都装上。"""
    import botocore.handlers

    environ = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TZ": "UTC", "GHERKAI_CONTAINER_ENGINE": "podman", "AWS_REGION": REGION,
               "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull, "BOTO_CONFIG": os.devnull,
               "AWS_EC2_METADATA_DISABLED": "true"}
    arranged = [list(botocore.handlers.BUILTIN_HANDLERS) if name == "BUILTIN_HANDLERS" else _Arranged(name)
                for _, name in _rig_attributes()]
    try:
        with pytest.MonkeyPatch.context() as mp:
            for key in list(os.environ):
                mp.delenv(key)
            for key, value in environ.items():
                mp.setenv(key, value)
            time.tzset()
            for (owner, name), value in zip(_rig_attributes(), arranged):
                mp.setattr(owner, name, value)
            rig = DeployRig(release="1.4.0", entry_point="aws-front", container_engine_env="docker", width=60, tz="Asia/Shanghai")
            with mock_aws():
                got = rig.run(["deploy", "delete-worker", *WHERE])
            after = {"environ": dict(os.environ), "tzname": time.tzname,
                     "attributes": [getattr(owner, name) for owner, name in _rig_attributes()]}
    finally:
        time.tzset()   # 环境变量已随上面的撤回复原，本机时区跟着复原
    assert (got, after) == (_delete_worker_not_yet("aws-front"), {"environ": environ, "tzname": ("UTC", "UTC"), "attributes": arranged})


@pytest.mark.parametrize("stacks, stderr", [
    ({}, None),
    ({REGION: ["BackendStack-dx"]}, "stack BackendStack-dx 已存在，但 /dx-backend/vpc 没有 VPC 取值记录——这个部署早于 VPC 取值登记机制，"
     "本次 deploy 无从核对 `--vpc new` 是否与当初一致。这恰是最危险的那一次 deploy：取值给错会被当成新建一套网络、把在用的整套换掉。\n"
     "出路：① 先 `gherkai deploy --provider aws --prefix dx- --region us-east-1 --diff …`（带同一组 flag）核对变更集；"
     "② 确认无误后带 `--allow-vpc-change` 放行这一次。\n"),
    ({"eu-west-1": ["BackendStack-dx"]}, None),
], ids=["absent", "present", "only_in_another_region"])
def test_describe_stacks_is_answered_from_the_given_stacks_at_the_sdk_boundary(monkeypatch, stacks, stderr):
    """CloudFormation 的 DescribeStacks 按 `stacks` 里命令所在区域的那一组作答、请求照样经过 SDK 的调用边界：stack 不在时（另一个区域
    里有同名的 stack 也算不在）deploy 当第一次部署往下走（这里 cdk 以 1 结束，只看 cdk 之前），在时读 VPC 取值记录、没有记录即以 2
    结束。整份请求序列逐个比。"""
    rig = DeployRig(release="1.6.0.dev2", cdk=Cdk(1), stacks=stacks)
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--vpc", "new", *WHERE])
        seen = list(requests)
    describe = AwsRequest("cloudformation", "DescribeStacks", {"StackName": "BackendStack-dx"})
    vpc = AwsRequest("ssm", "GetParameter", {"Name": "/dx-backend/vpc"})
    project = AwsRequest("ssm", "GetParameter", {"Name": "/dx-backend/device-farm-project"})
    if stderr is not None:
        assert (got, seen) == (Exit(2, "", stderr), [describe, vpc])
    else:
        assert seen == [describe, project]
        assert got == Exit(1, "", f"沿用 Device Farm 里已有的同名项目 dx-devices：{DEVICE_FARM_PROJECT}\n{_BOOTSTRAP_HINT}")


def test_describe_stacks_is_signed_before_it_is_answered(monkeypatch, tmp_path):
    """DescribeStacks 作答之前照真实路径签名：环境里取不到任何凭证时（没有访问密钥，配置文件与凭证文件都不存在，不查实例元数据），
    deploy 停在读 stack 那一步、以 2 结束，说明是读不到 stack 的那一句；stack 在不在都一样。请求只有那一次 DescribeStacks，cdk 与
    Device Farm 都没有碰。"""
    rig = DeployRig(release=_DEV, stacks={REGION: ["BackendStack-dx"]})
    with mock_aws():
        for var in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "--vpc", "new", *WHERE])
        seen = list(requests)
    assert got == Exit(2, "", (
        "读不到后端 stack BackendStack-dx：Unable to locate credentials\n需要 cloudformation:DescribeStacks 权限，以及可用的凭证与 region。\n"))
    assert (seen, rig.device_farm.calls) == ([AwsRequest("cloudformation", "DescribeStacks", {"StackName": "BackendStack-dx"})], [])


def test_any_other_cloudformation_operation_fails_the_test():
    """CloudFormation 只有 DescribeStacks 一项替身：执行期间新建的会话上发出别的 CloudFormation 操作（这里由容器引擎替身在探活时发出
    ListStacks）即让用例失败，是 pytest 的失败，被测代码宽泛的 except 接不住。"""
    class Probing(_Engine):
        def probe(self):
            super().probe()
            boto3.session.Session(region_name=REGION).client("cloudformation").list_stacks()

    rig = DeployRig(release="1.4.0", container=Probing())
    with mock_aws(), pytest.raises(pytest.fail.Exception) as failed:
        _seed_novaact()
        rig.run(PUSH)
    assert str(failed.value) == "测试装置没有这个 CloudFormation 操作的替身：before-call.cloudformation.ListStacks"


def test_shells_take_the_place_of_the_clients_make_aws_builds_and_the_asked_target_is_recorded():
    """`shells` 里的壳换进 `workers.make_aws` 建出的那一组，裸的 client 用生产建的；`aws_built` 记下被要的 (region, profile)。这里的壳
    让读数据版本参数失败：list-workers 以 2 结束、说明是读取失败的那一句，在标准错误上。"""
    from botocore.exceptions import ClientError

    from gherkai_deploy_aws import workers

    class Denied:
        """读参数一律被拒的 SSM 壳，其余照旧交给里面的 client。"""

        def __init__(self, inner):
            self._inner = inner

        def get_parameter(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetParameter")

        def __getattr__(self, item):
            return getattr(self._inner, item)

    with mock_aws():
        shell = Denied(boto3.client("ssm", region_name=REGION))
        assert shells_of(workers.Aws(ssm=shell, ecs=boto3.client("ecs", region_name=REGION), ecr=None, ddb=None)) == {
            "ssm": shell, "ecr": None, "ddb": None}
        rig = DeployRig(release="1.4.0", shells={"ssm": shell})
        got = rig.run(["deploy", "list-workers", *WHERE])
    assert got == Exit(2, "", (
        f"在区域 {REGION} 读取 /dx-backend/data-versions（这个后端记下的数据版本）失败：An error occurred (AccessDeniedException) when "
        "calling the GetParameter operation: no。请核对前缀、凭证、权限与区域后重新执行。\n"))
    assert rig.aws_built == [(REGION, None)]


def test_the_device_farm_stand_in_answers_the_resolution_and_records_the_call():
    """deploy 在 cdk 之前找回或建立项目：替身按给定的结果作答（这里是新建），记下前缀、profile 与 SSM 里读到的记录；交给 cdk 的
    context 里是这个 ARN。"""
    created = "arn:aws:devicefarm:us-west-2:123456789012:project:created-1"
    farm = DeviceFarm(resolution=devicefarm.ProjectResolution(arn=created, source="created"))
    rig = DeployRig(release="1.6.0.dev2", cdk=Cdk(1), device_farm=farm)
    with mock_aws():
        got = rig.run(["deploy", "--vpc", "new", *WHERE])
    assert got == Exit(1, "", (
        f"已在 Device Farm（us-west-2）建立项目 dx-devices：{created}\n"
        "提示：cdk deploy 失败原因见上方 cdk 输出。首次在某账户/region 部署最常见的一种是环境未 bootstrap——若报错提到 bootstrap，"
        "先运行 `gherkai deploy --provider aws --prefix dx- --region us-east-1 --bootstrap`。\n"))
    assert farm.calls == [("resolve_or_create_project", "dx-", None, None)]
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "deploy", "--app", APP, "--output", f"{WORK_DIR}/cdk.out", "-c", "prefix=dx-", "-c", f"version={_DEV}",
         "-c", f"device_farm_project={created}"],
        {"AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]


def test_the_cdk_context_cache_of_the_user_is_neither_read_nor_written(monkeypatch, tmp_path):
    """CDK 环境查询缓存的位置指向这一次执行自己的临时目录：使用者的缓存目录里已有这个前缀的缓存时，cdk 的工作目录里没有它（没有被
    复制进去），执行期间使用者的缓存目录之下没有任何文件操作（建了又删的也在内），执行之后它原样未变、缓存目录里也没有多出别的文件。"""
    user_cache = tmp_path / "user-cache"
    cached = user_cache / "gherkai" / "cdk-context" / "dx-cdk.context.json"
    cached.parent.mkdir(parents=True)
    cached.write_text('{"vpc-provider:account=1": "使用者的缓存"}\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CACHE_HOME", str(user_cache))
    rig = DeployRig(release="1.4.0", cdk=Cdk(0))
    with mock_aws(), file_ops(user_cache) as ops:
        assert rig.run(["destroy", "--vpc", "new", *WHERE]) == Exit(0, "", "")
    assert ops == []
    assert rig.cdk.files == [{"cdk.json": CDK_JSON}]
    assert tree(user_cache) == {
        ".": Dir(), "gherkai": Dir(), "gherkai/cdk-context": Dir(),
        "gherkai/cdk-context/dx-cdk.context.json": File('{"vpc-provider:account=1": "使用者的缓存"}\n'.encode("utf-8"))}


_DESKTOP_WEB = [{"device": "desktop", "ui_kinds": ["web"]}]


def _listed_once(rig: DeployRig, targets=_DESKTOP_WEB) -> Exit:
    """前缀 dx- 的后端上只有 novaact 的一条记录（推送时刻 2026-09-08T12:00:00+00:00，能力里的测试目标是 `targets`），从命令行入口执行
    一次 list-workers。"""
    with mock_aws():
        family = _seed_novaact().rpartition(":")[0]
        record = {"template_arn": f"{family}:1", "revision_arn": f"{family}:2", "digest": DIGEST,
                  "pushed_at": "2026-09-08T12:00:00+00:00", "worker_protocol_version": WORKER_PROTOCOL_VERSION,
                  "capabilities": {"engine": "novaact", "targets": targets}}
        boto3.client("ssm", region_name=REGION).put_parameter(
            Name="/dx-backend/worker-variant/novaact/login", Value=json.dumps(record), Type="String")
        return rig.run(["deploy", "list-workers", *WHERE])


def _listing(shown_at: str, targets_cell: str = "桌面网页") -> list:
    """`_listed_once` 那一套后端上 list-workers 的整份人读输出（`parse_output` 的结果），推送时间一格是 `shown_at`，支持的测试目标一格
    是 `targets_cell`（折了行的格以换行连接各行）。"""
    deploy = "gherkai deploy --provider aws --prefix dx- --region us-east-1 …"
    push = "gherkai deploy --provider aws push-worker --prefix dx- --region us-east-1 <镜像> --engine midscene --variant <名>"
    return [
        f"prefix dx-    后端的 worker 协议版本 {WORKER_PROTOCOL_VERSION}    后端没有记下发行版本    默认 variant （未初始化——运行一次 {deploy}）",
        "",
        "== novaact（family dx-novaact-worker，ECR repo dx-novaact-worker）==",
        Table(["variant", "digest", "推送时间（本地）", "worker 协议版本", "支持的测试目标", "会话预热", "revision"],
              [["login", "sha256:dddddddddddd", shown_at, str(WORKER_PROTOCOL_VERSION), targets_cell, "不支持", "dx-novaact-worker:2"]]),
        "",
        "== midscene（family dx-midscene-worker，ECR repo dx-midscene-worker）==",
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{push}` 推一个）",
    ]


@pytest.mark.parametrize("tz, shown_at", [
    ("UTC", "2026-09-08 12:00:00"), ("Asia/Shanghai", "2026-09-08 20:00:00"), ("America/Los_Angeles", "2026-09-08 05:00:00"),
])
def test_the_local_zone_is_the_given_one(tz, shown_at):
    """本机时区取 `tz`：list-workers 把推送时刻换算到它（三个时区里至少两个与执行测试的机器不同），整份人读输出逐行逐格比。"""
    got = _listed_once(DeployRig(release="1.4.0", tz=tz))
    assert (got.code, parse_output(got.out), got.err) == (0, _listing(shown_at), "")


def test_the_local_zone_of_the_test_process_is_restored_after_the_run():
    """执行之后本机时区复原：执行测试的进程在 UTC，装置按 Asia/Shanghai 执行一次 list-workers（推送时间按东八区写出），之后 time
    模块记着的本机时区（与 UTC 的差、时区名）回到 UTC，不留给后面的用例。C 库换算本机时间时会重读 TZ，环境变量撤回即生效；time 模块的
    这几项只在 tzset 时更新，所以比的是它们。"""
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("TZ", "UTC")
            time.tzset()
            got = _listed_once(DeployRig(release="1.4.0", tz="Asia/Shanghai"))
            after = (time.timezone, time.altzone, time.daylight, time.tzname)
    finally:
        time.tzset()
    assert (got.code, parse_output(got.out), got.err, after) == (
        0, _listing("2026-09-08 20:00:00"), "", (0, 0, 0, ("UTC", "UTC")))


def test_a_stand_in_the_path_lookup_does_not_choose_fails_the_test_before_the_command_runs(monkeypatch, tmp_path):
    """PATH 查找没有选中 cdk 的替身时（这里把替身改成不可执行，与放在不允许执行文件的文件系统上时相同；PATH 上别的目录里也没有 cdk
    与 npx），装置在执行命令之前让用例失败，cdk 一次都没有调用。"""
    monkeypatch.setenv("PATH", str(tmp_path))
    stand_in = Path(cdk_executable())
    rig = DeployRig(release="1.4.0", cdk=Cdk(0))
    stand_in.chmod(0o644)
    try:
        with mock_aws(), pytest.raises(pytest.fail.Exception) as failed:
            rig.run(["deploy", "--diff", "--vpc", "new", *WHERE])
    finally:
        stand_in.chmod(0o755)
    assert (str(failed.value), rig.cdk.calls) == (
        f"PATH 查找没有选中测试装置的 cdk 与 node 替身（cdk 的调用前缀是 []，node 是 {stand_in.with_name('node')}），放替身的临时"
        "目录可能不允许执行文件。装置没有执行这条命令，免得调用到机器上真实的 cdk。", [])


# 收集期取到的真实现：各包共用的测试环境在用例执行时才把它换成固定的宽度
_REAL_OUTPUT_WIDTH = textui.output_width


@pytest.mark.parametrize("width, cell", [
    (None, "桌面网页、Android 网页、Android 应用（会话上限 60 分钟）"),
    (60, "桌面网页、Androi\nd 网页、Android\n应用（会话上限\n60 分钟）"),
], ids=["not_a_terminal", "width_60"])
def test_the_table_width_is_the_given_one_and_otherwise_does_not_wrap(monkeypatch, width, cell):
    """表格的宽度：这条用例撤回共用测试环境固定宽度的替身，宽度由生产的判断取。不给 `width` 时标准输出不是终端（装置在执行期间把它
    接到临时文件），不折行；给出 60 时表按放得下标识列的最小宽度输出，支持的测试目标一格在格内折行。整份人读输出逐行逐格比（折了行的格
    以换行连接各行）。"""
    monkeypatch.setattr(textui, "output_width", _REAL_OUTPUT_WIDTH)
    targets = [*_DESKTOP_WEB, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 3600}]
    got = _listed_once(DeployRig(release="1.4.0", width=width), targets=targets)
    assert (got.code, parse_output(got.out), got.err) == (0, _listing("2026-09-08 12:00:00", cell), "")


# ── 各包同一套测试环境（cli/tests/_test_environment.py）──────────────────────

# 宿主设下、各包的测试环境要去掉或盖掉的环境变量：凭证来源、端点与按服务的端点覆盖、忽略端点设置的开关、SDK 的重试设置、region、
# 实例元数据开关，生产代码读的别的设置（项目配置文件、隧道令牌、steps 目录、引擎的拉起命令与工作目录、Nova Act 的超时、设备与 Device
# Farm、资源名前缀、容器引擎、Lambda 代码包的目录、cdk 的账号与 region、CDK 环境查询缓存的位置、颜色的三个变量、Nova Act worker 的事件
# 通道与产物落点与运行标识；带 `*` 的那两项各取一个具体的名字），标准库读的终端尺寸、解释器输出的颜色与 asyncio 的调试，与解释器
# 启动时读的警告设置。三个 AWS 文件另记内容
_HOST_SETTINGS = (
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3",
    "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "AWS_MAX_ATTEMPTS", "AWS_CREDENTIAL_FILE",
    "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_EC2_METADATA_DISABLED", "GHERKAI_CONFIG", "NGROK_AUTHTOKEN", "GHERKAI_STEPS_DIR",
    "GHERKAI_WORKER_NOVAACT_CMD", "GHERKAI_WORKER_MIDSCENE_CWD", "NOVA_ACT_TIMEOUT_S", "GHERKAI_ANDROID_DEVICE_ARN",
    "GHERKAI_IOS_DEVICE_ARN", "GHERKAI_DEVICE_FARM_PROJECT_ARN", "GHERKAI_APP_BUCKET", "AWS_RESOURCE_PREFIX", "GHERKAI_CONTAINER_ENGINE",
    "GHERKAI_LAMBDA_ASSET_DIR", "CDK_DEFAULT_ACCOUNT", "CDK_DEFAULT_REGION", "XDG_CACHE_HOME", "NO_COLOR", "FORCE_COLOR", "TERM",
    "EVENTS_FD", "EVENTS_DDB_TABLE", "GHERKAI_NO_ARTIFACTS", "RUN_ID", "COLUMNS", "LINES", "PYTHON_COLORS", "PYTHONASYNCIODEBUG",
    "PYTHONWARNINGS")
# 宿主给生产代码读的别的设置、标准库与解释器设下的值（凭证、端点与 SDK 设置一类另在 `_host_with_credentials` 里给出）
_HOST_PRODUCTION_SETTINGS = {
    "GHERKAI_STEPS_DIR": "/host/steps", "GHERKAI_WORKER_NOVAACT_CMD": "host-novaact-worker", "GHERKAI_WORKER_MIDSCENE_CWD": "/host",
    "NOVA_ACT_TIMEOUT_S": "7", "GHERKAI_ANDROID_DEVICE_ARN": "arn:host-android", "GHERKAI_IOS_DEVICE_ARN": "arn:host-ios",
    "GHERKAI_DEVICE_FARM_PROJECT_ARN": "arn:host-project", "GHERKAI_APP_BUCKET": "host-bucket", "AWS_RESOURCE_PREFIX": "host-",
    "GHERKAI_CONTAINER_ENGINE": "podman", "GHERKAI_LAMBDA_ASSET_DIR": "/host/assets", "CDK_DEFAULT_ACCOUNT": "123456789012",
    "CDK_DEFAULT_REGION": "eu-west-3", "XDG_CACHE_HOME": "/host/cache", "NO_COLOR": "1", "FORCE_COLOR": "1", "TERM": "dumb",
    "EVENTS_FD": "9", "EVENTS_DDB_TABLE": "host-events", "GHERKAI_NO_ARTIFACTS": "1", "RUN_ID": "host-run", "COLUMNS": "40", "LINES": "10",
    "PYTHON_COLORS": "1", "PYTHONASYNCIODEBUG": "1", "PYTHONWARNINGS": "default"}

# 各包的测试目录下执行的探针：记下用例开始时它看到的上面那些环境变量、三个 AWS 文件的内容、凭证链能取到的访问密钥、SDK 不给 region 时
# 取到的 region 与人读渲染的颜色与宽度；前一条用例给一个具名 logger 加处理器、改级别、设 propagate=False、往能力自述的缓存里放一项，
# 留下一个标记文件，后一条用例先确认标记已在（两条的先后颠倒时它失败，不会在前一条什么也没有留下时照样通过），再记下那个 logger 的状态与缓存
_PROBE = r'''
import json, logging, os

KEYS = %r


def test_probe_a_leaves_logging_state_and_a_cached_value_behind():
    logger = logging.getLogger("probe.leaky")
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.CRITICAL)
    logger.propagate = False
    try:
        from gherkai_runtime import compose
    except ImportError:
        compose = None
    if compose is not None:
        compose._CAPABILITIES_CACHE[("novaact", None)] = {"engine": "novaact"}
    open(os.environ["PROBE_OUT"] + ".a-ran", "w").close()


def test_probe_b():
    import boto3

    assert os.path.exists(os.environ["PROBE_OUT"] + ".a-ran"), "前一条探针用例没有先执行"

    try:
        from gherkai_runtime import textui
        presentation = [textui.use_color(), textui.output_width()]
    except ImportError:
        presentation = None
    session = boto3.session.Session()
    credentials = session.get_credentials()
    files = {key: open(os.environ[key], "rb").read().decode("utf-8")
             for key in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG")}
    try:
        from gherkai_runtime import compose
        cache = dict(compose._CAPABILITIES_CACHE)
    except ImportError:
        cache = None
    leaky = logging.getLogger("probe.leaky")
    with open(os.environ["PROBE_OUT"], "w", encoding="utf-8") as fh:
        json.dump({"env": {key: os.environ.get(key) for key in KEYS}, "files": files,
                   "access_key": credentials.access_key if credentials else None, "region": session.region_name,
                   "presentation": presentation, "logger": [len(leaky.handlers), leaky.level, leaky.propagate], "cache": cache}, fh)
''' % (_HOST_SETTINGS,)
_PACKAGE_TESTS = ("cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests")
_REPO = Path(__file__).resolve().parents[2]


def _host_with_credentials(tmp_path: Path) -> dict[str, str]:
    """一台设了真实凭证与各项设置的机器的环境：`_HOST_SETTINGS` 的每一项都设了宿主的值（profile 名、密钥、容器与 web identity 凭证、
    端点覆盖、region、打开的实例元数据、项目配置文件、隧道令牌与生产代码读的别的设置），三个 AWS 文件指向宿主的文件，凭证文件与
    BOTO_CONFIG 里各有一份密钥。"""
    host = tmp_path / "host"
    host.mkdir()
    (host / "credentials").write_text("[host]\naws_access_key_id = AKIAHOSTFILE\naws_secret_access_key = s\n", encoding="utf-8")
    (host / "config").write_text("[profile host]\nregion = eu-west-1\n", encoding="utf-8")
    (host / "boto").write_text("[Credentials]\naws_access_key_id = AKIAHOSTBOTO\naws_secret_access_key = s\n", encoding="utf-8")
    (host / "token").write_text("host-web-identity-token", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "BOTO_", "GHERKAI_", "NGROK_")) and k not in _HOST_SETTINGS}
    return {**env, **_HOST_PRODUCTION_SETTINGS, "AWS_PROFILE": "host", "AWS_DEFAULT_PROFILE": "host", "AWS_ACCESS_KEY_ID": "AKIAHOSTENV", "AWS_SECRET_ACCESS_KEY": "s",
            "AWS_SESSION_TOKEN": "host-session", "AWS_SECURITY_TOKEN": "host-security",
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/host", "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://127.0.0.1:1/host",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN": "host-authorization", "AWS_WEB_IDENTITY_TOKEN_FILE": str(host / "token"),
            "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/host", "AWS_ROLE_SESSION_NAME": "host",
            "AWS_ENDPOINT_URL": "http://host.invalid", "AWS_ENDPOINT_URL_S3": "http://127.0.0.1:9",
            "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "false", "AWS_MAX_ATTEMPTS": "7", "AWS_CREDENTIAL_FILE": str(host / "credentials"),
            "AWS_REGION": "eu-west-2",
            "AWS_DEFAULT_REGION": "eu-west-1", "AWS_EC2_METADATA_DISABLED": "false",
            "AWS_SHARED_CREDENTIALS_FILE": str(host / "credentials"), "AWS_CONFIG_FILE": str(host / "config"),
            "BOTO_CONFIG": str(host / "boto"), "GHERKAI_CONFIG": str(host / "gherkai.toml"), "NGROK_AUTHTOKEN": "host-token"}


def _probed(tmp_path: Path, package_tests: str, env: dict[str, str]):
    """在仓库的测试装置的副本里（各包的 conftest.py、共用的 _test_environment.py 与它导入的 _exits.py、cli 的 conftest 导入的
    _fake_worker.py），于 package_tests 这个测试目录下执行一次探针（临时目录的根是 tmp_path/basetemp），返回它记下的整份记录（`json_doc`
    读出的值）。

    探针所在的 pytest 子进程不收输出、以退出码 0 为前提：它的报告带临时目录的路径、耗时与随所装的第三方库而变的弃用警告，不是这里
    要比的出口；出口是探针写下的记录。它以别的退出码结束时 `check=True` 让用例失败。它继承外层的两条流：在 pytest 缺省的捕获方式下，
    失败时它的报告出现在这条用例捕获的输出里。"""
    import subprocess

    mirror = tmp_path / "mirror"
    for rel in [f"{d}/conftest.py" for d in _PACKAGE_TESTS] + ["cli/tests/_test_environment.py", "cli/tests/_exits.py",
                                                                "cli/tests/_fake_worker.py"]:
        (mirror / rel).parent.mkdir(parents=True, exist_ok=True)
        (mirror / rel).write_bytes((_REPO / rel).read_bytes())
    probe = mirror / package_tests / "test_probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    out = tmp_path / f"probe-{package_tests.replace('/', '-')}.json"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'basetemp'}", str(probe)],
                   cwd=mirror, env={**env, "PROBE_OUT": str(out)}, stdin=subprocess.DEVNULL, check=True, timeout=120)
    return json_doc(out.read_bytes().decode("utf-8"), end="")


@pytest.mark.parametrize("package_tests", _PACKAGE_TESTS)
def test_every_package_gives_its_cases_the_same_environment_on_a_machine_with_real_credentials(tmp_path, package_tests):
    """执行测试的机器设了 AWS 的各种凭证来源（环境变量里的密钥、profile 名、容器与 web identity 凭证，凭证文件与 BOTO_CONFIG 里的
    密钥）、端点与按服务的端点覆盖、忽略端点设置的开关、SDK 的重试设置、region、打开的实例元数据、项目配置文件、隧道令牌、生产代码与
    Nova Act worker 读的别的设置、终端尺寸、解释器输出的颜色、asyncio 的调试与警告设置：各包的测试目录下，用例开始时看到的都是同一份
    环境：凭证类与端点、SDK 设置的变量都不在，AWS 的配置文件、凭证文件与 BOTO_CONFIG 指向空文件，实例元数据关掉，AWS_REGION 是
    us-east-1、AWS_DEFAULT_REGION 不在（SDK 只读后者，不给 region 时取不到），项目配置文件、隧道令牌、别的设置与标准库、解释器的那几项
    都不在，CDK 环境查询缓存的位置是这条用例自己的（探针会话临时目录之下的 xdg-cache/2，第二条用例），凭证链取不到宿主的任何凭证；有命令行渲染层的包关色、表格不按终端取宽；前一条用例留下的 logger 状态复原成缺省（没有处理器、级别不设、向上传播），能力自述的缓存是空的。core 的
    测试另由它自己的夹具盖上 moto 用的假凭证（testing）与 AWS_DEFAULT_REGION（us-east-1），这是用例自己摆的输入，不是宿主的设置。"""
    host = _host_with_credentials(tmp_path)
    assert [key for key in _HOST_SETTINGS if key not in host] == []   # 布置的前提：宿主设了列出的每一项
    got = _probed(tmp_path, package_tests, host)
    fake = package_tests == "core/tests"
    assert got == {
        "env": {"AWS_PROFILE": None, "AWS_DEFAULT_PROFILE": None, "AWS_ACCESS_KEY_ID": "testing" if fake else None,
                "AWS_SECRET_ACCESS_KEY": "testing" if fake else None, "AWS_SESSION_TOKEN": "testing" if fake else None,
                "AWS_SECURITY_TOKEN": "testing" if fake else None, "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": None,
                "AWS_CONTAINER_CREDENTIALS_FULL_URI": None, "AWS_CONTAINER_AUTHORIZATION_TOKEN": None,
                "AWS_WEB_IDENTITY_TOKEN_FILE": None, "AWS_ROLE_ARN": None, "AWS_ROLE_SESSION_NAME": None, "AWS_ENDPOINT_URL": None,
                "AWS_ENDPOINT_URL_S3": None, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": None, "AWS_MAX_ATTEMPTS": None,
                "AWS_CREDENTIAL_FILE": None, "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1" if fake else None,
                "AWS_EC2_METADATA_DISABLED": "true", "GHERKAI_CONFIG": None, "NGROK_AUTHTOKEN": None, "GHERKAI_STEPS_DIR": None,
                "GHERKAI_WORKER_NOVAACT_CMD": None, "GHERKAI_WORKER_MIDSCENE_CWD": None, "NOVA_ACT_TIMEOUT_S": None,
                "GHERKAI_ANDROID_DEVICE_ARN": None, "GHERKAI_IOS_DEVICE_ARN": None, "GHERKAI_DEVICE_FARM_PROJECT_ARN": None,
                "GHERKAI_APP_BUCKET": None, "AWS_RESOURCE_PREFIX": None, "GHERKAI_CONTAINER_ENGINE": None, "GHERKAI_LAMBDA_ASSET_DIR": None,
                "CDK_DEFAULT_ACCOUNT": None, "CDK_DEFAULT_REGION": None,
                "XDG_CACHE_HOME": str(tmp_path / "basetemp" / "xdg-cache" / "2"), "NO_COLOR": None, "FORCE_COLOR": None,
                "TERM": None, "EVENTS_FD": None, "EVENTS_DDB_TABLE": None, "GHERKAI_NO_ARTIFACTS": None, "RUN_ID": None, "COLUMNS": None,
                "LINES": None, "PYTHON_COLORS": None, "PYTHONASYNCIODEBUG": None, "PYTHONWARNINGS": None},
        "files": {"AWS_CONFIG_FILE": "", "AWS_SHARED_CREDENTIALS_FILE": "", "BOTO_CONFIG": ""},
        "access_key": "testing" if fake else None, "region": "us-east-1" if fake else None, "presentation": [False, 100_000],
        "logger": [0, 0, True], "cache": {}}

"""说明里给出的 `gherkai deploy` 一族命令带 `--provider` 与产生它的那条命令解析出的前缀、region 与 profile（ADR 0041 决策六「照抄的
部署命令」一条）。

产生说明的命令从使用者的入口执行（命令行入口 `main`，部署命令经它加载 AWS provider；运行侧另有 submit、doctor、list-runs、settle-runs），整份
输出与测试里写出的期望逐字比。期望里的命令取出之后，占位换成样例值（`<镜像>`、`<e>`、`<名>`、`<秒数>`；deploy 本身的省略号换成它必给的
`--vpc`），交给真实的命令行解析器（命令行入口的主 parser 加 AWS provider），核 `--provider` 解析为部署包登记的 entry point 名、解析出的
子命令与各选项（执行的动作按 deploy 前端的分派取：deploy 本身的命令是真部署，不是 `--diff`、`--bootstrap` 这类只读或准备动作），再按
部署命令自己的解析链（provider 的 `_resolve_target`）解析一次，核前缀、region 与 profile 与测试里写出的、产生它的命令该解析出的值相同。
环境变量 `AWS_RESOURCE_PREFIX` 与 `AWS_REGION` 设成另一套后端的值：照抄的命令少带定位的哪一项，解析出的就是另一套后端的那个值。

部署命令一侧，产生说明的命令有几种给法：前缀、region、profile 都由选项给出；前缀带空格、profile 以连字符开头（照抄的命令写成
`--profile=值`）；profile 取自环境变量 AWS_PROFILE（照抄的命令同样带上它）；只设了 SDK 自己读的 AWS_DEFAULT_PROFILE（profile 交给 SDK 的
缺省，照抄的命令不带）。运行侧（submit、doctor、list-runs、settle-runs）请部署方去做的命令带运行侧解析出的前缀、region 与 profile；
经命令行入口执行的运行侧命令另有一种给法，前缀、region 与 profile 只由项目配置文件给出，这时命令行原值是 None，照抄的命令里的值若取自
命令行原值，解析出的就是别的值。
"""
from __future__ import annotations

import json
import platform
import re
import shlex

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from gherkai_cli import __main__ as m
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_deploy_aws import names, workers
from gherkai_deploy_aws.cli import Provider
from gherkai_deploy_aws.container import ImageInfo
from gherkai_runtime import compose
from gherkai_runtime import data_versions as dv

from _doctor_rows import doc as _doc
from _exits import Exit, Raised, cli_exit, outcome

OTHER_PREFIX, OTHER_REGION = "other-", "us-east-1"   # 环境变量所指的另一套后端
IMAGE = "acme:img"
PROVIDER = "aws"   # 部署包登记的 entry point 名：照抄的部署命令里 `--provider` 的取值
RELEASE, DEV = "1.5.0", "1.5.0.dev1"   # 命令行工具的发行版本：纯发行版本与开发版本各一个
ACCOUNT = "123456789012"   # moto 的固定账号
DIGEST = "sha256:" + "c" * 64   # 容器引擎替身推送之后给出的摘要
_DF_PROJECT = f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:project:p-1"

# （产生说明的命令带的定位选项，另设的环境变量，这条命令该解析出的（前缀，region，profile），照抄的命令里 `--provider aws` 之后、
# 子命令之后的那一段定位）
LOCATORS = [
    pytest.param("--prefix stage- --region eu-west-1 --profile ops", {}, ("stage-", "eu-west-1", "ops"),
                 "--prefix stage- --region eu-west-1 --profile ops", id="options"),
    pytest.param("--prefix 'my stage-' --region eu-west-1 --profile=-odd", {}, ("my stage-", "eu-west-1", "-odd"),
                 "--prefix 'my stage-' --region eu-west-1 --profile=-odd", id="quoted-and-dash"),
    pytest.param("--prefix=-x- --region eu-west-1", {"AWS_PROFILE": "envprof"}, ("-x-", "eu-west-1", "envprof"),
                 "--prefix=-x- --region eu-west-1 --profile envprof", id="profile-from-env"),
    # 只设 AWS_DEFAULT_PROFILE：profile 交给 SDK 的缺省，照抄的命令里没有 --profile；它指向一个存在的 profile，命令若带了 SDK 缺省的
    # profile 名就照得出
    pytest.param("--prefix stage- --region eu-west-1", {"AWS_DEFAULT_PROFILE": "envprof"}, ("stage-", "eu-west-1", None),
                 "--prefix stage- --region eu-west-1", id="profile-left-to-the-sdk"),
    # 前缀与 region 都不在命令行上、由环境变量给出：说明里的命令带的是解析出来的值，不是命令行上的原值（那时是没有值）。这一种
    # 给法下环境变量给出的就是产生说明的那条命令解析出的值，少带定位的改坏由前几种给法发现
    pytest.param("", {"AWS_RESOURCE_PREFIX": "envpfx-", "AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"},
                 ("envpfx-", "ap-south-1", None), "--prefix envpfx- --region ap-south-1", id="prefix-and-region-from-env"),
]

# 要在这个前缀下摆出 ECR 仓库或 task-def 模板的用例用这一组：仓库名与模板的 family 都由前缀推出，ECR 不接受带空格或以连字符开头的
# 仓库名，模板参数的形态核对不接受带空格的 family，带这种前缀的推送与重派生到不了给出这几句说明的那一步。这里的前缀都是两者接受的，
# 转义与 `--选项=值` 两种写法放在 profile 上（以连字符开头的那个取自环境变量 AWS_PROFILE）
RESOURCE_LOCATORS = [
    pytest.param("--prefix stage- --region eu-west-1 --profile ops", {}, ("stage-", "eu-west-1", "ops"),
                 "--prefix stage- --region eu-west-1 --profile ops", id="options"),
    pytest.param("--prefix stage- --region eu-west-1 --profile 'team dev'", {}, ("stage-", "eu-west-1", "team dev"),
                 "--prefix stage- --region eu-west-1 --profile 'team dev'", id="quoted"),
    pytest.param("--prefix stage- --region eu-west-1", {"AWS_PROFILE": "-ops"}, ("stage-", "eu-west-1", "-ops"),
                 "--prefix stage- --region eu-west-1 --profile=-ops", id="dash-profile-from-env"),
    pytest.param("--prefix stage- --region eu-west-1", {"AWS_DEFAULT_PROFILE": "envprof"}, ("stage-", "eu-west-1", None),
                 "--prefix stage- --region eu-west-1", id="profile-left-to-the-sdk"),
    pytest.param("", {"AWS_RESOURCE_PREFIX": "envpfx-", "AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"},
                 ("envpfx-", "ap-south-1", None), "--prefix envpfx- --region ap-south-1", id="prefix-and-region-from-env"),
]

# 各前缀对应的 stack 名（VPC 取值那两句点名它）
_STACK = {"stage-": "BackendStack-stage", "my stage-": "BackendStack-my stage", "-x-": "BackendStack--x",
          "envpfx-": "BackendStack-envpfx"}


@pytest.fixture(autouse=True)
def _other_backend_in_env(monkeypatch, tmp_path):
    """环境变量指向另一套后端；AWS 配置文件是一份临时文件，只含用例用到的几个 profile（`envprof`、`team dev` 与 `-ops`），各自
    写着另一套后端的 region 并带访问密钥：按这些 profile 建的 boto3 客户端在 moto 里也能签名，照抄的命令少带 region 时解析出的是另一套
    后端的 region。命令行工具的发行版本固定为纯发行版本 RELEASE（个别用例改成开发版本）。"""
    config = tmp_path / "aws-config"
    # 名字里带空格的 profile 在配置文件里要加引号（botocore 按 shell 的分词读节名）
    config.write_text("".join(f"[profile {name}]\nregion = {OTHER_REGION}\naws_access_key_id = t\naws_secret_access_key = t\n"
                              for name in ("envprof", '"team dev"', "-ops")), encoding="utf-8")
    for var, value in (("AWS_ACCESS_KEY_ID", "t"), ("AWS_SECRET_ACCESS_KEY", "t"), ("AWS_RESOURCE_PREFIX", OTHER_PREFIX),
                       ("AWS_REGION", OTHER_REGION), ("AWS_DEFAULT_REGION", OTHER_REGION), ("AWS_CONFIG_FILE", str(config)),
                       ("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials-absent"))):
        monkeypatch.setenv(var, value)
    for var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(m, "_installed_version", lambda: RELEASE)


def _set_env(monkeypatch, env: dict) -> None:
    for var, value in env.items():
        monkeypatch.setenv(var, value)


def _parse(command: str):
    """把一条 `gherkai …` 命令交给命令行入口的主 parser（deploy 族贴上 provider），返回解析结果；解析器拒绝即用例失败。命令里给了
    `--provider` 时解析结果里就是它的值，没有给时为 None（前端在分派时才把选中的名字放进去）。"""
    argv = shlex.split(command)
    assert argv[0] == "gherkai", command
    provider, name, error = m._peek_deploy_provider(argv[1:])
    assert error is None and isinstance(provider, Provider) and name == PROVIDER, (command, error)
    return m._build_parser(provider=provider, provider_name=name, provider_error=error).parse_args(argv[1:])


def _fill(command: str, **values: str) -> str:
    """占位换成样例值；deploy 本身的省略号换成它必给的 `--vpc`。"""
    for placeholder, value in {"<镜像>": IMAGE, "<e>": "novaact", "<名>": "login", **values}.items():
        command = command.replace(placeholder, value)
    return command.replace(" …", " --vpc default")


def _where(args) -> tuple:
    """部署命令按自己的解析链解析出的前缀、region、profile。"""
    target = Provider._resolve_target(args)
    return target.prefix, target.region, target.profile


def _locator_options(ns) -> tuple:
    """命令行上给出的定位选项（子命令的 parser 上没给即没有这个属性）。"""
    return getattr(ns, "prefix", None), getattr(ns, "region", None), getattr(ns, "profile", None)


def _action(ns) -> str:
    """照抄的命令执行的是哪个动作，按 deploy 前端的分派（`_cmd_deploy`）取：provider 的子命令（`push-worker`、`list-workers`；同给
    只读或准备动作的选项时前端拒绝执行，记作 refused），否则是 `--bootstrap`、`--diff`、`--synth-only` 三者之一，都没有即真部署。"""
    from gherkai_cli import deploy as front

    verb = getattr(ns, "_deploy_verb", None)
    if verb is not None:
        return "refused" if front.readonly_flag_conflict(ns) else verb.__name__.replace("_", "-")
    if ns.bootstrap:
        return "bootstrap"
    if ns.diff:
        return "diff"
    if ns.synth_only is not None:
        return "synth-only"
    return "deploy"


def _assert_same_backend(copied: str, where: tuple) -> None:
    """照抄的命令带 `--provider aws` 与 `where`（产生它的那条命令该解析出的前缀、region 与 profile，不论它们取自命令行选项还是环境变量；
    profile 交给 SDK 缺省时为 None、命令里不带），部署命令按自己的解析链解析出的也是这三项。"""
    ns = _parse(copied)
    assert (ns.provider, *_locator_options(ns)) == (PROVIDER, *where), copied
    assert _where(ns) == where, copied


def _assert_deploy(command: str, where: tuple) -> None:
    """deploy 本身的命令：省略号换成必给的 `--vpc` 之后解析为真部署（不是只读或准备动作），定位的一段见 `_assert_same_backend`。"""
    ns = _parse(_fill(command))
    assert (ns.command, _action(ns), ns.vpc) == ("deploy", "deploy", "default"), command
    _assert_same_backend(_fill(command), where)


def _assert_push(command: str, where: tuple, *, fills: list[dict], expect: list[tuple]) -> None:
    """推送命令：各组填值（`fills`）补上之后解析为 deploy 下的 push-worker，镜像、引擎、变体与是否设默认依次是 `expect` 里的值（两组
    不同的填值各解析一次，命令里写死的值分得出来）；定位的一段见 `_assert_same_backend`。"""
    for values, wanted in zip(fills, expect, strict=True):
        ns = _parse(_fill(command, **values))
        assert (ns.command, _action(ns)) == ("deploy", "push-worker"), command
        assert (ns.image, ns.engine, ns.variant, ns.set_default) == wanted, command
        _assert_same_backend(_fill(command, **values), where)


# ---- 部署命令的 AWS 一侧与容器引擎：moto 与替身 ----

class _Engine:
    """容器引擎替身：探活报 `probe`（给 None 即可用）；打过 tag 的目标引用 inspect 得到 linux/amd64 与发布的基础镜像带的两个标注
    （协议版本与本命令行工具相同，能力标注里的引擎取自目标引用的仓库名）；推送给出摘要 DIGEST。没有拉取：用到它的用例不同步基础镜像。"""

    def __init__(self, *, probe=None):
        self._probe = probe
        self.tagged: set[str] = set()

    def probe(self):
        return self._probe

    def tag(self, src, dst):
        self.tagged.add(dst)

    def inspect(self, ref):
        if ref not in self.tagged:
            return ImageInfo(exists=False)
        [engine] = [e for e in names.ENGINES if ref.rpartition(":")[0].endswith(f"{e}-worker")]
        caps = {"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}
        return ImageInfo(exists=True, os="linux", architecture="amd64",
                         labels={names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION: str(WORKER_PROTOCOL_VERSION),
                                 names.IMAGE_LABEL_WORKER_CAPABILITIES: json.dumps(caps)})

    def login(self, registry, username, password):
        pass

    def push(self, ref):
        return DIGEST

    def pull(self, ref, *, platform=None):
        pytest.fail(f"这条用例不该拉取镜像：{ref}")


def _moto_backend(monkeypatch, where: tuple, *, engine: _Engine) -> tuple[workers.Aws, list]:
    """在 moto 里摆出 `where` 那一套后端的 AWS 一侧（在 mock_aws 之内调用）：数据版本参数记着与本方相同的值，其余由用例另摆。部署
    命令建 AWS 客户端（`workers.make_aws`）拿到的是这里的客户端，所要的 region 与 profile 依次记进返回的列表；容器引擎是 `engine`。
    客户端在设产生说明的命令的环境变量之前建好，不随那些环境变量去读本机的 AWS 配置。"""
    prefix, region, _profile = where
    clients = {svc: boto3.client(svc, region_name=region) for svc in ("ssm", "ecs", "ecr", "dynamodb")}
    aws = workers.Aws(ssm=clients["ssm"], ecs=clients["ecs"], ecr=clients["ecr"], ddb=clients["dynamodb"])
    aws.ssm.put_parameter(Name=f"/{prefix}backend/data-versions", Value=json.dumps(dv.local_data_versions()), Type="String")
    asked: list = []
    monkeypatch.setattr(workers, "make_aws", lambda *, region, profile: (asked.append((region, profile)), aws)[1])
    monkeypatch.setattr(Provider, "_container_engine", staticmethod(lambda args: engine))
    return aws, asked


def _template(aws: workers.Aws, prefix: str, engine: str, *, container: str) -> str:
    """注册 `engine` 的模板 revision（family 是这个前缀下这个引擎的），容器名为 `container`，并把它记进模板参数 → revision ARN。"""
    arn = aws.ecs.register_task_definition(
        family=names.task_def_name(prefix, engine),
        containerDefinitions=[{"name": container, "image": f"{ACCOUNT}.dkr.ecr.x.amazonaws.com/{prefix}{engine}-worker:latest",
                               "memory": 2048}],
        requiresCompatibilities=["FARGATE"], networkMode="awsvpc", cpu="1024", memory="2048")["taskDefinition"]["taskDefinitionArn"]
    aws.ssm.put_parameter(Name=names.ssm_worker_template_path(prefix, engine), Value=arn, Type="String", Overwrite=True)
    return arn


# ---- push-worker 给出的命令 ----

@pytest.mark.parametrize("locator, env, where, shown", RESOURCE_LOCATORS)
def test_set_default_warning_gives_a_push_command_for_the_other_engine_on_the_same_backend(monkeypatch, capsys, locator, env, where,
                                                                                         shown):
    """push-worker --set-default 推送成功、在另一个引擎上没有读到有效登记：警告里那一行推送命令是 deploy 下的 push-worker，推的是
    另一个引擎上的同名 variant、不再设默认指针，带 `--provider aws` 与这条 push-worker 解析出的前缀、region 与 profile（命令里没有给
    `--provider`）。variant 取 smoke，与 `_fill` 给占位 `<名>` 填的值不同：命令里的变体若是占位，解析出的就不是 smoke。整份输出逐字比。"""
    prefix, region, _profile = where
    with mock_aws():
        aws, asked = _moto_backend(monkeypatch, where, engine=_Engine())
        aws.ecr.create_repository(repositoryName=f"{prefix}novaact-worker")
        _template(aws, prefix, "novaact", container="novaact-worker")
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy push-worker {IMAGE} --engine novaact --variant smoke --set-default {locator}"))
    command = f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine midscene --variant smoke"
    assert got == Exit(0, (
        "默认指针已设为 smoke（提交时不给 --worker-variant 即用它）\n"
        "警告：没有读到 variant `smoke` 在 midscene 上的有效登记。\n"
        f"     要在 midscene 上使用这个 variant，用 {command} 推送。\n"
        "\n"
        "✓ novaact / variant smoke\n"
        "  tag       smoke\n"
        f"  digest    {DIGEST}\n"
        f"  revision  arn:aws:ecs:{region}:{ACCOUNT}:task-definition/{prefix}novaact-worker:2\n"
        "提交时用 --worker-variant smoke\n"), "")
    assert asked == [where[1:]]
    _assert_push(command, where, fills=[{"<镜像>": "acme-midscene:smoke"}],
                 expect=[("acme-midscene:smoke", "midscene", "smoke", False)])


@pytest.mark.parametrize("locator, env, where, shown", RESOURCE_LOCATORS)
def test_push_into_a_template_without_the_container_gives_a_deploy_command_on_the_same_backend(monkeypatch, capsys, locator, env,
                                                                                             where, shown):
    """push-worker 推送之后从模板注册 revision，模板里没有本引擎的 container：以退出码 2 结束，请部署方重新运行的是真部署，带
    `--provider aws` 与这条 push-worker 解析出的前缀、region 与 profile。整份输出逐字比。"""
    prefix, _region, _profile = where
    with mock_aws():
        aws, asked = _moto_backend(monkeypatch, where, engine=_Engine())
        aws.ecr.create_repository(repositoryName=f"{prefix}novaact-worker")
        arn = _template(aws, prefix, "novaact", container="renamed")
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy push-worker {IMAGE} --engine novaact --variant smoke {locator}"))
    assert asked == [where[1:]]
    command = f"gherkai deploy --provider aws {shown} …"
    assert got == Exit(2, (
        f"模板 revision {arn} 里没有名为 'novaact-worker' 的 container——container 名是 RunTask 逐字匹配的硬契约。模板不该被手工改过；"
        f"重新运行 `{command}` 让 stack 重建模板。\n"), "")
    _assert_deploy(command, where)


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
def test_delete_worker_placeholder_gives_a_list_workers_command_on_the_same_backend(monkeypatch, capsys, locator, env, where, shown):
    """delete-worker 尚未提供：从命令行入口执行，给出的 list-workers 带前端选中的 provider 名与这条命令解析出的前缀、region 与 profile
    （命令里没有给 `--provider`，前端按唯一装上的 entry point 填进交给 provider 的 Namespace），是 deploy 下的 list-workers。整份输出
    逐字比。"""
    _set_env(monkeypatch, env)
    command = f"gherkai deploy --provider aws list-workers {shown}"
    assert cli_exit(capsys, shlex.split(f"deploy delete-worker {locator}")) == Exit(2, "", (
        "`delete-worker` 尚未提供。\n"
        "将来提供时会沿用 push-worker 的同一套清理规则（revision 退休满一段时间、且没有未结束的 run 仍在使用时才实际删除），"
        "并一并回收被删 variant 的 ECR 标签、重推时被替换下来的旧镜像层与 worker 镜像映射。\n"
        f"当前可用的命令：`{command}` 查看现有 variant 与待清理的 revision；重推同名 variant 会直接覆盖，无需先删除。\n"))
    ns = _parse(command)
    assert (ns.command, _action(ns)) == ("deploy", "list-workers")
    _assert_same_backend(command, where)


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
def test_list_workers_without_variants_gives_deploy_and_push_commands_on_the_same_backend(monkeypatch, capsys, locator, env, where,
                                                                                        shown):
    """list-workers 读到的后端还没有默认指针、两个引擎上都没有 variant：表头请部署方运行一次的是真部署，每个引擎下那一行另给一条推送
    这个引擎的命令（变体是读者填入的值，两组不同的填值各解析一次）。命令都带 `--provider aws` 与这条 list-workers 解析出的前缀、region
    与 profile。整份输出逐字比。"""
    prefix, _region, _profile = where
    with mock_aws():
        _aws, asked = _moto_backend(monkeypatch, where, engine=_Engine())
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy list-workers {locator}"))
    assert asked == [where[1:]]
    deploy = f"gherkai deploy --provider aws {shown} …"
    pushes = {engine: f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine {engine} --variant <名>"
              for engine in ("novaact", "midscene")}
    assert got == Exit(0, (
        f"prefix {prefix}    后端的 worker 协议版本 {WORKER_PROTOCOL_VERSION}    后端没有记下发行版本    "
        f"默认 variant （未初始化——运行一次 {deploy}）\n"
        "\n"
        f"== novaact（family {prefix}novaact-worker，ECR repo {prefix}novaact-worker）==\n"
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{pushes['novaact']}` 推一个）\n"
        "\n"
        f"== midscene（family {prefix}midscene-worker，ECR repo {prefix}midscene-worker）==\n"
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{pushes['midscene']}` 推一个）\n"), "")
    _assert_deploy(deploy, where)
    for engine, push in pushes.items():
        _assert_push(push, where, fills=[{"<名>": "login"}, {"<名>": "smoke"}],
                     expect=[(IMAGE, engine, "login", False), (IMAGE, engine, "smoke", False)])


# ---- deploy 给出的命令：从命令行入口经 Provider.deploy ----

class _Stacks:
    """CloudFormation 客户端替身：stack 在或不在（不在时是 CloudFormation 的 ValidationError 与「does not exist」）。"""

    def __init__(self, exists: bool):
        self._exists = exists

    def describe_stacks(self, StackName):  # noqa: N803（boto3 参数名）
        if self._exists:
            return {"Stacks": [{"StackName": StackName}]}
        raise ClientError({"Error": {"Code": "ValidationError", "Message": f"Stack with id {StackName} does not exist"}},
                          "DescribeStacks")


class _VpcRecord:
    """SSM 客户端替身：后端记下的 VPC 取值（None 即参数不存在）。"""

    def __init__(self, value: str | None):
        self._value = value

    def get_parameter(self, Name):  # noqa: N803
        if self._value is None:
            raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": Name}}, "GetParameter")
        return {"Parameter": {"Name": Name, "Value": self._value}}


def _deploy_front(monkeypatch, *, cdk_rc=0, stack_exists=False, recorded_vpc=None, stored_project=None,
                  project_error=None, image_steps=True, probe=None) -> None:
    """Provider.deploy 碰到的外部边界换成替身：Node 与 cdk 前置通过，容器引擎探活报 `probe`（None 即可用），cdk 以 `cdk_rc` 结束；
    后端读到的 stack 与 VPC 取值记录、Device Farm 项目记录与找回或建立的结果由各参数给出。`image_steps` 为真时 cdk 之后的镜像四步换成
    直接成功，为假时照常执行（建 AWS 客户端那一步由用例另换）。"""
    from gherkai_deploy_aws import cli as provider_cli
    from gherkai_runtime import devicefarm

    def resolve(prefix, *, profile, stored_arn, warn=None):
        if project_error is not None:
            raise project_error
        return devicefarm.ProjectResolution(arn=_DF_PROJECT, source="found")

    def no_client(**kw):
        pytest.fail("不该构造 Device Farm 客户端")

    monkeypatch.setattr(provider_cli, "check_node", lambda: None)
    monkeypatch.setattr(provider_cli, "check_cdk", lambda: None)
    monkeypatch.setattr(Provider, "_container_engine", staticmethod(lambda args: _Engine(probe=probe)))
    monkeypatch.setattr(Provider, "_invoke_cdk", lambda self, verb, args, **kw: cdk_rc)
    if image_steps:
        monkeypatch.setattr(Provider, "_worker_image_steps",
                            staticmethod(lambda target, version, engine, *, provider: workers.EXIT_OK))
    monkeypatch.setattr(provider_cli, "_make_cfn_client", lambda **kw: _Stacks(stack_exists))
    monkeypatch.setattr(provider_cli, "_make_ssm_client", lambda **kw: _VpcRecord(recorded_vpc))
    monkeypatch.setattr(devicefarm, "read_project_arn", lambda ssm, prefix: stored_project)
    monkeypatch.setattr(devicefarm, "resolve_or_create_project", resolve)
    monkeypatch.setattr(devicefarm, "_make_devicefarm_client", no_client)


def _found(prefix: str) -> str:
    """deploy 在 cdk 之前按名称找回已有项目时的那一句（标准错误）。"""
    return f"沿用 Device Farm 里已有的同名项目 {prefix}devices：{_DF_PROJECT}\n"


def _closing(command: str) -> str:
    """部署四步没有做完时的收尾句。"""
    return f"stack 已生效；worker 镜像步骤未完成。排除上面的原因之后可以重新执行 `{command}`。\n"


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
def test_dev_deploy_steps_give_push_reset_and_deploy_commands_on_the_same_backend(monkeypatch, capsys, locator, env, where, shown):
    """开发版本的 deploy，cdk 成功之后的三步：跳过基础镜像同步的警告里推 base 的命令（引擎是读者填入的值）；默认指针读到不能用作
    variant 名的值时，警告里重设的命令是 push-worker 带 `--set-default`（引擎与变体是读者填入的值）；重派生读不到模板参数时，说明与
    收尾句里请部署方运行的是真部署。命令都带 `--provider aws` 与这次 deploy 解析出的前缀、region 与 profile，填值的各组各解析一次。
    整份输出逐字比：三步的说明在标准输出，cdk 之前的说明在标准错误。"""
    prefix, _region, _profile = where
    monkeypatch.setattr(m, "_installed_version", lambda: DEV)
    _deploy_front(monkeypatch, image_steps=False)
    with mock_aws():
        aws, asked = _moto_backend(monkeypatch, where, engine=_Engine())
        aws.ssm.put_parameter(Name=f"/{prefix}backend/worker-default", Value="latest", Type="String")
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy --vpc default {locator}"))
    assert asked == [where[1:]]
    base = f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine <e> --variant base"
    reset = f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine <e> --variant <名> --set-default"
    deploy = f"gherkai deploy --provider aws {shown} …"
    assert got == Exit(1, (
        f"警告：CLI 版本 {DEV} 不是纯发行版（含 .dev/.post/本地段）——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
        f"     dev 版要能运行：本地 build 一份镜像后 `{base}`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 "
        "`--worker-variant base`，或推那个同名 variant）。\n"
        f"警告：默认 worker 镜像 variant 指针（SSM /{prefix}backend/worker-default）读到的值不能用作 variant 名。"
        "`latest` 是保留名，不能用作 variant 名，请换一个名字。\n"
        f"     部署不改动已有的默认设置，这个值照原样保留。要重设，用 {reset}。\n"
        f"读不到 novaact 的 worker task-def 模板（SSM /{prefix}backend/worker-template/novaact）：这个参数由 stack 随 `gherkai deploy` "
        "的 cdk 事务写入。\n"
        f"出路：先运行 `{deploy}`（本 prefix 的后端可能还没部署，或上次部署用的 CLI 版本还没有 worker 镜像机制）。\n"
        f"{_closing(deploy)}"), _found(prefix))
    _assert_push(base, where, fills=[{"<镜像>": IMAGE, "<e>": "novaact"}, {"<镜像>": "acme-midscene:base", "<e>": "midscene"}],
                 expect=[(IMAGE, "novaact", "base", False), ("acme-midscene:base", "midscene", "base", False)])
    _assert_push(reset, where,
                 fills=[{"<镜像>": IMAGE, "<e>": "novaact", "<名>": "login"},
                        {"<镜像>": "acme-midscene:smoke", "<e>": "midscene", "<名>": "smoke"}],
                 expect=[(IMAGE, "novaact", "login", True), ("acme-midscene:smoke", "midscene", "smoke", True)])
    _assert_deploy(deploy, where)


@pytest.mark.parametrize("locator, env, where, shown", RESOURCE_LOCATORS)
def test_rederive_from_a_template_without_the_container_gives_a_deploy_command_on_the_same_backend(monkeypatch, capsys, locator, env,
                                                                                                 where, shown):
    """开发版本的 deploy 重派生一个记录着旧模板的 variant，当前模板里没有本引擎的 container、取不到 ECR 仓库：说明与收尾句里请部署方
    重新运行的是真部署，带 `--provider aws` 与这次 deploy 解析出的前缀、region 与 profile。整份输出逐字比。"""
    prefix, region, _profile = where
    monkeypatch.setattr(m, "_installed_version", lambda: DEV)
    _deploy_front(monkeypatch, image_steps=False)
    with mock_aws():
        aws, asked = _moto_backend(monkeypatch, where, engine=_Engine())
        aws.ssm.put_parameter(Name=f"/{prefix}backend/worker-default", Value="base", Type="String")
        arn = _template(aws, prefix, "novaact", container="renamed")
        old = f"arn:aws:ecs:{region}:{ACCOUNT}:task-definition/{prefix}novaact-worker:9"
        record = {"template_arn": f"arn:aws:ecs:{region}:{ACCOUNT}:task-definition/{prefix}novaact-worker:8", "revision_arn": old,
                  "digest": DIGEST, "pushed_at": "2026-09-08T12:00:00+00:00", "worker_protocol_version": WORKER_PROTOCOL_VERSION,
                  "capabilities": {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}}
        aws.ssm.put_parameter(Name=f"/{prefix}backend/worker-variant/novaact/login", Value=json.dumps(record), Type="String")
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy --vpc default {locator}"))
    assert asked == [where[1:]]
    base = f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine <e> --variant base"
    deploy = f"gherkai deploy --provider aws {shown} …"
    assert got == Exit(1, (
        f"警告：CLI 版本 {DEV} 不是纯发行版（含 .dev/.post/本地段）——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
        f"     dev 版要能运行：本地 build 一份镜像后 `{base}`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 "
        "`--worker-variant base`，或推那个同名 variant）。\n"
        "已保留默认 worker 镜像 variant `base`（部署不改动已有的默认设置）\n"
        f"模板 revision {arn} 里没有名为 'novaact-worker' 的 container，取不到 ECR repo——重新运行 `{deploy}`。\n"
        f"{_closing(deploy)}"), _found(prefix))
    _assert_deploy(deploy, where)


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
def test_release_deploy_without_a_container_engine_gives_the_closing_command_on_the_same_backend(monkeypatch, capsys, locator, env,
                                                                                               where, shown):
    """纯发行版本的 deploy，机器上的容器引擎不可用：cdk 之前只警告，cdk 之后同步基础镜像要用它，以退出码 1 结束，收尾句里请部署方
    重新执行的是真部署，带 `--provider aws` 与这次 deploy 解析出的前缀、region 与 profile。整份输出逐字比。"""
    prefix, _region, _profile = where
    _deploy_front(monkeypatch, image_steps=False, probe="docker 不可用")
    with mock_aws():
        _aws, asked = _moto_backend(monkeypatch, where, engine=_Engine(probe="docker 不可用"))
        _set_env(monkeypatch, env)
        got = cli_exit(capsys, shlex.split(f"deploy --vpc default {locator}"))
    assert asked == [where[1:]]
    deploy = f"gherkai deploy --provider aws {shown} …"
    assert got == Exit(1, f"docker 不可用\n同步基础镜像要 pull/push，deploy 的机器需要容器引擎。\n{_closing(deploy)}", (
        "警告：docker 不可用\n     stack 照常部署；部署之后同步基础镜像要用容器引擎。\n"
        f"{_found(prefix)}"))
    _assert_deploy(deploy, where)


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
def test_deploy_steps_unfinished_sentence_names_the_provider_and_the_backend(monkeypatch, capsys, locator, env, where, shown):
    """cdk 成功之后建 AWS 客户端失败、镜像步骤没有做：从命令行入口执行，退出码 1，收尾句里重新执行的命令带前端选中的 provider 名与这次
    部署解析出的前缀、region 与 profile（命令里没有给 `--provider`）。整份输出逐字比：镜像步骤的说明在标准输出，deploy 在 cdk 之前的
    说明在标准错误。"""
    prefix, _region, _profile = where
    _deploy_front(monkeypatch, image_steps=False)

    def no_clients(*, region, profile):
        raise RuntimeError("凭证读不出")

    monkeypatch.setattr(workers, "make_aws", no_clients)
    _set_env(monkeypatch, env)
    deploy = f"gherkai deploy --provider aws {shown} …"
    assert cli_exit(capsys, shlex.split(f"deploy --vpc default {locator}")) == Exit(1, (
        "连不上 AWS：凭证读不出\n需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n"
        f"{_closing(deploy)}"), _found(prefix))
    _assert_deploy(deploy, where)


def _denied(**kw):
    from gherkai_runtime import devicefarm

    return devicefarm.DeviceFarmAccessDenied("ListProjects", "AccessDeniedException", **kw)


_PERMS = "us-west-2 上的 devicefarm:GetProject、devicefarm:ListProjects 与 devicefarm:CreateProject 权限"
_DENIED = "当前凭证没有 Device Farm 的 devicefarm:ListProjects 权限（AccessDeniedException）"

# （替身的设定，deploy 的退出码，这种情形下标准错误的整份文字（`{p}` 是前缀，`{stack}` 是 stack 名，`{cmd}` 是给出的命令），
# 照抄的命令执行的动作）。cdk 之前的几句与 cdk 失败时那一句都在标准错误，标准输出为空
_FRONT = [
    pytest.param(dict(cdk_rc=1), 1, (
        "{found}提示：cdk deploy 失败原因见上方 cdk 输出。首次在某账户/region 部署最常见的一种是环境未 bootstrap——若报错提到 bootstrap，"
        "先运行 `{cmd}`。\n"), "bootstrap", id="bootstrap_hint"),
    pytest.param(dict(stack_exists=True), 2, (
        "stack {stack} 已存在，但 /{p}backend/vpc 没有 VPC 取值记录——这个部署早于 VPC 取值登记机制，本次 deploy 无从核对 "
        "`--vpc default` 是否与当初一致。这恰是最危险的那一次 deploy：取值给错会被当成新建一套网络、把在用的整套换掉。\n"
        "出路：① 先 `{cmd}`（带同一组 flag）核对变更集；② 确认无误后带 `--allow-vpc-change` 放行这一次。\n"), "diff",
                 id="vpc_unrecorded"),
    pytest.param(dict(stack_exists=True, recorded_vpc="new"), 2, (
        "`--vpc default` 与后端记录的 VPC 取值 `new` 不一致（/{p}backend/vpc）。改这个取值就是 VPC 级资源替换，worker 网络会被重建。\n"
        "出路：① 先 `{cmd}`（带同一组 flag）核对变更集；② 确认无误后带 `--allow-vpc-change` 放行这一次。\n"), "diff",
                 id="vpc_mismatch"),
    pytest.param(dict(project_error=ConnectionError("network")), 1, (
        "没能在 Device Farm 找回或建立项目 {p}devices：network\n"
        "这类错误不按权限不足处理（多为限流、网络或服务端故障），为免误改设备授权，本次没有部署 stack。稍后重新运行 `{cmd}` 即可；"
        "项目若已建立，会按名称找回、不会重复建立。\n"), "deploy", id="device_farm_unavailable"),
    pytest.param(dict(project_error=_denied()), 0, (
        f"警告：{_DENIED}，无法找回或建立 Device Farm 项目。本次部署不启用设备支持，提交带设备目标的云端 run 会被拒绝。\n"
        f"     要启用，请给部署用的凭证加上 {_PERMS}，再重新运行 `{{cmd}}`。\n"), "deploy", id="denied_without_record"),
    pytest.param(dict(stored_project=_DF_PROJECT, project_error=_denied(stored_project_missing=True)), 0, (
        f"警告：{_DENIED}，无法按名称找回或新建 Device Farm 项目。本次按未启用设备支持部署：后端不再记录项目 {_DF_PROJECT}、"
        "Midscene worker 的设备授权随之撤掉，提交带设备目标的云端 run 会被拒绝。\n"
        f"     要恢复，请给部署用的凭证加上 {_PERMS}，再重新运行 `{{cmd}}`。\n"), "deploy",
                 id="denied_after_project_vanished"),
]


@pytest.mark.parametrize("locator, env, where, shown", LOCATORS)
@pytest.mark.parametrize("backend, rc, said, action", _FRONT)
def test_deploy_front_sentences_name_deploy_commands_on_the_same_backend(monkeypatch, capsys, locator, env, where, shown, backend, rc,
                                                                         said, action):
    """deploy 在 cdk 之前与 cdk 失败时给出的几句：需要先 bootstrap 的提示、stack 已存在而 VPC 取值没有记录或与记录不一致时的
    `--diff`、Device Farm 其它错误与两种无权限警告里请部署方重新运行的命令。从命令行入口执行（前端把选中的 entry point 名交给
    provider），整份输出逐字比；命令补全之后解析为说明所指的那个动作（请部署方重新运行的是真部署，不是只读或准备动作），带
    `--provider aws` 与这次部署解析出的前缀、region 与 profile；退出码是这种情形自己的。容器引擎不可用时的警告与 cdk 之前基础镜像
    前提不成时的说明不给命令。"""
    prefix, _region, _profile = where
    _deploy_front(monkeypatch, **backend)
    _set_env(monkeypatch, env)
    rest = {"bootstrap": " --bootstrap", "diff": " --diff …", "deploy": " …"}[action]
    command = f"gherkai deploy --provider aws {shown}{rest}"
    found = _found(prefix) if action == "bootstrap" else ""
    assert cli_exit(capsys, shlex.split(f"deploy --vpc default {locator}")) == Exit(
        rc, "", said.format(p=prefix, stack=_STACK[prefix], cmd=command, found=found))
    ns = _parse(_fill(command))
    assert (ns.command, _action(ns)) == ("deploy", action), command
    if action in ("deploy", "diff"):
        assert ns.vpc == "default", command  # 省略号留给必给的选项，`_fill` 把它换成 `--vpc default`
    _assert_same_backend(_fill(command), where)


# ---- 运行侧请部署方去做的：带与这套云端后端对应的 provider 名与运行侧解析出的前缀、region 与 profile ----

# 运行侧解析出的目标（直接调用说明的拼法时用）：前缀 stage-、region eu-west-1，profile 由选项给出、以连字符开头
_RUNTIME_WHERE = ("stage-", "eu-west-1", "-ops")


# 经命令行入口执行的运行侧命令，定位参数的几种给法：（命令行上的定位选项，项目配置文件的内容，另设的环境变量，该解析出的
# （前缀，region，profile），照抄的部署命令里 `--provider aws` 之后的那一段定位）。由选项给出时，环境变量指向另一套后端，照抄的命令里的值
# 若取自环境变量，解析出的就是那一套的值；只由项目配置文件给出时，命令行原值是 None，照抄的命令里的值若取自命令行原值，解析出的就是
# 别的值。profile 取自环境变量 AWS_PROFILE 的照样带上；只设 AWS_DEFAULT_PROFILE 时交给 SDK 的缺省、不带
RUNTIME_LOCATORS = [
    pytest.param(["--prefix", "stage-", "--region", "eu-west-1", "--profile=-ops"], None, {}, ("stage-", "eu-west-1", "-ops"),
                 "--prefix stage- --region eu-west-1 --profile=-ops", id="options"),
    pytest.param([], "[common]\nregion = 'eu-west-1'\nprofile = 'team dev'\n[cloud]\nprefix = 'stage-'\n", {},
                 ("stage-", "eu-west-1", "team dev"), "--prefix stage- --region eu-west-1 --profile 'team dev'", id="config-only"),
    pytest.param(["--prefix", "stage-", "--region", "eu-west-1"], None, {"AWS_PROFILE": "envprof"},
                 ("stage-", "eu-west-1", "envprof"), "--prefix stage- --region eu-west-1 --profile envprof", id="profile-from-env"),
    pytest.param(["--prefix", "stage-", "--region", "eu-west-1"], None, {"AWS_DEFAULT_PROFILE": "envprof"},
                 ("stage-", "eu-west-1", None), "--prefix stage- --region eu-west-1", id="profile-left-to-the-sdk"),
]


def _runtime_locator(monkeypatch, tmp_path, config: str | None, env: dict) -> None:
    """运行侧命令在 tmp_path 这个项目目录里执行；给了 `config` 即写成项目配置文件 gherkai.toml，前缀与 region 的环境变量删掉（它们排在
    配置文件之前）：部署命令不读配置文件，照抄的命令少带前缀，解析出的就是内建缺省前缀，少带 region，解析出的就是配置文件里那个
    profile 的 region。`env` 是另设的环境变量。"""
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    if config is not None:
        (tmp_path / "gherkai.toml").write_text(config, encoding="utf-8")
        for var in ("AWS_RESOURCE_PREFIX", "AWS_REGION", "AWS_DEFAULT_REGION"):
            monkeypatch.delenv(var)
    _set_env(monkeypatch, env)


def _variant_messages(prefix: str, region: str | None, profile: str | None) -> tuple:
    """`resolve_worker_variant` 在 moto 的空后端上的两种结局：不给变体（默认指针缺失）与给变体 login（novaact 上没有有效登记）。"""
    with mock_aws():
        clients = {svc: boto3.client(svc, region_name=OTHER_REGION) for svc in ("ssm", "ecs", "ecr")}
        return tuple(outcome(compose.resolve_worker_variant, prefix=prefix, region=region, profile=profile, variant=variant,
                             engines=["novaact"], **clients) for variant in (None, "login"))


def _no_pointer_said(prefix: str, deploy: str) -> str:
    return (f"后端没有 worker 默认 variant 指针（SSM /{prefix}backend/worker-default）——这个部署还没走过 worker 镜像交付的初始化。"
            f"请部署方运行一次 `{deploy}`（会把基础镜像同步成 `base` 并把默认指针初始化为它），或提交时用 `--worker-variant <名>` 显式指定。")


def _miss_said(prefix: str, push: str) -> str:
    return (f"没有读到变体 login 在 novaact 上的有效登记（/{prefix}backend/worker-variant/novaact/login）。"
            f"请部署方用 {push} 推送这个变体，或改用另一个已推送的变体提交。")


def test_runtime_side_variant_messages_name_deploy_commands_on_the_same_backend():
    """解析 worker 镜像变体时的两句（默认指针缺失、变体没有有效登记）：请部署方执行的命令带 `--provider aws` 与这次解析出的前缀、
    region 与 profile；以连字符开头的 profile 写成 `--profile=值`，在 `--provider` 加入之后照样解析得出。异常的类型与整句逐字比。"""
    deploy = "gherkai deploy --provider aws --prefix stage- --region eu-west-1 --profile=-ops …"
    push = "gherkai deploy --provider aws push-worker --prefix stage- --region eu-west-1 --profile=-ops <镜像> --engine novaact --variant login"
    assert _variant_messages(*_RUNTIME_WHERE) == (
        Raised(compose.WorkerVariantError, _no_pointer_said("stage-", deploy)),
        Raised(compose.WorkerVariantError, _miss_said("stage-", push)))
    _assert_deploy(deploy, _RUNTIME_WHERE)
    _assert_push(push, _RUNTIME_WHERE, fills=[{}], expect=[(IMAGE, "novaact", "login", False)])


def test_runtime_side_variant_messages_without_a_region_carry_only_the_prefix(monkeypatch):
    """region 解析不出、也没有解析出 profile 时（命令行、环境变量与 profile 都没有给出），两句里的部署命令只带 `--provider aws` 与前缀、
    不带 `--region` 与 `--profile`：照抄之后部署命令同样解析不出 region，前缀是给出说明的那一个（环境变量里的前缀仍指向另一套后端）。"""
    for var in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var)
    deploy = "gherkai deploy --provider aws --prefix stage- …"
    push = "gherkai deploy --provider aws push-worker --prefix stage- <镜像> --engine novaact --variant login"
    assert _variant_messages("stage-", None, None) == (
        Raised(compose.WorkerVariantError, _no_pointer_said("stage-", deploy)),
        Raised(compose.WorkerVariantError, _miss_said("stage-", push)))
    _assert_deploy(deploy, ("stage-", None, None))
    _assert_push(push, ("stage-", None, None), fills=[{}], expect=[(IMAGE, "novaact", "login", False)])


# 云端 submit 在解析 worker 镜像变体之前给出的计划行（一个 scope、缺省引擎）
_PLAN = "plan: 1 job(s)  (default_engine=novaact)\n"


@pytest.mark.parametrize("locator, config, env, where, shown", RUNTIME_LOCATORS)
def test_cloud_submit_variant_miss_names_a_push_command_on_the_backend_it_resolved(tmp_path, monkeypatch, capsys, locator,
                                                                                  config, env, where, shown):
    """云端 submit 的变体没有有效登记：从命令行入口执行，以退出码 2 结束，说明里的推送命令带 `--provider aws` 与 submit 解析之后的前缀、
    region 与 profile（不是命令行原值，也不是环境变量里另一套后端的值），引擎与变体是这次提交的值、镜像是占位。整份输出逐字比。"""
    from _backend_data_versions import stub_backend_data_versions

    _runtime_locator(monkeypatch, tmp_path, config, env)
    feature = tmp_path / "demo.feature"
    feature.write_text("Feature: demo\n  Scenario: s\n    When \"做点啥\"\n", encoding="utf-8")
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: None)
    with mock_aws():
        got = cli_exit(capsys, ["submit", str(feature), "--backend", "cloud", *locator, "--worker-variant", "login"])
    push = f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine novaact --variant login"
    assert got == Exit(2, "", f"{_PLAN}{_miss_said(where[0], push)}\n")
    _assert_push(push, where, fills=[{}], expect=[(IMAGE, "novaact", "login", False)])


@pytest.mark.parametrize("locator, config, env, where, shown", RUNTIME_LOCATORS)
@pytest.mark.parametrize("recorded", [pytest.param(None, id="absent"), pytest.param("broken", id="invalid")])
def test_cloud_submit_device_scope_messages_name_deploy_commands_on_the_same_backend(tmp_path, monkeypatch, capsys, recorded,
                                                                                     locator, config, env, where, shown):
    """带设备 scope 的云端 submit：从命令行入口执行，Device Farm 项目参数不存在、不合法这两句里请部署方重新运行的是真部署，带
    `--provider aws` 与这次提交解析出的前缀、region 与 profile（不是命令行原值，也不是环境变量里另一套后端的值）；以退出码 2 结束。
    整份输出逐字比。"""
    from test_backend_cloud import _patch_cloud_handles
    from test_project_config import DEV_ARN, DEVICE_FEATURE, _android_env

    _runtime_locator(monkeypatch, tmp_path, config, env)
    _android_env(monkeypatch)
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: recorded)
    feature = tmp_path / "demo.feature"
    feature.write_text(DEVICE_FEATURE, encoding="utf-8")
    got = cli_exit(capsys, ["submit", str(feature), "--backend", "cloud", *locator, "--android-device-arn", DEV_ARN])
    command = f"gherkai deploy --provider aws {shown} …"
    said = ("部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此）。请部署方用有 Device Farm "
            f"权限的凭证重新执行 {command}，再提交设备 scope。\n" if recorded is None else
            f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /{where[0]}backend/device-farm-project）：Device Farm 项目 ARN 形态不对："
            "须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 'broken'\n"
            f"这个参数由 gherkai deploy 写入，通常是被手工改过。请部署方重新运行 {command}，照它给出的办法把参数改回，再提交设备 scope。\n")
    assert got == Exit(2, "", (
        f"{_PLAN}novaact: variant base · digest sha256:abababababab · revision "
        f"arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n{said}"))
    _assert_deploy(command, where)




# doctor 一行说明里请部署方执行的命令：`gherkai deploy` 之后以空格分隔的各段，每段是占位、省略号或一串 ASCII 字符
_DOCTOR_COMMAND = r"gherkai deploy(?: (?:<[^>]+>|…|[!-~]+))+"
_DOCTOR_DV = dv.local_data_versions()
_DOCTOR_DV_DETAIL = ("本机与后端的数据版本都相同。run 记录格式版本 后端 {run_record_format}、本机 {run_record_format}；worker 协议版本 "
                     "后端 {worker_protocol}、本机 {worker_protocol}；云端后端接口版本 后端 {backend_interface}、本机 {backend_interface}"
                     "（后端记下的发行版本：1.5.0；本机 gherkai 1.5.0）").format(**_DOCTOR_DV)


def _doctor_cloud_rows(tmp_path, config: str | None, backend: list) -> list:
    """查云端的 doctor 在 `_doctor_cloud_stubs` 摆好的后端上出的各行：`backend` 是数据版本与资源两行之后的后端各行；没装部署 provider。"""
    config_file = (str((tmp_path / "gherkai.toml").resolve()) if config is not None
                   else "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）")
    region_origin = f"配置文件 {config_file} 的 [common] region" if config is not None else " --region"
    return [("✓", "cli.version", False, f"gherkai {RELEASE}，Python {platform.python_version()}"),
            ("✓", "config.file", False, config_file),
            ("✓", "aws.region", True, f"eu-west-1（取自{region_origin}）"),
            ("✓", "aws.identity", True, f"身份 arn:aws:sts::{ACCOUNT}:assumed-role/r/s"),
            ("✓", "backend.data_versions", True, _DOCTOR_DV_DETAIL, {"data_versions": {"cli": _DOCTOR_DV, "backend": _DOCTOR_DV}}),
            ("✓", "backend.resources", True, "运行状态表、events 表、cluster、两引擎 task-def、三个 Lambda 都在；报告前缀与 --report-dir 一致"),
            *backend,
            ("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）")]


def _doctor_cloud_stubs(monkeypatch) -> None:
    """查云端的 doctor 在身份、数据版本与资源三项上的替身（各项通过）；其余各行用例自己摆。"""
    from _backend_data_versions import stub_backend_data_versions

    monkeypatch.setattr(compose, "probe_aws_identity", lambda *, region, profile: {
        "account": ACCOUNT, "arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/r/s", "region": region})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: None)


def _doctor_cloud(monkeypatch, capsys, locator: list) -> Exit:
    """从命令行入口执行查云端的 doctor（`--json`）。没装部署 provider：只在这一次执行里把 entry point 换成空，之后把命令交给解析器时
    仍加载真实的 AWS provider。"""
    with monkeypatch.context() as mp, mock_aws():
        mp.setattr(m._deploy, "provider_entry_points", lambda: [])
        return cli_exit(capsys, ["doctor", "--backend", "cloud", *locator, "--json"])


@pytest.mark.parametrize("locator, config, env, where, shown", RUNTIME_LOCATORS)
def test_doctor_rows_name_deploy_commands_on_the_same_backend(tmp_path, monkeypatch, capsys, locator, config, env, where, shown):
    """查云端的 doctor 请部署方执行的部署命令带 `--provider aws` 与 doctor 解析出的前缀、region 与 profile。从命令行入口执行三次，整份
    `--json` 文档逐字比，再把各行里的命令交给解析器。六处：默认指针缺失；默认指针所指的变体在引擎上没有有效登记（`worker.<引擎>` 一行
    转述变体缺失的那一句，命令是推送，后端是 moto 里的空后端）；未启用设备支持；项目参数不合法；项目已被删除；提高停止宽限（解析出的
    `--stop-timeout` 是填入的值）。"""
    from gherkai_runtime import devicefarm

    _runtime_locator(monkeypatch, tmp_path, config, env)
    _doctor_cloud_stubs(monkeypatch)
    deploy = f"gherkai deploy --provider aws {shown} …"
    no_devices = ("-", "backend.devices.project", False,
                  "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此），带设备目标的云端 run "
                  f"会在提交前被拒。需要时请部署方用有 Device Farm 权限的凭证重新执行 {deploy}")

    # 默认指针缺失；没有部署设备支持
    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: None)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: None)
    first = _doctor_cloud(monkeypatch, capsys, locator)
    assert first == Exit(2, json.dumps(_doc(_doctor_cloud_rows(tmp_path, config, [
        ("✗", "backend.worker.default", True,
         f"后端没有默认 worker variant 指针——请部署方运行一次 {deploy} 初始化；或提交时用 --worker-variant 显式指定"),
        no_devices]), False), ensure_ascii=False, indent=2) + "\n", "")

    # 默认指针是 smoke，两个引擎上都没有它的登记（moto 里的空后端）；记录的项目参数不合法
    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: "smoke")
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: "broken")
    push = {e: f"gherkai deploy --provider aws push-worker {shown} <镜像> --engine {e} --variant smoke" for e in ("midscene", "novaact")}
    second = _doctor_cloud(monkeypatch, capsys, locator)
    assert second == Exit(2, json.dumps(_doc(_doctor_cloud_rows(tmp_path, config, [
        ("✓", "backend.worker.default", False, "默认 variant smoke"),
        *[("-", f"backend.worker.{e}", False,
           f"没有读到变体 smoke 在 {e} 上的有效登记（/{where[0]}backend/worker-variant/{e}/smoke）。请部署方用 {push[e]} 推送这个变体，"
           "或改用另一个已推送的变体提交。") for e in ("midscene", "novaact")],
        ("✗", "backend.worker.any", True, "两个引擎的默认 variant 镜像都不可用：云端后端一个 job 也起不来（见上各引擎那行）"),
        ("·", "backend.worker.grace", False, "未查：没有解析到镜像的引擎（见上 backend.worker.<引擎> 各行）"),
        ("-", "backend.devices.project", False,
         f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 /{where[0]}backend/device-farm-project）：Device Farm 项目 ARN 形态不对："
         "须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 'broken'。带设备目标的云端 run 会在提交前被拒；"
         f"这个参数由 gherkai deploy 写入，通常是被手工改过，请部署方重新运行 {deploy}，照它给出的办法把参数改回")]), False),
        ensure_ascii=False, indent=2) + "\n", "")

    # 两个引擎都解析到镜像，本机 worker 自报的收尾宽限大于云端的停止宽限；记录的项目已被删除
    revision = {e: f"arn:aws:ecs:eu-west-1:{ACCOUNT}:task-definition/{where[0]}{e}-worker:1" for e in ("midscene", "novaact")}
    monkeypatch.setattr(compose, "resolve_worker_variant", lambda **kw: {e: compose.WorkerResolution(
        engine=e, variant=kw["variant"], revision_arn=revision[e], digest="sha256:0", worker_protocol_version=WORKER_PROTOCOL_VERSION,
        capabilities={"engine": e, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]},
        pushed_at="2026-09-08T00:00:00+00:00") for e in kw["engines"]})
    monkeypatch.setattr(compose, "engine_min_grace", lambda engine, **kw: 200.0)
    monkeypatch.setattr(compose, "read_task_def_stop_timeout", lambda arn, **kw: 120)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: _DF_PROJECT)

    def no_project(*a, **kw):
        raise RuntimeError("NotFoundException: project not found")

    monkeypatch.setattr(devicefarm, "list_open_sessions", no_project)
    raise_timeout = f"gherkai deploy --provider aws {shown} --stop-timeout <秒数> …"
    third = _doctor_cloud(monkeypatch, capsys, locator)
    assert third == Exit(0, json.dumps(_doc(_doctor_cloud_rows(tmp_path, config, [
        ("✓", "backend.worker.default", False, "默认 variant smoke"),
        *[("✓", f"backend.worker.{e}", False, f"variant smoke → {revision[e]}（镜像的 worker 协议版本 {WORKER_PROTOCOL_VERSION}）")
          for e in ("midscene", "novaact")],
        ("✓", "backend.worker.any", True, "至少一个引擎的默认 variant 镜像可用"),
        ("-", "backend.worker.grace", False,
         "midscene: 收尾需 200s > 云端停止宽限 120s——收尾较慢时，worker 可能在释放会话或保存产物之前被强制终止。云端宽限尚未达到平台"
         f"上限时，可让部署方运行一次 {raise_timeout} 提高超时配置；已达平台上限时则无法再提高——这条差距来自平台限制，属已知并接受的"
         "代价，不必处理；novaact: 收尾需 200s > 云端停止宽限 120s——极端情形（停止信号正好落在一次耗满时长上限的 AI 操作刚开始时）"
         "收尾会被强制终止：浏览器会话改由云端会话超时回收、该 scope 最后一两张截图可能没有保存至 S3。云端宽限尚未达到平台上限时，"
         f"可让部署方运行一次 {raise_timeout} 提高超时配置；已达平台上限时则无法再提高——这条差距来自平台限制，属已知并接受的代价，"
         "不必处理"),
        ("✓", "backend.devices.project", False, f"Device Farm 项目 {_DF_PROJECT}（us-west-2）"),
        ("-", "backend.devices.sessions", False,
         "列举远程访问会话失败，无法检查是否有未结束的会话：NotFoundException: project not found。请排除凭证与网络问题后重新运行 "
         f"doctor；错误为项目不存在时，部署记录的 Device Farm 项目已被删除，请部署方重新执行 {deploy}")]), True),
        ensure_ascii=False, indent=2) + "\n", "")

    # 各行里的命令交给解析器：都落在 doctor 解析出的那一套后端上
    commands: dict[str, list[str]] = {}
    for got in (first, second, third):
        for c in json.loads(got.out)["checks"]:
            commands.setdefault(c["name"], []).extend(re.findall(_DOCTOR_COMMAND, c["detail"]))
    commands = {name: found for name, found in commands.items() if found}
    assert {name: len(found) for name, found in commands.items()} == {
        "worker.default": 1, "worker.midscene": 1, "worker.novaact": 1, "devices.project": 2, "devices.sessions": 1,
        "worker.grace": 2}, commands
    for engine in ("midscene", "novaact"):
        _assert_push(commands[f"worker.{engine}"][0], where, fills=[{}], expect=[(IMAGE, engine, "smoke", False)])
    for name in ("worker.default", "devices.project", "devices.sessions"):
        for command in commands[name]:
            _assert_deploy(command, where)
    # 填入的秒数与生产代码里可能写死的值（缺省与平台上限都是 120）不同
    for command in commands["worker.grace"]:
        grace = _fill(command, **{"<秒数>": "97"})
        _assert_deploy(grace, where)
        assert _parse(grace).stop_timeout == 97, grace


@pytest.mark.parametrize("status", [pytest.param(None, id="missing"), pytest.param("DELETING", id="deleting"),
                                    pytest.param("ARCHIVING", id="unknown"), pytest.param("CREATING", id="creating")])
@pytest.mark.parametrize("command", [pytest.param("list-runs", id="list_runs"), pytest.param("settle-runs", id="settle_runs")])
@pytest.mark.parametrize("locator, config, env, where, shown", RUNTIME_LOCATORS)
def test_cloud_listing_index_messages_name_a_deploy_command_on_the_backend_it_resolved(tmp_path, monkeypatch, capsys, locator,
                                                                                      config, env, where, shown, command, status):
    """`list-runs --backend cloud` 与不给 run 标识的云端 `settle-runs`：run 清单索引缺失、正在被删除或状态不认得时，请部署方重新执行
    的命令带 `--provider aws` 与这条命令解析出的前缀、region 与 profile（不是命令行原值，也不是环境变量里另一套后端的值）；索引还在建立时
    不请人重新部署，句里没有 `gherkai deploy`。都以退出码 2 结束，`--json` 下标准输出为空。整份标准错误逐字比，再把命令交给解析器。"""
    from _backend_data_versions import stub_backend_data_versions
    from gherkai_runtime import names as runtime_names

    _runtime_locator(monkeypatch, tmp_path, config, env)
    stub_backend_data_versions(monkeypatch)

    def not_ready(table):
        raise compose.RunListIndexUnavailable(status=status, table=table.name, index=runtime_names.RUNS_STATUS_GROUP_GSI)

    monkeypatch.setattr(compose, "check_run_list_index", not_ready)
    deploy = f"gherkai deploy --provider aws {shown} …"
    said = {None: f"云端后端还没有 run 清单索引，不能列出 run。请部署方重新执行 {deploy}。",
            "DELETING": f"云端后端的 run 清单索引正在被删除，不能列出 run。请部署方重新执行 {deploy}。",
            "ARCHIVING": f"云端后端的 run 清单索引当前不能查询（状态 ARCHIVING）。请稍后重试；若重试后仍无法查询，请部署方重新执行 {deploy}。",
            "CREATING": "云端后端的 run 清单索引还在建立，暂时不能列出 run。请稍后重试；长时间仍是这样时，请部署方检查索引的建立进度。"}[status]
    with mock_aws():
        got = cli_exit(capsys, [command, "--backend", "cloud", *locator, "--json"])
    assert got == Exit(2, "", f"{said}（表 stage-runs，索引 {runtime_names.RUNS_STATUS_GROUP_GSI}）\n")
    if status != "CREATING":
        _assert_deploy(deploy, where)


# ---- 点名 `gherkai deploy` 而不请读者执行的句子：逐句登记 ----

# 生产代码里到使用方终端的文字凡点名 `gherkai deploy` 的，或经共用的拼法带上定位的一段（上面各条用例），或登记在这里（ADR 0041
# 决策六「照抄的部署命令」一条的适用范围）。每项是（文件，句中含 `gherkai deploy` 的一段原文，属哪一类）：
#   help：`--help` 里的文字，在解析命令行之前输出，没有解析出的前缀可带；
#   fact：陈述某件事由哪条命令完成、或某条命令之后会做什么，不请读者执行；
#   self：自称正在执行的这条命令。
_NAMED_NOT_GIVEN = [
    ("cli/gherkai_cli/__main__.py", "须与 `gherkai deploy --prefix` 一致", "help"),
    ("cli/gherkai_cli/__main__.py", "缺省用部署的默认指针（`gherkai deploy` 初始化为 base）", "help"),
    ("cli/gherkai_cli/__main__.py", "variant 用 `gherkai deploy push-worker` 推", "help"),
    ("cli/gherkai_cli/__main__.py", "只影响 gherkai deploy / push-worker", "fact"),
    ("cli/gherkai_cli/__main__.py", "这个参数由 gherkai deploy 写入", "fact"),
    ("cli/gherkai_cli/settings.py", "由部署时的 gherkai deploy --stop-timeout 决定", "fact"),
    ("cli/gherkai_cli/submission.py", "这个参数由 gherkai deploy 写入", "fact"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "须与 `gherkai deploy` / submit 等云端命令的 --prefix 一致", "help"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会", "fact"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "要让 `gherkai deploy --diff` 能核对", "self"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "这个参数由 `gherkai deploy` 写入", "fact"),
    ("deploy_aws/gherkai_deploy_aws/cli.py", "找不到 node：`gherkai deploy` 需要 Node", "self"),
    ("deploy_aws/gherkai_deploy_aws/stack.py", "正式路径是 `gherkai deploy`", "fact"),
    ("deploy_aws/gherkai_deploy_aws/stack.py", "`gherkai deploy` 只传这两种值", "fact"),
    ("deploy_aws/gherkai_deploy_aws/workers.py", "之后 push-worker 或 gherkai deploy 末尾的清理会再去掉它", "fact"),
    ("deploy_aws/gherkai_deploy_aws/workers.py", "下次 push-worker 或 gherkai deploy 会再试", "fact"),
    ("deploy_aws/gherkai_deploy_aws/workers.py", "这个参数由 stack 随 `gherkai deploy` 的 cdk 事务写入", "fact"),
]
_NAMING = "gherkai deploy"


def _literals_naming_deploy() -> list[tuple[str, int, str]]:
    """四个包的生产代码里含 `gherkai deploy` 的字符串字面量（docstring 不算，它不到终端）：（相对路径，行号，字面量）。"""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    found = []
    for package in ("cli/gherkai_cli", "runtime/gherkai_runtime", "deploy_aws/gherkai_deploy_aws", "core/gherkai_core"):
        for path in sorted((root / package).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                          if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body
                          and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
            found += [(path.relative_to(root).as_posix(), node.lineno, node.value) for node in ast.walk(tree)
                      if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                      and _NAMING in node.value]
    return found


def test_every_literal_naming_gherkai_deploy_is_built_with_the_locator_or_registered_as_not_given():
    """生产代码里点名 `gherkai deploy` 的字面量与登记表做差集：字面量里每一处 `gherkai deploy` 都落在本文件登记的某一段原文之内；
    登记的每一段都还在它登记的文件里。经共用拼法给出的命令不以字面量出现，不在扫到的集合里。新写的句子请读者执行这条命令的，改用
    `compose.deploy_command`（部署侧 `workers.deploy_command`）带上定位的一段；不请读者执行的，登记进表并写明属哪一类。"""
    literals = _literals_naming_deploy()
    assert {kind for _, _, kind in _NAMED_NOT_GIVEN} <= {"help", "fact", "self"}
    unregistered = []
    for path, lineno, text in literals:
        spans = [(start, start + len(excerpt)) for file, excerpt, _ in _NAMED_NOT_GIVEN if file == path
                 for start in range(len(text)) if text.startswith(excerpt, start)]
        at = text.find(_NAMING)
        while at != -1:
            if not any(start <= at and at + len(_NAMING) <= end for start, end in spans):
                unregistered.append(f"{path}:{lineno}: {text[max(0, at - 30): at + 50]!r}")
            at = text.find(_NAMING, at + 1)
    assert unregistered == []
    stale = [(file, excerpt) for file, excerpt, _ in _NAMED_NOT_GIVEN
             if not any(path == file and excerpt in text for path, _, text in literals)]
    assert stale == []

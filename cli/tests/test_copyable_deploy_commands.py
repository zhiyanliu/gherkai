"""说明里给出的 `gherkai deploy` 一族命令照抄之后落在产生它的那条命令所在的后端（ADR 0041 决策六「照抄的部署命令」一条）。

每条命令从被测函数的真实输出里取出，占位换成样例值（`<镜像>`、`<e>`、`<名>`、`<秒数>`；deploy 本身的省略号换成它必给的 `--vpc`），
交给真实的命令行解析器（命令行入口的主 parser 加 AWS provider），核解析出的子命令与各选项（执行的动作按 deploy 前端的分派取：deploy
本身的命令是真部署，不是 `--diff`、`--bootstrap` 这类只读或准备动作），再按部署命令自己的解析链（provider 的 `_resolve_target`）
解析一次，核前缀、region 与 profile 与产生它的命令相同。环境变量 `AWS_RESOURCE_PREFIX` 与 `AWS_REGION` 设成另一套后端的值：照抄的
命令少带定位的哪一项，解析出的就是那一套。

产生说明的命令有三种给法：前缀、region、profile 都由选项给出；前缀带空格、profile 以连字符开头（照抄的命令写成 `--profile=值`）；
profile 取自环境变量（照抄的命令不带 profile，在同一个终端里照抄时 SDK 读到的是同一个环境变量）。运行侧（submit、doctor、list-runs、
settle-runs）请部署方去做的命令带运行侧解析出的前缀与 region，不带运行侧的 profile；经命令行入口执行的运行侧命令另有一种给法，前缀与
region 只由项目配置文件给出，这时命令行原值是 None，照抄的命令里的值若取自命令行原值就落到别处。
"""
from __future__ import annotations

import json
import re
import shlex

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from gherkai_cli import __main__ as m
from gherkai_deploy_aws import names, workers
from gherkai_deploy_aws.cli import Provider
from gherkai_deploy_aws.container import ContainerError
from gherkai_runtime import compose
from gherkai_runtime import data_versions as dv

OTHER_PREFIX, OTHER_REGION = "other-", "us-east-1"   # 环境变量所指的另一套后端
IMAGE = "acme:img"

# （产生说明的命令带的定位选项，另设的环境变量）
LOCATORS = [
    pytest.param("--prefix stage- --region eu-west-1 --profile ops", {}, id="options"),
    pytest.param("--prefix 'my stage-' --region eu-west-1 --profile=-odd", {}, id="quoted-and-dash"),
    pytest.param("--prefix=-x- --region eu-west-1", {"AWS_PROFILE": "envprof"}, id="profile-from-env"),
    # 前缀与 region 都不在命令行上、由环境变量给出：说明里的命令带的是解析出来的值，不是命令行上的原值（那时是没有值）。这一种
    # 给法下环境变量所指的就是产生说明的那一套后端，少带定位的改坏由前三种给法发现
    pytest.param("", {"AWS_RESOURCE_PREFIX": "envpfx-", "AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"},
                 id="prefix-and-region-from-env"),
]


@pytest.fixture(autouse=True)
def _other_backend_in_env(monkeypatch, tmp_path):
    """环境变量指向另一套后端；AWS 配置文件是一份只含 `envprof` 的临时文件（环境变量给出 profile 的那一种给法要它存在；带访问密钥，
    按这个 profile 建的 boto3 客户端在 moto 里也能签名）。"""
    config = tmp_path / "aws-config"
    config.write_text(f"[profile envprof]\nregion = {OTHER_REGION}\naws_access_key_id = t\naws_secret_access_key = t\n",
                      encoding="utf-8")
    for var, value in (("AWS_ACCESS_KEY_ID", "t"), ("AWS_SECRET_ACCESS_KEY", "t"), ("AWS_RESOURCE_PREFIX", OTHER_PREFIX),
                       ("AWS_REGION", OTHER_REGION), ("AWS_DEFAULT_REGION", OTHER_REGION), ("AWS_CONFIG_FILE", str(config)),
                       ("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials-absent"))):
        monkeypatch.setenv(var, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _parse(command: str):
    """把一条 `gherkai …` 命令交给命令行入口的主 parser（deploy 族贴上 provider），返回解析结果；解析器拒绝即用例失败。"""
    argv = shlex.split(command)
    assert argv[0] == "gherkai", command
    provider, error = m._peek_deploy_provider(argv[1:])
    assert error is None and isinstance(provider, Provider), (command, error)
    return m._build_parser(provider=provider, provider_error=error).parse_args(argv[1:])


def _fill(command: str, **values: str) -> str:
    """占位换成样例值；deploy 本身的省略号换成它必给的 `--vpc`。"""
    for placeholder, value in {"<镜像>": IMAGE, "<e>": "novaact", "<名>": "login", **values}.items():
        command = command.replace(placeholder, value)
    return command.replace(" …", " --vpc default")


def _where(args) -> tuple:
    """部署命令按自己的解析链定位到的后端：前缀、region、profile。"""
    target = Provider._resolve_target(args)
    return target.prefix, target.region, target.profile


def _producing(monkeypatch, command: str, env: dict):
    """产生说明的部署命令：设好环境变量，解析命令行，返回 (解析结果, CloudTarget)。"""
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    args = _parse(command)
    return args, Provider._resolve_target(args)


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


def _assert_same_backend(copied: str, args, target) -> None:
    """照抄的命令带着产生它的那条命令解析出的前缀与 region（不论它们取自命令行选项还是环境变量），profile 只在取自命令行选项时带；
    按部署命令的解析链定位到同一个后端。"""
    ns = _parse(copied)
    assert _locator_options(ns) == (target.prefix, target.region, target.echoed_profile), copied
    assert _locator_options(ns)[2] == getattr(args, "profile", None), copied
    assert _where(ns) == (target.prefix, target.region, target.profile), copied


def _ssm_only():
    return workers.Aws(ssm=boto3.client("ssm", region_name=OTHER_REGION), ecs=None, ecr=None, ddb=None)


# ---- 带占位的三种推送命令 ----

@pytest.mark.parametrize("locator, env", LOCATORS)
def test_set_default_warning_gives_a_push_command_for_the_other_engine_on_the_same_backend(monkeypatch, locator, env):
    """push-worker --set-default 在另一个引擎上没有读到有效登记时，警告里那一行推送命令：子命令是 deploy 下的 push-worker，推的是另一个
    引擎上的同名 variant、不再设默认指针，定位的一段与产生它的那条 push-worker 相同。variant 取 smoke，与 `_fill` 给占位 `<名>` 填的
    值不同：命令里的变体若是占位，解析出的就不是 smoke。"""
    args, target = _producing(
        monkeypatch, f"gherkai deploy push-worker {IMAGE} --engine novaact --variant smoke --set-default {locator}", env)
    lines: list[str] = []
    with mock_aws():
        workers._set_default(_ssm_only(), target=target, variant="smoke", engine="novaact", out=lines.append)
    [line] = [ln for ln in "\n".join(lines).splitlines() if "<镜像>" in ln]
    command = re.search(r"用 (gherkai deploy .*?) 推送。$", line).group(1)
    ns = _parse(_fill(command, **{"<镜像>": "acme-midscene:smoke"}))
    assert (ns.command, _action(ns)) == ("deploy", "push-worker")
    assert (ns.image, ns.engine, ns.variant, ns.set_default) == ("acme-midscene:smoke", "midscene", "smoke", False)
    _assert_same_backend(_fill(command), args, target)


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_invalid_default_pointer_warning_gives_a_reset_command_on_the_same_backend(monkeypatch, locator, env):
    """deploy 第 3 步读到不能用作 variant 名的默认指针：照原样保留，警告里重设的命令是 deploy 下的 push-worker 带 `--set-default`，
    引擎与变体是读者填入的值（两组不同的填值各解析一次，命令里写死的值分得出来），改写的是这次部署的那一套后端的默认指针。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    lines: list[str] = []
    with mock_aws():
        aws = _ssm_only()
        aws.ssm.put_parameter(Name=names.ssm_path(target.prefix, names.WORKER_DEFAULT_KEY), Value="latest", Type="String")
        assert workers.init_default_pointer(target=target, aws=aws, out=lines.append) == "latest"
    command = re.search(r"要重设，用 (gherkai deploy .*?)。$", "\n".join(lines)).group(1)
    for image, engine, variant in ((IMAGE, "novaact", "login"), ("acme-midscene:smoke", "midscene", "smoke")):
        ns = _parse(_fill(command, **{"<镜像>": image, "<e>": engine, "<名>": variant}))
        assert (ns.command, _action(ns)) == ("deploy", "push-worker")
        assert (ns.image, ns.engine, ns.variant, ns.set_default) == (image, engine, variant, True)
    _assert_same_backend(_fill(command), args, target)


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_skipped_base_sync_gives_a_base_push_command_on_the_same_backend(monkeypatch, locator, env):
    """deploy 第 2 步对非纯发行版本跳过基础镜像同步：警告里推 base 的命令是 deploy 下的 push-worker，variant 是 base，引擎是读者填入的
    值（两组不同的填值各解析一次，命令里写死的引擎分得出来），推到这次部署的那一套后端。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    lines: list[str] = []
    assert workers.sync_base(target=target, engines=names.ENGINES, version="1.5.0.dev1", container=None, aws=None,
                             clock=None, out=lines.append) == []
    command = re.search(r"本地 build 一份镜像后 `(gherkai deploy [^`]*)`", "\n".join(lines)).group(1)
    for image, engine in ((IMAGE, "novaact"), ("acme-midscene:base", "midscene")):
        ns = _parse(_fill(command, **{"<镜像>": image, "<e>": engine}))
        assert (ns.command, _action(ns)) == ("deploy", "push-worker")
        assert (ns.image, ns.engine, ns.variant, ns.set_default) == (image, engine, "base", False)
    _assert_same_backend(_fill(command), args, target)


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_delete_worker_placeholder_gives_a_list_workers_command_on_the_same_backend(monkeypatch, capsys, locator, env):
    """delete-worker 尚未提供：执行时给出的 list-workers 是 deploy 下的 list-workers，列的是这条命令所指的那一套后端。"""
    args, target = _producing(monkeypatch, f"gherkai deploy delete-worker {locator}", env)
    assert Provider().delete_worker(args) == 2
    err = capsys.readouterr().err
    assert err.startswith("`delete-worker` 尚未提供。\n"), err
    [command] = re.findall(r"`(gherkai deploy[^`]*)`", err)
    ns = _parse(command)
    assert (ns.command, _action(ns)) == ("deploy", "list-workers")
    _assert_same_backend(command, args, target)


# ---- 只点名部署命令的各句：补全占位与省略号之后同样落在这一套后端 ----

class _NoContainerYet:
    """容器引擎替身：探活报不可用，或拉取基础镜像失败。"""

    def __init__(self, *, probe=None, pull_error=None):
        self._probe, self._pull_error = probe, pull_error

    def probe(self):
        return self._probe

    def pull(self, ref, *, platform=None):
        raise ContainerError(self._pull_error)


def _deploy_side_sentences(target) -> list[str]:
    """部署命令一侧只点名 `gherkai deploy` 的各句（真实输出）：模板参数缺失、模板里没有本引擎的 container（注册与取仓库地址两处）、
    四步未完成的收尾句、容器引擎不可用、拉不到基础镜像、list-workers 表头与没有任何 variant 的那一行。"""
    sentences: list[str] = []
    with mock_aws():
        aws = workers.Aws(ssm=boto3.client("ssm", region_name=OTHER_REGION), ecs=boto3.client("ecs", region_name=OTHER_REGION),
                          ecr=boto3.client("ecr", region_name=OTHER_REGION), ddb=None)
        with pytest.raises(workers.WorkerCommandError) as missing:
            workers._template_arn(aws, target=target, engine="novaact")
        sentences.append(str(missing.value))
        arn = aws.ecs.register_task_definition(family="f", containerDefinitions=[{"name": "x", "image": "i", "memory": 512}])[
            "taskDefinition"]["taskDefinitionArn"]
        with pytest.raises(workers.WorkerCommandError) as unregistered:
            workers._register_revision(aws.ecs, template_arn=arn, engine="novaact", image_ref="r@d", digest="d", variant="v",
                                       version="1.5.0", target=target)
        sentences.append(str(unregistered.value))
        with pytest.raises(workers.WorkerCommandError) as no_repo:
            workers._repo_uri_from_template(aws.ecs, template_arn=arn, engine="novaact", target=target)
        sentences.append(str(no_repo.value))
        sentences.append(workers._steps_unfinished(target))
        # cdk 成功之后数据版本参数就是本次的值：部署四步开头的重读比得上，才走到容器引擎探活那一句；list-workers 开头比接口版本也读它
        aws.ssm.put_parameter(Name=names.ssm_path(target.prefix, names.DATA_VERSIONS_KEY),
                              Value=json.dumps(dv.local_data_versions()), Type="String")
        lines: list[str] = []
        assert workers.run_deploy_steps(target=target, version="1.5.0", container=_NoContainerYet(probe="docker 不可用"),
                                        aws=aws, out=lines.append) == workers.EXIT_FAILED
        with pytest.raises(workers.WorkerCommandError) as pull:
            workers.sync_base(target=target, engines=("novaact",), version="1.5.0",
                              container=_NoContainerYet(pull_error="manifest unknown"), aws=aws, clock=None, out=lines.append)
        sentences.append(str(pull.value))
        assert workers.list_workers(target=target, cli_version="1.5.0", aws=aws, out=lines.append) == workers.EXIT_OK
        sentences += lines
    return sentences


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_deploy_side_sentences_name_deploy_commands_on_the_same_backend(monkeypatch, locator, env):
    """部署命令给出的各句里点名的 `gherkai deploy` 命令都带这条命令的定位的一段：补全之后照抄，落在同一套后端。deploy 本身的那些
    带省略号，换成必给的 `--vpc` 之后解析得到真部署（不是只读或准备动作）。list-workers 那一行的推送命令，引擎是那一行的引擎，变体是
    读者填入的值（两组不同的填值各解析一次，命令里写死的变体分得出来）。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    # 陈述参数由谁写入的那半句不是给出的命令，先去掉
    text = "\n".join(_deploy_side_sentences(target)).replace("由 stack 随 `gherkai deploy` 的 cdk 事务写入", "")
    commands = re.findall(r"`(gherkai deploy[^`]*)`", text) + re.findall(r"运行一次 (gherkai deploy [^）]*)）", text)
    parsed = [(command, _parse(_fill(command))) for command in commands]
    # 模板参数缺失、注册、取仓库地址、收尾句、容器引擎、拉取各一条真部署，list-workers 两个引擎下各有一条真部署与一条推送，表头一条真部署
    assert sorted(_action(ns) for _, ns in parsed) == ["deploy"] * 9 + ["push-worker"] * 2, text
    for command, ns in parsed:
        assert ns.command == "deploy", command
        if _action(ns) == "deploy":
            assert ns.vpc == "default", command
        _assert_same_backend(_fill(command), args, target)
    pushes = [command for command, ns in parsed if _action(ns) == "push-worker"]
    for variant in ("login", "smoke"):
        pushed = [_parse(_fill(command, **{"<名>": variant})) for command in pushes]
        assert sorted((ns.engine, ns.variant) for ns in pushed) == [("midscene", variant), ("novaact", variant)]


# ---- deploy 命令前端的几句：经 Provider.deploy 给出 ----

_DF_PROJECT = f"arn:aws:devicefarm:{names.DEVICE_FARM_REGION}:123456789012:project:p-1"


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


def _deploy_front(monkeypatch, *, probe=None, cdk_rc=0, stack_exists=False, recorded_vpc=None, stored_project=None,
                  project_error=None) -> None:
    """Provider.deploy 碰到的外部边界换成替身：Node 与 cdk 前置通过，容器引擎探活报 `probe`，cdk 以 `cdk_rc` 结束，cdk 之后的镜像
    四步成功；后端读到的 stack 与 VPC 取值记录、Device Farm 项目记录与找回或建立的结果由各参数给出。"""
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
    monkeypatch.setattr(Provider, "_container_engine", staticmethod(lambda args: _NoContainerYet(probe=probe)))
    monkeypatch.setattr(Provider, "_invoke_cdk", lambda self, verb, args, **kw: cdk_rc)
    monkeypatch.setattr(Provider, "_worker_image_steps", staticmethod(lambda target, version, engine: workers.EXIT_OK))
    monkeypatch.setattr(provider_cli, "_make_cfn_client", lambda **kw: _Stacks(stack_exists))
    monkeypatch.setattr(provider_cli, "_make_ssm_client", lambda **kw: _VpcRecord(recorded_vpc))
    monkeypatch.setattr(devicefarm, "read_project_arn", lambda ssm, prefix: stored_project)
    monkeypatch.setattr(devicefarm, "resolve_or_create_project", resolve)
    monkeypatch.setattr(devicefarm, "_make_devicefarm_client", no_client)


def _denied(**kw):
    from gherkai_runtime import devicefarm

    return devicefarm.DeviceFarmAccessDenied("ListProjects", "AccessDeniedException", **kw)


# （替身的设定，deploy 的退出码，句中紧接在命令之前的几个字，照抄的命令执行的动作）
_FRONT = [
    pytest.param(dict(probe="docker 未安装或 daemon 未起"), 0, "装好容器引擎后重新运行", "deploy", id="engine_probe_warning"),
    pytest.param(dict(cdk_rc=1), 1, "先运行", "bootstrap", id="bootstrap_hint"),
    pytest.param(dict(stack_exists=True), 2, "先", "diff", id="vpc_unrecorded"),
    pytest.param(dict(stack_exists=True, recorded_vpc="new"), 2, "先", "diff", id="vpc_mismatch"),
    pytest.param(dict(project_error=ConnectionError("network")), 1, "稍后重新运行", "deploy", id="device_farm_unavailable"),
    pytest.param(dict(project_error=_denied()), 0, "再重新运行", "deploy", id="denied_without_record"),
    pytest.param(dict(stored_project=_DF_PROJECT, project_error=_denied(stored_project_missing=True)), 0, "再重新运行", "deploy",
                 id="denied_after_project_vanished"),
]


@pytest.mark.parametrize("locator, env", LOCATORS)
@pytest.mark.parametrize("backend, rc, lead, action", _FRONT)
def test_deploy_front_sentences_name_deploy_commands_on_the_same_backend(monkeypatch, capsys, locator, env, backend, rc, lead,
                                                                         action):
    """deploy 在 cdk 之前与 cdk 失败时给出的几句：容器引擎探活的警告、需要先 bootstrap 的提示、stack 已存在而 VPC 取值没有记录或与
    记录不一致时的 `--diff`、Device Farm 其它错误与两种无权限警告里请部署方重新运行的命令。命令补全之后解析为说明所指的那个动作
    （请部署方重新运行的是真部署，不是只读或准备动作），落在这次部署的那一套后端；退出码是这种情形自己的。"""
    _deploy_front(monkeypatch, **backend)
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    args.version = "1.5.0"  # 纯发行版本：探活只对它做
    assert Provider().deploy(args) == rc
    [command] = re.findall(rf"{lead} `(gherkai deploy[^`]*)`", capsys.readouterr().err)
    ns = _parse(_fill(command))
    assert (ns.command, _action(ns)) == ("deploy", action), command
    if action in ("deploy", "diff"):
        assert ns.vpc == "default", command  # 省略号留给必给的选项，`_fill` 把它换成 `--vpc default`
    _assert_same_backend(_fill(command), args, target)


# ---- 运行侧请部署方去做的：带运行侧解析出的前缀与 region，不带运行侧的 profile ----

def _runtime_target():
    """运行侧解析出的目标：前缀 stage-、region eu-west-1，profile 由选项给出（照抄的部署命令不带它）。"""
    return compose.resolve_cloud_target(prefix="stage-", region="eu-west-1", profile="submitter")


# 经命令行入口执行的运行侧命令，前缀与 region 的两种给法：（命令行上的定位选项，项目配置文件的内容）。由选项给出时，环境变量指向
# 另一套后端，照抄的命令里的值若取自环境变量就落到那一套；只由项目配置文件给出时，命令行原值是 None，照抄的命令里的值若取自命令行
# 原值就落到别处。两种给法解析出的都是 stage- 与 eu-west-1
RUNTIME_LOCATORS = [
    pytest.param(["--prefix", "stage-", "--region", "eu-west-1"], None, id="options"),
    pytest.param([], "[common]\nregion = 'eu-west-1'\n[cloud]\nprefix = 'stage-'\n", id="config-only"),
]


def _runtime_locator(monkeypatch, tmp_path, config: str | None) -> None:
    """运行侧命令在 tmp_path 这个项目目录里执行；给了 `config` 即写成项目配置文件 gherkai.toml。只由配置文件给出时，前缀与 region 的
    环境变量删掉（它们排在配置文件之前），环境变量 AWS_PROFILE 指向写着另一个 region 的 envprof：部署命令不读配置文件，照抄的命令
    少带前缀即落到内建缺省前缀，少带 region 即落到 envprof 的 region。"""
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    if config is not None:
        (tmp_path / "gherkai.toml").write_text(config, encoding="utf-8")
        for var in ("AWS_RESOURCE_PREFIX", "AWS_REGION", "AWS_DEFAULT_REGION"):
            monkeypatch.delenv(var)
        monkeypatch.setenv("AWS_PROFILE", "envprof")


def _assert_deploy_side_lands_where_runtime_side_does(command: str, target) -> None:
    """运行侧给出的 deploy 本身的命令：补全之后解析为真部署（省略号换成的 `--vpc` 解析得到，不是只读或准备动作），不带 profile，按
    部署命令的解析链落在运行侧解析出的前缀与 region 上。"""
    ns = _parse(_fill(command))
    assert (ns.command, _action(ns), ns.vpc) == ("deploy", "deploy", "default"), command
    assert getattr(ns, "profile", None) is None, command
    assert _where(ns)[:2] == (target.prefix, target.region), command


def _assert_push_lands_where_runtime_side_does(command: str, target, *, engine: str, variant: str) -> None:
    """运行侧给出的推送命令：补上镜像、引擎与变体之后解析为 deploy 下的 push-worker，不带 profile，落在运行侧解析出的前缀与 region 上。"""
    ns = _parse(f"{command} {IMAGE} --engine {engine} --variant {variant}")
    assert (ns.command, _action(ns), ns.engine, ns.variant) == ("deploy", "push-worker", engine, variant), command
    assert getattr(ns, "profile", None) is None, command
    assert _where(ns)[:2] == (target.prefix, target.region), command


def test_runtime_side_variant_messages_name_deploy_commands_on_the_same_backend():
    """submit 解析 worker 镜像变体时的两句（默认指针缺失、变体没有有效登记）：请部署方执行的命令带这次解析出的前缀与 region。"""
    target = _runtime_target()
    with mock_aws():
        clients = {svc: boto3.client(svc, region_name=OTHER_REGION) for svc in ("ssm", "ecs", "ecr")}
        with pytest.raises(compose.WorkerVariantError) as no_pointer:
            compose.resolve_worker_variant(prefix=target.prefix, region=target.region, variant=None, engines=["novaact"],
                                           **clients)
        with pytest.raises(compose.WorkerVariantError) as miss:
            compose.resolve_worker_variant(prefix=target.prefix, region=target.region, variant="login", engines=["novaact"],
                                           **clients)
    [pointer_command] = re.findall(r"`(gherkai deploy[^`]*)`", str(no_pointer.value))
    _assert_deploy_side_lands_where_runtime_side_does(pointer_command, target)
    push = re.search(r"请部署方用 (gherkai deploy push-worker .*?) 推送这个变体", str(miss.value)).group(1)
    _assert_push_lands_where_runtime_side_does(push, target, engine="novaact", variant="login")


def test_runtime_side_variant_messages_without_a_region_carry_only_the_prefix(monkeypatch):
    """region 解析不出时（命令行、环境变量与 profile 都没有给出），两句里的部署命令只带前缀、不带 `--region`：照抄之后部署命令同样
    解析不出 region，前缀是给出说明的那一个（环境变量里的前缀仍指向另一套后端）。"""
    for var in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var)
    with mock_aws():
        clients = {svc: boto3.client(svc, region_name=OTHER_REGION) for svc in ("ssm", "ecs", "ecr")}
        with pytest.raises(compose.WorkerVariantError) as no_pointer:
            compose.resolve_worker_variant(prefix="stage-", region=None, variant=None, engines=["novaact"], **clients)
        with pytest.raises(compose.WorkerVariantError) as miss:
            compose.resolve_worker_variant(prefix="stage-", region=None, variant="login", engines=["novaact"], **clients)
    [pointer_command] = re.findall(r"`(gherkai deploy[^`]*)`", str(no_pointer.value))
    push = re.search(r"请部署方用 (gherkai deploy push-worker .*?) 推送这个变体", str(miss.value)).group(1)
    for copied in (_fill(pointer_command), f"{push} {IMAGE} --engine novaact --variant login"):
        assert not [arg for arg in shlex.split(copied) if arg.startswith("--region")], copied
        ns = _parse(copied)
        assert _locator_options(ns) == ("stage-", None, None), copied
        assert _where(ns) == ("stage-", None, None), copied


@pytest.mark.parametrize("locator, config", RUNTIME_LOCATORS)
def test_cloud_submit_variant_miss_names_a_push_command_on_the_backend_it_resolved(tmp_path, monkeypatch, capsys, locator,
                                                                                  config):
    """云端 submit 的变体没有有效登记：说明里的推送命令带 submit 解析之后的前缀与 region（不是命令行原值，也不是环境变量里的值），
    以退出码 2 结束。"""
    from _backend_data_versions import stub_backend_data_versions

    _runtime_locator(monkeypatch, tmp_path, config)
    feature = tmp_path / "demo.feature"
    feature.write_text("Feature: demo\n  Scenario: s\n    When \"做点啥\"\n", encoding="utf-8")
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: None)
    with mock_aws():
        rc = m.main(["submit", str(feature), "--backend", "cloud", *locator, "--worker-variant", "login"])
    err = capsys.readouterr().err
    assert rc == 2, err
    push = re.search(r"请部署方用 (gherkai deploy push-worker .*?) 推送这个变体", err).group(1)
    _assert_push_lands_where_runtime_side_does(push, _runtime_target(), engine="novaact", variant="login")


@pytest.mark.parametrize("locator, config", RUNTIME_LOCATORS)
@pytest.mark.parametrize("recorded", [pytest.param(None, id="absent"), pytest.param("broken", id="invalid")])
def test_cloud_submit_device_scope_messages_name_deploy_commands_on_the_same_backend(tmp_path, monkeypatch, capsys, recorded,
                                                                                     locator, config):
    """带设备 scope 的云端 submit：Device Farm 项目参数不存在、不合法这两句里请部署方重新运行的命令带这次提交解析出的前缀与 region
    （不是命令行原值，也不是环境变量里的值），不带提交者的 profile；以退出码 2 结束。提交的目标与命令行入口一样经项目配置文件合成之后
    解析。"""
    from types import SimpleNamespace

    from gherkai_cli import submission

    _runtime_locator(monkeypatch, tmp_path, config)
    parser = m._build_parser()
    args = parser.parse_args(["submit", "demo.feature", "--backend", "cloud", *locator, "--profile", "submitter"])
    assert m._apply_project_config(args, parser) is None
    target = m._cloud_target(args)
    assert (target.prefix, target.region) == ("stage-", "eu-west-1")
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: recorded)
    assert submission.cloud_device_requests(args, target, SimpleNamespace(device_selections=[object()]), []) == 2
    [command] = re.findall(r"重新(?:执行|运行) (gherkai deploy .*?)，", capsys.readouterr().err)
    _assert_deploy_side_lands_where_runtime_side_does(command, target)


# doctor 一行说明里请部署方执行的命令：`gherkai deploy` 之后以空格分隔的各段，每段是占位、省略号或一串 ASCII 字符
_DOCTOR_COMMAND = r"gherkai deploy(?: (?:<[^>]+>|…|[!-~]+))+"


def test_doctor_rows_name_deploy_commands_on_the_same_backend(monkeypatch):
    """doctor 请部署方执行的部署命令带 doctor 解析出的前缀与 region，不带 doctor 的 profile。六处：默认指针缺失；默认指针所指的变体在
    引擎上没有有效登记（`worker.<引擎>` 一行转述变体缺失的那一句，命令是推送）；未启用设备支持；项目参数不合法；项目已被删除；提高
    停止宽限（解析出的 `--stop-timeout` 是填入的值）。"""
    from gherkai_runtime import devicefarm

    target = _runtime_target()
    rows: list[tuple[str, str]] = []

    def add(group, name, ok, detail, **kw):
        rows.append((name, detail))

    def no_project(*a, **kw):
        raise RuntimeError("NotFoundException: project not found")

    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: None)
    m._doctor_worker_variants(target, add)
    # 默认指针是 smoke，两个引擎上都没有它的登记（moto 里的空后端）
    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: "smoke")
    with mock_aws():
        for svc in ("ssm", "ecs", "ecr"):
            monkeypatch.setattr(compose, f"_make_{svc}_client",
                                lambda client=boto3.client(svc, region_name=OTHER_REGION), **kw: client)
        m._doctor_worker_variants(target, add)
    monkeypatch.setattr(devicefarm, "list_open_sessions", no_project)
    for project in (None, "broken", _DF_PROJECT):
        monkeypatch.setattr(compose, "read_device_farm_project", lambda project=project, **kw: project)
        m._doctor_devices(target, add)
    monkeypatch.setattr(compose, "engine_min_grace", lambda engine, **kw: 200.0)
    monkeypatch.setattr(compose, "read_task_def_stop_timeout", lambda arn, **kw: 120)
    m._doctor_worker_grace(target, add, {"novaact": "arn:aws:ecs:eu-west-1:123456789012:task-definition/f:1"})
    commands: dict[str, list[str]] = {}
    for name, detail in rows:
        commands.setdefault(name, []).extend(re.findall(_DOCTOR_COMMAND, detail))
    commands = {name: found for name, found in commands.items() if found}
    assert {name: len(found) for name, found in commands.items()} == {
        "worker.default": 1, "worker.midscene": 1, "worker.novaact": 1, "devices.project": 2, "devices.sessions": 1,
        "worker.grace": 1}, rows
    for engine in ("midscene", "novaact"):
        _assert_push_lands_where_runtime_side_does(commands[f"worker.{engine}"][0], target, engine=engine, variant="smoke")
    for name in ("worker.default", "devices.project", "devices.sessions"):
        for command in commands[name]:
            _assert_deploy_side_lands_where_runtime_side_does(command, target)
    # 填入的秒数与生产代码里可能写死的值（缺省与平台上限都是 120）不同
    [grace] = [_fill(command, **{"<秒数>": "97"}) for command in commands["worker.grace"]]
    _assert_deploy_side_lands_where_runtime_side_does(grace, target)
    assert _parse(grace).stop_timeout == 97, grace


@pytest.mark.parametrize("status", [pytest.param(None, id="missing"), pytest.param("DELETING", id="deleting"),
                                    pytest.param("ARCHIVING", id="unknown"), pytest.param("CREATING", id="creating")])
@pytest.mark.parametrize("command", [pytest.param("list-runs", id="list_runs"), pytest.param("settle-runs", id="settle_runs")])
@pytest.mark.parametrize("locator, config", RUNTIME_LOCATORS)
def test_cloud_listing_index_messages_name_a_deploy_command_on_the_backend_it_resolved(tmp_path, monkeypatch, capsys, locator,
                                                                                      config, command, status):
    """`list-runs --backend cloud` 与不给 run 标识的云端 `settle-runs`：run 清单索引缺失、正在被删除或状态不认得时，请部署方重新执行
    的命令带这条命令解析出的前缀与 region（不是命令行原值，也不是环境变量里的值）；索引还在建立时不请人重新部署，句里没有
    `gherkai deploy`。都以退出码 2 结束，`--json` 下标准输出为空。"""
    from _backend_data_versions import stub_backend_data_versions
    from gherkai_runtime import names as runtime_names

    _runtime_locator(monkeypatch, tmp_path, config)
    stub_backend_data_versions(monkeypatch)

    def not_ready(table):
        raise compose.RunListIndexUnavailable(status=status, table=table.name, index=runtime_names.RUNS_STATUS_GROUP_GSI)

    monkeypatch.setattr(compose, "check_run_list_index", not_ready)
    with mock_aws():
        rc = m.main([command, "--backend", "cloud", *locator, "--json"])
    out, err = capsys.readouterr()
    assert (rc, out) == (2, ""), err
    assert runtime_names.RUNS_STATUS_GROUP_GSI in err  # 结束在索引就绪检查的那一句，不是别的检查
    if status == "CREATING":
        assert "gherkai deploy" not in err
        return
    [copied] = re.findall(r"重新执行 (gherkai deploy .*?)。", err)
    _assert_deploy_side_lands_where_runtime_side_does(copied, _runtime_target())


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

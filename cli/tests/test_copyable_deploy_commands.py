"""说明里给出的 `gherkai deploy` 一族命令照抄之后落在产生它的那条命令所在的后端（ADR 0041 决策六「照抄的部署命令」一条）。

每条命令从被测函数的真实输出里取出，占位换成样例值（`<镜像>`、`<e>`、`<名>`；deploy 本身的省略号换成它必给的 `--vpc`），交给真实的
命令行解析器（命令行入口的主 parser 加 AWS provider），核解析出的子命令与各选项，再按部署命令自己的解析链（provider 的
`_resolve_target`）解析一次，核前缀、region 与 profile 与产生它的命令相同。环境变量 `AWS_RESOURCE_PREFIX` 与 `AWS_REGION` 设成
另一套后端的值：照抄的命令少带定位的哪一项，解析出的就是那一套。

产生说明的命令有三种给法：前缀、region、profile 都由选项给出；前缀带空格、profile 以连字符开头（照抄的命令写成 `--profile=值`）；
profile 取自环境变量（照抄的命令不带 profile，在同一个终端里照抄时 SDK 读到的是同一个环境变量）。运行侧（submit、doctor）请部署方
去做的命令带运行侧解析出的前缀与 region，不带运行侧的 profile。
"""
from __future__ import annotations

import json
import re
import shlex

import boto3
import pytest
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
]


@pytest.fixture(autouse=True)
def _other_backend_in_env(monkeypatch, tmp_path):
    """环境变量指向另一套后端；AWS 配置文件是一份只含 `envprof` 的临时文件（环境变量给出 profile 的那一种给法要它存在）。"""
    config = tmp_path / "aws-config"
    config.write_text(f"[profile envprof]\nregion = {OTHER_REGION}\n", encoding="utf-8")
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


def _assert_same_backend(copied: str, args, target) -> None:
    """照抄的命令带着产生它的命令在命令行上给的前缀、region 与 profile，按部署命令的解析链定位到同一个后端。"""
    ns = _parse(copied)
    assert _locator_options(ns) == _locator_options(args), copied
    assert _where(ns) == (target.prefix, target.region, target.profile), copied


def _ssm_only():
    return workers.Aws(ssm=boto3.client("ssm", region_name=OTHER_REGION), ecs=None, ecr=None, ddb=None)


# ---- 带占位的三种推送命令 ----

@pytest.mark.parametrize("locator, env", LOCATORS)
def test_set_default_warning_gives_a_push_command_for_the_other_engine_on_the_same_backend(monkeypatch, locator, env):
    """push-worker --set-default 在另一个引擎上没有读到有效登记时，警告里那一行推送命令：子命令是 deploy 下的 push-worker，推的是另一个
    引擎上的同名 variant、不再设默认指针，定位的一段与产生它的那条 push-worker 相同。"""
    args, target = _producing(
        monkeypatch, f"gherkai deploy push-worker {IMAGE} --engine novaact --variant login --set-default {locator}", env)
    lines: list[str] = []
    with mock_aws():
        workers._set_default(_ssm_only(), target=target, variant="login", engine="novaact", out=lines.append)
    [line] = [ln for ln in "\n".join(lines).splitlines() if "<镜像>" in ln]
    command = re.search(r"用 (gherkai deploy .*?) 推送。$", line).group(1)
    ns = _parse(_fill(command, **{"<镜像>": "acme-midscene:login"}))
    assert (ns.command, ns._deploy_verb.__name__) == ("deploy", "push_worker")
    assert (ns.image, ns.engine, ns.variant, ns.set_default) == ("acme-midscene:login", "midscene", "login", False)
    _assert_same_backend(_fill(command), args, target)


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_invalid_default_pointer_warning_gives_a_reset_command_on_the_same_backend(monkeypatch, locator, env):
    """deploy 第 3 步读到不能用作 variant 名的默认指针：照原样保留，警告里重设的命令是 deploy 下的 push-worker 带 `--set-default`，
    改写的是这次部署的那一套后端的默认指针。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    lines: list[str] = []
    with mock_aws():
        aws = _ssm_only()
        aws.ssm.put_parameter(Name=names.ssm_path(target.prefix, names.WORKER_DEFAULT_KEY), Value="latest", Type="String")
        assert workers.init_default_pointer(target=target, aws=aws, out=lines.append) == "latest"
    command = re.search(r"要重设，用 (gherkai deploy .*?)。$", "\n".join(lines)).group(1)
    ns = _parse(_fill(command))
    assert (ns.command, ns._deploy_verb.__name__) == ("deploy", "push_worker")
    assert (ns.image, ns.engine, ns.variant, ns.set_default) == (IMAGE, "novaact", "login", True)
    _assert_same_backend(_fill(command), args, target)


@pytest.mark.parametrize("locator, env", LOCATORS)
def test_skipped_base_sync_gives_a_base_push_command_on_the_same_backend(monkeypatch, locator, env):
    """deploy 第 2 步对非纯发行版本跳过基础镜像同步：警告里推 base 的命令是 deploy 下的 push-worker，variant 是 base，推到这次部署的
    那一套后端。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    lines: list[str] = []
    assert workers.sync_base(target=target, engines=names.ENGINES, version="1.5.0.dev1", container=None, aws=None,
                             clock=None, out=lines.append) == []
    command = re.search(r"本地 build 一份镜像后 `(gherkai deploy [^`]*)`", "\n".join(lines)).group(1)
    ns = _parse(_fill(command))
    assert (ns.command, ns._deploy_verb.__name__) == ("deploy", "push_worker")
    assert (ns.image, ns.engine, ns.variant, ns.set_default) == (IMAGE, "novaact", "base", False)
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
    assert (ns.command, ns._deploy_verb.__name__) == ("deploy", "list_workers")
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
    """部署命令给出的各句里点名的 `gherkai deploy` 命令都带这条命令的定位的一段：补全之后照抄，落在同一套后端。"""
    args, target = _producing(monkeypatch, f"gherkai deploy --vpc default {locator}", env)
    # 陈述参数由谁写入的那半句不是给出的命令，先去掉
    text = "\n".join(_deploy_side_sentences(target)).replace("由 stack 随 `gherkai deploy` 的 cdk 事务写入", "")
    commands = re.findall(r"`(gherkai deploy[^`]*)`", text) + re.findall(r"运行一次 (gherkai deploy [^）]*)）", text)
    # 模板参数缺失、注册、取仓库地址、收尾句、容器引擎、拉取各一条，list-workers 两个引擎下各有一条重新部署与一条推送，表头一条
    assert len(commands) == 11, text
    for command in commands:
        ns = _parse(_fill(command))
        assert ns.command == "deploy"
        _assert_same_backend(_fill(command), args, target)
    pushes = [_parse(_fill(c)) for c in commands if " push-worker " in c]
    assert sorted((ns.engine, ns.variant) for ns in pushes) == [("midscene", "login"), ("novaact", "login")]


# ---- 运行侧请部署方去做的：带运行侧解析出的前缀与 region，不带运行侧的 profile ----

def _runtime_target():
    """运行侧解析出的目标：前缀与 region 由选项给出，profile 也由选项给出（照抄的部署命令不带它）。"""
    return compose.resolve_cloud_target(prefix="stage-", region="eu-west-1", profile="submitter")


def _assert_deploy_side_lands_where_runtime_side_does(command: str, target) -> None:
    ns = _parse(_fill(command))
    assert ns.command == "deploy" and getattr(ns, "profile", None) is None, command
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
    ns = _parse(f"{push} {IMAGE} --engine novaact --variant login")
    assert ns._deploy_verb.__name__ == "push_worker" and getattr(ns, "profile", None) is None
    assert _where(ns)[:2] == (target.prefix, target.region)


def test_doctor_rows_name_deploy_commands_on_the_same_backend(monkeypatch):
    """doctor 请部署方执行的部署命令（默认指针缺失、未启用设备支持、项目参数不合法、项目已被删除、提高停止宽限）带 doctor 解析出的
    前缀与 region，不带 doctor 的 profile。"""
    from gherkai_runtime import devicefarm

    target = _runtime_target()
    rows: list[str] = []

    def add(group, name, ok, detail, **kw):
        rows.append(detail)

    def no_project(*a, **kw):
        raise RuntimeError("NotFoundException: project not found")

    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: None)
    m._doctor_worker_variants(target, add)
    monkeypatch.setattr(devicefarm, "list_open_sessions", no_project)
    for project in (None, "broken", f"arn:aws:devicefarm:{names.DEVICE_FARM_REGION}:123456789012:project:p-1"):
        monkeypatch.setattr(compose, "read_device_farm_project", lambda project=project, **kw: project)
        m._doctor_devices(target, add)
    monkeypatch.setattr(compose, "engine_min_grace", lambda engine, **kw: 200.0)
    monkeypatch.setattr(compose, "read_task_def_stop_timeout", lambda arn, **kw: 120)
    m._doctor_worker_grace(target, add, {"novaact": "arn:aws:ecs:eu-west-1:123456789012:task-definition/f:1"})
    text = "\n".join(rows)
    commands = re.findall(r"gherkai deploy --prefix \S+ --region \S+ (?:--stop-timeout <秒数> )?…", text)
    assert len(commands) == 5, text
    for command in commands:
        _assert_deploy_side_lands_where_runtime_side_does(command.replace("<秒数>", "120"), target)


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

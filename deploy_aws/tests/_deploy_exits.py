"""部署命令的用例从命令行入口进入的装置：摆好后端与替身，给一条完整的命令行，取回退出码、整个标准输出、整个标准错误与各边界上
记下的调用。

点名情形的用例从使用者所用的入口进入、把出口整份与测试里写出的期望相比（docs/ai-eng/peer-review.md 第一节「代码关口」条）。部署命令
（`gherkai deploy`、`deploy --diff`、`deploy push-worker`、`deploy list-workers`、`destroy`）的入口是命令行的 `gherkai_cli.__main__.main`：
前端经 entry point 发现并加载部署 provider、让它贴上自己的选项、解析参数、把动作分派给它（cli/gherkai_cli/deploy.py 模块头的 Provider
契约）。`DeployRig.run` 经 cli/tests/_exits.py 的 `cli_exit` 从那里进入，只在下面这些边界上换成替身，别的层照常执行：

- AWS：用例自己摆 moto（`mock_aws`），装置不启动它（tools/workers_real_aws/ 在真实账户上执行 test_workers.py 的同一批用例）。生产的
  `workers.make_aws` 与 `cli._make_*_client` 照常建 boto3 句柄，`DeployRig.aws_built` 按先后记下 `workers.make_aws` 每次被要的
  (region, profile)；请求序列用 `_exits.aws_requests` 取。`shells` 是放在 SDK client 上的替身壳（布置输入：在某次调用前后插入别的
  动作、让某次调用失败），装置把它们换进 `workers.make_aws` 建出的那一组；裸的 boto3 client 不换，一律用生产建的那一个。
- CloudFormation：本仓库装的 moto 只带 dynamodb 与 s3 的依赖，它的 CloudFormation 后端不可用，`DescribeStacks` 由装置在 botocore 的
  `before-call` 事件上按 `stacks`（{区域: stack 名}，与 moto 的各后端一样按区域存放）作答。作答之前先用这个 client 的签名器给请求签名，
  取凭证与签名照真实路径执行：取不到凭证时抛出的异常与真实路径在签名那一步抛出的相同。签过名之后，名字在这个 client 的区域里即这个
  stack 存在，否则是与真实服务给出的相同的 ValidationError（「does not exist」）。请求照样经过 `_make_api_call`，`aws_requests` 记得到；
  别的 CloudFormation 操作没有替身，用到即让用例失败。
- 容器引擎：`container.ContainerEngine`（`resolve_container_engine` 选定名字之后构造引擎对象的那一处）换成返回 `container` 的工厂。
  名字的选取（选项、环境变量、缺省）与未实装名字的拒绝照常执行，构造时收到的名字按先后记在 `DeployRig.engines_built`；引擎对象之下
  把动词翻成 docker 命令的那一层由 test_container.py 在子进程的边界上另核。不给 `container` 时，用到引擎的任何动作都让用例失败。
  选取时读的环境变量 `GHERKAI_CONTAINER_ENGINE` 属执行测试的环境：执行期间缺省去掉，`container_engine_env` 给出时设成它。
- cdk：`gherkai_deploy_aws.cli` 拉起子进程的 `subprocess.run` 换成先看 argv 的一层。装置在 PATH 最前放一个目录，里面的 `node` 与 `cdk`
  让工具链的前置照常通过（`shutil.which` 照常查找）：`node --version` 答 `NODE_VERSION`，argv[0] 是这个 `cdk` 的调用交给 `Cdk` 记下并
  给出退出码，其余子进程照常起。`Provider._invoke_cdk` 与它之上的各层照常执行。执行命令之前装置核对 PATH 查找选中的正是这两个替身：
  放替身的目录所在的文件系统不允许执行文件时，查找会跳过它们、落到机器上真实的 cdk 或 npx，这时让用例失败，不执行命令。
- Device Farm：项目的找回或建立（`devicefarm.resolve_or_create_project`）与只读核对（`devicefarm.verify_project`）属旁路，换成
  `DeviceFarm` 按给定的结果作答；Device Farm 客户端的构造一律让用例失败，漏换的调用到不了真实账户。读 SSM 里的项目记录照常经 moto。
- 前端：entry point 照常发现与加载。`entry_point` 给出 `PROVIDER_ENTRY_POINT` 以外的名字时，发现结果里本包的那一项改用这个名字，用来
  核说明里的 `--provider` 取自前端交下的 entry point 名、不取 provider 自述的名字（ADR 0037 决策 6 的 provider 契约）。
- 不受控的输入：本机发行版本（`__main__._installed_version`）取 `release`；时钟（`workers._utc_now`）取 `clock`；本机时区（`TZ`）取
  `tz`；CDK 环境查询缓存的位置（`XDG_CACHE_HOME`，见 `cli.context_cache_path`）指向这一次执行自己的临时目录，不读写使用者家目录里的
  缓存，也不读写用例自己设的位置（各包共用的测试环境给每条用例一处，这里每次执行另给一处，同一条用例里先后几次执行互不相见）。人读
  输出的颜色与表格的宽度由各包共用的测试环境固定（关色、不按终端取宽，见 cli/tests/_test_environment.py），不随执行测试的终端而变；
  给出 `width` 时把宽度定成这个值。`tz` 给 `AS_ARRANGED` 时装置不动它，用例自己已经固定了它。

替身都只在 `run` 执行期间生效，执行之后撤回；同一条用例可以先后执行几条命令，各次之间后端的状态照常保留在 moto 里。执行期间 botocore
的各个会话共用一个服务模型读取器：只为省去每建一个句柄就重读一遍模型文件的时间，读到的模型相同。

两条输出流怎样取、取不到什么、三条途径怎样核，都与 `cli_exit` 相同（cli/tests/_exits.py 模块头）：在文件描述符一层取，命令起的子进程
（上面 cdk 一条里照常起的那些）继承描述符写出的同样在内；命令执行期间出现警告、线程里没有处理的异常或无处可抛的异常，命令返回之后
用例失败；Ctrl-C 从入口抛出时同样失败。`run` 与 `deploy_main` 因此不接收 pytest 的捕获夹具。

只换前端一侧不受控输入的入口是 `deploy_main`：给自己的夹具已经摆好各边界的测试文件用（test_provider.py），它不装任何替身。

已知的限制：`Cdk` 不合成、不部署 stack，`writes_params` 只写版本戳与数据版本参数两项（stack 资源里别的参数、任务定义模板、VPC 取值
记录都不写）。CloudFormation 只有 `DescribeStacks` 一项替身：应答只带 StackName、StackStatus 与 CreationTime，不分账号；签名之后不发
请求，端点、重试与超时那一层不执行；替身只挂在 `run` 期间新建的 botocore 会话上（生产代码每建一个句柄就新建一个会话）。`DeviceFarm`
只按给定的结果作答，不模拟项目的增删。

moto 由用例自己摆（`mock_aws`）。装置经生产的 `make_aws` 建真实的 boto3 句柄，moto 没有生效时请求会发往真实的 AWS 端点，机器上有凭证
时就落到真实账户上；所以 `run` 在执行命令之前核对 moto 已经生效，没有就让用例失败。在真实账户上执行同一批用例的装置
（tools/workers_real_aws/）把 `REAL_ACCOUNT` 置真，这项核对随之不做。
"""
from __future__ import annotations

import atexit
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Exit, File, cli_exit, tree  # noqa: E402

__all__ = [
    "AS_ARRANGED", "Cdk", "CdkCall", "DEVICE_FARM_PROJECT", "DeployRig", "DeviceFarm", "FIXED_NOW", "NODE_VERSION",
    "PROVIDER_ENTRY_POINT", "WORK_DIR", "cdk_executable", "deploy_main", "fixed_clock", "shells_of",
]

PROVIDER_ENTRY_POINT = "aws"   # 本包在 `gherkai.deploy` 下登记的 entry point 名（deploy_aws/pyproject.toml）
FIXED_NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)   # 不给 `clock` 时时钟停在这一刻
NODE_VERSION = "v22.0.0"   # PATH 上那个 `node` 答的版本，满足工具链前置的下限
WORK_DIR = "<work-dir>"    # `CdkCall` 里 cdk 工作目录（每次调用新建的临时目录）的写法
# 生产一侧经环境变量交给 cdk 的几项（`Provider._invoke_cdk`）：`CdkCall.env` 不论它们从哪里来都记下
CDK_ENV_KEYS = ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "GHERKAI_LAMBDA_ASSET_DIR")
# 不给 `device_farm` 时找回的项目：账号取 moto 的固定账号
DEVICE_FARM_PROJECT = "arn:aws:devicefarm:us-west-2:123456789012:project:devices-0001"


class _AsArranged:
    def __repr__(self) -> str:
        return "AS_ARRANGED"


AS_ARRANGED = _AsArranged()   # 给 `tz`：装置不动它，用例自己已经固定了它

# 只由在真实账户上执行这批用例的装置（tools/workers_real_aws/）置真：这时请求本来就要发往真实端点，`DeployRig.run` 不核对 moto
REAL_ACCOUNT = False


def _require_moto() -> None:
    """moto 没有生效、又不是在真实账户上执行时，让用例失败（理由见模块头）。"""
    import moto.core.models

    if not REAL_ACCOUNT and not moto.core.models.botocore_stubber.enabled:
        pytest.fail("这条用例没有摆 mock_aws：部署命令建的是真实的 boto3 句柄，请求会发往真实的 AWS 端点。请在 mock_aws 之内调用 "
                    "DeployRig.run", pytrace=False)


def fixed_clock(instant: datetime) -> Callable[[], datetime]:
    """停在 `instant` 的时钟函数（被测代码的时间经 `workers._utc_now` 取得）。

    例：`DeployRig(release="1.4.0", clock=fixed_clock(datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)))`
    """
    return lambda: instant


# ── 工具链：PATH 上的 node 与 cdk ────────────────────────────────────────────

_TOOLCHAIN: list[Path] = []


def _toolchain_dir() -> Path:
    """放 `node` 与 `cdk` 的目录，每个测试进程建一次、进程退出时删除。两个文件只供 `shutil.which` 查找：它们的调用在
    `gherkai_deploy_aws.cli` 拉起子进程的那一层就被接住，真被执行时以 97 退出并说明原因。"""
    if not _TOOLCHAIN:
        root = Path(tempfile.mkdtemp(prefix="gherkai-deploy-exits-"))
        for tool in ("node", "cdk"):
            path = root / tool
            path.write_text(f"#!/bin/sh\necho '{tool} 是测试装置的替身，不该被执行' >&2\nexit 97\n", encoding="utf-8")
            path.chmod(0o755)
        atexit.register(shutil.rmtree, root, True)
        _TOOLCHAIN.append(root)
    return _TOOLCHAIN[0]


def cdk_executable() -> str:
    """工具链前置查到的 cdk 的路径，即 `CdkCall.argv[0]`。

    例：`assert rig.cdk.calls == [CdkCall([cdk_executable(), "diff", "--app", …], {…})]`
    """
    return str(_toolchain_dir() / "cdk")


# ── cdk ──────────────────────────────────────────────────────────────────────

class CdkCall(NamedTuple):
    """一次 cdk 调用：整份 argv（工作目录的路径换成 `WORK_DIR`）；生产一侧交给它的环境里的 `CDK_ENV_KEYS` 各项，与相对调用那一刻测试
    进程的环境改过值或新加的各项（`env`，值里的工作目录同样换成 `WORK_DIR`）；测试进程的环境里有、交给 cdk 的环境里没有的变量名
    （`dropped`，按名字排序；继承来的变量都交给了 cdk 时为空）。只记名字与有差别的值，失败说明里不出现执行测试那台机器的整份环境。
    生产一侧不给 env 时 cdk 继承测试进程的环境，`env` 只有其中的 `CDK_ENV_KEYS` 各项；给出空映射时 `env` 为空、`dropped` 是测试进程
    环境里的全部变量名。"""
    argv: list[str]
    env: dict[str, str]
    dropped: tuple[str, ...] = ()


class Cdk:
    """cdk 子进程的替身：按先后记下每次调用（`calls`，元素是 `CdkCall`）与调用那一刻工作目录这一层的文件（`files`，与 `calls` 一一对应，
    文件名到内容，取自 `_exits.tree`、按 UTF-8 严格解码），以 `returncode` 结束。`returncode` 为 None 表示这条命令不该调用 cdk，调用即让用例失败。

    `writes_params` 为真时，以 0 结束的 `deploy` 像 stack 那样写下版本戳（取 `-c version=` 的值）与数据版本参数（本机已安装的三个数据
    版本，与 stack 的写法相同），写在交给 cdk 的 `AWS_REGION` 所指的区域里；别的 stack 资源都不写。

    例：`cdk = Cdk(1)` …… `assert cdk.calls == [CdkCall([cdk_executable(), "deploy", …], {"AWS_REGION": "us-east-1", …})]`
    """

    def __init__(self, returncode: int | None = 0, *, writes_params: bool = False) -> None:
        self.returncode = returncode
        self.writes_params = writes_params
        self.calls: list[CdkCall] = []
        self.files: list[dict[str, str]] = []

    def __call__(self, argv: Sequence[str], *, cwd: str | None, env: Mapping[str, str] | None) -> subprocess.CompletedProcess:
        work = str(cwd) if cwd else None

        def scrub(text: str) -> str:
            return text.replace(work, WORK_DIR) if work else text

        inherited = dict(os.environ)
        given = inherited if env is None else dict(env)
        call = CdkCall([scrub(a) for a in argv],
                       {k: scrub(v) for k, v in given.items() if k in CDK_ENV_KEYS or inherited.get(k) != v},
                       tuple(sorted(k for k in inherited if k not in given)))
        if self.returncode is None:
            pytest.fail(f"这条命令不该调用 cdk：{call.argv}")
        self.calls.append(call)
        self.files.append({name: entry.data.decode("utf-8") for name, entry in tree(work).items()
                           if isinstance(entry, File) and "/" not in name} if work else {})
        if self.writes_params and len(argv) > 1 and argv[1] == "deploy" and self.returncode == 0:
            self._write_params(list(argv), given)
        return subprocess.CompletedProcess(list(argv), self.returncode)

    @staticmethod
    def _write_params(argv: list[str], env: Mapping[str, str]) -> None:
        import boto3

        from gherkai_deploy_aws import names
        from gherkai_runtime import data_versions

        context = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-c")
        prefix = context["prefix"]
        ssm = boto3.client("ssm", region_name=env.get("AWS_REGION"))
        versions = data_versions.local_data_versions()
        for path, value in ((names.ssm_version_path(prefix), context["version"]),
                            (names.ssm_data_versions_path(prefix),
                             json.dumps({f: versions[f] for f in names.DATA_VERSIONS_FIELDS}, separators=(",", ":")))):
            ssm.put_parameter(Name=path, Value=value, Type="String", Overwrite=True)


class _ProcessLayer:
    """`gherkai_deploy_aws.cli` 看到的 `subprocess`：`run` 先看 argv，其余属性照旧取自真实的模块。"""

    def __init__(self, cdk: Cdk, toolchain: Path) -> None:
        self._cdk, self._node, self._cdk_path = cdk, str(toolchain / "node"), str(toolchain / "cdk")

    def run(self, argv, *args: Any, **kwargs: Any):
        argv = list(argv)
        if argv[:1] == [self._cdk_path]:
            return self._cdk(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"))
        if argv == [self._node, "--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{NODE_VERSION}\n", stderr="")
        return subprocess.run(argv, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(subprocess, name)


# ── Device Farm（旁路）────────────────────────────────────────────────────────

class DeviceFarm:
    """Device Farm 项目解析的替身：`resolve_or_create_project` 答 `resolution`（是异常即抛出），`verify_project` 答 `exists`（是异常即
    抛出）；`warning` 给出时，找回或建立之前经 warn 回调发出这一句（真实实现在记录的项目已不存在时这样做）。每次调用按先后记进 `calls`：
    `("resolve_or_create_project", 前缀, profile, SSM 里读到的 ARN)` 或 `("verify_project", ARN, profile)`。

    例：`DeviceFarm(resolution=devicefarm.ProjectResolution(arn=ARN, source="created"))`
    """

    def __init__(self, *, resolution: Any = None, exists: bool | BaseException = True, warning: str | None = None) -> None:
        if resolution is None:
            from gherkai_runtime import devicefarm

            resolution = devicefarm.ProjectResolution(arn=DEVICE_FARM_PROJECT, source="found")
        self.resolution, self.exists, self.warning = resolution, exists, warning
        self.calls: list[tuple] = []

    def resolve_or_create_project(self, prefix: str, *, profile: str | None, stored_arn: str | None, warn=None):
        self.calls.append(("resolve_or_create_project", prefix, profile, stored_arn))
        if self.warning is not None and warn is not None:
            warn(self.warning)
        if isinstance(self.resolution, BaseException):
            raise self.resolution
        return self.resolution

    def verify_project(self, arn: str, *, profile: str | None) -> bool:
        self.calls.append(("verify_project", arn, profile))
        if isinstance(self.exists, BaseException):
            raise self.exists
        return self.exists


def _no_device_farm_client(**kw: Any):
    pytest.fail("测试装置之下不该构造 Device Farm 客户端")   # BaseException：被测代码宽泛的 except 接不住


# ── 容器引擎 ──────────────────────────────────────────────────────────────────

class _NoContainer:
    """不给 `container` 时的引擎对象：用到它的任何动作都让用例失败。"""

    def __getattr__(self, name: str) -> Any:
        pytest.fail(f"这条命令不该用到容器引擎（{name}）")


# ── CloudFormation（DescribeStacks）──────────────────────────────────────────

class _Http(NamedTuple):
    status_code: int
    headers: dict
    raw: None = None


def _describe_stacks(stacks: Mapping[str, frozenset[str]]):
    """`before-call.cloudformation.DescribeStacks` 的处理：先用这个 client 的签名器给请求签名（取凭证与签名照真实路径执行，取不到凭证
    时在这里抛出），再按 `stacks` 里这个 client 的区域作答，不发请求。"""
    def handler(model, params, request_signer, context, **kwargs):
        from botocore.awsrequest import create_request_object

        request_signer.sign(model.name, create_request_object(params))
        name = (params.get("body") or {}).get("StackName")
        if name in stacks.get(context["client_region"], frozenset()):
            return _Http(200, {}), {"Stacks": [{"StackName": name, "StackStatus": "UPDATE_COMPLETE",
                                                "CreationTime": FIXED_NOW}],
                                    "ResponseMetadata": {"HTTPStatusCode": 200}}
        return _Http(400, {}), {"Error": {"Code": "ValidationError", "Type": "Sender",
                                          "Message": f"Stack with id {name} does not exist"},
                                "ResponseMetadata": {"HTTPStatusCode": 400}}
    return handler


def _other_cloudformation_call(event_name: str, **kwargs):
    if not event_name.endswith(".DescribeStacks"):
        pytest.fail(f"测试装置没有这个 CloudFormation 操作的替身：{event_name}")


# ── botocore 的服务模型读取器 ────────────────────────────────────────────────

_LOADERS: dict[Any, Any] = {}


def _shared_data_loader(session) -> None:
    """`botocore.session.Session._register_data_loader` 的替换：同一个模型搜索路径的各会话共用一个读取器（缓存已读过的模型文件）。"""
    from botocore.loaders import create_loader

    def loader():
        path = session.get_config_variable("data_path")
        if path not in _LOADERS:
            _LOADERS[path] = create_loader(path)
        return _LOADERS[path]
    session._components.lazy_register_component("data_loader", loader)


# ── 前端 ──────────────────────────────────────────────────────────────────────

def _renamed_entry_points(name: str):
    """`importlib.metadata.entry_points` 的发现结果里，本包的部署 provider 那一项改名为 `name`（指向的对象不变），其余照旧。"""
    from importlib.metadata import EntryPoint, entry_points

    from gherkai_cli.deploy import PROVIDER_GROUP

    def discover(**kwargs: Any):
        found = entry_points(**kwargs)
        if kwargs.get("group") != PROVIDER_GROUP:
            return found
        return [EntryPoint(name=name, value=ep.value, group=ep.group) if ep.name == PROVIDER_ENTRY_POINT else ep for ep in found]
    return discover


def deploy_main(argv: Sequence[str], *, release: str | None, entry_point: str = PROVIDER_ENTRY_POINT) -> Exit:
    """从命令行的 main 执行一次 `gherkai <argv>`，只固定前端一侧的两项：本机发行版本取 `release`（None 即取不到，与未装成包时相同），
    部署 provider 的 entry point 名取 `entry_point`。不装任何边界上的替身：给自己的夹具已经摆好 AWS、cdk、容器引擎与 Device Farm 的
    测试文件用，新写的用例用 `DeployRig.run`。返回值同 `cli_exit`。

    例（在 test_provider.py 摆好的夹具里执行，后端没有 Device Farm 项目记录）：

        got = deploy_main(["deploy", "--diff", "--vpc", "new"], release="1.4.0", entry_point="aws-front")
        assert got == Exit(0, "", "提示：后端没有 Device Farm 项目记录（SSM 参数 /gherkai-backend/device-farm-project），用于计算变更集的"
                                  "模板按未启用设备支持生成、不含设备支持相关的授权与项目 ARN 参数；用有 Device Farm 权限的凭证执行 "
                                  "`gherkai deploy` 时会先按名称 gherkai-devices 找回或建立项目，实际变更会比这里多出这两部分。\\n")
    """
    import gherkai_cli.__main__ as cli_main
    from gherkai_cli import deploy as front

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli_main, "_installed_version", lambda: release)
        if entry_point != PROVIDER_ENTRY_POINT:
            mp.setattr(front, "entry_points", _renamed_entry_points(entry_point))
        return cli_exit(argv)


# ── 装置 ──────────────────────────────────────────────────────────────────────

def shells_of(aws: Any) -> dict[str, Any]:
    """`workers.Aws` 里不是 boto3 client 的那几项（替身壳）→ {字段名: 壳}，交给 `DeployRig(shells=...)`。

    例：`DeployRig(release=VERSION, shells=shells_of(workers.Aws(ssm=Spy(aws.ssm), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb)))`
    """
    import botocore.client

    if aws is None:
        return {}
    return {f.name: getattr(aws, f.name) for f in dataclasses.fields(aws)
            if not isinstance(getattr(aws, f.name), botocore.client.BaseClient)}


class DeployRig:
    """部署命令的一套装置（各边界换在哪里、为什么，见模块头）。构造时只记下布置，`run` 执行一条命令时才装上替身、执行之后撤回。

    参数：
    - `release`：本机发行版本，None 即取不到（与未装成包时相同）。必给：它决定 deploy 同步哪一份基础镜像、说明里怎样写本机一侧。
    - `entry_point`：部署 provider 的 entry point 名，缺省是本包登记的 `aws`。
    - `container`：容器引擎对象（如 test_workers.py 的 `FakeContainer`），它自己记下的调用序列照旧可取；不给即用到就失败。
    - `container_engine_env`：执行期间环境变量 `GHERKAI_CONTAINER_ENGINE` 的取值；不给即去掉它（执行测试的环境里设的不起作用）。
    - `cdk`：`Cdk` 替身；不给即这条命令不该调用 cdk。
    - `device_farm`：`DeviceFarm` 替身；不给即按名称找回 `DEVICE_FARM_PROJECT`、只读核对答项目还在。
    - `stacks`：CloudFormation 里存在的 stack，{区域: [stack 名（`names.stack_name(前缀)`）, …]}；不给即哪个区域都没有（第一次部署）。
    - `clock`：时钟函数，缺省停在 `FIXED_NOW`。
    - `width`：表格的输出宽度；不给即用各包共用的测试环境固定的宽度（不折行）。
    - `tz`：本机时区（TZ 的写法），缺省 UTC；给 `AS_ARRANGED` 即不动。
    - `shells`：{`workers.Aws` 的字段名: 替身壳}，换进 `workers.make_aws` 建出的那一组（见 `shells_of`）。

    执行之后可取：`aws_built`（`workers.make_aws` 每次被要的 (region, profile)）、`engines_built`（构造容器引擎时收到的名字）、
    `cdk.calls`、`device_farm.calls`，以及 `container` 自己的记录。

    例：
        rig = DeployRig(release="1.4.0", container=FakeContainer(), cdk=Cdk(0))
        with mock_aws():
            seed_backend(aws)
            got = rig.run(["deploy", "--vpc", "default", "--prefix", "gherkai-", "--region", "us-east-1"])
        assert got == Exit(0, "…", "…") and rig.cdk.calls == [CdkCall([cdk_executable(), "deploy", …], {…})]
    """

    def __init__(self, *, release: str | None, entry_point: str = PROVIDER_ENTRY_POINT, container: Any = None,
                 container_engine_env: str | None = None, cdk: Cdk | None = None, device_farm: DeviceFarm | None = None,
                 stacks: Mapping[str, Iterable[str]] | None = None, clock: Callable[[], datetime] | None = None,
                 width: int | None = None, tz: Any = "UTC", shells: Mapping[str, Any] | None = None) -> None:
        self.release, self.entry_point = release, entry_point
        self.container = container if container is not None else _NoContainer()
        self.container_engine_env = container_engine_env
        self.cdk = cdk if cdk is not None else Cdk(None)
        self.device_farm = device_farm if device_farm is not None else DeviceFarm()
        self.stacks = {region: frozenset(stack_names) for region, stack_names in (stacks or {}).items()}
        self.clock = clock or fixed_clock(FIXED_NOW)
        self.width = width
        self.tz = tz
        self.shells = dict(shells or {})
        self.aws_built: list[tuple[str | None, str | None]] = []
        self.engines_built: list[str] = []

    def run(self, argv: Sequence[str]) -> Exit:
        """装上替身，从命令行的 main 执行一次 `gherkai <argv>`，撤回替身，返回整份出口（`_exits.Exit`）。

        例（`rig = DeployRig(release="1.4.0")`，`mock_aws` 里还没有部署这个前缀的后端）：

            with mock_aws():
                got = rig.run(["deploy", "list-workers", "--json", "--prefix", "dx-", "--region", "us-east-1"])
            assert got == Exit(2, "", "在区域 us-east-1 的 /dx-backend/data-versions 读不到这个后端记下的数据版本（这个前缀与区域下也"
                                      "没有记下发行版本）。本机 gherkai 1.4.0 的云端后端接口版本是 1。数据版本相同的两方才能一起使用。\\n")
        """
        _require_moto()
        try:
            with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory(prefix="gherkai-cdk-cache-") as cache:
                self._install(mp, cache)
                return deploy_main(argv, release=self.release, entry_point=self.entry_point)
        finally:
            if self.tz is not AS_ARRANGED:
                time.tzset()   # 环境变量已随上面的撤回复原，本机时区跟着复原

    def _install(self, mp: pytest.MonkeyPatch, cache: str) -> None:
        import botocore.handlers
        import botocore.session

        # 生产代码每建一个句柄就建一个新会话，每个会话的读取器都重读一遍 botocore 自带的服务模型（每个句柄约 30 毫秒）；读取器只读这些
        # 静态文件，各会话共用一个、结果相同
        mp.setattr(botocore.session.Session, "_register_data_loader", _shared_data_loader)

        from gherkai_deploy_aws import cli as provider_cli
        from gherkai_deploy_aws import container, workers
        from gherkai_runtime import devicefarm, textui

        toolchain = _toolchain_dir()
        mp.setenv("PATH", f"{toolchain}{os.pathsep}{os.environ.get('PATH', '')}")
        chosen = (provider_cli.cdk_command(), shutil.which("node"))
        if chosen != ([str(toolchain / "cdk")], str(toolchain / "node")):
            pytest.fail(f"PATH 查找没有选中测试装置的 cdk 与 node 替身（cdk 的调用前缀是 {chosen[0]}，node 是 {chosen[1]}），"
                        "放替身的临时目录可能不允许执行文件。装置没有执行这条命令，免得调用到机器上真实的 cdk。")
        mp.setattr(provider_cli, "subprocess", _ProcessLayer(self.cdk, toolchain))
        mp.setenv("XDG_CACHE_HOME", cache)

        def engine(name: str, **kw: Any):
            self.engines_built.append(name)
            return self.container
        mp.setattr(container, "ContainerEngine", engine)
        if self.container_engine_env is None:
            mp.delenv(container.CONTAINER_ENGINE_ENV, raising=False)
        else:
            mp.setenv(container.CONTAINER_ENGINE_ENV, self.container_engine_env)

        mp.setattr(devicefarm, "resolve_or_create_project", self.device_farm.resolve_or_create_project)
        mp.setattr(devicefarm, "verify_project", self.device_farm.verify_project)
        mp.setattr(devicefarm, "_make_devicefarm_client", _no_device_farm_client)

        mp.setattr(botocore.handlers, "BUILTIN_HANDLERS", [
            *botocore.handlers.BUILTIN_HANDLERS,
            ("before-call.cloudformation.DescribeStacks", _describe_stacks(self.stacks)),
            ("before-call.cloudformation", _other_cloudformation_call),
        ])

        arranged = workers.make_aws   # 用例自己换过就是它换上的那一个

        def make_aws(*, region=None, profile=None):
            self.aws_built.append((region, profile))
            built = arranged(region=region, profile=profile)
            return dataclasses.replace(built, **self.shells) if self.shells else built
        mp.setattr(workers, "make_aws", make_aws)

        mp.setattr(workers, "_utc_now", self.clock)
        if self.width is not None:
            mp.setattr(textui, "output_width", lambda: self.width)
        if self.tz is not AS_ARRANGED:
            mp.setenv("TZ", self.tz)
            time.tzset()

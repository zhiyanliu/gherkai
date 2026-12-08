"""`push-worker` 八步 / `deploy` 三步 / 清理 pass / `list-workers` 测试（ADR 0038）。

**证据边界**：AWS 侧全走 moto（SSM/ECS/ECR/DynamoDB），容器引擎走假替身 —— 验的是**编排**（步序、幂等查重、
血缘 tags、退休 tag 的打与摘、清理的各道判定与交错、SSM 记录形状）。交错用钩子壳（`HookedSsm` / `HookedEcs` /
`HookedDdb`）摆到确定的位置上；它们验的是本模块的次序与判据，AWS 侧的可见性与次序（ADR 0038 实测项 10）不在其内。**mock 不出来的两类**另处交代：容器引擎的真实行为在
`test_container.py` 的真 docker 那三条；本文件默认不验证真 ECR 推送或 RunTask 拉起 revision；已完成的真实环境验证及
尚未覆盖的镜像形态见 ADR 0038 实测项 6。协议用例对真实账户执行的结果与适配边界见实测项 9、10。

**入口**：`push-worker`、`list-workers` 与 `deploy` 的用例从命令行的 main 进入（`_push`、`_list_workers`、`_list_workers_entry`、
`_deploy_steps`，经 `_deploy_exits.DeployRig`，各边界换在哪一层见那个模块的模块头）：钩子壳经装置换进命令自己建的 AWS 句柄，时钟与本机
发行版本由装置固定。直接调用内部某一步（`sync_base`、`rederive_variants`、`init_default_pointer`、`cleanup_pass`、`_push_one` 等）的
用例守的是那一步单独的判据，命令行给不出只执行那一步的输入，仍直接调用它。要区分命令行给不出的参数取值的用例（如 `cli_version` 为
None 与为 `unknown` 两种，命令行只交得出后者）同样直接调用 `push_worker` 或 `list_workers`。

moto 的两处已知偏差（顺手记下，别当成实现问题）：
- `DescribeTaskDefinition` **不返回 `registeredAt`** → 清理在 moto 下不给孤儿补打 `gherkai:retired-at`（取不到即本趟不打）。
  补打那几支经 `HookedEcs(registered_at=...)` 补上这个字段再验。
- `list_task_definitions` 不分页，故翻页逻辑本身没被 moto 覆盖（实现里带了 `nextToken` 循环）。
"""
from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose
from gherkai_runtime import data_versions as dv

from gherkai_deploy_aws import names, workers
from gherkai_deploy_aws.container import ContainerError, ImageInfo, LocalImageNotFound, PushDigestNotFound, pushed_digest

# 部署命令从命令行入口进入的装置在同一个目录里；tools/workers_real_aws/ 按路径载入本文件，这一目录不一定已在 sys.path 上
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _deploy_exits  # noqa: E402
from _deploy_exits import (  # noqa: E402
    AS_ARRANGED,
    DEVICE_FARM_PROJECT,
    WORK_DIR,
    Cdk,
    CdkCall,
    DeployRig,
    cdk_executable,
    fixed_clock,
    shells_of,
)
from _exits import AwsRequest, Exit, Raised, Table, aws_requests, json_doc, matching, outcome, parse_output, typed  # noqa: E402

PREFIX = "gherkai-"
VERSION = "1.4.0"
REGION = "us-east-1"
ACCOUNT = "123456789012"          # moto 的固定账号
REGISTRY = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"
NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
LOCAL_DV = dv.local_data_versions()   # 本方的三个数据版本：seed_backend 缺省写下它，即与本命令行工具同一组数据版本的后端
# 前端交给 provider 的 entry point 名（`args.provider`，ADR 0037 决策 6 的 provider 契约）：故意与 provider 自述的 `name`（aws）不同，
# 说明里给出的部署命令带的是它，才说明各条说明的 `--provider` 取自调用方交下来的这一项
PROVIDER = "aws-front"


# --------------------------------------------------------------------------- 夹具

def _target(*, prefix: str | None = None, region: str | None = None, profile: str | None = None):
    """被测命令解析出的 `CloudTarget`：前缀与 region 缺省取本模块的 PREFIX 与 REGION，调用时现读（真实账户装置改写这两个属性之后
    同样生效）；profile 给出时即取自命令行选项。"""
    return compose.resolve_cloud_target(prefix=prefix or PREFIX, region=region or REGION, profile=profile)


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    for var, value in (("AWS_ACCESS_KEY_ID", "t"), ("AWS_SECRET_ACCESS_KEY", "t"),
                       ("AWS_DEFAULT_REGION", REGION), ("AWS_REGION", REGION)):
        monkeypatch.setenv(var, value)


@pytest.fixture
def aws():
    with mock_aws():
        yield workers.Aws(
            ssm=boto3.client("ssm", region_name=REGION),
            ecs=boto3.client("ecs", region_name=REGION),
            ecr=boto3.client("ecr", region_name=REGION),
            ddb=boto3.client("dynamodb", region_name=REGION),
        )


def seed_backend(aws: workers.Aws, *, stamp: str | None = VERSION, cpu: str = "1024",
                 data_versions: dict | None = LOCAL_DV) -> dict[str, str]:
    """把「`gherkai deploy` 已经运行过一次」的后端摆出来：ECR repo ×2 + 模板 revision ×2（SSM worker-template）
    + 版本戳 + 数据版本参数 + runs 表（带状态分组索引）。返回 {engine: 模板 revision ARN}。

    `cpu` 供「deploy 改了模板」那组测试造出**第二个**模板 revision。`data_versions` 是数据版本参数里写下的三个值，缺省与本方
    相同，给 None 即不写这个参数（这个前缀下没有记下数据版本）。
    """
    templates = {}
    for engine in names.ENGINES:
        repo = names.ecr_repo_name(PREFIX, engine)
        try:
            aws.ecr.create_repository(repositoryName=repo)
        except aws.ecr.exceptions.RepositoryAlreadyExistsException:
            pass
        resp = aws.ecs.register_task_definition(
            family=names.task_def_name(PREFIX, engine),
            containerDefinitions=[{
                "name": names.container_name(engine),
                # CDK 的模板镜像栏是 `<repo-uri>:latest` 占位（ADR 0038「模板 revision」）
                "image": f"{REGISTRY}/{repo}:latest", "cpu": 0, "memory": 2048,
            }],
            requiresCompatibilities=["FARGATE"], networkMode="awsvpc", cpu=cpu, memory="2048",
            # 与 BackendStack 合成出的模板 revision 取值相同（test_stack 的 RuntimePlatform 断言守那一侧）
            runtimePlatform={"cpuArchitecture": "X86_64", "operatingSystemFamily": "LINUX"},
        )
        arn = resp["taskDefinition"]["taskDefinitionArn"]
        templates[engine] = arn
        aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_template_key(engine)),
                              Value=arn, Type="String", Overwrite=True)
    if stamp:
        aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "version"), Value=stamp,
                              Type="String", Overwrite=True)
    if data_versions is not None:
        aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY), Value=json.dumps(data_versions),
                              Type="String", Overwrite=True)
    table = names.default_name(PREFIX, names.BASE_RUNS_TABLE)
    if table not in aws.ddb.list_tables()["TableNames"]:
        aws.ddb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"},
                       {"AttributeName": "item_type", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                  {"AttributeName": "item_type", "AttributeType": "S"},
                                  {"AttributeName": names.STATE_STATUS_GROUP_ATTR, "AttributeType": "S"}],
            # 键与投影取 BackendStack 状态分组索引的形态（test_stack 逐字比对那一侧）
            GlobalSecondaryIndexes=[{
                "IndexName": names.RUNS_STATUS_GROUP_GSI,
                "KeySchema": [{"AttributeName": names.STATE_STATUS_GROUP_ATTR, "KeyType": "HASH"},
                              {"AttributeName": "run_id", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "INCLUDE",
                               "NonKeyAttributes": [names.STATE_WORKER_TASK_DEF_ARNS_ATTR]},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
    return templates


def capabilities_for(engine: str, **extra) -> dict:
    """与推送给的引擎相符的一份最小能力对象（`engine` 与 `targets` 两个必有键），`extra` 另加键。"""
    return {"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}], **extra}


def image_labels(engine: str, *, protocol=WORKER_PROTOCOL_VERSION, capabilities=None) -> dict[str, str]:
    """基础镜像带的两个镜像标注（键取 names 的常量）：协议版本缺省与本命令行工具相同，能力缺省是 `capabilities_for(engine)`。
    给 None 即不带那一个标注；`capabilities` 给字符串时原样作标注的值（用来摆不是 JSON 对象的标注）。"""
    labels: dict[str, str] = {}
    if protocol is not None:
        labels[names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION] = str(protocol)
    caps = capabilities_for(engine) if capabilities is None else capabilities
    if caps is not _NO_LABEL:
        labels[names.IMAGE_LABEL_WORKER_CAPABILITIES] = caps if isinstance(caps, str) else json.dumps(caps)
    return labels


_NO_LABEL = object()   # 给 image_labels 的 capabilities：不带能力标注


def _engine_of(ref: str) -> str:
    """目标引用 `<registry>/<prefix><engine>-worker:<tag>` 里的引擎。"""
    repo = ref.rpartition(":")[0].rpartition("/")[2]
    [engine] = [e for e in names.ENGINES if repo.endswith(f"{e}-worker")]
    return engine


class FakeContainer:
    """容器引擎替身，形态照真实 docker：

    - `tag(src, dst)`：本机没有 `src`（`exists=False`）时抛 `LocalImageNotFound`（真 docker 以退出码 1 结束、报 `No such image`，
      两种镜像存储下相同）；否则记下 `dst`。
    - `inspect(ref)`：只认打过 tag 的目标引用（别的引用读作不存在），给出存在、平台与镜像标注。`labels` 缺省时按目标引用里的引擎
      给 `image_labels(引擎)`（协议版本与本命令行工具相同、能力标注里的引擎与推送给的相同），给 dict 即一律用它。
    - `push(ref)`：按推送输出给摘要——拼一段 docker 形态的推送输出（`push_output(tag, digest)` 可换掉它），经 container 的
      `pushed_digest` 取摘要，取不到时与真实引擎同样抛 `PushDigestNotFound`。摘要缺省按序生成，`digests` 给定时按序取。
    """

    def __init__(self, *, arch: str | None = "amd64", os_: str | None = "linux", exists: bool = True,
                 digests: list[str] | None = None, probe_error: str | None = None, multi_platform: bool = False,
                 labels: dict | None = None, push_output=None):
        self.arch, self.os_, self.exists = arch, os_, exists
        self.multi_platform = multi_platform  # 本地引用是多平台索引（containerd 镜像存储）
        self.probe_error = probe_error
        self.labels = labels
        self.push_output = push_output or _docker_push_output
        self._queue = list(digests or [])
        self._n = 0
        self.tagged: dict[str, str] = {}
        self.pushed: dict[str, str] = {}
        self.calls: list[tuple] = []

    def _next_digest(self) -> str:
        if self._queue:
            return self._queue.pop(0)
        self._n += 1
        return "sha256:" + f"{self._n:064x}"

    def probe(self):
        self.calls.append(("probe",))
        return self.probe_error

    def tag(self, src, dst):
        self.calls.append(("tag", src, dst))
        if not self.exists:
            raise LocalImageNotFound(f"本机没有镜像 {src}（`docker tag` 报：Error response from daemon: No such image: {src}）")
        self.tagged[dst] = src

    def inspect(self, ref: str) -> ImageInfo:
        self.calls.append(("inspect", ref))
        if ref not in self.tagged:
            return ImageInfo(exists=False)
        labels = self.labels if self.labels is not None else image_labels(_engine_of(ref))
        return ImageInfo(exists=True, os=self.os_, architecture=self.arch, labels=labels, multi_platform=self.multi_platform)

    def login(self, registry, username, password):
        self.calls.append(("login", registry, username))

    def push(self, ref):
        self.calls.append(("push", ref))
        repo, _, tag = ref.rpartition(":")
        digest = pushed_digest(self.push_output(repo, tag, self._next_digest()), tag)
        if digest is None:
            raise PushDigestNotFound(_fake_push_digest_not_found(ref))
        self.pushed[ref] = digest
        return digest

    def pull(self, ref, *, platform=None):
        self.calls.append(("pull", ref, platform))
        if getattr(self, "pull_fails", False):
            raise ContainerError("模拟 GHCR 拉取失败")


# 不给 `digests` 时替身给出的第一个摘要（按序生成的第一个）
FIRST_DIGEST = "sha256:" + "0" * 63 + "1"


def _fake_push_digest_not_found(ref: str) -> str:
    """替身取不到摘要时 `PushDigestNotFound` 带的文字。生产一侧的措辞由 `test_container.py` 核；这里只用来核 workers 把它原样带进
    说明、接上自己的后半句。"""
    return f"（替身）`docker push {ref}` 的推送输出里取不到摘要。"


def _docker_push_output(repo: str, tag: str, digest: str) -> list[str]:
    """docker 推送一份单平台镜像时的输出（标准输出被捕获、不是终端时逐行打印；最后一行是推送结果，ADR 0038 实测项 13）。"""
    return [f"The push refers to repository [{repo}]", "5f70bf18a086: Preparing", "5f70bf18a086: Pushed",
            f"{tag}: digest: {digest} size: 1234"]


class Spy:
    """boto3 client 的记名壳（验「这一步之前一次 AWS 都没调」）。"""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[str] = []

    def __getattr__(self, item):
        attr = getattr(self._inner, item)
        if not callable(attr):
            return attr

        def wrapped(*a, **kw):
            self.calls.append(item)
            return attr(*a, **kw)

        return wrapped


class ReadingSsm:
    """SSM client 的记参壳：记下每次 `get_parameter` 读的参数名（验「读了哪几个参数、各几次」）——`Spy` 只记方法名，数不出这个。"""

    def __init__(self, inner):
        self._inner = inner
        self.reads: list[str] = []

    def get_parameter(self, **kw):
        self.reads.append(kw["Name"])
        return self._inner.get_parameter(**kw)

    def __getattr__(self, item):
        return getattr(self._inner, item)


class CountingEcs:
    """ECS client 的记参壳（数「同一个 task-def 被 describe 了几次」）——`Spy` 只记方法名，数不出这个。"""

    def __init__(self, inner):
        self._inner = inner
        self.described: list[str] = []

    def describe_task_definition(self, **kw):
        self.described.append(kw["taskDefinition"])
        return self._inner.describe_task_definition(**kw)

    def __getattr__(self, item):
        return getattr(self._inner, item)


class Clock:
    """前进的时钟函数：每读一次前进 `step`，`jump` 模拟两次读之间过了很久；`peek` 读当前值、不前进（测试自己用）。"""

    def __init__(self, start: datetime = NOW, step: timedelta = timedelta(seconds=1)):
        self.t, self.step = start, step

    def __call__(self) -> datetime:
        self.t += self.step
        return self.t

    def peek(self) -> datetime:
        return self.t

    def jump(self, delta: timedelta) -> None:
        self.t += delta


class HookedSsm:
    """SSM client 的钩子壳：每次**新一轮**映射枚举（不带 `NextToken` 的那页）之前 / 之后，写参数之前 / 之后各留一个回调，
    用来把「另一条命令恰在这一刻写映射」「读映射花了很久」这类交错摆到确定的位置上。回调收到第几轮枚举（从 1 计）或
    `put_parameter` 的参数。"""

    def __init__(self, inner, *, before_enumeration=None, after_enumeration=None, before_put=None, after_put=None):
        self._inner = inner
        self.before_enumeration, self.after_enumeration = before_enumeration, after_enumeration
        self.before_put, self.after_put = before_put, after_put
        self.enumerations = 0

    def get_parameters_by_path(self, **kw):
        if "NextToken" not in kw:
            self.enumerations += 1
            if self.before_enumeration:
                self.before_enumeration(self.enumerations)
        resp = self._inner.get_parameters_by_path(**kw)
        if not resp.get("NextToken") and self.after_enumeration:
            self.after_enumeration(self.enumerations)
        return resp

    def put_parameter(self, **kw):
        if self.before_put:
            self.before_put(kw)
        resp = self._inner.put_parameter(**kw)
        if self.after_put:
            self.after_put(kw)
        return resp

    def __getattr__(self, item):
        return getattr(self._inner, item)


NO_REGISTERED_AT = object()   # HookedEcs 的 `registered_at` 表里给某个 ARN：结果里没有 `registeredAt`（服务没有返回注册时刻）


class HookedEcs:
    """ECS client 的钩子壳。

    - `registered_at`：给 `DescribeTaskDefinition` 的结果补上 `registeredAt`（moto 不返回这个字段；真实 ECS 返回）。
      取值是一个时刻，或 `{arn: 时刻}`（不在表里的 ARN 不补）；表里的值为 `NO_REGISTERED_AT` 时从结果里去掉这个字段，
      对真实账户执行时同样摆得出服务没有返回注册时刻。
    - `on_describe(kw, n)`：第 n 次 describe（按 ARN 分别计数，从 1 计）之前调用，可改动 moto 里的状态或抛错。
    - `on_register(arn, n)`：第 n 次注册成功之后调用。
    - `after_tag(arn)`：每次 `TagResource` 成功返回之后调用。
    - `tag_error`：`TagResource` 一律抛这个异常（请求不交给底层的 client）。
    - `untag_error`：`UntagResource` 一律抛这个异常。
    - `list_error`：`ListTaskDefinitions` 一律抛这个异常。
    - `tagged` 记下每次 `TagResource` 请求的 ARN，`listed` 记下每次 `ListTaskDefinitions` 请求的参数（请求发出即记，
      不论成败）；`untag_failed` 记下底层 `UntagResource` 报错的 ARN（`untag_error` 注入的不算）。
    """

    def __init__(self, inner, *, registered_at=None, on_describe=None, on_register=None, after_tag=None, tag_error=None,
                 untag_error=None, list_error=None):
        self._inner = inner
        self.registered_at, self.on_describe, self.on_register = registered_at, on_describe, on_register
        self.after_tag, self.tag_error = after_tag, tag_error
        self.untag_error, self.list_error = untag_error, list_error
        self.describes: dict[str, int] = {}
        self.registered: list[str] = []
        self.tagged: list[str] = []
        self.listed: list[dict] = []
        self.untagged: list[str] = []
        self.untag_failed: list[str] = []
        self.deregistered: list[str] = []

    def describe_task_definition(self, **kw):
        arn = kw["taskDefinition"]
        self.describes[arn] = self.describes.get(arn, 0) + 1
        if self.on_describe:
            self.on_describe(kw, self.describes[arn])
        resp = self._inner.describe_task_definition(**kw)
        when = self.registered_at.get(arn) if isinstance(self.registered_at, dict) else self.registered_at
        if when is NO_REGISTERED_AT:
            resp["taskDefinition"].pop("registeredAt", None)
        elif when is not None:
            resp["taskDefinition"]["registeredAt"] = when
        return resp

    def register_task_definition(self, **kw):
        resp = self._inner.register_task_definition(**kw)
        arn = resp["taskDefinition"]["taskDefinitionArn"]
        self.registered.append(arn)
        if self.on_register:
            self.on_register(arn, len(self.registered))
        return resp

    def tag_resource(self, **kw):
        self.tagged.append(kw["resourceArn"])
        if self.tag_error is not None:
            raise self.tag_error
        resp = self._inner.tag_resource(**kw)
        if self.after_tag:
            self.after_tag(kw["resourceArn"])
        return resp

    def list_task_definitions(self, **kw):
        self.listed.append(kw)
        if self.list_error is not None:
            raise self.list_error
        return self._inner.list_task_definitions(**kw)

    def untag_resource(self, **kw):
        self.untagged.append(kw["resourceArn"])
        if self.untag_error is not None:
            raise self.untag_error
        try:
            return self._inner.untag_resource(**kw)
        except Exception:
            self.untag_failed.append(kw["resourceArn"])
            raise

    def deregister_task_definition(self, **kw):
        self.deregistered.append(kw["taskDefinition"])
        return self._inner.deregister_task_definition(**kw)

    def __getattr__(self, item):
        return getattr(self._inner, item)


INDEX_MISSING = "（索引不存在）"


class HookedDdb:
    """DynamoDB client 的钩子壳：记下每次调用与每次 `Query` 的（索引名、分区键值）；`index_status` 改写 `DescribeTable` 里
    状态分组索引的 `IndexStatus`（`INDEX_MISSING` 即把它从结果里拿掉），`gsis` 把 `DescribeTable` 的索引清单整个换掉，
    `describe_error` / `query_error` 让对应调用抛错，`page_size` 给每次 `Query` 加上 `Limit`、逼出翻页，
    `after_query(resp)` 在每次 `Query` 成功返回之后调用（收到这一页的结果）。"""

    def __init__(self, inner, *, index_status=None, gsis=None, describe_error=None, query_error=None, page_size=None,
                 after_query=None):
        self._inner = inner
        self.index_status, self.gsis = index_status, gsis
        self.describe_error, self.query_error, self.page_size = describe_error, query_error, page_size
        self.after_query = after_query
        self.calls: list[str] = []
        self.queried: list[tuple[str, str]] = []

    def describe_table(self, **kw):
        self.calls.append("describe_table")
        if self.describe_error is not None:
            raise self.describe_error
        resp = self._inner.describe_table(**kw)
        if self.gsis is not None:
            resp["Table"]["GlobalSecondaryIndexes"] = self.gsis
        gsis = resp["Table"].get("GlobalSecondaryIndexes") or []
        if self.index_status == INDEX_MISSING:
            resp["Table"]["GlobalSecondaryIndexes"] = [g for g in gsis if g["IndexName"] != names.RUNS_STATUS_GROUP_GSI]
        elif self.index_status is not None:
            for g in gsis:
                if g["IndexName"] == names.RUNS_STATUS_GROUP_GSI:
                    g["IndexStatus"] = self.index_status
        return resp

    def query(self, **kw):
        self.calls.append("query")
        [value] = kw["ExpressionAttributeValues"].values()
        self.queried.append((kw.get("IndexName"), value["S"]))
        if self.query_error is not None:
            raise self.query_error
        if self.page_size is not None:
            kw = {**kw, "Limit": self.page_size}
        resp = self._inner.query(**kw)
        if self.after_query:
            self.after_query(resp)
        return resp

    def __getattr__(self, item):
        self.calls.append(item)
        return getattr(self._inner, item)


def _client_error(code: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, "Op")


def _at(t: datetime):
    """固定时刻的时钟函数（被测代码的时间一律经注入的时钟函数取得）。"""
    return lambda: t


def _out():
    """收集打印文本的 out 替身 → (调用函数, 取全文函数)。"""
    lines: list[str] = []
    return (lambda *a: lines.append(" ".join(str(x) for x in a))), (lambda: "\n".join(lines))


def _steps_unfinished_said() -> str:
    """部署四步没有做完时的收尾句：重新执行的命令带前端交来的 provider 名（PROVIDER）与 `_target()` 的定位的一段。前缀与 region
    调用时现读，与 `_target` 相同。"""
    return ("stack 已生效；worker 镜像步骤未完成。排除上面的原因之后可以重新执行 "
            f"`gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …`。")


def _release(version: str | None) -> str | None:
    """命令行入口里本机的发行版本：`names.UNKNOWN_RELEASE_VERSION` 与 None 都是取不到（前端交给 provider 的是 None，provider 记为
    unknown）。"""
    return None if version in (None, names.UNKNOWN_RELEASE_VERSION) else version


def _command(argv: list[str], *, aws, container=None, version: str | None = VERSION, clock=None, cdk=None):
    """从命令行入口执行一次部署命令（`DeployRig.run`）：前端交给 provider 的 entry point 名是 PROVIDER，本机发行版本是 `version`，
    时钟是 `clock`（缺省停在 NOW），`aws` 里的替身壳换进命令建出的 AWS 句柄（裸的 client 用命令自己建的）。表格宽度与本机时区由本模块的
    夹具固定，装置不动它们。返回 `(Exit, 装置)`。"""
    rig = DeployRig(release=_release(version), entry_point=PROVIDER, container=container, cdk=cdk, clock=clock or _at(NOW),
                    shells=shells_of(aws), tz=AS_ARRANGED)
    return rig.run(argv), rig


def _push(aws, container, *, engine="novaact", variant="login", set_default=False, now=NOW, version=VERSION, clock=None) -> Exit:
    """`gherkai deploy push-worker acme:img --engine <engine> --variant <variant> [--set-default] --prefix <PREFIX> --region <REGION>`
    从命令行入口执行（`_command`）：容器引擎是 `container`，时钟停在 `now`（给出 `clock` 时用它）。返回整份出口（`Exit`：退出码、整个
    标准输出、整个标准错误）：做成了什么在标准输出，诊断、警告、过程说明与给读者的下一步在标准错误（ADR 0041 决策三）。前缀与 region
    调用时现读（真实账户装置改写这两个属性之后同样生效）。"""
    got, _rig = _command(["deploy", "push-worker", "acme:img", "--engine", engine, f"--variant={variant}",
                          *(["--set-default"] if set_default else []), "--prefix", PREFIX, "--region", REGION],
                         aws=aws, container=container, version=version, clock=clock or _at(now))
    return got


def _list_workers(*, aws=None, version: str | None = VERSION, profile: str | None = None) -> Exit:
    """`gherkai deploy list-workers --prefix <PREFIX> --region <REGION> [--profile <profile>]` 从命令行入口执行（`_command`），返回整份
    出口（`Exit`）：读到的内容在标准输出，连不上、比不上与读失败的说明在标准错误。"""
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION,
                          *(["--profile", profile] if profile is not None else [])], aws=aws, version=version)
    return got


def _deploy_steps(*, container, aws=None, version: str | None = VERSION, clock=None) -> Exit:
    """`gherkai deploy --vpc default --prefix <PREFIX> --region <REGION>` 从命令行入口执行（`_command`），停在 cdk 之后的镜像步骤里：
    后端没有这个 stack（第一次部署，cdk 之前不读 VPC 取值记录与数据版本），cdk 以 0 结束、不写参数，各步读到的是用例摆好的后端；Device
    Farm 按名称找回装置给的项目。返回整份出口（`Exit`）：镜像步骤做成了什么在标准输出；标准错误先是 cdk 之前的那几句
    （`_before_cdk`），再是镜像步骤的诊断、警告与各步的标题。"""
    got, _rig = _command(["deploy", "--vpc", "default", "--prefix", PREFIX, "--region", REGION], aws=aws, container=container,
                         version=version, clock=clock, cdk=Cdk(0))
    return got


def _synced_titles(version: str = VERSION) -> str:
    """deploy 同步两个引擎的基础镜像时标准错误上的两个标题（过程）。"""
    return "".join(f"\n== 基础镜像同步 {e}：ghcr.io/zhiyanliu/gherkai-worker-{e}:{version} ==\n" for e in ("novaact", "midscene"))


# 第一次部署、后端没有默认指针也没有对应关系记录时，镜像步骤在标准输出上做成的结果：第 3 步初始化默认指针，第 4 步无事可做
_FIRST_DEPLOY_DONE = "默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）\n各 variant 的 worker 运行配置已是最新，无需更新\n"


def _before_cdk(container, version: str | None = VERSION) -> str:
    """`_deploy_steps` 那条 deploy 在 cdk 之前写到标准错误的几句：纯发行版本先探活一次容器引擎（不可用只警告），之后是找回项目的那一句。"""
    warned = getattr(container, "probe_error", None) if compose.is_pure_release(version or names.UNKNOWN_RELEASE_VERSION) else None
    return ((f"警告：{warned}\n     stack 照常部署；部署之后同步基础镜像要用容器引擎。\n" if warned else "")
            + f"沿用 Device Farm 里已有的同名项目 {PREFIX}devices：{DEVICE_FARM_PROJECT}\n")


def _matching_compared() -> "dv.DataVersionsComparison":
    """命令开头读到的数据版本与本方相同时的那一次比较结果（直接调用 `_push_one` 与 `sync_base` 时交给它们）。"""
    return dv.compare_data_versions(dv.BackendDataVersions(prefix=PREFIX, region=REGION, found=True, values=LOCAL_DV))


def _mapping(aws, engine, variant):
    """`<engine>/<variant>` 那条对应关系记录读回的值（`json_doc`，参数值末尾没有换行）：与写出的期望整份相比时按确切类型比，`2` 与
    `2.0`、`true` 与 `1` 分得开（读方只认整数的协议版本）；参数值不是恰好一个标准 JSON 值即抛出。从中取一项另作输入或比较时用 `.value`。"""
    raw = aws.ssm.get_parameter(Name=names.ssm_path(
        PREFIX, names.worker_variant_key(engine, variant)))["Parameter"]["Value"]
    return json_doc(raw, end="")


def _revisions(aws, engine) -> list[str]:
    return aws.ecs.list_task_definitions(familyPrefix=names.task_def_name(PREFIX, engine),
                                         status="ACTIVE")["taskDefinitionArns"]


def _inactive_revisions(aws, engine) -> list[str]:
    """`engine` 那个 family 里已注销、没有删除的 revision（状态 INACTIVE）。清理回收一个 revision 是先注销、再删除，删除之后它不在
    这里，也不在 `_revisions` 里：只看 `_revisions` 分不开「回收了」与「只注销、没有删除」。"""
    return aws.ecs.list_task_definitions(familyPrefix=names.task_def_name(PREFIX, engine),
                                         status="INACTIVE")["taskDefinitionArns"]


def _tags(aws, arn) -> dict[str, str]:
    resp = aws.ecs.describe_task_definition(taskDefinition=arn, include=["TAGS"])
    return {t["key"]: t["value"] for t in resp.get("tags") or []}


def _stored(aws) -> dict[str, str]:
    """这个前缀之下的全部 SSM 参数：路径 → 值，翻页读全。核「没有写下对应关系记录」时整份比：多写了别的参数、写到了别的键下都照得出。
    前缀调用时现读（真实账户装置改写它之后同样生效）。"""
    stored: dict[str, str] = {}
    for page in aws.ssm.get_paginator("get_parameters_by_path").paginate(Path=f"/{PREFIX}backend/", Recursive=True):
        stored.update({p["Name"]: p["Value"] for p in page["Parameters"]})
    return stored


def _seeded(templates: dict[str, str]) -> dict[str, str]:
    """`seed_backend` 按缺省写下的全部参数（路径 → 值）：两个引擎的模板参数、版本戳与数据版本参数。`templates` 是它返回的模板 ARN。"""
    return {f"/{PREFIX}backend/worker-template/novaact": templates["novaact"],
            f"/{PREFIX}backend/worker-template/midscene": templates["midscene"],
            f"/{PREFIX}backend/version": VERSION,
            f"/{PREFIX}backend/data-versions": json.dumps(LOCAL_DV)}


def _pushed(variant: str, digest: str, revision: int, *, engine: str = "novaact") -> str:
    """push-worker 推送成功时标准输出末尾的那一块：引擎与 variant、ECR 里的 tag、digest、写进对应关系记录的 revision（这个 family 的
    第 `revision` 个）。前缀、区域与账号调用时现读（真实账户装置改写这三个属性之后同样成立）。"""
    return (f"\n✓ {engine} / variant {variant}\n  tag       {variant}\n  digest    {digest}\n"
            f"  revision  arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}{engine}-worker:{revision}\n")


def _aws_call_failed(reason: str) -> str:
    """push-worker 在推送路径上遇到别的 AWS 调用失败时（兜底的那一支）标准错误上的整句：原错误与所需的部署方权限。前缀调用时现读。"""
    return (f"AWS 调用失败：{reason}\n需要部署方权限（向 worker 镜像 ECR 仓库推送所需的 ecr:BatchCheckLayerAvailability/"
            "InitiateLayerUpload/UploadLayerPart/CompleteLayerUpload/PutImage，另需 ecr:GetAuthorizationToken/DescribeImages、"
            "ecs:RegisterTaskDefinition/ListTaskDefinitions/DescribeTaskDefinition/TagResource/UntagResource、"
            f"iam:PassRole、SSM 读写 /{PREFIX}backend/*、运行记录表的 DescribeTable 与索引 Query），以及可用的凭证/region。\n")


def _skipped(variant: str, revision: int, *, engine: str = "novaact") -> str:
    """跳过注册时标准输出上的那一行（做成的结果：映射已指向这个 revision）。前缀调用时现读。"""
    return f"{engine}/{variant}：映射已指向用当前模板与本 digest 注册的 {PREFIX}{engine}-worker:{revision}，跳过注册\n"


# 写映射之前连续两次再读都不满足时 push-worker 标准错误上的那一句（novaact/login）
_REREAD_GAVE_UP = ("连续两次未能确认刚注册的 novaact/login revision 可用且未被标记为待清理，映射没有改动。"
                   "revision 可能已被标记为待清理、已注销或已删除，也可能尚未在查询结果中可见；请稍后重新执行这条命令。\n")


def _not_on_the_other_engine(variant: str, other: str) -> str:
    """`--set-default` 没有读到这个 variant 在另一个引擎上的有效登记时标准错误上的警告（推送命令带前端交来的 provider 名与这条
    push-worker 的定位的一段）。前缀与 region 调用时现读。"""
    return (f"警告：没有读到 variant `{variant}` 在 {other} 上的有效登记。\n"
            f"     要在 {other} 上使用这个 variant，用 gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} "
            f"--region {REGION} <镜像> --engine {other} --variant {variant} 推送。\n")


def _submit_with(variant: str) -> str:
    """push-worker 推送成功时标准错误末尾那一句：给读者的下一步，提交时怎样选用这个 variant。"""
    return f"提交时用 --worker-variant {variant}\n"


def _push_ok(variant: str, digest: str, revision: int, *, engine: str = "novaact", out: str = "", err: str = "") -> Exit:
    """push-worker 推送成功的整份出口：标准输出是 `out` 加末尾那一块（`_pushed`），标准错误是 `err` 加末尾那一句（`_submit_with`）。
    `out` 是那一块之前做成的结果（tag 原已存在时 digest 的变化、默认指针、清理回收），`err` 是之前的过程说明与警告。"""
    return Exit(0, out + _pushed(variant, digest, revision, engine=engine), err + _submit_with(variant))


def _listing_doc(*, novaact: list | None = None, pending: list | None = None, default_variant: str | None = None) -> dict:
    """`list-workers --json` 的整份文档，后端是本模块摆出的（后端的 worker 协议版本是 P）：novaact 的各 variant 与待清理各条取给出的，
    midscene 两项都为空。前缀调用时现读。"""
    return {"prefix": PREFIX, "backend_worker_protocol_version": P, "default_variant": default_variant,
            "engines": {"novaact": {"family": f"{PREFIX}novaact-worker", "ecr_repo": f"{PREFIX}novaact-worker",
                                    "variants": novaact or [], "pending_cleanup": pending or []},
                        "midscene": {"family": f"{PREFIX}midscene-worker", "ecr_repo": f"{PREFIX}midscene-worker", "variants": [],
                                     "pending_cleanup": []}}}


# --------------------------------------------------------------------------- 对应关系记录的枚举与筛选

def _revision_arn(engine: str, number: int = 7) -> str:
    """本引擎 family 的一个完整的任务定义 revision ARN（不必真的注册过）。"""
    return f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{names.task_def_name(PREFIX, engine)}:{number}"


def _record(engine: str, *, revision: str | None = None, template: str = "arn:tpl", digest: str = "sha256:" + "a" * 64,
            **extra) -> dict:
    """一条读得懂的对应关系记录（推送写出的六个键），`extra` 改写或另加键。"""
    return {"template_arn": template, "revision_arn": revision or _revision_arn(engine), "digest": digest,
            "pushed_at": NOW.isoformat(), "worker_protocol_version": WORKER_PROTOCOL_VERSION,
            "capabilities": capabilities_for(engine), **extra}


def _variant_param(engine, variant, *, revision=None, raw=None):
    """`_iter_variant_params` 那种 `(相对于根的键, value)` 二元组，键为 `<engine>/<variant>`（不经 SSM，直接交给筛选函数）。"""
    if raw is None:
        raw = json.dumps(_record(engine, revision=revision))
    return f"{engine}/{variant}", raw


def test_engine_mappings_filters_one_engine_out_of_a_shared_enumeration():
    """`engine_mappings` 吃**已枚举好**的参数序列：只留本引擎的、按 variant 名排序，读不懂的丢掉、不抛；不按发行版本筛。

    「吃序列而不自己枚举」是接口的一部分——同一份物化结果能连着喂多个引擎，翻页次数才不随引擎数增长
    （逐引擎重走枚举结果一样、只是多打 AWS 调用，只断结果照不出）。
    """
    params = [
        _variant_param("novaact", "login"),
        _variant_param("novaact", "base"),
        _variant_param("midscene", "login"),                        # 另一个引擎
        _variant_param("novaact", "broken", raw="{ 这不是 JSON"),    # 坏参数：丢掉、不该让整份列举瘫掉
        _variant_param("novaact", "halfwritten", raw='{"template_arn": "arn:tpl"}'),   # 缺键：同上
        _variant_param("novaact", "latest"),                        # 路径末段不是合法的 variant 名：不是推送写下的，同上
        _variant_param("novaact", "a/b"),                           # 同上（多出一层路径）
        ("novaact", _variant_param("novaact", "x")[1]),             # 少一层路径：没有 variant 段，同上
    ]

    nova = workers.engine_mappings(params, prefix=PREFIX, engine="novaact")
    assert [m.variant for m in nova] == ["base", "login"]
    assert {m.engine for m in nova} == {"novaact"}
    # 同一份序列再喂另一个引擎（多引擎共用一次枚举的实际用法）
    assert [m.variant for m in workers.engine_mappings(params, prefix=PREFIX, engine="midscene")] == ["login"]


def test_enumeration_reads_every_parameter_under_the_worker_variant_root_and_nothing_else(aws):
    """枚举 `worker-variant/` 根下的全部参数（跨页读完），产出 `(相对于根的键, value)`，不论路径形态：少一段、多一段的也在其中
    （清理对账要看它们，见 `_referenced_arns`）；别的根下的参数（如 1.5 之前按发行版本命名的 `worker-image/`、默认指针）不在其中。"""
    for i in range(12):                      # 多于 GetParametersByPath 的一页（10 条）
        aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key("novaact", f"v{i:02d}")),
                              Value=f"rec{i}", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key("midscene", "base")),
                          Value="mid", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "worker-variant/misfiled"), Value="short", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "worker-variant/novaact/a/b"), Value="long", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "worker-image/novaact/1.4.9-login"), Value="old", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY), Value="base", Type="String")
    got = sorted(workers._iter_variant_params(aws.ssm, PREFIX))
    assert got == sorted([(f"novaact/v{i:02d}", f"rec{i}") for i in range(12)]
                         + [("midscene/base", "mid"), ("misfiled", "short"), ("novaact/a/b", "long")])


# --------------------------------------------------------------------------- push-worker 八步

def _ssm_get(key: str) -> AwsRequest:
    """读这个前缀下 `key` 那一个参数的请求（`aws_requests` 记下的形态）。前缀调用时现读。"""
    return AwsRequest("ssm", "GetParameter", {"Name": f"/{PREFIX}backend/{key}"})


def _describe_td(arn: str) -> AwsRequest:
    """描述一个 revision（连同它的 tags）的请求。"""
    return AwsRequest("ecs", "DescribeTaskDefinition", {"taskDefinition": arn, "include": ["TAGS"]})


def _list_td(engine: str) -> AwsRequest:
    """列举这个前缀下 `engine` 那个 family 的 ACTIVE revision 的请求。前缀调用时现读。"""
    return AwsRequest("ecs", "ListTaskDefinitions", {"familyPrefix": f"{PREFIX}{engine}-worker", "status": "ACTIVE"})


def _enumerate_variants() -> AwsRequest:
    """枚举这个前缀下全部对应关系记录的请求。前缀调用时现读。"""
    return AwsRequest("ssm", "GetParametersByPath", {"Path": f"/{PREFIX}backend/worker-variant", "Recursive": True})


# 任务定义里由服务填写、注册请求不带的字段：从模板复制 revision 时不带走（与被测代码的那份清单各自写出）
_TASK_DEF_READ_ONLY = ("taskDefinitionArn", "revision", "status", "requiresAttributes", "compatibilities", "registeredAt",
                       "registeredBy")


def test_push_worker_happy_path(aws, monkeypatch):
    """示范：从命令行入口执行一次干净的推送（`gherkai deploy push-worker acme:img --engine novaact --variant login`）。tag 成 ECR
    目标引用、读它的标注 → 推送、digest 取自推送输出 → 从模板注册 revision（镜像按 digest、血缘 tags 齐）→ 写 SSM 对应关系记录，六个
    键（ADR 0038「push-worker 流程」步 7），协议版本与能力取自目标引用上的两个标注、不认识的键照原样记下。出口整份比对：退出码 0、
    标准输出是点名推上去的镜像与 revision 的那一块、标准错误是提交时怎样选用它的那一句；容器引擎的整份调用序列（registry 取自取仓库地址那一次的应答、不拼 STS；推送之后不再
    inspect）；SSM、ECR 与 ECS 的整份请求序列（推送之后的清理只读：枚举记录、列举并描述两个 family 的 revision）；对应关系记录与注册的
    revision 读回整份。

    revision 的期望由用例摆下的模板读回之后拼出：模板的各个字段原样带走，只有镜像栏换成按 digest 的引用。同一个文件在真实账户上执行时
    （tools/workers_real_aws/），模板读回还带着执行角色与服务补上的缺省字段，所以期望取模板读回的整份、不写成 moto 的字面量；服务
    填写的注册时刻与注册者（registeredAt、registeredBy）不受用例控制，按要素比较时不比这两个字段。"""
    templates = seed_backend(aws)
    family = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker"
    template = aws.ecs.describe_task_definition(taskDefinition=f"{family}:1")["taskDefinition"]
    caps = capabilities_for("novaact", session_warmup=True, not_yet_known={"x": [1, 2]})
    digest = "sha256:" + "b" * 64
    c = FakeContainer(digests=[digest], labels=image_labels("novaact", capabilities=caps))
    # `aws` 夹具给的替身壳（真实账户装置的注册适配与惰性建表）换进命令建出的句柄；moto 上它们都是裸的 client，没有可换的
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, container=c, clock=fixed_clock(NOW), tz=AS_ARRANGED, shells=shells_of(aws))
    requests = aws_requests(monkeypatch)
    got = rig.run(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "login",
                           "--prefix", PREFIX, "--region", REGION])
    seen = list(requests)

    # 同一个 family 里，seed_backend 注册的模板是第 1 个 revision，这次推送注册的是第 2 个。前缀、region 与账号取本模块的
    # PREFIX、REGION 与 ACCOUNT（真实账户装置改写这三个属性之后同样成立）
    assert got == _push_ok("login", digest, 2)
    repo_uri = f"{REGISTRY}/{PREFIX}novaact-worker"
    target = f"{repo_uri}:login"       # ECR 里的 tag 即 variant 名，不带发行版本
    assert c.calls == [("probe",), ("tag", "acme:img", target), ("inspect", target), ("login", REGISTRY, "AWS"), ("push", target)]
    assert (rig.engines_built, rig.aws_built) == (["docker"], [(REGION, None)])

    record = {"template_arn": f"{family}:1", "revision_arn": f"{family}:2", "digest": digest,
              "pushed_at": "2026-09-08T12:00:00+00:00", "worker_protocol_version": WORKER_PROTOCOL_VERSION,
              "capabilities": {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
                               "session_warmup": True, "not_yet_known": {"x": [1, 2]}}}
    [container] = template["containerDefinitions"]
    copied = {**{k: v for k, v in template.items() if k not in _TASK_DEF_READ_ONLY},
              "containerDefinitions": [{**container, "image": f"{repo_uri}@{digest}"}]}
    lineage = [{"key": "gherkai:variant", "value": "login"}, {"key": "gherkai:version", "value": VERSION},
               {"key": "gherkai:digest", "value": digest}, {"key": "gherkai:template", "value": f"{family}:1"}]

    midscene = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}midscene-worker"
    assert seen == [
        _ssm_get("data-versions"), _ssm_get("worker-template/novaact"),                      # 数据版本的前置、模板参数
        AwsRequest("ecr", "GetAuthorizationToken", {}),                                      # 仓库地址与登录凭证
        AwsRequest("ecr", "DescribeImages", {"repositoryName": f"{PREFIX}novaact-worker", "imageIds": [{"imageTag": "login"}]}),
        _ssm_get("worker-variant/novaact/login"),                                            # 原记录
        _describe_td(f"{family}:1"),
        AwsRequest("ecs", "RegisterTaskDefinition", {**copied, "tags": lineage}),
        _describe_td(f"{family}:2"),                                                         # 写记录之前重读新 revision
        AwsRequest("ssm", "PutParameter", {"Name": f"/{PREFIX}backend/worker-variant/novaact/login", "Value": json.dumps(record),
                                           "Type": "String", "Overwrite": True}),
        AwsRequest("ecs", "UntagResource", {"resourceArn": f"{family}:2", "tagKeys": ["gherkai:retired-at"]}),   # 无条件摘除
        _enumerate_variants(), _list_td("novaact"), _describe_td(f"{family}:1"), _describe_td(f"{family}:2"),   # 清理
        _list_td("midscene"), _describe_td(f"{midscene}:1"),
    ]

    written = _mapping(aws, "novaact", "login")
    assert (written, list(written.value)) == (
        record, ["template_arn", "revision_arn", "digest", "pushed_at", "worker_protocol_version", "capabilities"])
    described = aws.ecs.describe_task_definition(taskDefinition=f"{family}:2", include=["TAGS"])
    uncontrolled = ("registeredAt", "registeredBy")
    assert ({k: v for k, v in described["taskDefinition"].items() if k not in uncontrolled},
            {t["key"]: t["value"] for t in described["tags"]}) == (
        {**{k: v for k, v in template.items() if k not in uncontrolled}, "taskDefinitionArn": f"{family}:2", "revision": 2,
         "containerDefinitions": [{**container, "image": f"{repo_uri}@{digest}"}]},
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": digest, "gherkai:template": templates["novaact"]})


class _Timeline:
    """跨容器引擎与 AWS 的调用次序：各边界在调用发出的那一刻记下一项（`(来源, 动作)`）。"""

    def __init__(self):
        self.events: list[tuple[str, str]] = []

    def client(self, inner, source: str):
        timeline = self

        class _Recorded:
            def __getattr__(self, item):
                attr = getattr(inner, item)
                if not callable(attr):
                    return attr

                def wrapped(*a, **kw):
                    timeline.events.append((source, item))
                    return attr(*a, **kw)
                return wrapped
        return _Recorded()

    def container(self, inner: "FakeContainer"):
        timeline = self

        class _Recorded:
            def __getattr__(self, item):
                attr = getattr(inner, item)

                def wrapped(*a, **kw):
                    timeline.events.append(("container", item))
                    return attr(*a, **kw)
                return wrapped
        return _Recorded()


def test_push_steps_happen_in_the_order_the_flow_defines(aws):
    """步 2 到步 7 的先后（ADR 0038「push-worker 流程」）：取仓库地址 → tag 成目标引用 → 对目标引用 inspect → 读原 digest → 用同一份
    凭据登录 → 推送 → 注册 revision → 写对应关系记录。校验都在推送与任何 ECS 调用之前，此前的远程调用只有 SSM 点读与取地址那一次。"""
    seed_backend(aws)
    t = _Timeline()
    spied = workers.Aws(ssm=t.client(aws.ssm, "ssm"), ecs=t.client(aws.ecs, "ecs"), ecr=t.client(aws.ecr, "ecr"), ddb=aws.ddb)
    assert _push(spied, t.container(FakeContainer())) == _push_ok("login", FIRST_DIGEST, 2)
    before_push = t.events[:t.events.index(("container", "push"))]
    assert {source for source, _ in before_push} <= {"ssm", "ecr", "container"}
    assert [e for e in before_push if e[0] != "ssm"] == [
        ("container", "probe"), ("ecr", "get_authorization_token"), ("container", "tag"), ("container", "inspect"),
        ("ecr", "describe_images"), ("container", "login")]
    assert [e[1] for e in before_push if e[0] == "ssm"] == ["get_parameter", "get_parameter"]   # 数据版本参数与模板参数
    after_push = t.events[len(before_push):]
    assert after_push.index(("ecs", "register_task_definition")) < after_push.index(("ssm", "put_parameter"))


def test_digest_comes_from_the_push_output(aws):
    """digest 的唯一来源是推送输出里推送结果那一行（ADR 0038「push-worker 流程」步 4）：不在推送之后再 inspect；revision 的镜像栏、
    血缘 tag 与记录里的 digest 都是那一行里的摘要，推送输出里另有提示行时也一样。"""
    seed_backend(aws)
    digest = "sha256:" + "c" * 64

    def output(repo, tag, _digest):
        return [f"The push refers to repository [{repo}]", "5f70bf18a086: Layer already exists",
                "missing content for linux/arm64, only linux/amd64 was pushed",
                f"{tag}: digest: {digest} size: 528"]

    c = FakeContainer(push_output=output)
    assert _push(aws, c) == _push_ok("login", digest, 2)
    assert [k for k, *_ in c.calls].count("inspect") == 1
    record = _mapping(aws, "novaact", "login").value
    assert record["digest"] == digest
    assert _tags(aws, record["revision_arn"])[names.TAG_DIGEST] == digest
    td = aws.ecs.describe_task_definition(taskDefinition=record["revision_arn"])["taskDefinition"]
    assert td["containerDefinitions"][0]["image"].endswith(f"@{digest}")


@pytest.mark.parametrize("lines", [
    pytest.param(lambda repo, tag, d: [f"The push refers to repository [{repo}]", "5f70bf18a086: Pushed"], id="no_result_line"),
    pytest.param(lambda repo, tag, d: [f"{tag}: digest: {d} size: 1", f"{tag}: digest: sha256:{'e' * 64} size: 2"],
                 id="two_result_lines"),
    pytest.param(lambda repo, tag, d: [f"other: digest: {d} size: 1"], id="result_line_of_another_tag"),
    pytest.param(lambda repo, tag, d: [f"{tag}: digest: sha256:{'e' * 63} size: 1"], id="short_digest"),
])
@pytest.mark.parametrize("tag_in_ecr", [False, True], ids=["tag_never_pushed", "tag_already_in_ecr"])
def test_push_output_without_exactly_one_result_line_exits_2_without_registering(aws, lines, tag_in_ecr):
    """推送以 0 退出，但输出里没有恰好一行这次推送的推送结果：按推送失败、以退出码 2 结束，说明是容器引擎一侧的那句（取不到摘要，
    措辞由 `test_container.py` 核）接上没有注册 revision、也没有写记录；ECS 一次都没有调用，对应关系记录不存在。ECR 里这个 tag 原已
    有镜像时同样如此：摘要只取自推送输出，不回头问仓库这个 tag 现在指向什么（那可能是推送之前的那一份）。"""
    templates = seed_backend(aws)
    if tag_in_ecr:
        _put_image_with_tag(aws, "login")
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=aws.ecr, ddb=aws.ddb)
    target = f"{REGISTRY}/{PREFIX}novaact-worker:login"
    assert _push(spies, FakeContainer(push_output=lines)) == Exit(
        2, "", _fake_push_digest_not_found(target) + "没有注册 revision，也没有写对应关系记录。\n")
    assert spies.ecs.calls == [] and "put_parameter" not in spies.ssm.calls
    assert _stored(aws) == _seeded(templates)


def _put_image_with_tag(aws, tag: str, *, engine: str = "novaact") -> str:
    """在 moto 的 ECR 里摆出「这个 tag 原已有镜像」（真 ECR 里由此前的一次推送留下），返回它的摘要。"""
    resp = aws.ecr.put_image(repositoryName=names.ecr_repo_name(PREFIX, engine), imageTag=tag, imageManifest=json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": 1, "digest": "sha256:" + "0" * 64},
        "layers": []}))
    return resp["image"]["imageId"]["imageDigest"]


class _PushedByTheEngine(FakeContainer):
    """推送交给真实的 `ContainerEngine`（可执行文件换成替身脚本），其余动词照 `FakeContainer`：push-worker 收到的说明是容器引擎一侧
    实际给出的那一句。"""

    def __init__(self, engine, **kw):
        super().__init__(**kw)
        self.engine = engine

    def push(self, ref):
        self.calls.append(("push", ref))
        return self.engine.push(ref)


def test_push_worker_ends_with_the_engines_sentence_when_the_push_output_has_no_result_line(aws, tmp_path):
    """经真实的 `ContainerEngine`：推送以 0 退出、输出里没有结果行时，push-worker 以退出码 2 结束，标准输出为空，标准错误是转来的推送
    输出与容器引擎一侧那一句、接上没有注册 revision 也没有写记录；ECS 一次都没有调用，对应关系记录不存在。"""
    from gherkai_deploy_aws.container import ContainerEngine

    script = tmp_path / "docker"
    script.write_text("#!/bin/sh\necho 'The push refers to repository [r]'\necho '5f70bf18a086: Pushed'\n", encoding="utf-8")
    script.chmod(0o755)
    templates = seed_backend(aws)
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=aws.ecr, ddb=aws.ddb)
    target = f"{REGISTRY}/{PREFIX}novaact-worker:login"
    # 推送输出原样转到使用者的标准错误（那不是终端时逐行转写），之后是容器引擎一侧那一句与 push-worker 接上的半句
    assert _push(spies, _PushedByTheEngine(ContainerEngine("docker", binary=str(script)))) == Exit(2, "", (
        "The push refers to repository [r]\n5f70bf18a086: Pushed\n"
        f"`{script} push {target}` 以 0 结束，但输出里没有恰好一行「login: digest: sha256:<64 位十六进制> size: <字节数>」"
        f"形态的推送结果，没有从推送输出里取到这次推上去的镜像的摘要。没有注册 revision，也没有写对应关系记录。\n"))
    assert spies.ecs.calls == [] and "put_parameter" not in spies.ssm.calls
    assert _stored(aws) == _seeded(templates)


def test_arch_mismatch_exits_2_before_pushing_or_any_ecs_call(aws):
    """架构判据在推送与任何 ECS 动作之前拦下（ADR 0038 步 2：把 Fargate 启动期的 `exec format error` 提前）。

    「之前」的边界：取仓库地址（`GetAuthorizationToken`）与打 tag 在核对之前（核对的是打好 tag 的目标引用）；读原 digest、登录、推送
    与 ECS 都没有发生。"""
    seed_backend(aws)
    aws = workers.Aws(ssm=aws.ssm, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(arch="arm64")
    got = _push(aws, c)
    assert got == Exit(2, "", ("镜像 'acme:img' 的平台是 linux/arm64，worker 固定 linux/amd64（云端 worker 任务是 X86_64）。\n"
                               "重 build 时带上平台：docker build --platform linux/amd64 -t acme:img .\n"
                               "（arm Mac 上漏 `--platform` 的后果本来要拖到 Fargate 启动期 `exec format error` 才暴露，这里提前拦下。）\n"))
    assert _rebuild_command(got.err, "重 build 时带上平台：") == ["docker", "build", "--platform", "linux/amd64", "-t", "acme:img", "."]
    assert aws.ecr.calls == ["get_authorization_token"] and aws.ecs.calls == []
    assert [k for k, *_ in c.calls] == ["probe", "tag", "inspect"]


def _rebuild_command(text: str, lead: str) -> list[str]:
    """从实际输出里取出 `lead` 之后到行尾的那条重新构建的命令，按 shell 分词。"""
    import shlex

    [line] = [ln for ln in text.splitlines() if ln.startswith(lead)]
    return shlex.split(line[len(lead):])


def test_push_rejects_multi_platform_index_without_amd64_content_with_its_own_hint(aws):
    """containerd 镜像存储下的多平台索引、本机没有 linux/amd64 内容：同样在推送与任何 ECS 动作之前拦下，提示说清是索引没有内容、
    而不是「平台是 ?/?」（ADR 0038 步 2）。对偶：索引里有 amd64 内容则照常通过架构判据（别的用例走的 amd64 路径不受影响）。"""
    seed_backend(aws)
    aws = workers.Aws(ssm=aws.ssm, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(arch=None, os_=None, multi_platform=True)
    got = _push(aws, c)
    assert got == Exit(2, "", ("镜像 'acme:img' 在本机是多平台索引，但没有 linux/amd64 的内容可推（worker 固定 linux/amd64，云端 worker 任务是"
                               " X86_64）。\n重 build 时只构建这一个平台：docker build --platform linux/amd64 -t acme:img .\n"
                               "（容器引擎用的是 containerd 镜像存储：多平台镜像只有拉取或构建到本机的平台才有内容。）\n"))
    assert _rebuild_command(got.err, "重 build 时只构建这一个平台：") == [
        "docker", "build", "--platform", "linux/amd64", "-t", "acme:img", "."]
    assert aws.ecr.calls == ["get_authorization_token"] and aws.ecs.calls == []
    assert [k for k, *_ in c.calls] == ["probe", "tag", "inspect"]


def test_missing_local_image_exits_2(aws):
    """本地引用不存在时打 tag 先失败，译成「本地找不到镜像」：不 inspect、不读原 digest、不登录推送，ECS 一次都没有调用。"""
    templates = seed_backend(aws)
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(exists=False)
    assert _push(spies, c) == Exit(2, "", (
        "本地找不到镜像 'acme:img'：push-worker 只推已经构建好的镜像，不替你 build。\n"
        "定制镜像的 Dockerfile 模板见 https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md 。\n"))
    assert [k for k, *_ in c.calls] == ["probe", "tag"]
    assert spies.ecr.calls == ["get_authorization_token"] and spies.ecs.calls == []
    assert "put_parameter" not in spies.ssm.calls
    assert _stored(aws) == _seeded(templates)


# ---- 镜像标注的读出与校验（ADR 0038「概念模型」节下「镜像标注」段「读出」一段）----

P = WORKER_PROTOCOL_VERSION
_LABEL_P, _LABEL_C = names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION, names.IMAGE_LABEL_WORKER_CAPABILITIES
_INHERIT = "gherkai 发布的基础镜像带这个标注，以它为 FROM 构建的镜像会继承。没有推送这个镜像。"


def _rejected_before_pushing(aws, labels: dict, *, version: str = VERSION, engine: str = "novaact") -> Exit:
    """用带 `labels` 的镜像执行一次 push-worker：断言标注读自打好 tag 的目标引用，读原 digest、登录、推送都没有发生，ECS 一次都没有调用，
    SSM 没有写，对应关系记录不存在；返回整份出口，由用例与写出的期望整份比对。"""
    templates = seed_backend(aws)
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(labels=labels)
    got = _push(spies, c, engine=engine, version=version)
    target = f"{REGISTRY}/{PREFIX}{engine}-worker:login"
    assert c.calls == [("probe",), ("tag", "acme:img", target), ("inspect", target)]
    assert spies.ecr.calls == ["get_authorization_token"] and spies.ecs.calls == []
    assert "put_parameter" not in spies.ssm.calls
    assert _stored(aws) == _seeded(templates)
    return got


def test_image_without_the_protocol_label_is_rejected_before_pushing(aws):
    """没有协议版本标注：说明这个镜像的元数据里没有它、读不出镜像的 worker 协议版本，基础镜像带它、FROM 会继承；不是比出了不同，
    不加固定话。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", protocol=None))
    assert got == Exit(2, "", f"镜像 acme:img 的元数据里没有 worker 协议版本标注（{_LABEL_P}），读不出镜像的 worker 协议版本。{_INHERIT}\n")


@pytest.mark.parametrize("value", ["", "abc", "0", "-1", "2.0", " 2", "2 ", "٢", "1e1", "02", "00"])
def test_protocol_label_that_is_not_a_decimal_positive_integer_is_rejected_before_pushing(aws, value):
    """协议版本标注不是十进制正整数（空串、文字、0、负数、小数、带空白、非 ASCII 的数字、指数写法、带前导零）：点名这个标注与读到的值。"""
    got = _rejected_before_pushing(aws, {**image_labels("novaact"), _LABEL_P: value})
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本标注（{_LABEL_P}）是 {value!r}，不是十进制正整数，读不出镜像的 worker 协议版本。"
                    f"没有推送这个镜像。\n")


def test_a_long_protocol_label_is_quoted_up_to_200_bytes_cut_at_a_character_boundary(aws):
    """说明里引用的标注原值至多 200 字节、截在字符边界：第 200 个字节落在一个三字节汉字中间时，引用的是它之前的 199 个字符，
    汉字与之后的内容都不出现。"""
    value = "a" * 199 + "汉" + "b" * 5000
    got = _rejected_before_pushing(aws, {**image_labels("novaact"), _LABEL_P: value})
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本标注（{_LABEL_P}）是 {'a' * 199!r}，不是十进制正整数，读不出镜像的 worker 协议版本。"
                    f"没有推送这个镜像。\n")


def test_a_long_ascii_protocol_label_is_quoted_up_to_exactly_200_bytes(aws):
    """原值长于 200 字节、全是单字节字符：引出的恰是前 200 个字节，不多不少。"""
    got = _rejected_before_pushing(aws, {**image_labels("novaact"), _LABEL_P: "a" * 250})
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本标注（{_LABEL_P}）是 '{'a' * 200}'，不是十进制正整数，读不出镜像的 worker 协议版本。"
                    f"没有推送这个镜像。\n")


def test_a_protocol_label_with_more_digits_than_the_interpreter_converts_is_a_different_protocol_version(aws):
    """协议版本标注是十进制正整数、位数超过解释器整数位数的上限（`sys.get_int_max_str_digits()`，缺省 4300）：它是一个与本机不同的协议
    版本，以协议版本不同的那一句结束，镜像一侧引出原值的前 200 个字节、不做整数转换；不归为 AWS 调用失败，不带解释器的原话。"""
    got = _rejected_before_pushing(aws, {**image_labels("novaact"), _LABEL_P: "1" * 4301})
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本是 {'1' * 200}，本机 gherkai {VERSION} 是 {P}，这个后端记下的也是 {P}。"
                    f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}\n")


@pytest.mark.parametrize("version, shown", [("1.6.0", "gherkai 1.6.0 是"), (names.UNKNOWN_RELEASE_VERSION, "gherkai 未知是")])
def test_protocol_label_differing_from_the_cli_states_the_three_values_and_the_fixed_sentence(aws, version, shown):
    """协议版本标注与命令行工具的不同：写镜像、本机与后端三方的值，末尾加固定话（ADR 0037 决策 7「说明的要点」表「推送：协议版本
    不同」一行）；本机的发行版本取不到时写「未知」。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", protocol=P + 1), version=version)
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本是 {P + 1}，本机 {shown} {P}，这个后端记下的也是 {P}。没有推送这个镜像。"
                    f"{DATA_VERSIONS_MUST_MATCH}\n")


def test_protocol_label_is_judged_before_the_capability_label(aws):
    """协议版本标注的三项排在能力标注各项之前：协议版本不同的镜像同时缺能力标注时，报的是协议版本不同（能力标注的名字不在跨版本
    不变的约定之内，协议版本不同的一方可能读不到它）：整份说明是协议版本不同的那一句，没有提到能力标注。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", protocol=P + 1, capabilities=_NO_LABEL))
    assert got == Exit(2, "", f"镜像 acme:img 的 worker 协议版本是 {P + 1}，本机 gherkai {VERSION} 是 {P}，这个后端记下的也是 {P}。"
                              f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}\n")


def test_image_without_the_capability_label_is_rejected_before_pushing(aws):
    """没有能力标注：与缺协议版本标注同样处理（不设缺省），说明点名这个标注、读不出镜像的能力。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities=_NO_LABEL))
    assert got == Exit(2, "", f"镜像 acme:img 的元数据里没有能力标注（{_LABEL_C}），读不出镜像的能力。{_INHERIT}\n")


def _caps_text(engine: str, extra: str) -> str:
    """一份合约定的能力标注的 JSON 文本，在末尾的 `}` 之前接上 `extra`（原样的一段 JSON 文本，用来摆标准 JSON 之外的写法）。"""
    return json.dumps(capabilities_for(engine))[:-1] + extra + "}"


@pytest.mark.parametrize("value", [
    "不是 JSON", "[1, 2]", '"novaact"', "null", "3", "[" * 100000,
    # NaN、Infinity、-Infinity 不属标准 JSON：出现在任何位置（不认识的键里、被后一个重复键盖掉的值里）都按不是 JSON 对象
    _caps_text("novaact", ', "later_key": NaN'), _caps_text("novaact", ', "later_key": [Infinity]'),
    _caps_text("novaact", ', "later_key": -Infinity'), _caps_text("novaact", ', "session_warmup": NaN, "session_warmup": true'),
])
def test_capability_label_that_is_not_a_json_object_is_rejected_before_pushing(aws, value):
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities=value))
    assert got == Exit(2, "", f"镜像 acme:img 的能力标注（{_LABEL_C}）不是 JSON 对象。没有推送这个镜像。\n")


@pytest.mark.parametrize("extra, said", [
    (', "later_key": 1e400', "里有超出双精度浮点数范围的数字"),
    (', "later_key": [-1e400]', "里有超出双精度浮点数范围的数字"),
    (', "note": "\\ud800"', "里有不成对的代理项"),
    (', "\\udc00": 1', "里有不成对的代理项"),
    (', "later_key": ' + "1" * 4301, "里有位数超出可读范围的整数"),
], ids=["overflow", "negative-overflow", "lone-surrogate-in-a-value", "lone-surrogate-in-a-key", "long-integer"])
def test_capability_label_that_cannot_be_written_back_as_standard_json_is_rejected_before_pushing(aws, extra, said):
    """能力标注读得出、读出的对象写不回标准 JSON 的 UTF-8 文本（超出双精度浮点数范围、读成无穷的数字，不成对的代理项），或其中有超出可读
    范围的整数字面量：这三种文法合法，不说成不是 JSON 对象，在标注校验这一步拒绝，说明点名能力标注、陈述是哪一种；不带解释器的报错原话，也不归为 AWS
    调用失败。这样的对象记进对应关系记录，记录与 list-workers --json 的输出就不是标准 JSON，或在算记录大小、写记录时以编码错误失败。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities=_caps_text("novaact", extra)))
    assert got == Exit(2, "", f"镜像 acme:img 的能力标注（{_LABEL_C}）{said}。没有推送这个镜像。\n")


@pytest.mark.parametrize("drop, said", [("engine", "缺 engine（所属的引擎）"), ("targets", "缺 targets（支持的测试目标）")])
def test_capability_label_missing_a_required_key_is_rejected_before_pushing(aws, drop, said):
    """能力标注缺必有键 `engine` 或 `targets`：说明点名不合的那一项与本机协议版本的约定（缺 targets 同样被拒，ADR 0049 决策 2 末条）；
    不是数据版本不合，不加固定话。"""
    caps = capabilities_for("novaact")
    del caps[drop]
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities=caps))
    assert got == Exit(2, "", f"镜像 acme:img 的能力标注（{_LABEL_C}）不合本机 gherkai {VERSION} 的 worker 协议版本 {P} 的约定：{said}。"
                    f"没有推送这个镜像。\n")


def test_capability_label_naming_another_engine_states_both_engines(aws):
    """能力标注里的引擎与 `--engine` 不同：陈述两边的值，句子是 ADR 写定的那一句；不是数据版本不合，不加固定话。"""
    got = _rejected_before_pushing(aws, image_labels("midscene"))
    assert got == Exit(2, "", "镜像 acme:img 的能力标注写的引擎是 midscene，这次推送给的是 novaact。没有推送这个镜像。\n")


def test_capability_label_missing_a_key_is_judged_before_naming_another_engine(aws):
    """缺必有键排在引擎不同之前（ADR 0038「读出」一段的次序）：引擎写错、同时缺 targets 时，报的是缺 targets。"""
    caps = capabilities_for("midscene")
    del caps["targets"]
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities=caps))
    assert got == Exit(2, "", f"镜像 acme:img 的能力标注（gherkai.worker-capabilities）不合本机 gherkai {VERSION} 的 worker 协议版本 {P} 的约定："
                    "缺 targets（支持的测试目标）。没有推送这个镜像。\n")


@pytest.mark.parametrize("change, said", [
    ({"session_warmup": "yes"}, "session_warmup（是否支持会话预热）不是布尔值"),
    ({"targets": [{"device": "desktop", "ui_kinds": ["native"]}]}, "targets（支持的测试目标）不合测试目标的约定"),
    ({"targets": None}, "targets（支持的测试目标）不合测试目标的约定"),
])
def test_capability_label_with_a_known_key_out_of_contract_is_rejected_before_pushing(aws, change, said):
    """能力标注里已知键的取值不合约定：经与本机读能力自述同一处的契约校验，说明点名那一项。"""
    got = _rejected_before_pushing(aws, image_labels("novaact", capabilities={**capabilities_for("novaact"), **change}))
    assert got == Exit(2, "", f"镜像 acme:img 的能力标注（{_LABEL_C}）不合本机 gherkai {VERSION} 的 worker 协议版本 {P} 的约定：{said}。"
                    f"没有推送这个镜像。\n")


def test_engine_label_of_a_midscene_push_is_judged_against_midscene(aws):
    """引擎的判据是这次推送给的引擎：推给 midscene 的镜像，能力标注写 midscene 才放行，写 novaact 即被拒。"""
    got = _rejected_before_pushing(aws, image_labels("novaact"), engine="midscene")
    assert got == Exit(2, "", "镜像 acme:img 的能力标注写的引擎是 novaact，这次推送给的是 midscene。没有推送这个镜像。\n")


# ---- 记录大小（ADR 0038「push-worker 流程」步 2）----

def _longest_record_size(template: str, caps: dict) -> int:
    """推送之前核对时那条记录的字符数：digest、revision ARN 与推送时刻按各自形态的最大长度计（与写出同一个序列化）。"""
    longest = {"template_arn": template, "revision_arn": f"{template.rpartition(':')[0]}:2147483647",
               "digest": "sha256:" + "f" * 64, "pushed_at": "9999-12-31T23:59:59.999999+00:00",
               "worker_protocol_version": P, "capabilities": caps}
    return _ssm_chars(json.dumps(longest, ensure_ascii=False))


def _ssm_chars(value: str) -> int:
    """SSM 给参数值计的字符数（测试一侧独立算）：基本多文种平面之外的一个字符计两个，其余计一个。"""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in value)


def _padded(template: str, size: int, fill: str) -> dict:
    """能力对象：另加一个不认识的键、用 `fill` 填到核对时那条记录恰好 `size` 个字符。"""
    caps = capabilities_for("novaact", padding="")
    caps["padding"] = fill * (size - _longest_record_size(template, caps))
    assert _longest_record_size(template, caps) == size
    return caps


@pytest.mark.parametrize("fill", ["x", "汉"], ids=["ascii", "han"])
def test_record_size_is_checked_in_characters_before_pushing(aws, fill):
    """核对时那条记录恰好 4096 个字符的镜像照常推送（汉字也按字符计：这时的字节数远大于 4096），多一个字符的在读原 digest、登录、推送
    与任何 ECS 调用之前被拒，说明陈述记录的字符数、上限与能力标注占的字符数。"""
    templates = seed_backend(aws)
    at_limit = _padded(templates["novaact"], 4096, fill)
    c = FakeContainer(labels=image_labels("novaact", capabilities=at_limit))
    assert _push(aws, c) == _push_ok("login", FIRST_DIGEST, 2)
    assert _mapping(aws, "novaact", "login").value["capabilities"] == at_limit
    if fill == "汉":
        assert len(json.dumps(at_limit, ensure_ascii=False).encode("utf-8")) > 4096

    over = _padded(templates["novaact"], 4097, fill)
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(labels=image_labels("novaact", capabilities=over))
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "big"))
    caps_size = len(json.dumps(over, ensure_ascii=False))
    assert _push(spies, c, variant="big") == Exit(2, "", (
        f"推送之后要写下的对应关系记录（{path}）至多有 4097 个字符，超过 SSM 标准参数的上限 4096 个字符；其中镜像 acme:img"
        f" 的能力标注（{_LABEL_C}）里的对象占 {caps_size} 个字符。没有推送这个镜像。\n"))
    assert not any(k in ("login", "push") for k, *_ in c.calls)
    assert spies.ecr.calls == ["get_authorization_token"] and spies.ecs.calls == []


def test_record_size_counts_a_character_outside_the_bmp_as_two(aws):
    """SSM 按 UTF-16 的码元计上限（ADR 0038「push-worker 流程」步 2 的实测：4095 个 ASCII 字符加一个 U+1F600 的值被拒）：基本多文种
    平面之外的一个字符计两个。核对时那条记录按字符个数是 4096、按 SSM 的计法是 4097 的镜像，在读原 digest、登录、推送与任何 ECS 调用
    之前被拒，说明里的字符数是 SSM 的计法；按 SSM 的计法恰好 4096 的照常推送。"""
    templates = seed_backend(aws)
    at_limit = _padded(templates["novaact"], 4094, "x")
    at_limit["padding"] += "\U0001F600"
    assert _longest_record_size(templates["novaact"], at_limit) == 4096
    c = FakeContainer(labels=image_labels("novaact", capabilities=at_limit))
    assert _push(aws, c) == _push_ok("login", FIRST_DIGEST, 2)
    assert _mapping(aws, "novaact", "login").value["capabilities"] == at_limit

    over = _padded(templates["novaact"], 4095, "x")
    over["padding"] += "\U0001F600"
    record = {"template_arn": templates["novaact"], "revision_arn": f"{templates['novaact'].rpartition(':')[0]}:2147483647",
              "digest": "sha256:" + "f" * 64, "pushed_at": "9999-12-31T23:59:59.999999+00:00", "worker_protocol_version": P,
              "capabilities": over}
    assert len(json.dumps(record, ensure_ascii=False)) == 4096  # 按字符个数没有超
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer(labels=image_labels("novaact", capabilities=over))
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "big"))
    caps_size = len(json.dumps(over, ensure_ascii=False)) + 1
    assert _push(spies, c, variant="big") == Exit(2, "", (
        f"推送之后要写下的对应关系记录（{path}）至多有 4097 个字符，超过 SSM 标准参数的上限 4096 个字符；其中镜像 acme:img"
        f" 的能力标注（{_LABEL_C}）里的对象占 {caps_size} 个字符。没有推送这个镜像。\n"))
    assert not any(k in ("login", "push") for k, *_ in c.calls)
    assert spies.ecr.calls == ["get_authorization_token"] and spies.ecs.calls == []


def _interface_plus_one() -> dict:
    return {**LOCAL_DV, names.BACKEND_INTERFACE_FIELD: LOCAL_DV[names.BACKEND_INTERFACE_FIELD] + 1}


def _protocol_plus_one() -> dict:
    return {**LOCAL_DV, names.WORKER_PROTOCOL_FIELD: LOCAL_DV[names.WORKER_PROTOCOL_FIELD] + 1}


def test_push_ends_on_an_interface_version_mismatch_before_any_container_ecr_or_ecs_call(aws):
    """开头比云端后端接口版本（ADR 0037 决策 7「各入口比什么」表首行）：不同即以退出码 2 结束、没有放行的选项，说明与云端各命令开头
    同一句（两边的接口版本与发行版本，末尾固定话）；容器引擎（含探活）、ECR 与 ECS 一次都不碰：被拦下的人要处理的是版本。部署前端
    取不到发行版本时交来的是 `unknown`，这一句里同样写「未知」。"""
    seed_backend(aws, stamp="1.5.2", data_versions=_interface_plus_one())
    aws = workers.Aws(ssm=aws.ssm, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer()
    i = LOCAL_DV[names.BACKEND_INTERFACE_FIELD]
    for version, shown in (("1.6.0", "gherkai 1.6.0 "), (names.UNKNOWN_RELEASE_VERSION, "gherkai 未知")):
        assert _push(aws, c, version=version) == Exit(2, "", (
            f"本机 {shown}与这个云端后端（前缀 {PREFIX}，区域 {REGION}）的云端后端接口版本不同：本机 {i}，"
            f"后端记下的是 {i + 1}（后端记下的发行版本：1.5.2）。没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}\n"))
    assert c.calls == [] and aws.ecr.calls == [] and aws.ecs.calls == []


def test_push_ends_on_a_cli_protocol_mismatch_with_the_same_read(aws):
    """接口版本相同之后，用同一次读数比本命令行工具自己的 worker 协议版本：不同即以退出码 2 结束（「说明的要点」表「推送：协议版本
    不同」），容器引擎、ECR 与 ECS 一次都不碰；数据版本参数只读一次，版本戳只在比不上时另读一次。部署前端取不到发行版本时交来的是
    `unknown`，说明里写「未知」。"""
    seed_backend(aws, stamp="1.5.2", data_versions=_protocol_plus_one())
    reading = ReadingSsm(aws.ssm)
    aws = workers.Aws(ssm=reading, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    c = FakeContainer()
    p = LOCAL_DV[names.WORKER_PROTOCOL_FIELD]
    assert _push(aws, c, version=names.UNKNOWN_RELEASE_VERSION) == Exit(2, "", (
        f"本机 gherkai 未知的 worker 协议版本是 {p}，这个后端记下的是 {p + 1}（后端记下的发行版本：1.5.2）。"
        f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}\n"))
    assert c.calls == [] and aws.ecr.calls == [] and aws.ecs.calls == []
    assert reading.reads == [names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY), names.ssm_path(PREFIX, "version")]


def test_push_without_recorded_data_versions_names_the_full_path_and_the_region_of_the_client(aws):
    """这个前缀与区域下没有数据版本参数（也没有版本戳）：以退出码 2 结束，说明点名参数的完整路径与读它的 client 实际所在的区域
    （注入句柄时调用方不给 region，区域只能取自 client）。"""
    seed_backend(aws, stamp=None, data_versions=None)
    c = FakeContainer()
    assert _push(aws, c) == Exit(2, "", (
        f"在区域 {REGION} 的 /{PREFIX}backend/data-versions 读不到这个后端记下的数据版本（这个前缀与区域下也没有记下发行版本）。"
        f"本机 gherkai {VERSION} 的云端后端接口版本是 {LOCAL_DV[names.BACKEND_INTERFACE_FIELD]}。{DATA_VERSIONS_MUST_MATCH}\n"))
    assert c.calls == []


def test_push_reads_the_data_versions_parameter_as_standard_json(aws):
    """数据版本参数的内容按标准 JSON 读（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：三个键都在、取值合约定，只是被后一个重复键盖掉的
    那个值是 NaN，同样读不懂；以退出码 2 结束、不碰容器引擎，说明是读不懂的那一句、引出原值，写在标准错误上，标准输出为空。"""
    seed_backend(aws)
    raw = '{"run_record_format": NaN, ' + json.dumps(LOCAL_DV)[1:]
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY), Value=raw, Type="String", Overwrite=True)
    c = FakeContainer()
    got, _rig = _command(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant=login", "--prefix", PREFIX,
                          "--region", REGION], aws=aws, container=c)
    assert (got, c.calls) == (Exit(2, "", (f"/{PREFIX}backend/data-versions 的内容读不懂：{raw}（后端记下的发行版本：{VERSION}；本机 "
                                           f"gherkai {VERSION}）。{DATA_VERSIONS_MUST_MATCH}\n")), [])


def test_push_with_matching_data_versions_reads_the_parameter_once_and_not_the_stamp(aws):
    """三个值都相同：照常推送；数据版本参数只读一次，版本戳不读（发行版本只在比不上时进说明）。"""
    seed_backend(aws)
    reading = ReadingSsm(aws.ssm)
    assert _push(workers.Aws(ssm=reading, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok("login", FIRST_DIGEST, 2)
    dv_path, stamp_path = names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY), names.ssm_path(PREFIX, "version")
    assert reading.reads.count(dv_path) == 1 and stamp_path not in reading.reads


def test_dedupe_skips_register_when_template_and_digest_match(aws):
    """重推同一份镜像（同模板、同 digest）→ **跳过注册**：`RegisterTaskDefinition` 不幂等，二元组查重是那道闸。跳过时映射所指的
    revision 的血缘 tags 原样不动。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "d" * 64
    c = FakeContainer(digests=[digest, digest])
    assert _push(aws, c) == _push_ok("login", digest, 2)
    first = _revisions(aws, "novaact")
    assert _push(aws, c) == _push_ok("login", digest, 2, out=_skipped("login", 2))
    assert (_revisions(aws, "novaact"), _tags(aws, _novaact_revision(2))) == (
        first, {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": digest, "gherkai:template": templates["novaact"]}
    ), "同二元组不该再注册一个 revision"


def test_dedupe_skip_leaves_a_readable_record_exactly_as_it_was(aws):
    """同一 digest 再推、记录读得懂：跳过注册，记录逐字不变、没有写 SSM（ADR 0038「push-worker 流程」步 5）。记录里先摆一个不认识的键、
    第二次推送晚一个小时：跳过分支若补写记录，不论只刷新推送时刻还是按这次的标注整条换新，记录的原值都会变。映射所指的 revision 的
    血缘 tags 同样不动。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "d" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    raw = json.dumps({**_mapping(aws, "novaact", "login").value, "written_by_a_later_release": [1]})
    aws.ssm.put_parameter(Name=path, Value=raw, Type="String", Overwrite=True)
    first = _revisions(aws, "novaact")
    puts: list[str] = []
    ssm = HookedSsm(aws.ssm, before_put=lambda kw: puts.append(kw["Name"]))
    assert _push(workers.Aws(ssm=ssm, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest]),
                 now=NOW + timedelta(hours=1)) == _push_ok("login", digest, 2, out=_skipped("login", 2))
    stored = aws.ssm.get_parameter(Name=path)["Parameter"]["Value"]
    assert (puts, stored, _revisions(aws, "novaact"), _tags(aws, _novaact_revision(2))) == (
        [], raw, first,
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": digest, "gherkai:template": templates["novaact"]})


def _register_unmapped(aws, templates, *, digest: str, variant: str = "login", version: str = VERSION,
                       engine: str = "novaact") -> str:
    """按血缘 tags 注册一个不写进映射的 revision（中断在注册与写映射之间留下的那种）。"""
    repo_uri = f"{REGISTRY}/{PREFIX}{engine}-worker"
    return workers._register_revision(aws.ecs, template_arn=templates[engine], engine=engine,
                                      image_ref=f"{repo_uri}@{digest}", digest=digest, variant=variant, version=version,
                                      target=_target(), provider=PROVIDER)


def _failing_mapping_put(aws, *, times: int = 1) -> HookedSsm:
    """写 `worker-variant/*` 映射的前 `times` 次抛错（模拟中断在注册与写映射之间）。"""
    left = {"n": times}

    def before_put(kw):
        if "/worker-variant/" in kw["Name"] and left["n"] > 0:
            left["n"] -= 1
            raise RuntimeError("模拟中断：写映射之前进程被结束")

    return HookedSsm(aws.ssm, before_put=before_put)


def _fail_default_pointer(kw):
    if kw["Name"] == names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY):
        raise RuntimeError("模拟失败：写默认指针被拒")


def _failing_default_pointer_put(aws) -> HookedSsm:
    """写默认指针一律抛错：`push-worker --set-default` 在写映射之后、末尾的清理之前失败返回。"""
    return HookedSsm(aws.ssm, before_put=_fail_default_pointer)


def test_interrupted_push_registers_a_new_revision_when_executed_again(aws):
    """中断在注册与写映射之间，重新执行时新注册一个写进映射、不沿用上次注册的那个（ADR 0038 步 5，被拒方案「孤儿复用」）：
    上次那个从未进入映射，留给清理在静默期之后回收。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "e" * 64
    broken = workers.Aws(ssm=_failing_mapping_put(aws), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb)
    assert _push(broken, FakeContainer(digests=[digest])) == Exit(2, "", _aws_call_failed("模拟中断：写映射之前进程被结束"))
    # 上次注册、没有写进映射的是第 2 个 revision，ACTIVE 的里只有它带这个 variant 的血缘 tags（第 1 个是模板，不带 tag）；重新执行注册
    # 第 3 个、写进映射，第 2 个仍在
    assert (_revisions(aws, "novaact"), _tags(aws, _novaact_revision(1)), _tags(aws, _novaact_revision(2))) == (
        [_novaact_revision(1), _novaact_revision(2)], {},
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": digest, "gherkai:template": templates["novaact"]})
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 3)
    assert (_mapping(aws, "novaact", "login"), _revisions(aws, "novaact")) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=digest),
        [_novaact_revision(1), _novaact_revision(2), _novaact_revision(3)])


@pytest.mark.parametrize("history", ["never_tagged", "tag_removed"])
def test_an_unmapped_revision_is_never_written_into_a_mapping(aws, history):
    """不在映射里、与本次（模板，digest，variant，版本）全同的 revision——从没带过 `gherkai:retired-at`，或带过、又被清理摘掉——
    推送都不把它写进映射：一个 revision 进入映射只有发起注册的那条命令一条路（ADR 0038「候选与静默期起点」段）。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "f" * 64
    left = _register_unmapped(aws, templates, digest=digest)
    if history == "tag_removed":
        _retire_now(aws, left, NOW - timedelta(hours=2))
        aws.ecs.untag_resource(resourceArn=left, tagKeys=[names.TAG_RETIRED_AT])
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 3)
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == _novaact_revision(3) != left


def test_same_digest_under_another_variant_gets_its_own_revision(aws):
    """同 digest 的另一个 variant 注册自己的 revision、不写进 base 的那个（真账户上遇到过跨 variant 共用：base 换 digest
    重推后共用的 revision 被回收，另一 variant 的映射悬空）。每个新注册的 revision 只被发起注册的那条映射引用。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "a" * 64
    assert _push(aws, FakeContainer(digests=[digest]), variant="base") == _push_ok("base", digest, 2)
    assert _push(aws, FakeContainer(digests=[digest]), variant="login") == _push_ok("login", digest, 3)
    assert (_mapping(aws, "novaact", "base"), _mapping(aws, "novaact", "login")) == (
        _record("novaact", revision=_novaact_revision(2), template=templates["novaact"], digest=digest),
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=digest))


def test_push_target_and_record_do_not_depend_on_the_release_version(aws):
    """ECR 里的 tag 即 variant 名、对应关系记录的键只由（引擎，variant）构成，都不带执行推送的 gherkai 的发行版本（ADR 0038
    「概念模型」节；被拒方案「variant 名、ECR 里的 tag 或记录键带发行版本」）：不同发行版本推同一个 variant 写的是同一条
    记录，同一份镜像（同模板、同 digest）走跳过注册的分支。发行版本只作事实记进血缘 tag：跳过注册时那个 revision 的血缘 tags 仍是第一次
    推送记下的，不换成这次的发行版本。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "5" * 64
    dev = "1.4.0.post3.dev0+28c1684"      # 带本地段与 dev 段：拼不进 docker tag 的那种发行版本
    first = FakeContainer(digests=[digest])
    assert _push(aws, first, version=dev) == _push_ok("login", digest, 2)
    target = f"{REGISTRY}/{PREFIX}novaact-worker:login"
    steps = [("probe",), ("tag", "acme:img", target), ("inspect", target), ("login", REGISTRY, "AWS"), ("push", target)]
    record = _record("novaact", revision=_novaact_revision(2), template=templates["novaact"], digest=digest)
    lineage = {"gherkai:variant": "login", "gherkai:version": dev, "gherkai:digest": digest, "gherkai:template": templates["novaact"]}
    assert (first.calls, _mapping(aws, "novaact", "login"), _tags(aws, _novaact_revision(2))) == (steps, record, lineage)
    before = _revisions(aws, "novaact")

    second = FakeContainer(digests=[digest])
    assert _push(aws, second, version=VERSION) == _push_ok("login", digest, 2, out=_skipped("login", 2))
    assert (second.calls, _revisions(aws, "novaact"), _mapping(aws, "novaact", "login"), _tags(aws, _novaact_revision(2))) == (
        steps, before, record, lineage)


def test_repush_retires_the_replaced_revision_and_prints_digest_change(aws):
    """重推同名 variant（新 digest）：新 revision 上位、**旧的只打退休 tag、不删**，并在标准输出上写「原 digest → 新 digest」，那一行
    以引擎与 variant 开头。"""
    templates = seed_backend(aws)
    old_digest, new_digest = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    c = FakeContainer(digests=[old_digest, new_digest])
    assert _push(aws, c) == _push_ok("login", old_digest, 2)
    # 真 ECR 里 tag 会指向新 digest；moto 侧手工把「tag 原已存在」摆出来（push 前的 describe-images 那一问）。原 digest 是仓库为这份镜像
    # 给出的摘要，取自摆放时的应答；说明里写它的前 12 位十六进制
    in_ecr = _put_image_with_tag(aws, "login")
    assert _push(aws, c, now=NOW + timedelta(minutes=5)) == _push_ok("login", new_digest, 3, out=(
        f"novaact/login：tag login 原已存在，原 digest {in_ecr[:19]} → 新 digest sha256:{'2' * 12}（重推同名 variant 放行；运行中 run "
        "手里的旧 revision 按 digest 指着旧镜像层、不受影响）\n"))
    assert (_mapping(aws, "novaact", "login"), _tags(aws, _novaact_revision(2)), _revisions(aws, "novaact")) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=new_digest,
                pushed_at="2026-09-08T12:05:00+00:00"),
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": old_digest,
         "gherkai:template": templates["novaact"], "gherkai:retired-at": "2026-09-08T12:05:00+00:00"},
        # 退休不等于立刻删（运行中 run 的后续 job 还要用它起 task）
        [_novaact_revision(1), _novaact_revision(2), _novaact_revision(3)])


def test_skip_branch_requires_the_mapped_revision_to_be_active(aws):
    """二元组一致、映射所指的 revision 已注销：按映射缺失处理——新注册一个替换悬空的映射，已不是 ACTIVE 的旧 revision
    不打 `gherkai:retired-at`（ADR 0038 步 5 与「注册与回收的竞争」段其三）。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "d" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    dangling = _novaact_revision(2)
    aws.ecs.deregister_task_definition(taskDefinition=dangling)
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 3, err=(
        f"novaact/login：未能确认映射所指的 {PREFIX}novaact-worker:2 仍可用（可能已注销或已删除），重新注册一个\n"))
    assert (_mapping(aws, "novaact", "login"), _tags(aws, dangling)) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=digest),
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": digest, "gherkai:template": templates["novaact"]})


def test_skip_branch_removes_a_stale_retired_at_from_the_mapped_revision(aws):
    """跳过分支确认 ACTIVE 之后无条件摘一次 `gherkai:retired-at`：此前某次交错留下的 tag 不等到命令末尾的清理（ADR 0038 步 5）。"""
    seed_backend(aws)
    digest = "sha256:" + "d" * 64
    _push(aws, FakeContainer(digests=[digest]))
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    _retire_now(aws, arn, NOW - timedelta(minutes=10))
    # 写默认指针失败、命令在末尾的清理之前返回：摘除只能来自跳过分支本身
    assert _push(workers.Aws(ssm=_failing_default_pointer_put(aws), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=[digest]), set_default=True) == Exit(
        2, _skipped("login", 2), _aws_call_failed("模拟失败：写默认指针被拒"))
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


def _retired_at_not_removed(revision: str) -> str:
    """写映射的一方摘除在用 revision 上的退休时刻失败（`UntagResource` 抛出 Throttling）时标准错误上的那一句警告；`revision` 写成
    `<family>:<号>`。"""
    return (f"警告：未能去掉在用 revision {revision} 上的退休时刻（Throttling）。不影响本次结果，之后 push-worker 或 gherkai deploy "
            "末尾的清理会再去掉它。\n")


def test_failing_to_remove_retired_at_in_the_skip_branch_only_warns(aws):
    """重推同一个 digest 走跳过分支，确认映射所指的 revision 仍为 ACTIVE 之后摘除 `gherkai:retired-at` 失败只警告：推送照常以 0 结束，
    跳过注册的那一行与推送成功的那一块在标准输出上，警告与提交时怎样选用它的那一句在标准错误上（ADR 0041 决策三：警告是诊断）。从命令行
    入口执行，整份出口比对。前缀调用时现读。"""
    seed_backend(aws)
    digest = "sha256:" + "d" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    ecs = HookedEcs(aws.ecs, untag_error=RuntimeError("Throttling"))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest])) == _push_ok(
        "login", digest, 2, out=_skipped("login", 2), err=_retired_at_not_removed(f"{PREFIX}novaact-worker:2"))


def _deny_describe_of(arn: str, code: str = "ClientException"):
    """`on_describe` 钩子：描述 `arn` 一律抛 `code`（ECS 对权限问题也可能回 `ClientException`）。"""
    def deny(kw, n):
        if kw["taskDefinition"] == arn:
            raise _client_error(code)
    return deny


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException"])
def test_skip_branch_read_failure_other_than_client_exception_fails_the_command_without_listing(aws, code):
    """跳过判据按错误码给读失败分流：读映射所指 revision 时报访问被拒或限流，错误含义明确，原样抛出、命令失败，
    不发列举请求、不新注册（与提交侧 preflight 同一判据）。"""
    seed_backend(aws)
    digest = "sha256:" + "d" * 64
    _push(aws, FakeContainer(digests=[digest]))
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    before = _revisions(aws, "novaact")
    ecs = HookedEcs(aws.ecs, on_describe=_deny_describe_of(arn, code))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest])) == Exit(
        2, "", _aws_call_failed(str(_client_error(code))))
    assert ecs.listed == [] and ecs.registered == []
    assert _revisions(aws, "novaact") == before


def test_skip_branch_client_exception_on_a_revision_still_listed_as_active_fails_the_command(aws):
    """描述映射所指的 revision 报 `ClientException`，但它仍在 family 的 ACTIVE revision 里：描述失败另有原因（如权限），
    列举核对之后原错误原样抛出、命令失败，不当成已删除去新注册、替换映射（ADR 0038「缺失的判定口径」）。"""
    seed_backend(aws)
    digest = "sha256:" + "d" * 64
    _push(aws, FakeContainer(digests=[digest]))
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    before = _revisions(aws, "novaact")
    ecs = HookedEcs(aws.ecs, on_describe=_deny_describe_of(arn))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest])) == Exit(
        2, "", _aws_call_failed(str(_client_error("ClientException"))))
    assert len(ecs.listed) == 1 and ecs.registered == []
    assert _revisions(aws, "novaact") == before and _mapping(aws, "novaact", "login").value["revision_arn"] == arn


def test_skip_branch_fails_the_command_when_listing_cannot_confirm_the_revision_is_gone(aws):
    """描述报 `ClientException`、列举 ACTIVE revision 被拒：无从核对它是否仍被列出，列举的错误抛出、命令失败，不新注册。"""
    seed_backend(aws)
    digest = "sha256:" + "d" * 64
    _push(aws, FakeContainer(digests=[digest]))
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    before = _revisions(aws, "novaact")
    ecs = HookedEcs(aws.ecs, on_describe=_deny_describe_of(arn), list_error=_client_error("AccessDeniedException"))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest])) == Exit(
        2, "", _aws_call_failed(str(_client_error("AccessDeniedException"))))
    assert ecs.registered == [] and _revisions(aws, "novaact") == before


class _Deleted:
    """摆出「revision 已被删除」：注销它（于是列举 ACTIVE revision 不再有它），并让经 `hook` 的描述报 `ClientException`
    （moto 对已删除的 revision 的形态；真实账户的一次观察中，发起删除后仍能描述该 revision、返回状态为 `DELETE_IN_PROGRESS`，这里摆出的是列举这一支，见 ADR 0038 实测项 11）。

    不调 moto 的 `DeleteTaskDefinitions`：moto 删掉 family 里编号最大的 revision 之后，下一次注册会重用这个编号、
    得到同一个 ARN，真实 ECS 不重用编号。
    """

    def __init__(self, aws):
        self._aws = aws
        self.arns: set[str] = set()

    def delete(self, arn: str) -> None:
        self._aws.ecs.deregister_task_definition(taskDefinition=arn)
        self.arns.add(arn)

    def hook(self, kw, n):
        if kw["taskDefinition"] in self.arns:
            raise _client_error("ClientException")


def test_skip_branch_treats_a_deleted_revision_as_a_missing_mapping(aws):
    """二元组一致、映射所指的 revision 已被删除（描述报 `ClientException`，本次 ACTIVE 列举未发现它）：按映射缺失
    处理，新注册一个替换映射，不给已删除的那个打 tag。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "d" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    gone = _novaact_revision(2)
    deleted = _Deleted(aws)
    deleted.delete(gone)
    ecs = HookedEcs(aws.ecs, on_describe=deleted.hook)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(digests=[digest])) == _push_ok(
        "login", digest, 3, err=f"novaact/login：未能确认映射所指的 {PREFIX}novaact-worker:2 仍可用（可能已注销或已删除），重新注册一个\n")
    assert (_mapping(aws, "novaact", "login"), ecs.registered, ecs.tagged) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=digest),
        [_novaact_revision(3)], [])


def test_digest_change_does_not_tag_a_replaced_revision_that_is_no_longer_active(aws):
    """改 digest 重推、映射所指的旧 revision 已注销：替换映射之后不对它发打标请求（已不是 ACTIVE 的不打，ADR 0038
    「注册与回收的竞争」段其三），也不打印打标失败的警告。"""
    templates = seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "1" * 64])) == _push_ok("login", "sha256:" + "1" * 64, 2)
    aws.ecs.deregister_task_definition(taskDefinition=_novaact_revision(2))
    ecs = HookedEcs(aws.ecs)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=["sha256:" + "2" * 64])) == _push_ok("login", "sha256:" + "2" * 64, 3)
    assert (_mapping(aws, "novaact", "login"), ecs.tagged) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest="sha256:" + "2" * 64), [])


def _tag_on_register(aws, *, times: int):
    """新注册的前 `times` 个 revision 在注册之后、再读之前被打上 `gherkai:retired-at`（模拟恰有一趟清理给它补打）。"""
    def on_register(arn, n):
        if n <= times:
            _retire_now(aws, arn, NOW)
    return on_register


def test_reread_before_writing_the_mapping_registers_again_once(aws):
    """注册之后、写映射之前再读一次：带着 `gherkai:retired-at` 的不写进映射，重新注册一个，写进映射的是不带 tag 的那个
    （ADR 0038 步 6）。"""
    seed_backend(aws)
    ecs = HookedEcs(aws.ecs, on_register=_tag_on_register(aws, times=1))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok("login", FIRST_DIGEST, 3)
    first, second = ecs.registered
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == second
    assert names.TAG_RETIRED_AT in _tags(aws, first) and names.TAG_RETIRED_AT not in _tags(aws, second)


def test_reread_failing_twice_fails_the_command_without_touching_the_mapping(aws):
    """第二次注册的再读仍不满足：命令失败并提示重新执行，映射不改动。"""
    seed_backend(aws)
    old_digest = "sha256:" + "1" * 64
    _push(aws, FakeContainer(digests=[old_digest]))
    before = _mapping(aws, "novaact", "login").value
    ecs = HookedEcs(aws.ecs, on_register=_tag_on_register(aws, times=2))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=["sha256:" + "2" * 64])) == Exit(2, "", _REREAD_GAVE_UP)
    assert len(ecs.registered) == 2
    assert _mapping(aws, "novaact", "login") == before


def _ecs_deleting_on_register(aws, *, times: int) -> HookedEcs:
    """新注册的前 `times` 个 revision 在注册之后、再读之前被删除（模拟一趟清理已把它回收）。"""
    deleted = _Deleted(aws)

    def on_register(arn, n):
        if n <= times:
            deleted.delete(arn)

    return HookedEcs(aws.ecs, on_register=on_register, on_describe=deleted.hook)


def test_reread_finding_the_new_revision_deleted_registers_again(aws):
    """写映射之前的再读发现刚注册的 revision 已被删除：与带着 tag、已不是 ACTIVE 一样重新注册一个，写进映射的是第二个
    （ADR 0038 步 6），不让命令以读取错误结束。"""
    seed_backend(aws)
    ecs = _ecs_deleting_on_register(aws, times=1)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok("login", FIRST_DIGEST, 3)
    first, second = ecs.registered
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == second
    assert first not in _revisions(aws, "novaact")


def test_reread_finding_both_new_revisions_deleted_fails_the_command(aws):
    """连续两次注册的 revision 在再读时都已被删除：命令失败并提示重新执行，映射不改动。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]))
    before = _mapping(aws, "novaact", "login").value
    ecs = _ecs_deleting_on_register(aws, times=2)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=["sha256:" + "2" * 64])) == Exit(2, "", _REREAD_GAVE_UP)
    assert len(ecs.registered) == 2
    assert _mapping(aws, "novaact", "login") == before


class _UnlistedEcs(HookedEcs):
    """摆出「刚注册的 revision 尚未在查询结果中可见」：新注册的前 `times` 个 revision 实际为 ACTIVE，但经本壳的描述报
    `ClientException`，列举 ACTIVE revision 的结果里也没有它。直接经 moto 读取仍看得到它的真实状态。"""

    def __init__(self, inner, *, times: int):
        self.hidden: set[str] = set()

        def hide(arn, n):
            if n <= times:
                self.hidden.add(arn)

        def deny(kw, n):
            if kw["taskDefinition"] in self.hidden:
                raise _client_error("ClientException")

        super().__init__(inner, on_register=hide, on_describe=deny)

    def list_task_definitions(self, **kw):
        resp = super().list_task_definitions(**kw)
        return {**resp, "taskDefinitionArns": [a for a in resp["taskDefinitionArns"] if a not in self.hidden]}


def test_reread_not_yet_listing_the_new_revision_registers_a_second_one(aws):
    """再读时刚注册的 revision 描述报 `ClientException`、ACTIVE 列举暂时还没有它：按本次未确认可用处理，再注册一个并把
    第二个写进映射。第一个实际仍为 ACTIVE（未列出不证明它已被注销或删除），只是多出一条从未被映射引用的 revision。"""
    seed_backend(aws)
    ecs = _UnlistedEcs(aws.ecs, times=1)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok("login", FIRST_DIGEST, 3)
    first, second = ecs.registered
    assert first != second and _mapping(aws, "novaact", "login").value["revision_arn"] == second
    assert {first, second} <= set(_revisions(aws, "novaact"))


def test_reread_not_yet_listing_either_new_revision_fails_the_command(aws):
    """连续两次再读都未在 ACTIVE 列举里发现刚注册的 revision：命令失败、映射不改动，提示说明它可能尚未可见、请稍后重新
    执行；两个 revision 实际都仍为 ACTIVE。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]))
    before = _mapping(aws, "novaact", "login").value
    ecs = _UnlistedEcs(aws.ecs, times=2)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=["sha256:" + "2" * 64])) == Exit(2, "", _REREAD_GAVE_UP)
    assert len(ecs.registered) == 2
    assert _mapping(aws, "novaact", "login") == before
    assert set(ecs.registered) <= set(_revisions(aws, "novaact"))


def test_new_revision_reclaimed_by_real_cleanup_passes_before_the_reread_is_registered_again(aws):
    """两趟真实的清理 pass 在注册与再读之间回收刚注册的 revision：第一趟按孤儿补打 `gherkai:retired-at`，时钟推进过静默期
    之后第二趟注销并删除它；推送继续时再读未在 ACTIVE 列举里发现它，重新注册一个并写进映射。

    moto 删掉 family 里编号最大的 revision 之后，下一次注册重用这个编号、得到同一个 ARN（真实 ECS 不重用编号），所以这里
    按注册次数与映射所指 revision 的状态断言，不比较两次注册的 ARN。"""
    seed_backend(aws)
    t = [NOW]
    clock = lambda: t[0]  # noqa: E731
    cleaner = HookedEcs(aws.ecs, registered_at=NOW - timedelta(minutes=10))
    passes: list[workers.CleanupOutcome] = []

    def reclaim(arn, n):
        if n != 1:
            return
        passes.append(_cleanup(aws, clock, ecs=cleaner)[0])
        assert names.TAG_RETIRED_AT in _tags(aws, arn)
        t[0] += workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1)
        passes.append(_cleanup(aws, clock, ecs=cleaner)[0])
        assert arn in passes[-1].deleted

    ecs = HookedEcs(aws.ecs, on_register=reclaim)
    # 第二次注册的编号与被回收的那个相同（moto 重用编号，见上）
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(), clock=clock) == _push_ok(
        "login", FIRST_DIGEST, 2)
    assert len(passes) == 2 and len(ecs.registered) == 2
    mapped = _mapping(aws, "novaact", "login").value["revision_arn"]
    assert mapped == ecs.registered[1] and mapped in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, mapped)


def test_writing_the_mapping_is_followed_by_removing_retired_at_from_the_new_revision(aws):
    """写映射成功之后立即对写进映射的 revision 无条件摘除 `gherkai:retired-at`：再读之后、写映射之前被补打的 tag
    不留在在用的 revision 上（ADR 0038 步 7 与「打 tag 与写映射的交错」段）。"""
    seed_backend(aws)

    def tag_just_before_write(kw):
        if "/worker-variant/" in kw["Name"]:
            _retire_now(aws, json.loads(kw["Value"])["revision_arn"], NOW)

    def before_put(kw):
        tag_just_before_write(kw)
        _fail_default_pointer(kw)

    # 写默认指针失败、命令在末尾的清理之前返回：摘除只能来自写映射之后的那一步
    ssm = HookedSsm(aws.ssm, before_put=before_put)
    assert _push(workers.Aws(ssm=ssm, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(), set_default=True) == Exit(
        2, "", _aws_call_failed("模拟失败：写默认指针被拒"))
    assert names.TAG_RETIRED_AT not in _tags(aws, _mapping(aws, "novaact", "login").value["revision_arn"])


def test_failing_to_remove_retired_at_after_writing_the_mapping_only_warns(aws):
    """写映射之后摘除新 revision 上的 `gherkai:retired-at` 失败只警告：推送照常以 0 结束，警告在标准错误上、点名 revision 与原错误。"""
    seed_backend(aws)
    ecs = HookedEcs(aws.ecs, untag_error=RuntimeError("Throttling"))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok(
        "login", FIRST_DIGEST, 2, err=(f"警告：未能去掉在用 revision {PREFIX}novaact-worker:2 上的退休时刻（Throttling）。不影响本次结果，"
                                       "之后 push-worker 或 gherkai deploy 末尾的清理会再去掉它。\n"))


def test_failing_to_record_the_retirement_of_the_replaced_revision_only_warns(aws):
    """重推同名 variant（新 digest）时给被替换的旧 revision 记录退休时刻失败只警告：推送照常以 0 结束，推上去的镜像照旧在标准输出上，
    警告在标准错误上、点名旧 revision 与原错误（ADR 0038 步 8；ADR 0041 决策三：警告是诊断）。整份出口比对。"""
    seed_backend(aws)
    new_digest = "sha256:" + "2" * 64
    c = FakeContainer(digests=[FIRST_DIGEST, new_digest])
    assert _push(aws, c) == _push_ok("login", FIRST_DIGEST, 2)
    ecs = HookedEcs(aws.ecs, tag_error=RuntimeError("Throttling"))
    old = _novaact_revision(2)
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), c, now=NOW + timedelta(minutes=5)) == _push_ok(
        "login", new_digest, 3, err=(f"警告：给被替换的旧 revision 记录退休时刻失败（{old}）：Throttling\n"
                                     "     不影响本次结果：它已不在映射里，之后的清理会补记退休时刻，满 1 小时后回收。\n"))
    assert names.TAG_RETIRED_AT not in _tags(aws, old)


def test_retired_at_of_the_replaced_revision_is_read_after_the_mapping_write(aws):
    """替换的一步打的值不早于写映射成功的时刻（ADR 0038「时钟（实装要求）」段）：时钟在命令开始之后、写映射之前已走了很久，
    值取的是写映射之后的那一刻，不是命令开始时、也不是推送时间。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]))
    old = _mapping(aws, "novaact", "login").value["revision_arn"]
    clock = Clock()
    written: list[datetime] = []

    def before_put(kw):
        if "/worker-variant/" in kw["Name"]:
            clock.jump(timedelta(hours=3))      # 写映射这一步之前过了很久

    def after_put(kw):
        if "/worker-variant/" in kw["Name"]:
            written.append(clock.peek())

    assert _push(workers.Aws(ssm=HookedSsm(aws.ssm, before_put=before_put, after_put=after_put),
                             ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb),
                 FakeContainer(digests=["sha256:" + "2" * 64]), clock=clock) == _push_ok("login", "sha256:" + "2" * 64, 3)
    assert workers._parse_ts(_tags(aws, old)[names.TAG_RETIRED_AT]) >= written[0]


def test_set_default_writes_pointer_and_warns_about_the_other_engine(aws):
    """`--set-default`：写指针；没有读到该 variant 在**另一个引擎**上的有效登记 → **警告不拦**（单引擎团队不必凭空推
    另一引擎），说明只陈述读到的（ADR 0038 步 7）。"""
    seed_backend(aws)
    got = _push(aws, FakeContainer(), set_default=True)
    assert aws.ssm.get_parameter(Name=names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY)
                                 )["Parameter"]["Value"] == "login"
    # 推送命令带前端交来的 provider 名与这条 push-worker 的定位的一段；照抄之后解析出的子命令与各选项由
    # cli/tests/test_copyable_deploy_commands.py 核。推送给的那个引擎（novaact）不比、不警告。revision 是写进对应关系记录的那一个。
    # 默认指针设成了什么是结果、在标准输出上；警告在标准错误上
    assert got == Exit(0, ("默认指针已设为 login（提交时不给 --worker-variant 即用它）\n"
                           "\n"
                           "✓ novaact / variant login\n"
                           "  tag       login\n"
                           f"  digest    sha256:{'0' * 63}1\n"
                           f"  revision  {_mapping(aws, 'novaact', 'login').value['revision_arn']}\n"),
                       (_not_on_the_other_engine("login", "midscene") + "提交时用 --worker-variant login\n"))


@pytest.mark.parametrize("denied", [False, True], ids=["record-missing", "read-denied"])
def test_set_default_has_written_the_pointer_by_the_time_it_reads_the_other_engines_record(aws, denied):
    """`--set-default` 先写默认指针、再读另一个引擎的记录（ADR 0038 步 7）：读那条记录的时刻，指针已经是这次推送的 variant。
    两步的先后在读被拒时看得出结果：命令以退出码 2 结束，指针留在新值上，下一次不给 variant 的提交从它解析。"""
    from botocore.exceptions import ClientError

    seed_backend(aws)
    pointer = names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY)
    aws.ssm.put_parameter(Name=pointer, Value="base", Type="String", Overwrite=True)
    other = names.ssm_path(PREFIX, names.worker_variant_key("midscene", "login"))
    pointer_at_read = []

    class Ssm:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def get_parameter(self, **kw):
            if kw["Name"] == other:
                pointer_at_read.append(self._inner.get_parameter(Name=pointer)["Parameter"]["Value"])
                if denied:
                    raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetParameter")
            return self._inner.get_parameter(**kw)

    got = _push(workers.Aws(ssm=Ssm(aws.ssm), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer(), set_default=True)
    pointer_set = "默认指针已设为 login（提交时不给 --worker-variant 即用它）\n"
    assert got == (Exit(2, pointer_set, _aws_call_failed(
        "An error occurred (AccessDeniedException) when calling the GetParameter operation: denied")) if denied else
        _push_ok("login", FIRST_DIGEST, 2, out=pointer_set, err=_not_on_the_other_engine("login", "midscene")))
    assert pointer_at_read == ["login"]
    assert aws.ssm.get_parameter(Name=pointer)["Parameter"]["Value"] == "login"


def test_set_default_no_warning_once_both_engines_have_it(aws):
    """另一个引擎上已有这个 variant 的有效登记：`--set-default` 写下默认指针，不警告。这个前缀之下的参数整份比：两条对应关系记录与默认
    指针都写下了，没有别的写。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "0" * 63 + "1"   # 每个替身推送的第一份摘要
    assert _push(aws, FakeContainer(), engine="midscene") == _push_ok("login", digest, 2, engine="midscene")
    assert _push(aws, FakeContainer(), engine="novaact", set_default=True) == _push_ok(
        "login", digest, 2, out="默认指针已设为 login（提交时不给 --worker-variant 即用它）\n")
    assert _stored(aws) == {
        **_seeded(templates),
        f"/{PREFIX}backend/worker-variant/midscene/login": json.dumps(_record(
            "midscene", revision=f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}midscene-worker:2",
            template=templates["midscene"], digest=digest)),
        f"/{PREFIX}backend/worker-variant/novaact/login": json.dumps(_record(
            "novaact", revision=_novaact_revision(2), template=templates["novaact"], digest=digest)),
        f"/{PREFIX}backend/worker-default": "login",
    }


def test_set_default_reads_the_other_engines_record_and_warns_when_it_is_unreadable(aws):
    """有效登记只看记录本身：另一引擎上这个 variant 的记录在、却读不懂（不是 JSON）→ 同样警告；读的是不带发行版本的
    `worker-variant/<另一引擎>/<variant>` 那一条。"""
    seed_backend(aws)
    other = names.ssm_path(PREFIX, names.worker_variant_key("midscene", "login"))
    aws.ssm.put_parameter(Name=other, Value="{ 这不是 JSON", Type="String")
    pointer_set = "默认指针已设为 login（提交时不给 --worker-variant 即用它）\n"
    assert _push(aws, FakeContainer(), set_default=True) == _push_ok(
        "login", FIRST_DIGEST, 2, out=pointer_set, err=_not_on_the_other_engine("login", "midscene"))
    # 这次另一引擎是 novaact，记录读得懂：不警告
    assert _push(aws, FakeContainer(), engine="midscene", set_default=True) == _push_ok(
        "login", FIRST_DIGEST, 2, engine="midscene", out=pointer_set)


def test_missing_template_points_at_gherkai_deploy(aws):
    """模板参数由 **stack 资源**写（随 cdk 事务）——缺它就是「这个 prefix 还没部署」，提示指向 `gherkai deploy`。"""
    seed_backend(aws)
    aws.ssm.delete_parameter(Name=names.ssm_path(PREFIX, names.worker_template_key("novaact")))
    assert _push(aws, FakeContainer()) == Exit(2, "", (
        f"读不到 novaact 的 worker task-def 模板（SSM /{PREFIX}backend/worker-template/novaact）：这个参数由 stack 随 `gherkai deploy` "
        "的 cdk 事务写入。\n"
        f"出路：先运行 `gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …`（本 prefix 的后端可能还没部署，"
        "或上次部署用的 CLI 版本还没有 worker 镜像机制）。\n"))


_TAG_FORM = "variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 `-`，总长不超过 128 个字符。"


@pytest.mark.parametrize("variant, profile, expected", [
    # 保留名 latest，profile 指向不存在的名字：报的是变体名，不是连不上 AWS
    ("latest", "ghost", Exit(2, "", "`latest` 是保留名，不能用作 variant 名，请换一个名字。\n")),
    # 不合 tag 字符集的名字，profile 也不给
    ("-bad", None, Exit(2, "", f"variant 名不合法：'-bad'。{_TAG_FORM}\n")),
    ("v" * 129, None, Exit(2, "", f"variant 名不合法：{'v' * 129!r}。{_TAG_FORM}\n")),
    # 对照：变体名合法而 profile 不存在，仍是连不上 AWS 那一句
    ("login", "ghost", Exit(2, "", "连不上 AWS：The config profile (ghost) could not be found\n需要可用的凭证与 region（--region / AWS_REGION / "
                                    "--profile）。\n")),
], ids=["latest-with-a-missing-profile", "bad-without-region", "too-long-without-region", "valid-name-with-a-missing-profile"])
def test_push_worker_checks_the_variant_name_before_resolving_its_target(variant, profile, expected, monkeypatch, tmp_path):
    """`gherkai deploy push-worker` 从命令行入口执行，不给 region（环境变量里也没有）：变体名是不读 AWS 的入参校验，排在选容器引擎、解析
    前缀 / region / profile 与建任何 AWS 句柄之前（ADR 0037 决策 7「次序」）。名字不合法时以那一句说明、退出码 2 结束，没有建 AWS 句柄与
    容器引擎、没有发请求，也没有读 AWS 的配置文件与凭证文件；对照的一格变体名合法、profile 不存在，解析 profile 时读了配置文件，报的是
    连不上 AWS。整份比退出码与两条流，以及建句柄、建容器引擎、发出的请求与打开的文件的整份序列。"""
    from _exits import FileOp, file_ops

    for var in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(var)
    aws_dir = tmp_path / "aws"
    aws_dir.mkdir()
    (aws_dir / "config").write_text("[default]\noutput = json\n", encoding="utf-8")
    (aws_dir / "credentials").write_text("", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_dir / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(aws_dir / "credentials"))
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, container=FakeContainer())
    with mock_aws(), file_ops(aws_dir) as opens:
        requests = aws_requests(monkeypatch)
        got = rig.run(["deploy", "push-worker", "acme:img", "--engine", "novaact", f"--variant={variant}", "--prefix", PREFIX,
                               *(["--profile", profile] if profile is not None else [])])
        seen = list(requests)
    read = [FileOp("open", "config", "O_RDONLY"), FileOp("open", "credentials", "O_RDONLY")] if variant == "login" else []
    assert (got, rig.aws_built, rig.engines_built, seen, opens) == (expected, [], ["docker"] if variant == "login" else [], [], read)


# 模板参数里不能当作 novaact 模板的几种值：只含空白、带首尾空白、末尾换行、另一个引擎的模板、本 family 不带编号的 ARN
# （描述请求按 family 解析成它最新的 revision，那可能是某个 variant 的）
BAD_TEMPLATE_KINDS = ("blank", "padded", "newline", "other_engine", "no_revision")


def _put_bad_template(aws, templates, kind: str) -> tuple[str, str]:
    """把 novaact 的模板参数改成 `kind` 那种值 → (参数路径, 写下的值)。"""
    tpl = templates["novaact"]
    value = {"blank": "   ", "padded": f" {tpl} ", "newline": f"{tpl}\n", "other_engine": templates["midscene"],
             "no_revision": tpl.rsplit(":", 1)[0]}[kind]
    path = names.ssm_worker_template_path(PREFIX, "novaact")
    aws.ssm.put_parameter(Name=path, Value=value, Type="String", Overwrite=True)
    return path, value


def _bad_template_said(path: str, value: str) -> str:
    """novaact 的模板参数不合形态时那一句的样例：点名参数路径、回显读到的原值，陈述应有的形态（本后端前缀下这个引擎的 family 与修订
    ARN 的写法），出路只说把参数改回去（stack 没有变化时重新部署不一定改写这个参数，不把它写成出路）。"""
    family = f"{PREFIX}novaact-worker"
    return (f"novaact 的 worker task-def 模板参数（SSM {path}）读到的值不是这个引擎的 worker 模板：{value!r}，"
            f"应是 family {family} 的 task-def revision ARN（形如 arn:aws:ecs:<区域>:<账号>:task-definition/{family}:<编号>）。\n"
            "这个参数由 stack 随 `gherkai deploy` 的 cdk 事务写入，通常是被手工改过。"
            "出路：把它改回 stack 写入的那个 revision ARN 之后重新执行。")


@pytest.mark.parametrize("kind", BAD_TEMPLATE_KINDS)
def test_push_rejects_a_template_parameter_that_is_not_this_engines_revision_before_inspecting(aws, kind):
    """模板参数读到的原值整串核：须是这个引擎 family 的 task-def revision ARN。不是 → 退出码 2，说明点名参数路径与读到的值、
    陈述应有的形态（本引擎的 family 与修订 ARN 的写法），请把它改回 stack 写入的值；容器引擎只做过探活，没有 inspect、打 tag
    与推送，ECR、ECS 一次都没调用，也没有写对应关系记录。"""
    templates = seed_backend(aws)
    path, value = _put_bad_template(aws, templates, kind)
    c = FakeContainer()
    spies = workers.Aws(ssm=aws.ssm, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=Spy(aws.ddb))
    # 整份输出逐字比：只比出路那一句或逐个要素，照不出插在前面各句之间的另一条出路
    assert _push(spies, c) == Exit(2, "", _bad_template_said(path, value) + "\n")
    assert c.calls == [("probe",)]
    assert (spies.ecs.calls, spies.ecr.calls, spies.ddb.calls) == ([], [], [])
    # 参数只有布置下的那些：novaact 的模板参数是写进去的那个不合形态的值，没有写对应关系记录
    assert _stored(aws) == {**_seeded(templates), path: value}


@pytest.mark.parametrize("kind", BAD_TEMPLATE_KINDS)
def test_base_sync_and_rederive_judge_the_template_parameter_as_push_does(aws, kind):
    """基础镜像同步与重派生经同一个函数取模板：同一个值在 push-worker、基础镜像同步与重派生上判定相同、说明相同，都在 inspect、
    推送与任何 ECR、ECS 调用之前拒绝（基础镜像同步的 pull 在取模板之前）；已有的对应关系记录不变。"""
    templates = seed_backend(aws)
    assert _push(aws, FakeContainer()) == _push_ok("login", FIRST_DIGEST, 2)
    before = _mapping(aws, "novaact", "login").value
    path, value = _put_bad_template(aws, templates, kind)
    said = Raised(workers.WorkerCommandError, _bad_template_said(path, value))
    assert _push(aws, FakeContainer()) == Exit(2, "", _bad_template_said(path, value) + "\n")
    spies = workers.Aws(ssm=aws.ssm, ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=Spy(aws.ddb))
    c = FakeContainer()
    (out, data), (err, diag) = _out(), _out()
    assert outcome(workers.sync_base, target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                   compared=_matching_compared(), container=c, aws=spies, clock=_at(NOW), out=out, err=err) == said
    # 先拉基础镜像、往诊断出口写出这一步的标题，取模板时拒绝
    base = f"ghcr.io/zhiyanliu/gherkai-worker-novaact:{VERSION}"
    assert (c.calls, data(), diag()) == ([("pull", base, "linux/amd64")], "", f"\n== 基础镜像同步 novaact：{base} ==")
    # 重派生在写出任何东西之前拒绝
    (out, data), (err, diag) = _out(), _out()
    assert outcome(workers.rederive_variants, target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=spies,
                   clock=_at(NOW), out=out, err=err) == said
    assert (data(), diag()) == ("", "")
    assert (spies.ecs.calls, spies.ecr.calls, spies.ddb.calls) == ([], [], [])
    assert _mapping(aws, "novaact", "login") == before


@pytest.mark.parametrize("kind", BAD_TEMPLATE_KINDS)
@pytest.mark.parametrize("version", [VERSION, "1.6.0.dev3"], ids=["release", "dev"])
def test_deploy_steps_do_not_promise_that_rerunning_fixes_a_bad_template_parameter(aws, kind, version):
    """部署四步在模板参数不合形态处结束时（纯发行版本在基础镜像同步，开发版本在重派生）：退出码 1，输出以取模板的那一句加
    收尾句结束。收尾句陈述 stack 已生效、排除原因后可以重新执行，不预告重新执行的结果：参数没有改回时再执行仍在同一处结束，整段
    输出里因此没有「幂等收敛」一类的话，与前一句「把它改回」不相抵（ADR 0038「四步的失败语义」）。"""
    templates = seed_backend(aws)
    # 先有一条对应关系记录，开发版本的重派生才会去取模板
    assert _push(aws, FakeContainer()) == _push_ok("login", FIRST_DIGEST, 2)
    path, value = _put_bad_template(aws, templates, kind)
    c = FakeContainer()
    got = _deploy_steps(version=version, container=c, aws=aws, clock=_at(NOW))
    # 整份输出逐字比：纯发行版本先拉 novaact 的基础镜像（标题在标准错误上）再取模板；开发版本跳过同步（标准错误上的警告里推 base 的
    # 命令）、初始化默认指针（结果在标准输出上），在重派生取模板处结束
    if version == VERSION:
        done, before = "", f"\n== 基础镜像同步 novaact：ghcr.io/zhiyanliu/gherkai-worker-novaact:{VERSION} ==\n"
    else:
        done = "默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）\n"
        before = (f"警告：CLI 版本 {version} 不是纯发行版（含 .dev/.post/本地段）——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
                  f"     dev 版要能运行：本地 build 一份镜像后 `gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} "
                  f"--region {REGION} <镜像> --engine <e> --variant base`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 "
                  "`--worker-variant base`，或推那个同名 variant）。\n")
    assert got == Exit(1, done, f"{_before_cdk(c, version)}{before}{_bad_template_said(path, value)}\n{_steps_unfinished_said()}\n")


def test_deploy_steps_end_with_the_same_closing_sentence_when_the_clients_cannot_be_built(aws, monkeypatch):
    """部署四步在建 AWS 客户端这一步就失败时（cdk 已成功，随后凭证或区域取不到）：退出码 1，输出是建连失败的那一句加同一句
    收尾句，同样不预告重新执行的结果。这个出口与三步里任一步抛出的那个出口各自输出收尾句，这里守的是建连这一个。"""
    def no_clients(*, region, profile):
        raise RuntimeError("You must specify a region.")

    monkeypatch.setattr(workers, "make_aws", no_clients)
    c = FakeContainer()
    assert _deploy_steps(version=VERSION, container=c, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}连不上 AWS：You must specify a region.\n需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n"
        f"{_steps_unfinished_said()}\n"))


class _RecordingSsm(ReadingSsm):
    """`ReadingSsm` 再记下写参数的调用，读与写都按先后记进共用的 `events`；`deny` 给出时，读数据版本参数抛它。"""

    def __init__(self, inner, events: list, *, deny: BaseException | None = None):
        super().__init__(inner)
        self.events, self.deny = events, deny

    def get_parameter(self, **kw):
        self.events.append(("read", kw["Name"]))
        if self.deny is not None and kw["Name"] == names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY):
            raise self.deny
        return super().get_parameter(**kw)

    def put_parameter(self, **kw):
        self.events.append(("put", kw["Name"]))
        return self._inner.put_parameter(**kw)


class _ProbeSeesReads(FakeContainer):
    """探活的那一刻记下此前已有的事件（核重读在探活之前已经发生）。"""

    def __init__(self, events: list, **kw):
        super().__init__(**kw)
        self.events = events

    def probe(self):
        self.events.append(("probe", tuple(self.events)))
        return super().probe()


def test_deploy_steps_reread_the_data_versions_after_connecting_and_before_probing(aws, monkeypatch):
    """cdk 之后的三步开头读一次数据版本参数（ADR 0037 决策 7「`deploy` 入口的检查」末条）：在建连之后、容器引擎探活之前；比得上即照常
    执行后三步，不另读版本戳（同一决策「版本戳另读」：比得上时不读）。探活那一刻，建连与这次读取都已发生。"""
    seed_backend(aws)
    events: list = []

    def connect(*, region, profile):
        events.append(("connect",))
        return workers.Aws(ssm=_RecordingSsm(aws.ssm, events), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb)

    monkeypatch.setattr(workers, "make_aws", connect)
    c = _ProbeSeesReads(events)
    assert _deploy_steps(version=VERSION, container=c, clock=_at(NOW)) == Exit(0, _FIRST_DEPLOY_DONE, _before_cdk(c) + _synced_titles())
    # 第一次探活是 deploy 在 cdk 之前的那一次（纯发行版本、第一次部署：只警告不拦），那时还没有建连；第二次是三步开头的那一次
    [(_, before_cdk), (_, seen)] = [e for e in events if e[0] == "probe"]
    dv_path = names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY)
    assert before_cdk == () and seen[:2] == (("probe", ()), ("connect",)) and ("read", dv_path) in seen
    assert events.count(("read", dv_path)) == 1
    assert ("read", names.ssm_path(PREFIX, names.BACKEND_VERSION_KEY)) not in events


def _mismatched_data_versions():
    return [
        pytest.param(json.dumps({**LOCAL_DV, names.RUN_RECORD_FORMAT_FIELD: LOCAL_DV[names.RUN_RECORD_FORMAT_FIELD] + 1}),
                     id="values-differ"),
        pytest.param(None, id="not-recorded"),
        pytest.param("not json", id="unreadable"),
    ]


@pytest.mark.parametrize("raw", _mismatched_data_versions())
def test_deploy_steps_stop_with_exit_1_and_do_nothing_when_the_reread_does_not_match(aws, raw):
    """重读到的数据版本与本次的不同（含没有记下与读不懂）：以退出码 1 结束，后三步与清理都不做——不探活、不拉取不推送、不写参数、
    不注册 revision、不读 runs 表。说明陈述 stack 已生效、比不上的号在两边的值与两边的发行版本、后三步都没有做，末尾加固定话，不给
    重新执行 gherkai deploy 的提示（「说明的要点」表「`deploy` 在 cdk 之后比不上」一行；值不同的那一句与样例逐字同构）。"""
    templates = seed_backend(aws, data_versions=None)
    dv_path = names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY)
    if raw is not None:
        aws.ssm.put_parameter(Name=dv_path, Value=raw, Type="String", Overwrite=True)
    events: list = []
    spied = workers.Aws(ssm=_RecordingSsm(aws.ssm, events), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=Spy(aws.ddb))
    c = FakeContainer()
    got = _deploy_steps(version=VERSION, container=c, aws=spied, clock=_at(NOW))
    # 容器引擎只有 deploy 在 cdk 之前的那一次探活（纯发行版本、第一次部署：只警告不拦），三步开头不探活
    assert c.calls == [("probe",)] and (spied.ecs.calls, spied.ecr.calls, spied.ddb.calls) == ([], [], [])
    assert events == [("read", dv_path), ("read", names.ssm_path(PREFIX, names.BACKEND_VERSION_KEY))]
    # 整份说明逐字比：比不上的号在两边的值、两边的发行版本、后三步都没有做与固定话，没有重新执行 gherkai deploy 的提示
    shown = f"/{PREFIX}backend/data-versions"
    compared = {
        None: (f"在区域 {REGION} 的 {shown} 读不到后端现在记下的数据版本：run 记录格式版本 后端未记下 · 本次 2；"
               "worker 协议版本 后端未记下 · 本次 2；云端后端接口版本 后端未记下 · 本次 1"),
        "not json": (f"后端现在记下的数据版本读不懂（{shown} 的内容：not json）：run 记录格式版本 后端读不懂 · 本次 2；"
                     "worker 协议版本 后端读不懂 · 本次 2；云端后端接口版本 后端读不懂 · 本次 1"),
    }.get(raw, "后端现在记下的数据版本与本次部署的不同：run 记录格式版本 后端 3 · 本次 2")
    assert got == Exit(1, "", (f"{_before_cdk(c)}本次部署的 stack 已生效，{compared}（后端记下的发行版本：{VERSION}，本次是 gherkai "
                               f"{VERSION}）。本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}\n"))
    # 参数只有布置下的那些：没有写默认指针，也没有写别的
    assert _stored(aws) == {f"/{PREFIX}backend/worker-template/novaact": templates["novaact"],
                            f"/{PREFIX}backend/worker-template/midscene": templates["midscene"],
                            f"/{PREFIX}backend/version": VERSION,
                            **({} if raw is None else {shown: raw})}


def test_deploy_steps_write_unknown_for_this_release_when_the_reread_does_not_match(aws):
    """这次部署取不到发行版本（前端交来 `names.UNKNOWN_RELEASE_VERSION`）而重读比不上：说明里本次一侧写「未知」，不显示这个字面量
    （ADR 0037 决策 7 总则 4）；退出码同样是 1。"""
    rf = names.RUN_RECORD_FORMAT_FIELD
    seed_backend(aws, data_versions={**LOCAL_DV, rf: LOCAL_DV[rf] + 1})
    c = FakeContainer()
    assert _deploy_steps(version=names.UNKNOWN_RELEASE_VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c, names.UNKNOWN_RELEASE_VERSION)}本次部署的 stack 已生效，后端现在记下的数据版本与本次部署的不同：run 记录格式版本 "
        f"后端 {LOCAL_DV[rf] + 1} · 本次 {LOCAL_DV[rf]}（后端记下的发行版本：{VERSION}，本次是 gherkai 未知）。本次没有同步基础镜像、"
        f"没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}\n"))


def test_deploy_steps_stop_with_exit_1_and_the_closing_sentence_when_the_reread_fails(aws):
    """重读本身失败（权限、凭证、网络）：以退出码 1 结束，后三步与清理都不做；说明点名参数、区域与原错误，接部署四步共用的收尾句
    （排除原因后可以重新执行，带这次部署的定位的一段，ADR 0038「四步的失败语义」），不说成比不上、不加固定话，也不另读版本戳。"""
    seed_backend(aws)
    events: list = []
    spied = workers.Aws(ssm=_RecordingSsm(aws.ssm, events, deny=_client_error("AccessDeniedException")),
                        ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=Spy(aws.ddb))
    c = FakeContainer()
    dv_path = names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY)
    assert _deploy_steps(version=VERSION, container=c, aws=spied, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}在区域 {REGION} 读取 {dv_path}（这个后端记下的数据版本）失败：{_client_error('AccessDeniedException')}。\n"
        f"{_steps_unfinished_said()}\n"))
    assert events == [("read", dv_path)]
    # 容器引擎只有 deploy 在 cdk 之前的那一次探活（纯发行版本、第一次部署：只警告不拦），三步开头不探活
    assert c.calls == [("probe",)] and (spied.ecs.calls, spied.ecr.calls, spied.ddb.calls) == ([], [], [])


# --------------------------------------------------------------------------- 清理 pass

def _retire_now(aws, arn, when: datetime):
    aws.ecs.tag_resource(resourceArn=arn, tags=[{"key": names.TAG_RETIRED_AT, "value": when.isoformat()}])


def _cleanup(aws, now, *, ecs=None, ssm=None, ddb=None, engines=names.ENGINES):
    """执行一趟清理 pass，返回（结果，（写到数据出口的文字，写到诊断出口的文字））：回收了哪些是结果，警告是诊断。"""
    (out, data), (err, diag) = _out(), _out()
    outcome = workers.cleanup_pass(prefix=PREFIX, engines=engines, ssm=ssm or aws.ssm, ecs=ecs or aws.ecs,
                                   ddb=ddb or aws.ddb, clock=now if callable(now) else _at(now), out=out, err=err)
    return outcome, (data(), diag())


def _reclaim_skipped(reason: str) -> str:
    """清理留下全部成熟候选时诊断出口上的那一句警告，`reason` 是没有通过的那一步（写出的字面量）。"""
    return (f"警告：{reason}，无法确认哪些旧的 worker revision 仍在使用，这次没有回收旧的 revision；"
            "下次 push-worker 或 gherkai deploy 会再试。")


def _changed_during_the_pass(revision: str, detail: str) -> str:
    """注销之前的最后核对发现候选有变化时诊断出口上的那一句警告；`revision` 写成 `<family>:<号>`。"""
    return f"警告：{revision} 在这次清理期间有变化（{detail}），这次不回收它；之后的清理会按届时的状态重新判断。"


def _unmapped_retired(aws, templates, *, retired_at: datetime, variant: str = "login",
                      digest: str = "sha256:" + "b" * 64) -> str:
    """一个已退休（`gherkai:retired-at` = `retired_at`）、不在任何映射里的 revision。"""
    arn = _register_unmapped(aws, templates, digest=digest, variant=variant)
    _retire_now(aws, arn, retired_at)
    return arn


def _put_state(aws, run_id: str, status: str, arns: list[str]):
    """一个 run 的 STATE item：分组属性取 core 写端的同一个派生函数，与 `DynamoDBRunStore` 写出的形态一致。"""
    from gherkai_core.adapters.run_store.ddb import status_group
    from gherkai_core.model import Status

    aws.ddb.put_item(TableName=names.default_name(PREFIX, names.BASE_RUNS_TABLE), Item={
        "run_id": {"S": run_id}, "item_type": {"S": "STATE"}, "status": {"S": status},
        names.STATE_STATUS_GROUP_ATTR: {"S": status_group(Status(status))},
        names.STATE_WORKER_TASK_DEF_ARNS_ATTR: {"L": [{"S": a} for a in arns]},
    })


def _write_mapping_to(aws, arn: str, *, variant: str = "late"):
    """另一条命令把 `arn` 写进一条映射（交错用例里摆在某一刻）。"""
    aws.ssm.put_parameter(
        Name=names.ssm_path(PREFIX, names.worker_variant_key("novaact", variant)),
        Value=json.dumps(_record("novaact", revision=arn, digest="sha256:" + "0" * 64)), Type="String", Overwrite=True)


def test_cleanup_keeps_within_the_quiet_period(aws):
    """退休未满 1 小时 → 不删。静默期覆盖「preflight 刚解析成 R、definition 尚未落库」的窗口 +
    注销后最多 10 分钟才生效的 AWS 延迟。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW)
    outcome, _ = _cleanup(aws, NOW + timedelta(minutes=59))
    assert outcome.deleted == ()
    assert any(a == arn and "静默期" in why for a, why in outcome.kept)
    assert arn in _revisions(aws, "novaact")


def test_cleanup_deletes_after_quiet_period_when_unreferenced(aws):
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW)
    outcome, _ = _cleanup(aws, NOW + timedelta(hours=2))
    assert outcome.deleted == (arn,), outcome
    assert arn not in _revisions(aws, "novaact")


def test_cleanup_removes_retired_at_from_a_revision_that_is_still_mapped(aws):
    """仍在任一映射里的 revision 不是候选；它若带着 `gherkai:retired-at`，清理摘掉这个 tag（ADR 0038「候选与静默期起点」段）。"""
    seed_backend(aws)
    _push(aws, FakeContainer())
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    _retire_now(aws, arn, NOW - timedelta(hours=3))
    outcome, _ = _cleanup(aws, NOW)
    assert outcome.deleted == () and all(a != arn for a, _ in outcome.kept)
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)
    assert arn in _revisions(aws, "novaact")


@pytest.mark.parametrize("status", ["pending", "running"])
def test_cleanup_keeps_when_a_live_run_references_it(aws, status):
    """引用快照里有它（STATE 顶层 `worker_task_def_arns`，run 未到终态）→ 留着。detached run 逐 job 起 task，删早了剩余
    job 全起不来。两个非终态都在 `live` 分组里。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW)
    _put_state(aws, "r1", status, [arn])
    outcome, _ = _cleanup(aws, NOW + timedelta(hours=2))
    assert outcome.deleted == ()
    assert any(a == arn and "未到终态" in why for a, why in outcome.kept)


def test_cleanup_deletes_when_the_referencing_run_is_terminal(aws):
    """同一份数据、run 已到终态（passed）→ 不在 `live` 分组里，引用快照不含它。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW)
    _put_state(aws, "r1", "passed", [arn])
    outcome, _ = _cleanup(aws, NOW + timedelta(hours=2))
    assert outcome.deleted == (arn,), outcome


def test_one_query_reads_both_a_pending_and_a_running_run(aws):
    """`pending` 与 `running` 的 run 在同一次 `Query`（状态分组索引的 `live` 分组）里被读到：两个各被一个 run 引用的成熟
    候选都留下，整趟只查一次，不按状态分区逐个读（ADR 0038「引用检查」段③）。"""
    templates = seed_backend(aws)
    pending_ref = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="a", digest="sha256:" + "1" * 64)
    running_ref = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="b", digest="sha256:" + "2" * 64)
    _put_state(aws, "r1", "pending", [pending_ref])
    _put_state(aws, "r2", "running", [running_ref])
    ddb = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, NOW, ddb=ddb)
    assert outcome.deleted == ()
    assert {a for a, why in outcome.kept if "未到终态" in why} == {pending_ref, running_ref}, outcome
    assert ddb.queried == [(names.RUNS_STATUS_GROUP_GSI, names.STATUS_GROUP_LIVE)]


def test_snapshot_reads_every_page_of_the_live_group_and_leaves_out_finished_runs(aws):
    """快照按 `LastEvaluatedKey` 翻页读完 `live` 分组、取 `worker_task_def_arns` 的并集；已收尾的 run（各终态）不在快照里，
    不带 revision 列表的 run 不贡献 ARN。"""
    from gherkai_core.model import TERMINAL_STATUSES

    seed_backend(aws)
    table = names.default_name(PREFIX, names.BASE_RUNS_TABLE)
    _put_state(aws, "r-live-1", "pending", ["arn:a", "arn:b"])
    _put_state(aws, "r-live-2", "running", ["arn:b", "arn:c"])
    _put_state(aws, "r-live-3", "running", ["arn:d"])
    _put_state(aws, "r-live-4", "pending", [])
    for i, status in enumerate(sorted(s.value for s in TERMINAL_STATUSES)):
        _put_state(aws, f"r-done-{i}", status, [f"arn:done-{status}"])
    ddb = HookedDdb(aws.ddb, page_size=1)
    assert workers._live_reference_snapshot(ddb, table) == {"arn:a", "arn:b", "arn:c", "arn:d"}
    assert len(ddb.queried) > 1 and set(ddb.queried) == {(names.RUNS_STATUS_GROUP_GSI, names.STATUS_GROUP_LIVE)}


class _MemoryJobsObjects:
    """jobs 对象存取的内存替身，接口同 `S3JobsObjects`（put 给出地址、get 按地址取回）。这里的用例核的是清理读运行态里记下的
    任务定义修订，与 jobs 对象放在哪里无关；用替身不建桶，这些用例经 `tools/workers_real_aws` 对真实账户执行时也不留下桶。"""

    def __init__(self) -> None:
        self._objects: dict[str, list] = {}

    def put(self, run_id: str, jobs: list) -> str:
        ref = f"s3://memory/definitions/{run_id}/{len(self._objects)}.json"
        self._objects[ref] = jobs
        return ref

    def get(self, run_id: str, ref) -> list:
        return self._objects[ref]


def _run_store_writer(table: str):
    """core 的 DynamoDBRunStore 真写端：建 run 要写提交记录的 jobs 对象，这里交给内存替身（见 `_MemoryJobsObjects`）。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    return DynamoDBRunStore(boto3.resource("dynamodb", region_name=REGION).Table(table), jobs_objects=_MemoryJobsObjects())


def _defined_job(scope_id: str):
    """运行定义里的一个 job（建 run 的入口拒绝没有 job 的运行定义）。"""
    from gherkai_core.model import Job, Scenario, Step

    return Job(scope_id=scope_id, scope_name=scope_id, engine="novaact", timeout_s=300.0,
               scenarios=(Scenario(id=scope_id, name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))


def test_snapshot_sees_what_the_real_run_store_writes_until_the_run_finishes(aws):
    """跨组件：core 的 `DynamoDBRunStore` 真写端写出的 STATE 被真快照读到。建 run 后、换到 `running` 后都在 `live` 分组里，
    终态写记下最后一个 job、run 随之成为终态之后不在；META item 与不带 revision 的 run 不贡献 ARN（ADR 0038「不变量」清理 pass 条
    「引用检查」段③）。"""
    from gherkai_core.model import JobState, RunMeta, RunState, Status
    from gherkai_core.run_status import CommitOutcome

    seed_backend(aws)
    table = names.default_name(PREFIX, names.BASE_RUNS_TABLE)
    store = _run_store_writer(table)

    def create(run_id: str, worker_task_defs: dict[str, str] | None) -> None:
        meta = RunMeta(run_id=run_id, created_at="2026-09-08T00:00:00Z", jobs=(_defined_job("a.feature:3"),),
                       worker_task_defs=worker_task_defs, deadline_at="2026-01-01T01:00:00+00:00",
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        state = RunState(run_id=run_id, status=Status.PENDING,
                         jobs={"a.feature:3": JobState(scope_id="a.feature:3", status=Status.PENDING)})
        store.create_run(meta, state)

    create("run-01", {"novaact": "arn:shared", "midscene": "arn:shared"})
    create("run-02", None)
    assert workers._live_reference_snapshot(aws.ddb, table) == {"arn:shared"}
    store.update_job_state("run-01", JobState(scope_id="a.feature:3", status=Status.RUNNING))
    assert workers._live_reference_snapshot(aws.ddb, table) == {"arn:shared"}
    assert store.commit_job_states("run-01", [JobState(scope_id="a.feature:3", status=Status.PASSED)],
                                   ended_at="2026-09-08T00:10:00Z") == CommitOutcome.ENDED_RUN
    assert workers._live_reference_snapshot(aws.ddb, table) == set()


def test_cleanup_keeps_a_revision_while_its_run_is_pending_or_running_and_reclaims_it_after_the_run_finishes(aws):
    """同一个 run 先拦下、收尾之后再回收（ADR 0038 实测项 9 前半，「引用检查」段③④与「为什么一次快照就够」段其三）。
    run 由 core 的 `DynamoDBRunStore` 真写端建立并推进，清理每一趟都经状态分组索引的 `live` 分组取一次快照。串起的步骤：

    1. 一个不在任何映射里、`gherkai:retired-at` 早已满静默期的 revision R；写端建一个引用 R 的 run，run 级为 `pending`。
    2. 一趟清理：R 是成熟候选，快照里有它，留下，原因是有未到终态的 run 引用；不发注销请求，R 仍为 ACTIVE、tag 不变。
    3. 写端把一个 job 写成 `running`，run 级随同一次写换到 `running`；再一趟清理同样留下 R。
    4. 写端以终态写（`commit_job_states`）记下这个 job 的终态，run 随之成为终态、离开 `live` 分组；下一趟清理回收 R。

    守的是：两个非终态都经同一个分组拦下同一个 revision，run 收尾之后的下一趟不再被它拦下。每一趟只查 `live` 分组一次。"""
    from gherkai_core.model import JobState, RunMeta, RunState, Status
    from gherkai_core.run_status import CommitOutcome

    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    retired_raw = _tags(aws, arn)[names.TAG_RETIRED_AT]
    table = names.default_name(PREFIX, names.BASE_RUNS_TABLE)
    store = _run_store_writer(table)
    scope = "a.feature:3"
    store.create_run(
        RunMeta(run_id="run-01", created_at="2026-09-08T09:00:00Z", jobs=(_defined_job(scope),), worker_task_defs={"novaact": arn},
                deadline_at="2026-01-01T01:00:00+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id="run-01", status=Status.PENDING, jobs={scope: JobState(scope_id=scope, status=Status.PENDING)}))

    def one_pass(at: datetime):
        ecs, ddb = HookedEcs(aws.ecs), HookedDdb(aws.ddb)
        outcome, _ = _cleanup(aws, at, ecs=ecs, ddb=ddb)
        assert ddb.queried == SNAPSHOT_DONE, ddb.queried
        return outcome, ecs

    for i, status in enumerate((Status.PENDING, Status.RUNNING)):
        if status == Status.RUNNING:
            store.update_job_state("run-01", JobState(scope_id=scope, status=Status.RUNNING))
        assert store.load_run_state("run-01").status == status
        outcome, ecs = one_pass(NOW + timedelta(minutes=i))
        assert outcome.deleted == () and ecs.deregistered == [], (status, outcome)
        assert any(a == arn and "仍有未到终态的 run 引用" in why for a, why in outcome.kept), (status, outcome)
        assert arn in _revisions(aws, "novaact") and _tags(aws, arn)[names.TAG_RETIRED_AT] == retired_raw

    assert store.commit_job_states("run-01", [JobState(scope_id=scope, status=Status.PASSED)],
                                   ended_at="2026-09-08T12:05:00Z") == CommitOutcome.ENDED_RUN
    assert store.load_run_state("run-01").status == Status.PASSED
    outcome, ecs = one_pass(NOW + timedelta(minutes=10))
    assert outcome.deleted == (arn,) and ecs.deregistered == [arn], outcome
    assert arn not in _revisions(aws, "novaact")


def test_cleanup_backfills_retired_at_on_an_orphan_with_a_value_after_reading_the_mappings(aws):
    """不在任何映射里、还没有 `gherkai:retired-at`、`registeredAt` 早于本趟读映射的时刻 → 补打、本趟留下。补打的值不早于
    读完映射的时刻：读映射之前已过了很久（命令开始时刻早得多）时，值仍取补打那一刻（ADR 0038「时钟（实装要求）」段）。"""
    templates = seed_backend(aws)
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    clock = Clock()
    read_done: list[datetime] = []
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: clock.jump(timedelta(hours=2)) if n == 1 else None,
                    after_enumeration=lambda n: read_done.append(clock.peek()))
    ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    outcome, _ = _cleanup(aws, clock, ssm=ssm, ecs=ecs)
    assert outcome.deleted == ()
    assert any(a == orphan and "记录退休时刻" in why for a, why in outcome.kept), outcome
    assert workers._parse_ts(_tags(aws, orphan)[names.TAG_RETIRED_AT]) >= read_done[0]


def test_cleanup_treats_a_revision_referenced_only_outside_the_worker_variant_root_as_an_orphan(aws):
    """对账只读 `worker-variant/*`：只被别的根下的参数引用的 revision（1.5 之前的命令行工具按发行版本写在 `worker-image/`
    下的那种）不在任何对应关系记录里，按孤儿补打、满静默期后回收（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）；
    同时被 `worker-variant/*` 引用的照旧不是候选。"""
    templates = seed_backend(aws)
    old_only = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="login", version="1.4.9")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "worker-image/novaact/1.4.9-login"), Type="String",
                          Value=json.dumps({"template_arn": templates["novaact"], "revision_arn": old_only,
                                            "digest": "sha256:" + "9" * 64, "pushed_at": NOW.isoformat()}))
    assert _push(aws, FakeContainer(digests=["sha256:" + "8" * 64]), variant="base") == _push_ok("base", "sha256:" + "8" * 64, 3)
    in_use = _mapping(aws, "novaact", "base").value["revision_arn"]
    ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    outcome, _ = _cleanup(aws, NOW, ecs=ecs)
    assert ecs.tagged == [old_only]
    assert any(a == old_only and "记录退休时刻" in why for a, why in outcome.kept), outcome
    assert names.TAG_RETIRED_AT not in _tags(aws, in_use)

    outcome, _ = _cleanup(aws, NOW + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1))
    assert outcome.deleted == (old_only,)
    assert in_use in _revisions(aws, "novaact")


# `worker-variant/` 根下推送不会写出的四种参数（相对于根的键）：路径少一段、多一段、variant 名不合法，以及路径合形态而内容读不懂
STRAY_RECORD_KEYS = ("misfiled", "novaact/a/b", "novaact/latest", "novaact/half")


def _put_stray_record(aws, key: str, arn: str) -> None:
    """在 `worker-variant/<key>` 写一个只带 `revision_arn` 的 JSON 对象（缺 template_arn 与 digest，按记录读不懂）。"""
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, f"{names.WORKER_VARIANT_ROOT_KEY}/{key}"), Type="String",
                          Overwrite=True, Value=json.dumps({"revision_arn": arn}))


@pytest.mark.parametrize("key", STRAY_RECORD_KEYS)
def test_cleanup_counts_any_parameter_under_the_root_that_yields_a_revision_arn_as_a_reference(aws, key):
    """`worker-variant/` 根下的参数不论路径形态、内容读不读得懂，值是 JSON 对象且取得到 `revision_arn`，它所指的 revision 就算
    被引用：清理不给它补打 `gherkai:retired-at`（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段：宁滞留不早删）。
    已带着这个 tag、满静默期的 revision 同样不回收，由 `test_cleanup_keeps_a_retired_revision_referenced_only_by_such_a_parameter`
    核。"""
    templates = seed_backend(aws)
    arn = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    _put_stray_record(aws, key, arn)
    ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    outcome, _ = _cleanup(aws, NOW, ecs=ecs)
    assert ecs.tagged == [] and names.TAG_RETIRED_AT not in _tags(aws, arn), outcome


@pytest.mark.parametrize("key", STRAY_RECORD_KEYS)
def test_cleanup_keeps_a_retired_revision_referenced_only_by_such_a_parameter(aws, key):
    """已退休满静默期、只被一个这样的参数引用的 revision：第一次读就算被引用，不进候选、不注销，摘掉 tag。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    _put_stray_record(aws, key, arn)
    ddb = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, NOW, ddb=ddb)
    assert outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)
    assert ddb.calls == [], "没有成熟候选，不读 runs 表"


@pytest.mark.parametrize("extra", [', "later": NaN', ', "later": 1e400', ', "later": "\\ud800"'],
                         ids=["nan", "overflow", "lone-surrogate"])
def test_cleanup_counts_a_record_that_is_not_standard_json_as_a_reference_when_it_yields_a_revision_arn(aws, extra):
    """对账不用记录的标准 JSON 读法：一条记录的文本带 NaN 一类字面量、超出双精度浮点数范围的数字或不成对的代理项，按记录读不懂（列不出、
    推送整条换新），可它取得到 `revision_arn`，所指的 revision 仍算被引用：已退休满静默期也不注销，摘掉 tag（ADR 0038「SSM 参数与命名
    真源」节「对应关系记录的读写」段：宁滞留不早删）。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    raw = json.dumps(_record("novaact", revision=arn, template=templates["novaact"]))[:-1] + extra + "}"
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login")), Type="String", Value=raw)
    assert workers.read_mapping(aws.ssm, prefix=PREFIX, engine="novaact", variant="login") is None
    assert list(workers._mapped_arn(raw)) == [arn]
    outcome, _ = _cleanup(aws, NOW)
    assert outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


# 对应关系记录合约定、只在末尾多一个键的三种参数（多出的那一段）：NaN 与 4301 位的整数取得到 `revision_arn`、算引用；嵌套十万层的数组
# 超出解析器可读的层数，取不到、不算引用（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）。4301 位超出解释器整数位数的
# 缺省上限（4300 位）。参数按高级层写下：带 4301 位整数的记录超出标准参数的 4096 个字符；嵌套十万层的那一份超出任何一层的上限，只摆得
# 进 moto
_ODD_RECORD_TAILS = {"nan": ', "later": NaN', "long-integer": ', "later": ' + "1" * 4301,
                     "deep-nesting": ', "later": ' + "[" * 100000 + "]" * 100000}


def _retired_revision_under_an_odd_record(aws, tail: str, *, data_versions: dict = LOCAL_DV) -> str:
    """已退休满静默期（3 小时前）、只被 `novaact/login` 那一个参数指着的 revision：参数是一条合约定的记录在末尾的 `}` 之前接上 `tail`。
    后端的数据版本参数取 `data_versions`（缺省与本方相同）。返回这个 revision 的 ARN（family 里的第 2 个 revision，第 1 个是模板）。"""
    templates = seed_backend(aws, data_versions=data_versions)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    raw = json.dumps(_record("novaact", revision=arn, template=templates["novaact"]))[:-1] + tail + "}"
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login")), Type="String",
                          Tier="Advanced", Value=raw)
    return arn


def _skip_on_a_real_account(case: str) -> None:
    """嵌套十万层的那一份参数超出 SSM 参数任何一层的大小上限，只摆得进 moto：在真实账户上执行这批用例时（`_deploy_exits.REAL_ACCOUNT`）
    跳过这一格。"""
    if case == "deep-nesting" and _deploy_exits.REAL_ACCOUNT:
        pytest.skip("嵌套十万层的参数超出 SSM 参数的大小上限，真实账户上摆不出")


def _novaact_revision(number: int) -> str:
    """本模块的前缀与区域下 novaact family 第 `number` 个 revision 的 ARN（前缀、区域与账号现读本模块的值）。"""
    return f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker:{number}"


def _push_output_after_the_cleanup(case: str) -> Exit:
    """`_ODD_RECORD_TAILS` 里那一种记录之下推送另一个 variant（base）的整份出口：标准输出上末尾的清理回收了什么在前，推送成功的那一块在后
    （新注册的是第 3 个 revision），标准错误是提交时怎样选用它的那一句；只有嵌套过深的那一份让被指着的第 2 个 revision 不算引用、满静默期
    而被回收。前缀调用时现读。"""
    reclaimed = {"nan": "", "long-integer": "", "deep-nesting": f"清理：回收 1 个 revision（{PREFIX}novaact-worker:2）\n"}[case]
    return _push_ok("base", "sha256:" + "5" * 64, 3, out=reclaimed)


@pytest.mark.parametrize("case", list(_ODD_RECORD_TAILS))
def test_push_worker_cleanup_counts_an_odd_record_as_a_reference_only_when_it_yields_a_revision_arn(aws, case):
    """`gherkai deploy push-worker acme:img --engine novaact --variant base` 末尾的清理：NaN 与 4301 位整数的那两份取得到 `revision_arn`，
    被指着的 revision 算引用、不回收，清理不说话；嵌套十万层的那一份取不到，清理照常进行、回收那个满静默期的 revision，不整趟放弃、
    不带解释器的原话。出口整份比对：退出码 0、标准输出整份、标准错误只有提交时怎样选用它的那一句。"""
    _skip_on_a_real_account(case)
    _retired_revision_under_an_odd_record(aws, _ODD_RECORD_TAILS[case])
    got, _rig = _command(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "base", "--prefix", PREFIX,
                          "--region", REGION], aws=aws, container=FakeContainer(digests=["sha256:" + "5" * 64]))
    assert got == _push_output_after_the_cleanup(case)


@pytest.mark.parametrize("case", list(_ODD_RECORD_TAILS))
def test_push_worker_cleanup_keeps_the_revision_an_odd_record_points_at_unless_it_cannot_be_read(aws, case):
    """同一次推送之后读回 ECS：NaN 与 4301 位整数的那两份所指的 revision 仍为 ACTIVE，退休 tag 已摘掉、血缘 tags 照旧；嵌套十万层的
    那一份所指的已被回收（注销之后删除），ACTIVE 的只剩模板与这次推送注册的那一个。三种都没有只注销、没有删除的 revision。"""
    _skip_on_a_real_account(case)
    arn = _retired_revision_under_an_odd_record(aws, _ODD_RECORD_TAILS[case])
    got, _rig = _command(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant", "base", "--prefix", PREFIX,
                          "--region", REGION], aws=aws, container=FakeContainer(digests=["sha256:" + "5" * 64]))
    assert got == _push_output_after_the_cleanup(case)
    if case == "deep-nesting":
        assert (_revisions(aws, "novaact"), _inactive_revisions(aws, "novaact")) == ([_novaact_revision(1), _novaact_revision(3)], [])
        return
    assert (_revisions(aws, "novaact"), _inactive_revisions(aws, "novaact")) == ([_novaact_revision(1), arn, _novaact_revision(3)], [])
    assert _tags(aws, arn) == {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": "sha256:" + "b" * 64,
                               "gherkai:template": _novaact_revision(1)}


@pytest.mark.parametrize("case", list(_ODD_RECORD_TAILS))
def test_list_workers_json_lists_the_revision_of_an_odd_record_as_pending_only_when_it_cannot_be_read(aws, case):
    """`gherkai deploy list-workers --json`：三份记录按记录读都读不懂、不列为 variant；NaN 与 4301 位整数的那两份所指的 revision 算引用、
    不列为待清理，嵌套十万层的那一份所指的列为已退休待清理。三种都以 0 结束、标准错误为空，整个标准输出是一个文档。注册时刻经钩子壳去掉
    （moto 本来就不返回它），真实账户上同样摆得出。"""
    _skip_on_a_real_account(case)
    # 后端的 worker 协议版本写成 7：文档里的那一项是命令开头读到的值（list-workers 开头只比云端后端接口版本）
    arn = _retired_revision_under_an_odd_record(aws, _ODD_RECORD_TAILS[case],
                                                data_versions={**LOCAL_DV, names.WORKER_PROTOCOL_FIELD: 7})
    ecs = HookedEcs(aws.ecs, registered_at={arn: NO_REGISTERED_AT})
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION],
                         aws=workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb))
    pending = ([{"revision_arn": arn, "reason": "retired", "variant": "login", "retired_at": "2026-09-08T09:00:00+00:00",
                 "registered_at": None}] if case == "deep-nesting" else [])
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "prefix": PREFIX, "backend_worker_protocol_version": 7, "default_variant": None,
        "engines": {
            "novaact": {"family": f"{PREFIX}novaact-worker", "ecr_repo": f"{PREFIX}novaact-worker", "variants": [],
                        "pending_cleanup": pending},
            "midscene": {"family": f"{PREFIX}midscene-worker", "ecr_repo": f"{PREFIX}midscene-worker", "variants": [],
                         "pending_cleanup": []},
        },
    }, "")


@pytest.mark.parametrize("key", STRAY_RECORD_KEYS)
def test_reread_before_deregistering_counts_such_a_parameter(aws, key):
    """注销之前的重读与第一次读经同一个收集函数：成熟候选在两次读之间被一个这样的参数引用，同样不注销、摘掉 tag。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: _put_stray_record(aws, key, arn) if n == 2 else None)
    outcome, _ = _cleanup(aws, NOW, ssm=ssm)
    assert ssm.enumerations == 2 and outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert any(a == arn and "重新被映射引用" in why for a, why in outcome.kept), outcome
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


@pytest.mark.parametrize("registered_at", ["missing", "not_before_t1"])
def test_cleanup_does_not_backfill_when_registered_at_is_missing_or_not_before_reading(aws, registered_at):
    """`registeredAt` 取不到（moto 即如此）或不早于本趟开始读映射的时刻（另一条命令刚注册、尚未写映射）→ 本趟不打、留下。"""
    templates = seed_backend(aws)
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    clock = Clock(start=NOW, step=timedelta(0))   # 不前进：t1 恰为 NOW
    ecs = HookedEcs(aws.ecs, registered_at=None if registered_at == "missing" else NOW)
    ddb = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, clock, ecs=ecs, ddb=ddb)
    assert outcome.deleted == ()
    assert any(a == orphan and "本次不记录" in why for a, why in outcome.kept), outcome
    assert names.TAG_RETIRED_AT not in _tags(aws, orphan)
    assert ddb.calls == [], "没有成熟候选、也没有补打，不读 runs 表"


def test_backfilled_orphan_is_reclaimed_an_hour_after_the_backfill_not_after_registration(aws):
    """静默期从补打的时刻起算，不从 `registeredAt` 起算（被拒方案「孤儿的静默期从 `registeredAt` 起算」）。"""
    templates = seed_backend(aws)
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    _cleanup(aws, NOW, ecs=ecs)
    assert _tags(aws, orphan)[names.TAG_RETIRED_AT] == NOW.isoformat()
    outcome, _ = _cleanup(aws, NOW + timedelta(minutes=59), ecs=ecs)
    assert outcome.deleted == ()
    outcome, _ = _cleanup(aws, NOW + timedelta(minutes=61), ecs=ecs)
    assert outcome.deleted == (orphan,), outcome


def test_reread_removes_a_backfilled_tag_once_the_revision_has_entered_a_mapping(aws):
    """本趟补打之后另一条命令把它写进映射：注销之前的映射重读看到它在映射里，当场摘掉（ADR 0038「打 tag 与写映射的交错」段）。
    只补打过、没有成熟候选时照常重读，但不读 runs 表。"""
    templates = seed_backend(aws)
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: _write_mapping_to(aws, orphan) if n == 2 else None)
    ddb = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, NOW, ssm=ssm, ddb=ddb, ecs=HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1)))
    assert ssm.enumerations == 2 and outcome.deleted == ()
    assert names.TAG_RETIRED_AT not in _tags(aws, orphan)
    assert ddb.calls == [], "没有成熟候选，不读 runs 表"


def test_reread_keeps_a_mature_candidate_that_has_entered_a_mapping_and_removes_its_tag(aws):
    """成熟候选在快照之后、注销之前已被写进映射：不注销、摘掉 tag（ADR 0038「注册与回收的竞争」段其二）。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: _write_mapping_to(aws, arn) if n == 2 else None)
    outcome, _ = _cleanup(aws, NOW, ssm=ssm)
    assert outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert any(a == arn and "重新被映射引用" in why for a, why in outcome.kept), outcome
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


def test_reread_removes_the_tag_of_a_remapped_mature_candidate_even_when_the_index_is_not_ready(aws):
    """就绪检查没有通过时，重读照常进行：已被写进映射的成熟候选同样摘掉 tag（任何一趟见到「仍在映射里却带着这个 tag」都摘）。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: _write_mapping_to(aws, arn) if n == 2 else None)
    outcome, _ = _cleanup(aws, NOW, ssm=ssm, ddb=HookedDdb(aws.ddb, index_status="CREATING"))
    assert ssm.enumerations == 2 and outcome.deleted == ()
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


def test_reread_failure_removes_this_passes_backfills_and_keeps_every_candidate(aws):
    """重读失败：本趟补打的 tag 全部摘掉（下一趟重打），成熟候选全部留下，打一行警告。"""
    templates = seed_backend(aws)
    mature = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")

    def fail_second(n):
        if n == 2:
            raise RuntimeError("Throttling")

    ssm = HookedSsm(aws.ssm, before_enumeration=fail_second)
    outcome, (data, text) = _cleanup(aws, NOW, ssm=ssm, ecs=HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1)))
    assert outcome.deleted == () and mature in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, orphan)
    assert (data, text) == ("", _reclaim_skipped("重新读取 worker 镜像映射失败（Throttling）"))


def _change_on_final_check(aws, arn: str, change: str):
    """最后核对那次 describe（同一 ARN 的第二次：第一次在列 family 时）之前改动它。"""
    def on_describe(kw, n):
        if kw["taskDefinition"] != arn or n != 2:
            return
        if change == "rewritten":
            _retire_now(aws, arn, NOW)
        elif change == "removed":
            aws.ecs.untag_resource(resourceArn=arn, tagKeys=[names.TAG_RETIRED_AT])
        elif change == "inactive":
            aws.ecs.deregister_task_definition(taskDefinition=arn)
        else:
            raise RuntimeError("Throttling")
    return on_describe


@pytest.mark.parametrize("change", ["rewritten", "removed", "inactive", "read_fails"])
def test_final_check_skips_a_candidate_that_changed_and_continues_with_the_others(aws, change):
    """注销之前逐个再读：`gherkai:retired-at` 与判定成熟时逐字相同、且仍为 ACTIVE 才注销；被改写、被摘掉、已不是 ACTIVE
    或读取失败的本趟跳过并打一行警告，其余候选照常核对（ADR 0038「引用检查」段⑤）。回收了哪一个是结果，在数据出口上；跳过的那一个
    的警告在诊断出口上，两个出口都整份比对。前缀调用时现读。"""
    skipped = f"{PREFIX}novaact-worker:2"
    warned = {"rewritten": _changed_during_the_pass(skipped, "退休时刻已改变"),
              "removed": _changed_during_the_pass(skipped, "退休时刻已被去掉"),
              "inactive": _changed_during_the_pass(skipped, "已不是 ACTIVE"),
              "read_fails": f"警告：读取 {skipped} 的当前状态失败（Throttling），这次不回收它；之后的清理会重新判断。"}[change]
    templates = seed_backend(aws)
    changed = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="login")
    other = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="base", digest="sha256:" + "c" * 64)
    assert (changed, other) == (_novaact_revision(2), _novaact_revision(3))
    ecs = HookedEcs(aws.ecs, on_describe=_change_on_final_check(aws, changed, change))
    outcome, said = _cleanup(aws, NOW, ecs=ecs)
    assert changed not in outcome.deleted and changed not in ecs.deregistered
    assert outcome.deleted == (other,), outcome
    assert said == (f"清理：回收 1 个 revision（{PREFIX}novaact-worker:3）", warned)


def _after_mapping_reread(ecs: HookedEcs, ddb: HookedDdb, arn: str, act, seen: list):
    """`after_enumeration` 钩子：这一趟的映射重读（第二轮映射枚举）取回最后一页之后、最后核对之前执行 `act()`。

    位置以映射重读为锚、不以最后核对的那次 describe 为锚：去掉最后核对的实现里同一位置照样存在，用例才会在
    「不注销」的断言上失败，而不是因为停不到预定位置。那一刻对 `arn` 已发出的 describe 次数（1 即只有列 family 那一次，
    最后核对还没发生）与快照的 `Query` 记进 `seen`，由用例断言（钩子里抛出的断言会被当成重读失败吞掉）。"""
    def after_enumeration(n):
        if n == 2:
            seen.append((ecs.describes.get(arn, 0), list(ddb.queried)))
            act()
    return after_enumeration


SNAPSHOT_DONE = [(names.RUNS_STATUS_GROUP_GSI, names.STATUS_GROUP_LIVE)]   # 这一趟的引用快照已完成


def _final_check_pass(aws, arn: str, change: str, *, at: datetime, value: datetime | None = None):
    """一趟在快照与映射重读之后、最后核对之前被改动了候选 tag 的清理 → (outcome, (数据出口的文字, 诊断出口的文字), ecs)：
    `rewritten` 改写为 `value`，`removed` 摘掉。断言改动确实落在这个位置。"""
    def act():
        if change == "rewritten":
            _retire_now(aws, arn, value)
        else:
            aws.ecs.untag_resource(resourceArn=arn, tagKeys=[names.TAG_RETIRED_AT])

    ecs, ddb, seen = HookedEcs(aws.ecs), HookedDdb(aws.ddb), []
    ssm = HookedSsm(aws.ssm, after_enumeration=_after_mapping_reread(ecs, ddb, arn, act, seen))
    outcome, said = _cleanup(aws, at, ssm=ssm, ecs=ecs, ddb=ddb)
    assert seen == [(1, SNAPSHOT_DONE)], seen
    return outcome, said, ecs


def test_candidate_whose_retired_at_is_rewritten_before_the_final_check_is_judged_again_by_the_new_value(aws):
    """成熟候选的 `gherkai:retired-at` 在快照与映射重读之后、最后核对之前被改写为新值：这一趟不注销；之后各趟按新值重新
    判定，新值未满静默期即留下，满了才回收（ADR 0038「引用检查」段⑤与实测项 10「注销之前的最后核对」）。串起的步骤：

    1. 一个不在任何映射里、tag 早已满静默期的 revision R，被一趟清理收为成熟候选；这一趟做完就绪检查、快照与映射重读之后，
       最后核对之前 R 的 tag 被改写为这一趟的时刻。
    2. 这一趟：最后核对读到的值与判定成熟时不同，不发注销请求，R 仍为 ACTIVE、带着新值。
    3. 新值之后未满静默期的一趟：按新值判为未满，留下，不发注销请求。
    4. 新值满静默期之后的一趟：回收 R。

    守的是：最后核对比较的是 tag 的值，不只是 tag 在不在；被跳过的候选之后按届时的值重新判定，不沿用这一趟的旧值。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    assert arn == _novaact_revision(2)
    outcome, said, ecs = _final_check_pass(aws, arn, "rewritten", at=NOW, value=NOW)
    assert arn not in ecs.deregistered and arn not in outcome.deleted
    assert any(a == arn and "退休时刻已改变" in why for a, why in outcome.kept), outcome
    assert said == ("", _changed_during_the_pass(f"{PREFIX}novaact-worker:2", "退休时刻已改变"))
    assert arn in _revisions(aws, "novaact") and _tags(aws, arn)[names.TAG_RETIRED_AT] == NOW.isoformat()

    ecs = HookedEcs(aws.ecs)
    outcome, _ = _cleanup(aws, NOW + workers.RETIRE_QUIET_PERIOD - timedelta(minutes=1), ecs=ecs)
    assert outcome.deleted == () and ecs.deregistered == []
    assert any(a == arn and "静默期" in why for a, why in outcome.kept), outcome
    assert arn in _revisions(aws, "novaact")

    outcome, _ = _cleanup(aws, NOW + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1))
    assert outcome.deleted == (arn,), outcome
    assert arn not in _revisions(aws, "novaact")


def test_candidate_whose_retired_at_is_removed_before_the_final_check_is_backfilled_and_reclaimed_later(aws):
    """成熟候选的 `gherkai:retired-at` 在快照与映射重读之后、最后核对之前被摘掉：这一趟不注销；下一趟按「不在映射、无 tag」
    处理，补打、留下，再满静默期才回收（ADR 0038「引用检查」段⑤与「候选与静默期起点」段）。串起的步骤：

    1. 一个不在任何映射里、tag 早已满静默期的 revision R，被一趟清理收为成熟候选；这一趟做完就绪检查、快照与映射重读之后，
       最后核对之前 R 的 tag 被摘掉。
    2. 这一趟：最后核对读到 tag 已不在，不发注销请求，R 仍为 ACTIVE、不带 tag。
    3. 下一趟：R 不在任何映射里、没有 tag、注册时刻早于本趟读映射的时刻，补打（值为本趟的时刻）、本趟留下。
    4. 补打之后未满静默期的一趟：留下，不发注销请求。
    5. 补打满静默期之后的一趟：回收 R。

    守的是：被摘掉 tag 的候选只会从更晚的补打时刻重新起算，回收推迟、不提前。真实 ECS 返回的 `registeredAt` 是真实时刻、
    晚于注入的时钟，补打那一趟起的描述按注入的时钟覆盖这个字段（moto 不返回它）。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    assert arn == _novaact_revision(2)
    outcome, said, ecs = _final_check_pass(aws, arn, "removed", at=NOW)
    assert arn not in ecs.deregistered and arn not in outcome.deleted
    assert any(a == arn and "退休时刻已被去掉" in why for a, why in outcome.kept), outcome
    assert said == ("", _changed_during_the_pass(f"{PREFIX}novaact-worker:2", "退休时刻已被去掉"))
    assert arn in _revisions(aws, "novaact") and names.TAG_RETIRED_AT not in _tags(aws, arn)

    cleaner = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    backfilled_at = NOW + timedelta(minutes=10)
    outcome, _ = _cleanup(aws, backfilled_at, ecs=cleaner)
    assert outcome.deleted == () and cleaner.tagged == [arn], cleaner.tagged
    assert _tags(aws, arn)[names.TAG_RETIRED_AT] == backfilled_at.isoformat()
    assert any(a == arn and "本次记录退休时刻" in why for a, why in outcome.kept), outcome

    outcome, _ = _cleanup(aws, backfilled_at + workers.RETIRE_QUIET_PERIOD - timedelta(minutes=1), ecs=cleaner)
    assert outcome.deleted == () and cleaner.deregistered == []
    assert any(a == arn and "静默期" in why for a, why in outcome.kept), outcome

    outcome, _ = _cleanup(aws, backfilled_at + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1), ecs=cleaner)
    assert outcome.deleted == (arn,), outcome
    assert arn not in _revisions(aws, "novaact")


class _PartyStopped(BaseException):
    """停在预定位置的一方被中止，或停留超时：从 `hold()` 抛出，让那一方从停点直接退出、不再执行其余步骤。

    继承 `BaseException` 而不是 `Exception`：被测代码对 AWS 调用失败有宽泛的 `except Exception`，继承 `Exception` 的
    异常会被它接住，那一方随后照常执行其余步骤、继续发出调用。被测的 `gherkai_deploy_aws.workers` 里没有接住
    `BaseException` 的处理，也没有 `finally` 块。"""


_PARTY_THREADS: list[threading.Thread] = []   # 启动过的参与方线程，供 `lingering_party_threads()` 查询


def lingering_party_threads() -> list[threading.Thread]:
    """仍然存活的参与方线程。正常收尾时为空；对真实账户执行这些用例的装置（`tools/workers_real_aws/`）在每条用例对账户
    的清理之前查询它，不为空即说明有一方中止之后仍可能发出调用：装置记下这一点，跳过这条用例的清理（那一方可能在清理
    期间恢复执行、重新写入资源），并终止整个会话，不再执行后续用例，资源留给进程退出之后的清扫。"""
    _PARTY_THREADS[:] = [t for t in _PARTY_THREADS if t.is_alive()]
    return list(_PARTY_THREADS)


class _Party:
    """在独立线程里执行交错中的一方（一条推送或一趟清理），并把它停在钩子回调里的预定位置：钩子在那一方的线程里调用
    `hold()`，主线程 `release_until_done()` 放行并等它结束、取回返回值（它抛出的异常在主线程原样抛出）。一方可以依次停在
    几个位置：`release_until_held()` 放行它，并等它停在下一个位置；`release_until_done()` 之后它不再停留，余下的 `hold()`
    直接返回（中止之后除外，见下）。

    次序为何确定（适用于没有超时、没有中止的执行）：主线程启动或放行一方之后，等到它停在预定位置（`start_until_held()` /
    `release_until_held()`）或结束（`release_until_done()`）才往下走，停住的一方在被放行之前不发出任何调用。于是任一时刻
    至多一方在执行，各方 AWS 调用的先后完全由主线程启动与放行的先后决定，与线程调度无关。没有停在预定位置就结束的，
    主线程立即报错，不等超时。

    超时与中止：停留超过 `timeout` 仍未被放行的一方，从停点抛出 `_PartyStopped` 退出；用例结束时（含断言失败）
    `_parties` 中止各方，停着的一方同样从停点抛出 `_PartyStopped` 退出，不再发出后续调用。中止那一刻仍在执行、没有停着的
    一方（只在主线程等它超时之后才会出现）在下一个停点退出，没有下一个停点的执行到结束。`_parties` 等待之后仍有存活的
    线程，用例以错误失败，错误信息写明是哪一方，`lingering_party_threads()` 也能查到它。

    超时取得宽，是因为真实账户上第一次 DynamoDB 调用要等建表，这期间其余各方一直停着；测试本辅助的用例传入小的
    `timeout`。"""

    TIMEOUT = 1800.0   # 秒

    def __init__(self, name: str, target, *, timeout: float = TIMEOUT):
        self.name, self._target, self.timeout = name, target, timeout
        self.result = None
        self.error: BaseException | None = None
        self._cond = threading.Condition()
        self._holds = 0          # 已停留的次数
        self._releases = 0       # 已放行的次数
        self._free = False       # `release_until_done()` 之后不再停留
        self._finished = False
        self._aborted = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _run(self):
        try:
            self.result = self._target()
        except BaseException as exc:  # noqa: BLE001  交给主线程原样抛出
            self.error = exc
        finally:
            with self._cond:
                self._finished = True
                self._cond.notify_all()

    def hold(self) -> None:
        with self._cond:
            if self._aborted:
                raise _PartyStopped(f"{self.name}：用例已中止")
            if self._free:
                return
            self._holds += 1
            n = self._holds
            self._cond.notify_all()
            if not self._cond.wait_for(lambda: self._releases >= n or self._free or self._aborted, self.timeout):
                raise _PartyStopped(f"{self.name}：停留超时，没有被放行")
            if self._aborted:
                raise _PartyStopped(f"{self.name}：用例已中止")

    def _until_held(self, n: int) -> None:
        with self._cond:
            settled = self._cond.wait_for(lambda: self._holds >= n or self._finished, self.timeout)
            held = self._holds >= n
        # 显式抛出 AssertionError，不用 assert 语句：说明只有这一句，不随本文件是否经测试框架改写断言而变
        if not settled:
            raise AssertionError(f"{self.name} 超时仍未停在预定位置")
        if not held:
            raise AssertionError(f"{self.name} 没有停在预定位置就结束了：error={self.error!r} result={self.result!r}")

    def start_until_held(self) -> None:
        _PARTY_THREADS.append(self._thread)
        self._thread.start()
        self._until_held(1)

    def release_until_held(self) -> None:
        with self._cond:
            self._releases += 1
            n = self._releases + 1
            self._cond.notify_all()
        self._until_held(n)

    def release_until_done(self):
        with self._cond:
            self._releases += 1
            self._free = True
            self._cond.notify_all()
        self._thread.join(self.timeout)
        if self._thread.is_alive():
            raise AssertionError(f"{self.name} 放行之后没有结束")
        if self.error is not None:
            raise self.error
        return self.result

    def signal_abort(self) -> None:
        with self._cond:
            self._aborted = True
            self._cond.notify_all()


@contextlib.contextmanager
def _parties(*parties: _Party):
    """用例结束时（含断言失败）中止各方：先通知全部参与方，再在共同的期限内统一等待，之后仍有存活的线程即让用例失败。"""
    try:
        yield parties
    finally:
        for party in parties:
            party.signal_abort()
        deadline = time.monotonic() + max(party.timeout for party in parties)
        for party in parties:
            if party._thread.is_alive():   # 尚未启动的一方不必等待
                party._thread.join(max(0.0, deadline - time.monotonic()))
        alive = [party.name for party in parties if party._thread.is_alive()]
        if alive:
            raise AssertionError(f"中止之后仍未结束的参与方：{'、'.join(alive)}；它们之后仍可能发出调用")


def _party_under_broad_except(calls: list, *, timeout: float) -> _Party:
    """一方：停点处的调用被生产代码那样的 `try/except Exception` 包着，停点之后与 `except` 之后各记一次后续调用。"""
    def target():
        try:
            calls.append("停点之前")
            party.hold()
            calls.append("停点之后")
        except Exception:
            calls.append("接住异常之后")
        calls.append("其余步骤")
    party = _Party("一方", target, timeout=timeout)
    return party


def test_aborted_party_held_under_a_broad_except_issues_no_further_call_and_has_ended():
    calls: list[str] = []
    party = _party_under_broad_except(calls, timeout=5.0)

    def failing_case():
        with _parties(party):
            party.start_until_held()
            raise AssertionError("用例中的断言失败")

    assert outcome(failing_case) == Raised(AssertionError, "用例中的断言失败")
    assert calls == ["停点之前"], calls
    assert not party._thread.is_alive()
    assert Raised.of(party.error) == Raised(_PartyStopped, "一方：用例已中止")
    assert party._thread not in lingering_party_threads()


def test_hold_timeout_does_not_let_a_party_under_a_broad_except_go_on():
    calls: list[str] = []
    party = _party_under_broad_except(calls, timeout=0.2)
    with _parties(party):
        party.start_until_held()
        party._thread.join(5.0)
        assert not party._thread.is_alive(), "停留超时之后应已结束"
        assert calls == ["停点之前"], calls
        assert Raised.of(party.error) == Raised(_PartyStopped, "一方：停留超时，没有被放行")


def test_party_still_running_when_aborted_exits_at_its_next_hold_even_after_release():
    """`release_until_done()` 之后 `hold()` 本应直接返回；中止之后仍在执行的一方到下一个停点就退出，不再执行其余步骤。"""
    calls: list[str] = []
    gate = threading.Event()

    def target():
        try:
            party.hold()
            gate.wait(5.0)          # 放行之后的一段慢步骤，主线程等它超时
            calls.append("下一个停点之前")
            party.hold()
            calls.append("下一个停点之后")
        except Exception:
            calls.append("接住异常之后")
        calls.append("其余步骤")
    party = _Party("一方", target, timeout=0.2)
    with _parties(party):
        party.start_until_held()
        assert outcome(party.release_until_done) == Raised(AssertionError, "一方 放行之后没有结束")
        party.signal_abort()
        gate.set()
        party._thread.join(5.0)
        assert not party._thread.is_alive()
        assert calls == ["下一个停点之前"], calls
        assert Raised.of(party.error) == Raised(_PartyStopped, "一方：用例已中止")


def test_parties_fails_the_test_when_a_party_is_still_alive_after_the_wait():
    gate = threading.Event()
    stuck = _Party("不响应的一方", lambda: gate.wait(10.0), timeout=0.2)   # 不经停点，中止对它不起作用

    def stuck_case():
        with _parties(stuck):
            stuck.start_until_held()

    try:
        # 没有停在预定位置的那一句被收尾时的这一句替换
        assert outcome(stuck_case) == Raised(AssertionError, "中止之后仍未结束的参与方：不响应的一方；它们之后仍可能发出调用")
        assert stuck._thread in lingering_party_threads()
    finally:
        gate.set()
        stuck._thread.join(5.0)
    assert stuck._thread not in lingering_party_threads()


def test_final_check_keeps_a_revision_a_push_wrote_after_the_backfilling_pass_removed_its_tag(aws):
    """「摘掉自己补打的 tag 放行推送」的交错（ADR 0038「注册与回收的竞争」段其二、残余风险⑥(b)，实测项 10 同名一条）。
    三方各在一个线程里，按协议位置依次启动与放行（次序为何确定见 `_Party`）：

    1. 推送 Q 注册 R（步 6），停在写映射之前的再读之前（注册请求返回之后、对 R 的第一次 describe 之前）。
    2. 清理 P0 读映射（R 不在其中），补打 R（值 v0），停在映射重读之前（第二轮映射枚举之前）。
    3. 时钟越过 v0 之后的静默期，清理 P1 把 R 收为成熟候选，做完就绪检查、快照与映射重读（R 仍不在映射里），停在最后核对
       之前（映射重读取回最后一页之后，位置的取法见 `_after_mapping_reread`）。
    4. 放行 P0：映射重读失败，按协议摘掉本趟补打的 tag，R 不再带 tag。
    5. 放行 Q：再读看到 R 为 ACTIVE、不带 tag，不重新注册，把 R 写进映射。
    6. 放行 P1：最后核对读到 tag 已不在，不发注销请求。

    守的是：P1 凭 v0 收下的候选已被写进映射，注销之前的最后核对拦下它，R 仍在映射里、仍为 ACTIVE。真实 ECS 返回的
    `registeredAt` 是真实时刻、晚于注入的时钟，P0 的描述按注入的时钟覆盖这个字段（moto 不返回它）。"""
    templates = seed_backend(aws)
    backfilled_at = NOW + timedelta(minutes=1)
    matured_at = backfilled_at + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1)

    q_ecs = HookedEcs(aws.ecs, on_register=lambda arn, n: q.hold() if n == 1 else None)
    q = _Party("推送 Q", lambda: _push(workers.Aws(ssm=aws.ssm, ecs=q_ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()))

    def p0_reread(n):
        if n == 2:
            p0.hold()
            raise RuntimeError("Throttling")

    p0_ssm, p0_ecs = HookedSsm(aws.ssm, before_enumeration=p0_reread), HookedEcs(aws.ecs, registered_at=NOW)
    p0 = _Party("清理 P0", lambda: _cleanup(aws, backfilled_at, ssm=p0_ssm, ecs=p0_ecs))

    p1_ecs, p1_ddb, p1_seen = HookedEcs(aws.ecs), HookedDdb(aws.ddb), []
    p1_ssm = HookedSsm(aws.ssm, after_enumeration=lambda n: _after_mapping_reread(
        p1_ecs, p1_ddb, q_ecs.registered[0], p1.hold, p1_seen)(n))
    p1 = _Party("清理 P1", lambda: _cleanup(aws, matured_at, ssm=p1_ssm, ecs=p1_ecs, ddb=p1_ddb))

    with _parties(q, p0, p1):
        q.start_until_held()
        [r] = q_ecs.registered
        assert q_ecs.describes.get(r, 0) == 0, "推送应停在对 R 的再读之前"

        p0.start_until_held()
        assert p0_ssm.enumerations == 2 and p0_ecs.tagged == [r]
        assert _tags(aws, r)[names.TAG_RETIRED_AT] == backfilled_at.isoformat()

        p1.start_until_held()
        assert p1_seen == [(1, SNAPSHOT_DONE)], "P1 应已完成快照与映射重读、尚未做最后核对"
        assert p1_ecs.deregistered == []
        # 三方都还没有写 SSM：参数只有布置下的那些，没有对应关系记录
        assert _stored(aws) == _seeded(templates)

        p0_outcome, (p0_data, p0_text) = p0.release_until_done()
        assert p0_outcome.deleted == () and p0_ecs.untagged == [r]
        assert (p0_data, p0_text) == ("", _reclaim_skipped("重新读取 worker 镜像映射失败（Throttling）"))
        assert names.TAG_RETIRED_AT not in _tags(aws, r)

        q_got = q.release_until_done()
        assert q_got == _push_ok("login", FIRST_DIGEST, 2)
        assert q_ecs.registered == [r], "再读看到 ACTIVE、不带 tag，不应重新注册"
        assert _mapping(aws, "novaact", "login").value["revision_arn"] == r

        p1_outcome, (p1_data, p1_text) = p1.release_until_done()
    assert r not in p1_ecs.deregistered and p1_outcome.deleted == ()
    assert any(a == r and "退休时刻已被去掉" in why for a, why in p1_outcome.kept), p1_outcome
    assert (r, p1_data, p1_text) == (
        _novaact_revision(2), "", _changed_during_the_pass(f"{PREFIX}novaact-worker:2", "退休时刻已被去掉"))
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == r and r in _revisions(aws, "novaact")


def test_final_check_keeps_a_revision_whose_mapping_is_replaced_while_the_pass_holds_its_stale_retired_at(aws):
    """在映射里却带着早于它离开映射的 `gherkai:retired-at`（值为 t0）的 revision、映射被替换的交错（ADR 0038「引用检查」段
    ⑤其一、残余风险①）。替换的一方与清理各在一个线程里，按协议位置依次启动与放行（次序为何确定见 `_Party`）：

    1. 摆出 R：推送注册 R 并写进 login 的映射；R 带着 t0（远早于静默期）——补打之后被写进映射、各道摘除都没有生效时
       留下的状态，这里直接打上。
    2. login 换 digest 重推 Q：注册 R3，把映射替换为 R3（写映射成功），停在给 R 打 tag 之前（这次 `put_parameter` 返回之后）。
    3. 清理 P 读映射（R 已不在其中），按 t0 把 R 收为成熟候选，做完就绪检查、快照与映射重读，停在最后核对之前（映射重读
       取回最后一页之后，位置的取法见 `_after_mapping_reread`）。
    4. 放行 Q：替换的一步给 R 写入新时刻，Q 正常结束。
    5. 放行 P：最后核对读到的值已不是 t0，不发注销请求。

    守的是：清理凭旧值收下的候选，替换的一步在最后核对之前写入新时刻时不被注销，R 之后从新时刻起算静默期。"""
    seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "4" * 64])) == _push_ok("login", "sha256:" + "4" * 64, 2)
    stale = _mapping(aws, "novaact", "login").value["revision_arn"]
    t0 = NOW - timedelta(hours=3)
    _retire_now(aws, stale, t0)

    replaced_at = NOW + timedelta(minutes=1)
    login_mapping = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    q_ssm = HookedSsm(aws.ssm, after_put=lambda kw: q.hold() if kw["Name"] == login_mapping else None)
    q_ecs = HookedEcs(aws.ecs)
    q = _Party("替换 Q", lambda: _push(workers.Aws(ssm=q_ssm, ecs=q_ecs, ecr=aws.ecr, ddb=aws.ddb),
                                     FakeContainer(digests=["sha256:" + "8" * 64]), now=replaced_at))

    p_ecs, p_ddb, p_seen = HookedEcs(aws.ecs), HookedDdb(aws.ddb), []
    p_ssm = HookedSsm(aws.ssm, after_enumeration=_after_mapping_reread(p_ecs, p_ddb, stale, lambda: p.hold(), p_seen))
    p = _Party("清理 P", lambda: _cleanup(aws, NOW, ssm=p_ssm, ecs=p_ecs, ddb=p_ddb))

    with _parties(q, p):
        q.start_until_held()
        [r3] = q_ecs.registered
        assert _mapping(aws, "novaact", "login").value["revision_arn"] == r3
        assert q_ecs.tagged == [], "Q 应停在给 R 打 tag 之前"

        p.start_until_held()
        assert p_seen == [(1, SNAPSHOT_DONE)], "P 应已完成快照与映射重读、尚未做最后核对"
        assert p_ecs.deregistered == []
        assert _tags(aws, stale)[names.TAG_RETIRED_AT] == t0.isoformat()

        q_got = q.release_until_done()
        assert q_got == _push_ok("login", "sha256:" + "8" * 64, 3)
        assert q_ecs.tagged == [stale]
        assert _tags(aws, stale)[names.TAG_RETIRED_AT] == replaced_at.isoformat()

        p_outcome, (p_data, p_text) = p.release_until_done()
    assert stale not in p_ecs.deregistered and p_outcome.deleted == ()
    assert any(a == stale and "退休时刻已改变" in why for a, why in p_outcome.kept), p_outcome
    assert (stale, p_data, p_text) == (
        _novaact_revision(2), "", _changed_during_the_pass(f"{PREFIX}novaact-worker:2", "退休时刻已改变"))
    assert stale in _revisions(aws, "novaact")
    assert _tags(aws, stale)[names.TAG_RETIRED_AT] == replaced_at.isoformat()


def _held_push(aws):
    """一条在三个位置停留的推送 Q（novaact/login，映射原本缺失）→ (Q, Q 的 ECS 钩子壳, Q 的 SSM 钩子壳)：
    ① 写映射之前的再读之后、写映射（这条映射的 `put_parameter`）之前；② 写映射返回之后、写映射一方的立即摘除之前；
    ③ 立即摘除之后、命令末尾的清理开始读映射之前。三处都以 Q 自己的调用为锚：①② 是这条映射的写请求前后，③ 是
    Q 第一次枚举映射（步 1 到步 8 只点读 SSM，不枚举）。"""
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    q_ecs = HookedEcs(aws.ecs)
    q_ssm = HookedSsm(aws.ssm, before_put=lambda kw: q.hold() if kw["Name"] == path else None,
                      after_put=lambda kw: q.hold() if kw["Name"] == path else None,
                      before_enumeration=lambda n: q.hold() if n == 1 else None)
    q = _Party("推送 Q", lambda: _push(workers.Aws(ssm=q_ssm, ecs=q_ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()))
    return q, q_ecs, q_ssm


def _start_held_push(aws, q, q_ecs) -> str:
    """启动 Q 到位置①，断言它确已注册 R、做完写映射之前的再读（对 R 的 describe 恰一次，那时 R 不带 tag）、尚未写映射：这个前缀下的
    参数与启动 Q 之前整份相同。"""
    before = _stored(aws)
    q.start_until_held()
    [r] = q_ecs.registered
    assert q_ecs.describes.get(r) == 1, "推送应停在对 R 的再读之后"
    assert names.TAG_RETIRED_AT not in _tags(aws, r)
    assert _stored(aws) == before
    return r


@pytest.mark.parametrize("order", ["pass_removes_first", "push_removes_first"])
def test_reread_removes_the_backfilled_tag_of_a_revision_a_held_push_writes_into_its_mapping(aws, order):
    """「打 tag 与写映射的交错」里 tw 落在 r1 与 r3 之间的那种次序，由真实的推送写映射（ADR 0038「打 tag 与写映射的交错」段、
    「候选与静默期起点」段的「重读」，实测项 10「交错」一条）。推送与清理各在一个线程里，按协议位置依次启动与放行（次序为何
    确定见 `_Party`，推送的三个停留位置见 `_held_push`）：

    1. 推送 Q 注册 R（步 6），做完写映射之前的再读（R 为 ACTIVE、不带 tag），停在写映射之前。
    2. 清理 P 读映射（R 不在其中），按注册时刻早于本趟读映射的时刻给 R 补打（值为本趟的时刻），停在补打返回之后、
       映射重读之前。
    3. 放行 Q 写映射（步 7），停在写映射返回之后、它自己的立即摘除之前：R 已在映射里，仍带着 P 补打的 tag。
    4. 两种次序：
       - `pass_removes_first`：先放行 P，P 的重读看到 R 已在映射里，当场摘掉；这时 Q 还没有摘，R 已不带 tag，摘除出自 P。
         再放行 Q 做完立即摘除（对已不带 tag 的 R 再摘一次）。
       - `push_removes_first`：先放行 Q 做完立即摘除、停在它末尾的清理之前，R 已不带 tag；再放行 P，P 的重读同样看到
         R 在映射里，对已不带 tag 的 R 再摘一次，照常成功。
    5. 放行 Q 做完末尾的清理。

    两种次序里 P 都不发注销请求，Q 末尾的清理也不发。守的是：补打之后、重读之前被写进映射的 revision，由补打的那一趟在重读
    之后当场摘掉，不依赖写映射一方的摘除；写映射一方的立即摘除在命令末尾的清理之前完成。最终 R 在映射里、为 ACTIVE、
    不带 tag。真实 ECS 返回的 `registeredAt` 是真实时刻、晚于注入的时钟，P 的描述按注入的时钟覆盖这个字段（moto 不返回它）。"""
    seed_backend(aws)
    backfilled_at = NOW + timedelta(minutes=1)
    q, q_ecs, q_ssm = _held_push(aws)
    p_ecs = HookedEcs(aws.ecs, registered_at=NOW, after_tag=lambda arn: p.hold() if arn in q_ecs.registered else None)
    p_ssm = HookedSsm(aws.ssm)
    p = _Party("清理 P", lambda: _cleanup(aws, backfilled_at, ssm=p_ssm, ecs=p_ecs))

    with _parties(q, p):
        r = _start_held_push(aws, q, q_ecs)

        p.start_until_held()
        assert p_ecs.tagged == [r] and p_ssm.enumerations == 1, "P 应停在补打之后、映射重读之前"
        assert _tags(aws, r)[names.TAG_RETIRED_AT] == backfilled_at.isoformat()

        q.release_until_held()
        assert _mapping(aws, "novaact", "login").value["revision_arn"] == r
        assert q_ecs.untagged == [], "Q 应停在它自己的摘除之前"
        assert _tags(aws, r)[names.TAG_RETIRED_AT] == backfilled_at.isoformat()

        if order == "pass_removes_first":
            p_outcome, _ = p.release_until_done()
            assert p_ecs.untagged == [r] and p_ecs.untag_failed == [] and p_ssm.enumerations == 2
            assert q_ecs.untagged == [], "这时 Q 还没有摘，摘除出自 P 的重读"
            assert names.TAG_RETIRED_AT not in _tags(aws, r)
            q.release_until_held()
            assert q_ecs.untagged == [r] and q_ecs.untag_failed == [] and q_ssm.enumerations == 1
        else:
            q.release_until_held()
            assert q_ecs.untagged == [r] and q_ecs.untag_failed == [] and q_ssm.enumerations == 1
            assert names.TAG_RETIRED_AT not in _tags(aws, r), "Q 写映射之后、末尾的清理之前已摘掉"
            assert p_ecs.untagged == []
            p_outcome, _ = p.release_until_done()
            assert p_ecs.untagged == [r] and p_ecs.untag_failed == [] and p_ssm.enumerations == 2

        q_got = q.release_until_done()
    assert q_got == _push_ok("login", FIRST_DIGEST, 2)
    assert q_ecs.registered == [r]
    assert p_outcome.deleted == () and p_ecs.deregistered == [] and q_ecs.deregistered == [], p_outcome
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == r and r in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, r)


@pytest.mark.parametrize("matured_by", ["manual_tag", "earlier_backfill"])
def test_reread_keeps_a_mature_candidate_that_a_held_push_writes_into_its_mapping_after_the_snapshot(aws, matured_by):
    """注销之前的映射重读拦下成熟候选，由真实的推送写映射（ADR 0038「注册与回收的竞争」段其二的映射重读、「候选与静默期
    起点」段的「重读」，实测项 10「注销之前的重读」一条）。推送与清理各在一个线程里，按协议位置依次启动与放行（次序为何
    确定见 `_Party`，推送的三个停留位置见 `_held_push`）：

    1. 推送 Q 注册 R（步 6），做完写映射之前的再读（R 为 ACTIVE、不带 tag），停在写映射之前。
    2. R 在再读之后带上一个已满静默期的 `gherkai:retired-at`：`manual_tag` 手工打一个早于此刻 3 小时的值；
       `earlier_backfill` 由一趟完整的清理 P0 按注册时刻补打（值为 P0 的时刻），清理 P 的时刻取补打之后满静默期。
    3. 清理 P 读映射（R 不在其中），把 R 收为成熟候选，做完就绪检查与快照（快照里没有 R），停在快照最后一页返回之后、
       映射重读之前。
    4. 放行 Q 写映射（步 7），停在写映射返回之后、它自己的立即摘除之前：R 已在映射里，仍带着那个 tag。
    5. 放行 P：重读看到 R 已在映射里，不注销、摘掉 tag，也不对 R 做最后核对；这时 Q 还没有摘，摘除出自 P。
    6. 放行 Q 做完立即摘除与末尾的清理。

    守的是：快照之后、重读之前被写进映射的成熟候选，注销之前的映射重读把它留下并摘掉 tag，不依赖最后核对，也不依赖写映射
    一方的摘除。最终 R 在映射里、为 ACTIVE、不带 tag。`earlier_backfill` 里 P0 的描述按注入的时钟覆盖 `registeredAt`
    （真实 ECS 返回的是真实时刻、晚于注入的时钟；moto 不返回它）。"""
    seed_backend(aws)
    if matured_by == "manual_tag":
        retired_raw, matured_at = (NOW - timedelta(hours=3)).isoformat(), NOW
    else:
        retired_raw, matured_at = NOW.isoformat(), NOW + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1)
    q, q_ecs, q_ssm = _held_push(aws)
    p_ecs, p_ssm = HookedEcs(aws.ecs), HookedSsm(aws.ssm)
    p_ddb = HookedDdb(aws.ddb, after_query=lambda resp: p.hold() if not resp.get("LastEvaluatedKey") else None)
    p = _Party("清理 P", lambda: _cleanup(aws, matured_at, ssm=p_ssm, ecs=p_ecs, ddb=p_ddb))

    with _parties(q, p):
        r = _start_held_push(aws, q, q_ecs)

        if matured_by == "manual_tag":
            _retire_now(aws, r, NOW - timedelta(hours=3))
        else:
            p0_ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
            p0_outcome, _ = _cleanup(aws, NOW, ecs=p0_ecs)
            assert p0_ecs.tagged == [r] and p0_ecs.untagged == [] and p0_outcome.deleted == (), p0_outcome
        assert _tags(aws, r)[names.TAG_RETIRED_AT] == retired_raw

        p.start_until_held()
        assert p_ddb.queried == SNAPSHOT_DONE and p_ssm.enumerations == 1, "P 应停在快照之后、映射重读之前"
        assert p_ddb.calls == ["describe_table", "query"], "P 应先做就绪检查、再取快照"
        assert p_ecs.describes.get(r) == 1 and p_ecs.untagged == [] and p_ecs.deregistered == []

        q.release_until_held()
        assert _mapping(aws, "novaact", "login").value["revision_arn"] == r
        assert q_ecs.untagged == [], "Q 应停在它自己的摘除之前"
        assert _tags(aws, r)[names.TAG_RETIRED_AT] == retired_raw

        p_outcome, _ = p.release_until_done()
        assert r not in p_ecs.deregistered and p_outcome.deleted == (), p_outcome
        assert p_ecs.untagged == [r] and p_ecs.untag_failed == []
        assert p_ssm.enumerations == 2
        assert p_ecs.describes.get(r) == 1, "已在映射里的候选不再做最后核对"
        assert any(a == r and "重新被映射引用" in why for a, why in p_outcome.kept), p_outcome
        assert q_ecs.untagged == [], "这时 Q 还没有摘，摘除出自 P 的重读"
        assert names.TAG_RETIRED_AT not in _tags(aws, r) and r in _revisions(aws, "novaact")

        q.release_until_held()
        assert q_ecs.untagged == [r] and q_ecs.untag_failed == []
        q_got = q.release_until_done()
    assert q_got == _push_ok("login", FIRST_DIGEST, 2)
    assert q_ecs.registered == [r] and q_ecs.deregistered == []
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == r and r in _revisions(aws, "novaact")
    assert names.TAG_RETIRED_AT not in _tags(aws, r)


@pytest.mark.parametrize("index_status", [INDEX_MISSING, "CREATING", "UPDATING", "DELETING", "describe_fails"])
def test_readiness_check_only_lets_an_active_index_through(aws, index_status):
    """就绪检查：状态分组索引的 `IndexStatus` 为 `ACTIVE` 才继续；缺失、`CREATING`、`UPDATING`、`DELETING` 或
    `DescribeTable` 本身失败，全部候选留下、打一行警告、不 `Query`（ADR 0038「引用检查」段②）。数据出口为空，诊断出口恰是点名
    没有通过的原因的那一句。前缀调用时现读。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ddb = (HookedDdb(aws.ddb, describe_error=RuntimeError("AccessDenied")) if index_status == "describe_fails"
           else HookedDdb(aws.ddb, index_status=index_status))
    reason = {INDEX_MISSING: "运行记录表上没有索引 status_group-run_id-index",
              "describe_fails": f"读取运行记录表 {PREFIX}runs 的状态失败（AccessDenied）"}.get(
        index_status, f"运行记录表的索引 status_group-run_id-index 尚未就绪（当前状态 {index_status}）")
    outcome, (data, text) = _cleanup(aws, NOW, ddb=ddb)
    assert outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert "query" not in ddb.calls
    assert (data, text) == ("", _reclaim_skipped(reason))


def test_readiness_check_with_an_active_index_proceeds_to_one_snapshot(aws):
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ddb = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, NOW, ddb=ddb)
    assert outcome.deleted == (arn,)
    assert ddb.calls == ["describe_table", "query"]
    assert ddb.queried == [(names.RUNS_STATUS_GROUP_GSI, names.STATUS_GROUP_LIVE)]


def test_readiness_check_looks_at_the_status_group_index_only(aws):
    """就绪检查看的是状态分组索引：表上别的索引都为 `ACTIVE`、唯独它不在时，全部候选留下、不 `Query`，警告点名它。"""
    templates = seed_backend(aws)
    arn = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    ddb = HookedDdb(aws.ddb, gsis=[{"IndexName": "other-index", "IndexStatus": "ACTIVE"}])
    outcome, (data, text) = _cleanup(aws, NOW, ddb=ddb)
    assert outcome.deleted == () and arn in _revisions(aws, "novaact")
    assert "query" not in ddb.calls
    assert (data, text) == ("", _reclaim_skipped("运行记录表上没有索引 status_group-run_id-index"))


def test_snapshot_query_failure_keeps_every_candidate_but_still_rereads_for_backfills(aws):
    """快照的 `Query` 失败：全部候选留下并警告；本趟补打过 tag 的仍照常做映射重读。"""
    templates = seed_backend(aws)
    mature = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3))
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "9" * 64, variant="stray")
    ssm = HookedSsm(aws.ssm, before_enumeration=lambda n: _write_mapping_to(aws, orphan) if n == 2 else None)
    ddb = HookedDdb(aws.ddb, query_error=RuntimeError("ProvisionedThroughputExceeded"))
    outcome, (data, text) = _cleanup(aws, NOW, ssm=ssm, ddb=ddb, ecs=HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1)))
    assert outcome.deleted == () and mature in _revisions(aws, "novaact")
    assert (data, text) == ("", _reclaim_skipped("查询运行记录表失败（ProvisionedThroughputExceeded）"))
    assert ssm.enumerations == 2 and names.TAG_RETIRED_AT not in _tags(aws, orphan)


def test_cleanup_does_not_read_the_runs_table_without_a_mature_candidate(aws):
    """没有成熟候选就不读 runs 表（多数 pass 如此）：只有未满静默期的候选时，一次 DynamoDB 调用都没有，也不重读映射。"""
    templates = seed_backend(aws)
    _unmapped_retired(aws, templates, retired_at=NOW)
    ddb = HookedDdb(aws.ddb)
    ssm = HookedSsm(aws.ssm)
    outcome, _ = _cleanup(aws, NOW + timedelta(minutes=30), ddb=ddb, ssm=ssm)
    assert outcome.deleted == () and ddb.calls == [] and ssm.enumerations == 1


def test_snapshot_read_volume_does_not_grow_with_the_number_of_candidates(aws):
    """每趟一次快照：成熟候选从 1 个到 3 个，`Query` 次数不变（被拒方案「对每个候选 revision 逐个 `Query`」）。"""
    templates = seed_backend(aws)
    _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="a", digest="sha256:" + "1" * 64)
    one = HookedDdb(aws.ddb)
    _cleanup(aws, NOW, ddb=one)
    for variant, d in (("b", "2"), ("c", "3"), ("d", "4")):
        _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant=variant, digest="sha256:" + d * 64)
    three = HookedDdb(aws.ddb)
    outcome, _ = _cleanup(aws, NOW, ddb=three)
    assert len(outcome.deleted) == 3
    assert three.calls.count("query") == one.calls.count("query") == 1


def test_cleanup_skips_the_whole_pass_when_the_mappings_cannot_be_listed(aws):
    """读不全 `worker-variant/*` 映射 → **整趟放弃**，不把所有 revision 判成孤儿。

    「读不全就当没有映射」会让每个在用 revision 都变成孤儿并被补打，一小时后的下一趟就会批量回收。
    """
    seed_backend(aws)
    _push(aws, FakeContainer())
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]

    class _BrokenSsm:
        def __getattr__(self, item):
            def boom(**kw):
                raise RuntimeError("AccessDenied: ssm:GetParametersByPath")
            return boom

    ecs = HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1))
    assert _cleanup(aws, NOW, ssm=_BrokenSsm(), ecs=ecs) == (
        workers.CleanupOutcome(deleted=(), kept=()),
        ("", "警告：读不全 worker 镜像映射（AccessDenied: ssm:GetParametersByPath）——本次跳过清理（读不全就分不清哪些还在用，宁可不清也"
             "不误删）。"))
    # 在用的 revision 仍是 ACTIVE，也没有被补打退休时刻：tags 只有推送时打的血缘
    family = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker"
    assert (arn, _revisions(aws, "novaact"), _tags(aws, arn)) == (
        f"{family}:2", [f"{family}:1", f"{family}:2"],
        {"gherkai:variant": "login", "gherkai:version": VERSION, "gherkai:digest": "sha256:" + "0" * 63 + "1",
         "gherkai:template": f"{family}:1"})


def _family_not_listed(engine: str) -> str:
    """末尾的清理列不出 `engine` 的 family 时标准错误上的那一句警告（`ListTaskDefinitions` 以 AccessDeniedException 被拒）。前缀调用时
    现读。"""
    return (f"警告：清理旧 revision 时列不出 {PREFIX}{engine}-worker 的 revision：An error occurred (AccessDeniedException) when "
            "calling the Op operation: AccessDeniedException（留到下次清理）\n")


def test_push_worker_says_the_warnings_of_its_cleanup_on_standard_error(aws):
    """push-worker 末尾的清理列不出 family 的 revision（`ListTaskDefinitions` 被拒，推送本身不列 family）：推送照常以 0 结束，标准输出
    只有推送成功的那一块，清理的警告（每个引擎的 family 各一句，留到下次清理）与提交时怎样选用它的那一句在标准错误上（ADR 0041 决策三：
    警告是诊断）。从命令行入口执行，整份出口比对。"""
    seed_backend(aws)
    ecs = HookedEcs(aws.ecs, list_error=_client_error("AccessDeniedException"))
    assert _push(workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), FakeContainer()) == _push_ok(
        "login", FIRST_DIGEST, 2, err=_family_not_listed("novaact") + _family_not_listed("midscene"))


def test_deploy_says_the_warnings_of_its_cleanup_on_standard_error(aws):
    """deploy 第四步末尾的清理列不出 family 的 revision（同上）：部署照常以 0 结束，标准输出是三步做成的结果，标准错误依次是 cdk 之前的
    那一句、基础镜像同步的两个标题与清理的两句警告。从命令行入口执行，整份出口比对。"""
    seed_backend(aws)
    c = FakeContainer()
    ecs = HookedEcs(aws.ecs, list_error=_client_error("AccessDeniedException"))
    assert _deploy_steps(container=c, aws=workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), clock=_at(NOW)) == Exit(
        0, _FIRST_DEPLOY_DONE, _before_cdk(c) + _synced_titles() + _family_not_listed("novaact") + _family_not_listed("midscene"))


def test_cleanup_never_touches_the_template_revision(aws):
    """模板 revision **没有血缘 tags** → 永不进清理候选（它是所有 variant 的母本，删了就没法再注册）。"""
    templates = seed_backend(aws)
    outcome, _ = _cleanup(aws, NOW + timedelta(days=30), ecs=HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=60)))
    assert outcome.deleted == () and outcome.kept == ()
    for arn in templates.values():
        assert arn in _revisions(aws, arn.rsplit("/", 1)[-1].split("-")[1])
        assert names.TAG_RETIRED_AT not in _tags(aws, arn)


class _StubEcs:
    """最小 ECS 替身：一个已退休满静默期、不在映射里的 revision，专供删除没完成的几种形态。

    `delete_failures` / `delete_error` 造出删除没完成的两种形态：批量 API 的逐项失败（放在响应的 `failures` 里、
    不抛异常）与调用本身抛错；`deregister_error` 造出注销这一步就失败的形态。
    """

    def __init__(self, arn: str, family: str, tags: dict[str, str], *,
                 delete_failures: list[dict] | None = None, delete_error: Exception | None = None,
                 deregister_error: Exception | None = None):
        self.arn, self.family, self._tags = arn, family, dict(tags)
        self.delete_failures, self.delete_error = delete_failures or [], delete_error
        self.deregister_error = deregister_error
        self.deregistered: list[str] = []
        self.deleted: list[str] = []

    def list_task_definitions(self, **kw):
        return {"taskDefinitionArns": [self.arn] if kw.get("familyPrefix") == self.family else []}

    def describe_task_definition(self, **kw):
        return {"taskDefinition": {"family": self.family, "taskDefinitionArn": self.arn, "status": "ACTIVE",
                                   "registeredAt": NOW - timedelta(days=1)},
                "tags": [{"key": k, "value": v} for k, v in self._tags.items()]}

    def deregister_task_definition(self, **kw):
        if self.deregister_error is not None:
            raise self.deregister_error
        self.deregistered.append(kw["taskDefinition"])

    def delete_task_definitions(self, **kw):
        if self.delete_error is not None:
            raise self.delete_error
        if self.delete_failures:
            return {"taskDefinitions": [], "failures": self.delete_failures}
        self.deleted.extend(kw["taskDefinitions"])
        return {"taskDefinitions": [{"taskDefinitionArn": a} for a in kw["taskDefinitions"]], "failures": []}


def _mature_stub(**kw) -> tuple[str, _StubEcs]:
    family = names.task_def_name(PREFIX, "novaact")
    arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{family}:99"
    return arn, _StubEcs(arn, family, {names.TAG_VARIANT: "stray", names.TAG_DIGEST: "sha256:" + "8" * 64,
                                       names.TAG_RETIRED_AT: (NOW - timedelta(hours=5)).isoformat()}, **kw)


def test_cleanup_deletes_a_mature_candidate_on_the_stub(aws):
    seed_backend(aws)
    arn, stub = _mature_stub()
    outcome, _ = _cleanup(aws, NOW, ecs=stub, engines=("novaact",))
    assert outcome.deleted == (arn,) and stub.deregistered == [arn] and stub.deleted == [arn]


def test_cleanup_does_not_count_a_per_item_delete_failure_as_reclaimed(aws):
    """`DeleteTaskDefinitions` 是批量 API：逐项失败放在响应的 `failures` 里、不抛异常——不读它就会把没删掉的也算成回收。"""
    seed_backend(aws)
    arn, stub = _mature_stub(delete_failures=[{"arn": "arn:x", "reason": "INVALID", "detail": "busy"}])
    outcome, _ = _cleanup(aws, NOW, ecs=stub, engines=("novaact",))
    assert outcome.deleted == ()
    assert outcome.kept == ((arn, "已退休，已注销、删除未完成：INVALID（busy）"),), outcome


def test_cleanup_reports_a_delete_error_after_deregister_as_not_retryable(aws):
    """注销成功、删除抛错：revision 已是 INACTIVE，`scan_family` 只列 ACTIVE、以后再也扫不到——原因串不能写成会重试的样子。"""
    seed_backend(aws)
    arn, stub = _mature_stub(delete_error=RuntimeError("Throttling"))
    outcome, _ = _cleanup(aws, NOW, ecs=stub, engines=("novaact",))
    assert outcome.deleted == () and stub.deregistered == [arn]
    assert outcome.kept == ((arn, "已退休，已注销、删除未完成：Throttling"),), outcome
    assert "本次回收失败" not in outcome.kept[0][1]


def test_cleanup_reports_a_deregister_error_as_retryable(aws):
    """注销这一步就抛错：revision 仍是 ACTIVE，下次 pass 还会扫到它——原因串保留「本次回收失败」。"""
    seed_backend(aws)
    arn, stub = _mature_stub(deregister_error=RuntimeError("Throttling"))
    outcome, _ = _cleanup(aws, NOW, ecs=stub, engines=("novaact",))
    assert outcome.deleted == () and stub.deregistered == [] and stub.deleted == []
    assert outcome.kept == ((arn, "已退休，本次回收失败：Throttling"),), outcome


def test_push_worker_runs_a_cleanup_pass_at_the_end(aws):
    """步 8 末的机会式 pass（无定时任务）：一个早已退休的 revision 在下一次 push 时被回收。"""
    templates = seed_backend(aws)
    stale = _register_unmapped(aws, templates, digest="sha256:" + "7" * 64, variant="old")
    _retire_now(aws, stale, NOW - timedelta(hours=3))
    # 早已退休的是第 2 个 revision，这次推送注册的是第 3 个
    assert _push(aws, FakeContainer()) == _push_ok("login", FIRST_DIGEST, 3, out=f"清理：回收 1 个 revision（{PREFIX}novaact-worker:2）\n")
    # 退休满静默期且无引用 → 该被这次 pass 回收：注销之后删除，ACTIVE 与 INACTIVE 里都没有它
    assert (_revisions(aws, "novaact"), _inactive_revisions(aws, "novaact")) == ([_novaact_revision(1), _novaact_revision(3)], [])


# --------------------------------------------------------------------------- deploy 三步

def test_init_default_pointer_only_when_missing(aws):
    """默认指针缺失时初始化为 base，已存在时照原样保留（默认指针记的是团队意图，升级不重置，ADR 0038）：两种都是做成的结果、写到数据
    出口，诊断出口上没有警告。"""
    seed_backend(aws)
    (out, data), (err, diag) = _out(), _out()
    assert workers.init_default_pointer(target=_target(), provider=PROVIDER, aws=aws, out=out, err=err) == "base"
    assert (data(), diag()) == ("默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）", "")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY), Value="common",
                          Type="String", Overwrite=True)
    (out, data), (err, diag) = _out(), _out()
    assert workers.init_default_pointer(target=_target(), provider=PROVIDER, aws=aws, out=out, err=err) == "common"
    assert (data(), diag()) == ("已保留默认 worker 镜像 variant `common`（部署不改动已有的默认设置）", "")


_TAG_RULE = "variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 `-`，总长不超过 128 个字符。"


@pytest.mark.parametrize("value, reason", [
    ("   ", f"variant 名不合法：'   '。{_TAG_RULE}"),
    (" login ", f"variant 名不合法：' login '。{_TAG_RULE}"),
    ("login\n", f"variant 名不合法：'login\\n'。{_TAG_RULE}"),
    ("bad/name", f"variant 名不合法：'bad/name'。{_TAG_RULE}"),
    ("latest", "`latest` 是保留名，不能用作 variant 名，请换一个名字。"),
])
def test_default_pointer_is_read_as_is_and_any_value_counts_as_present(aws, value, reason):
    """默认指针读到的值不去空白（与提交时的读法同一条规则：只有参数不存在才是缺失）：只含空白或带首尾空白的值也算已存在，
    deploy 不改写它。读到的值整串经 variant 名校验（与 list-workers 表头、提交时的解析同一处）：不合法时说明写明它不能用作
    variant 名、点名参数路径并给出重设的命令，不说成保留了一个 variant。"""
    seed_backend(aws)
    path = names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY)
    aws.ssm.put_parameter(Name=path, Value=value, Type="String", Overwrite=True)
    assert workers.read_default_variant(aws.ssm, PREFIX) == value
    (out, data), (err, text) = _out(), _out()
    assert workers.init_default_pointer(target=_target(), provider=PROVIDER, aws=aws, out=out, err=err) == value
    assert aws.ssm.get_parameter(Name=path)["Parameter"]["Value"] == value
    # 重设的命令带前端交来的 provider 名与这次 deploy 的定位的一段；照抄之后解析出的子命令与各选项由
    # cli/tests/test_copyable_deploy_commands.py 核。不说成保留了一个 variant：整份输出逐字比，数据出口上没有「已保留」那一句，
    # 警告在诊断出口上
    assert data() == ""
    assert text() == (f"警告：后端的默认 worker variant 指针（SSM /{PREFIX}backend/worker-default）读到的值不能用作 variant 名。{reason}"
                      "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。\n"
                      f"     部署不改动已有的默认设置，这个值照原样保留。要重设，用 gherkai deploy --provider {PROVIDER} push-worker "
                      f"--prefix {PREFIX} --region {REGION} <镜像> --engine <e> --variant <名> --set-default。")


# 默认指针读到不能用作 variant 名的值时，说明共用的事实部分（点名参数、读到的值与应有的形态、由谁写入）：取值是带前导空格的 base 与
# 保留名 latest。前缀调用时现读（真实账户装置改写它之后同样生效）
_POINTER_FORMS = {
    " base": ("variant 名不合法：' base'。variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 "
              "`-`，总长不超过 128 个字符。"),
    "latest": "`latest` 是保留名，不能用作 variant 名，请换一个名字。",
}


def _pointer_facts(value: str) -> str:
    return (f"后端的默认 worker variant 指针（SSM /{PREFIX}backend/worker-default）读到的值不能用作 variant 名。{_POINTER_FORMS[value]}"
            "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。")


@pytest.mark.parametrize("value", list(_POINTER_FORMS))
def test_deploy_step_three_says_who_writes_a_default_pointer_that_is_not_a_variant_name(aws, value):
    """从命令行入口执行 `gherkai deploy --vpc default`，默认指针读到的是带前导空格的 base 或保留名 latest：第 3 步不改写它，警告点名参数、
    写明读到的值与应有的形态与由谁写入，再给重设的命令；部署照常完成，退出码 0。整份出口比：标准输出是三步做成的结果（这里只有各
    variant 已是最新），标准错误依次是找回项目的那一句、基础镜像同步的两个标题与默认指针的警告；默认指针读回仍是原值。"""
    seed_backend(aws)
    aws.ssm.put_parameter(Name=f"/{PREFIX}backend/vpc", Value="default", Type="String")
    aws.ssm.put_parameter(Name=f"/{PREFIX}backend/worker-default", Value=value, Type="String")
    c = FakeContainer(digests=["sha256:" + "1" * 64, "sha256:" + "2" * 64])
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, container=c, cdk=Cdk(0),
                    stacks={REGION: [f"BackendStack-{PREFIX[:-1]}"]}, clock=fixed_clock(NOW), tz=AS_ARRANGED, shells=shells_of(aws))
    got = rig.run(["deploy", "--vpc", "default", "--prefix", PREFIX, "--region", REGION])
    base = {e: f"ghcr.io/zhiyanliu/gherkai-worker-{e}:{VERSION}" for e in ("novaact", "midscene")}
    assert got == Exit(0, "各 variant 的 worker 运行配置已是最新，无需更新\n", (
        f"沿用 Device Farm 里已有的同名项目 {PREFIX}devices：{DEVICE_FARM_PROJECT}\n"
        f"\n== 基础镜像同步 novaact：{base['novaact']} ==\n\n== 基础镜像同步 midscene：{base['midscene']} ==\n"
        f"警告：{_pointer_facts(value)}\n"
        f"     部署不改动已有的默认设置，这个值照原样保留。要重设，用 gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} "
        f"--region {REGION} <镜像> --engine <e> --variant <名> --set-default。\n"))
    assert aws.ssm.get_parameter(Name=f"/{PREFIX}backend/worker-default")["Parameter"]["Value"] == value


def test_deploy_with_matching_data_versions_runs_cdk_and_then_the_worker_image_steps(aws, monkeypatch):
    """示范：从命令行入口执行 `gherkai deploy --vpc default`，stack 已在、记下的 VPC 取值与数据版本都与本次相同，cdk 以 0 结束。cdk 之前
    读 stack、VPC 取值、数据版本与 Device Farm 项目记录（都相同：不输出、不另读版本戳、不数 run），找回项目、交给 cdk；cdk 之后的三步
    开头重读一次数据版本，第 2 步拉这次的发行版本在 GHCR 上的基础镜像、走推送同一条路径推成 `base`（在目标引用上读两个标注，记录
    记下协议版本与能力，digest 取自推送输出），第 3 步把缺失的默认指针初始化为 base，第 4 步各 variant 已是最新（ADR 0038「`gherkai
    deploy` 的 worker 镜像四步」，ADR 0037 决策 7「`deploy` 入口的检查」）。出口整份比对：退出码 0、标准输出是三步做成的结果、标准错误
    是找回项目的那一句与基础镜像同步的两个标题（过程，ADR 0041 决策三）；容器引擎与 cdk 的整份调用序列；全部 AWS 请求的整份序列（没有 DynamoDB 请求：不数 run）；这个前缀下的参数读回整份。

    注册的 revision 的期望由用例摆下的模板读回之后拼出，理由同推送的示范：模板的各个字段原样带走，只有镜像栏换成按 digest 的引用。"""
    templates = seed_backend(aws)
    aws.ssm.put_parameter(Name=f"/{PREFIX}backend/vpc", Value="default", Type="String")
    first, second = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    family = {e: f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}{e}-worker" for e in ("novaact", "midscene")}
    template = {e: aws.ecs.describe_task_definition(taskDefinition=f"{family[e]}:1")["taskDefinition"] for e in ("novaact", "midscene")}
    c = FakeContainer(digests=[first, second])
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, container=c, cdk=Cdk(0),
                    stacks={REGION: [f"BackendStack-{PREFIX[:-1]}"]}, clock=fixed_clock(NOW), tz=AS_ARRANGED, shells=shells_of(aws))
    requests = aws_requests(monkeypatch)
    got = rig.run(["deploy", "--vpc", "default", "--prefix", PREFIX, "--region", REGION])
    seen = list(requests)

    base = {e: f"ghcr.io/zhiyanliu/gherkai-worker-{e}:{VERSION}" for e in ("novaact", "midscene")}
    target = {e: f"{REGISTRY}/{PREFIX}{e}-worker:base" for e in ("novaact", "midscene")}
    assert got == Exit(0, "默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）\n各 variant 的 worker 运行配置已是最新，无需更新\n",
                       (f"沿用 Device Farm 里已有的同名项目 {PREFIX}devices：{DEVICE_FARM_PROJECT}\n"
                        f"\n== 基础镜像同步 novaact：{base['novaact']} ==\n\n== 基础镜像同步 midscene：{base['midscene']} ==\n"))
    # cdk 之前探活一次（纯发行版本、协议版本不变：只警告不拦），三步开头再探活一次，之后两个引擎各拉、打 tag、读标注、登录、推送
    assert c.calls == [("probe",), ("probe",),
                       *[call for e in ("novaact", "midscene") for call in (
                           ("pull", base[e], "linux/amd64"), ("tag", base[e], target[e]), ("inspect", target[e]),
                           ("login", REGISTRY, "AWS"), ("push", target[e]))]]
    assert rig.cdk.calls == [CdkCall(
        [cdk_executable(), "deploy", "--app", f"{shlex.quote(sys.executable)} -m gherkai_deploy_aws.app", "--output",
         f"{WORK_DIR}/cdk.out", "-c", f"prefix={PREFIX}", "-c", f"version={VERSION}", "-c", "use_default_vpc=true",
         "-c", f"device_farm_project={DEVICE_FARM_PROJECT}"],
        {"AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "GHERKAI_LAMBDA_ASSET_DIR": WORK_DIR})]
    assert (rig.engines_built, rig.aws_built, rig.device_farm.calls) == (
        ["docker"], [(REGION, None)], [("resolve_or_create_project", PREFIX, None, None)])

    def param(key: str) -> AwsRequest:
        return AwsRequest("ssm", "GetParameter", {"Name": f"/{PREFIX}backend/{key}"})

    digest = {"novaact": first, "midscene": second}
    record = {e: {"template_arn": f"{family[e]}:1", "revision_arn": f"{family[e]}:2", "digest": digest[e], "pushed_at": NOW.isoformat(),
                  "worker_protocol_version": WORKER_PROTOCOL_VERSION, "capabilities": capabilities_for(e)}
              for e in ("novaact", "midscene")}
    registered = {e: {**{k: v for k, v in template[e].items() if k not in _TASK_DEF_READ_ONLY},
                      "containerDefinitions": [{**template[e]["containerDefinitions"][0],
                                                "image": f"{REGISTRY}/{PREFIX}{e}-worker@{digest[e]}"}],
                      "tags": [{"key": "gherkai:variant", "value": "base"}, {"key": "gherkai:version", "value": VERSION},
                               {"key": "gherkai:digest", "value": digest[e]}, {"key": "gherkai:template", "value": f"{family[e]}:1"}]}
                  for e in ("novaact", "midscene")}

    def untag(arn: str) -> AwsRequest:
        return AwsRequest("ecs", "UntagResource", {"resourceArn": arn, "tagKeys": ["gherkai:retired-at"]})

    assert seen == [
        AwsRequest("cloudformation", "DescribeStacks", {"StackName": f"BackendStack-{PREFIX[:-1]}"}),
        param("vpc"), param("data-versions"), param("device-farm-project"),          # cdk 之前
        param("data-versions"),                                                       # 三步开头的重读
        *[r for e in ("novaact", "midscene") for r in (                               # 第 2 步：推送同一条路径推成 base
            param(f"worker-template/{e}"),
            AwsRequest("ecr", "GetAuthorizationToken", {}),                           # 仓库地址与登录凭证
            AwsRequest("ecr", "DescribeImages", {"repositoryName": f"{PREFIX}{e}-worker", "imageIds": [{"imageTag": "base"}]}),
            param(f"worker-variant/{e}/base"),                                        # 原记录
            _describe_td(f"{family[e]}:1"),
            AwsRequest("ecs", "RegisterTaskDefinition", registered[e]),
            _describe_td(f"{family[e]}:2"),                                           # 写记录之前重读新 revision
            AwsRequest("ssm", "PutParameter", {"Name": f"/{PREFIX}backend/worker-variant/{e}/base", "Value": json.dumps(record[e]),
                                               "Type": "String", "Overwrite": True}),
            untag(f"{family[e]}:2"))],                                                # 无条件摘除
        param("worker-default"),                                                      # 第 3 步
        AwsRequest("ssm", "PutParameter", {"Name": f"/{PREFIX}backend/worker-default", "Value": "base", "Type": "String",
                                           "Overwrite": True}),
        _enumerate_variants(),                                                        # 第 4 步：各 variant 已从当前模板派生
        *[r for e in ("novaact", "midscene") for r in (
            param(f"worker-template/{e}"), AwsRequest("ecs", "DescribeTaskDefinition", {"taskDefinition": f"{family[e]}:2"}),
            untag(f"{family[e]}:2"))],
        _enumerate_variants(),                                                        # 清理：枚举记录、列举并描述两个 family
        *[r for e in ("novaact", "midscene") for r in (_list_td(e), _describe_td(f"{family[e]}:1"), _describe_td(f"{family[e]}:2"))],
    ]
    stored = aws.ssm.get_parameters_by_path(Path=f"/{PREFIX}backend/", Recursive=True)["Parameters"]
    assert {p["Name"]: p["Value"] for p in stored} == {
        f"/{PREFIX}backend/data-versions": json.dumps(LOCAL_DV), f"/{PREFIX}backend/version": VERSION,
        f"/{PREFIX}backend/vpc": "default", f"/{PREFIX}backend/worker-default": "base",
        **{f"/{PREFIX}backend/worker-template/{e}": templates[e] for e in ("novaact", "midscene")},
        **{f"/{PREFIX}backend/worker-variant/{e}/base": json.dumps(record[e]) for e in ("novaact", "midscene")}}


def test_sync_base_rejects_a_base_image_whose_capability_label_names_another_engine_with_exit_1(aws):
    """同步的基础镜像的能力标注里的引擎不是所同步的那个：在推送与任何 ECS 调用之前拒绝，说明与 push-worker 同一句；在 cdk 之后，
    部署以退出码 1 结束，接四步共用的收尾句（ADR 0038「镜像标注」段「读出」、「四步的失败语义」）。"""
    seed_backend(aws)
    c = FakeContainer(labels=image_labels("midscene"))
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    ref = "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0"
    assert _deploy_steps(version=VERSION, container=c, aws=spies, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}\n== 基础镜像同步 novaact：{ref} ==\n"
        f"镜像 {ref} 的能力标注写的引擎是 midscene，这次推送给的是 novaact。没有推送这个镜像。\n"
        f"{_steps_unfinished_said()}\n"))
    assert not any(call[0] in ("login", "push") for call in c.calls)
    assert spies.ecs.calls == [] and spies.ecr.calls == ["get_authorization_token"]
    assert "put_parameter" not in spies.ssm.calls


@pytest.mark.parametrize("extra, said", [
    (', "note": "\\ud800"', "里有不成对的代理项"),
    (', "later_key": 1e400', "里有超出双精度浮点数范围的数字"),
    (', "later_key": ' + "1" * 4301, "里有位数超出可读范围的整数"),
], ids=["lone-surrogate", "overflow", "long-integer"])
def test_sync_base_rejects_a_capability_label_that_cannot_be_written_back_with_exit_1_and_the_closing_sentence(aws, extra, said):
    """同步的基础镜像的能力标注写不回标准 JSON 的 UTF-8 文本：在推送与任何 ECS 调用之前，按标注校验那一句拒绝，部署以退出码 1 结束、
    接四步共用的收尾句；不经兜底的 AWS 调用失败，也不带解释器的报错原话。整份输出与样例逐字相等。"""
    seed_backend(aws)
    c = FakeContainer(labels=image_labels("novaact", capabilities=_caps_text("novaact", extra)))
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    ref = "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0"
    assert _deploy_steps(version=VERSION, container=c, aws=spies, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}\n== 基础镜像同步 novaact：{ref} ==\n"
        f"镜像 {ref} 的能力标注（gherkai.worker-capabilities）{said}。没有推送这个镜像。\n"
        f"{_steps_unfinished_said()}\n"))
    assert not any(call[0] in ("login", "push") for call in c.calls)
    assert spies.ecs.calls == [] and spies.ecr.calls == ["get_authorization_token"]
    assert "put_parameter" not in spies.ssm.calls


@pytest.mark.parametrize("label, shown", [
    (str(WORKER_PROTOCOL_VERSION + 1), str(WORKER_PROTOCOL_VERSION + 1)),
    # 位数超过解释器整数位数的上限：同样是一个不同的协议版本，镜像一侧引出原值的前 200 个字节、不做整数转换
    ("1" * 4301, "1" * 200),
], ids=["higher", "more-digits-than-the-interpreter-converts"])
def test_sync_base_rejects_a_base_image_of_another_protocol_version_with_the_three_values_and_exit_1(aws, label, shown):
    """同步的基础镜像的协议版本标注与这次部署的命令行工具不同：写镜像、本机与后端三方的值（后端一侧取自部署四步开头那一次读到的），
    末尾加固定话；在推送与任何 ECS 调用之前结束，部署以退出码 1 结束、接四步共用的收尾句（ADR 0038「gherkai deploy 的 worker 镜像
    四步」第 2 步、ADR 0037 决策 7「说明的要点」表「推送：协议版本不同」一行）。"""
    seed_backend(aws)
    c = FakeContainer(labels={**image_labels("novaact"), names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION: label})
    spies = workers.Aws(ssm=Spy(aws.ssm), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=aws.ddb)
    ref = "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0"
    p = WORKER_PROTOCOL_VERSION
    assert _deploy_steps(version=VERSION, container=c, aws=spies, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}\n== 基础镜像同步 novaact：{ref} ==\n"
        f"镜像 {ref} 的 worker 协议版本是 {shown}，本机 gherkai {VERSION} 是 {p}，这个后端记下的也是 {p}。"
        f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}\n{_steps_unfinished_said()}\n"))
    assert not any(call[0] in ("login", "push") for call in c.calls)
    assert spies.ecs.calls == [] and spies.ecr.calls == ["get_authorization_token"]
    assert "put_parameter" not in spies.ssm.calls


@pytest.mark.parametrize("dev", [
    "1.4.0.post3.dev0+28c1684",
    # 取不到发行版本时 deploy 传下来的字面量（ADR 0037 决策 6「版本戳」）：按非纯发行版本处理，同样跳过
    pytest.param("unknown", id="unknown"),
])
def test_sync_base_skips_non_pure_release_but_deploy_continues(aws, dev):
    """dev 版（`.dev`/`.post`/本地段）**GHCR 上不存在对应基础镜像** → 明确警告 + 跳过基础镜像同步，第 3/4 步照常执行。

    判据复用 `compose.is_pure_release`（决策 2b：非纯净版本一定带 `+`/`.dev`）。硬失败会逼 contributor 绕过命令。两种情形各说各的原因
    （ADR 0038 四步第 2 步）：取不到时写「未知」，不显示字面量，也不说成带 .dev/.post/本地段。警告在标准错误上，第 3/4 步做成的结果在
    标准输出上。
    """
    seed_backend(aws, stamp=dev)
    c = FakeContainer()
    if dev == names.UNKNOWN_RELEASE_VERSION:
        reason, lead = "CLI 版本未知（取不到发行版本，例如直接从源码执行）", "从源码执行时要能运行"
    else:
        reason, lead = f"CLI 版本 {dev} 不是纯发行版（含 .dev/.post/本地段）", "dev 版要能运行"
    assert _deploy_steps(version=dev, container=c, aws=aws, clock=_at(NOW)) == Exit(0, (
        "默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）\n各 variant 的 worker 运行配置已是最新，无需更新\n"), (
        f"{_before_cdk(c, dev)}警告：{reason}——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
        f"     {lead}：本地 build 一份镜像后 `gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} "
        "<镜像> --engine <e> --variant base`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 `--worker-variant base`，"
        "或推那个同名 variant）。\n"))
    assert not any(k == "pull" for k, *_ in c.calls), "dev 版不该去拉 GHCR"
    assert aws.ssm.get_parameter(Name=names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY)
                                 )["Parameter"]["Value"] == "base", "第 3 步照常执行"


def test_sync_base_pull_failure_names_the_image_and_the_engines_words_without_asserting_a_cause(aws):
    """拉不到基础镜像：以退出码 1 结束，说明给出拉的是哪一份与容器引擎的原话，不断定原因（可能是这个版本还没有发布，也可能是出网、
    限流、鉴权），也不预告重新执行的结果；之后只接四步共用的收尾句（ADR 0038「四步的失败语义」）。"""
    seed_backend(aws)
    c = FakeContainer()
    c.pull_fails = True
    ref = "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0"
    # 整份输出与样例逐字相等：cdk 已成功而后续步骤失败 → 退出码 1；拉的是哪一份、容器引擎的原话，之后只有收尾句，没有一句断定原因或
    # 预告重新执行的结果
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}\n== 基础镜像同步 novaact：{ref} ==\n拉不到 novaact 的基础镜像 {ref}：模拟 GHCR 拉取失败\n"
        f"{_steps_unfinished_said()}\n"))


def test_rederive_registers_from_the_new_template_and_retires_the_old(aws):
    """deploy 改了模板（如 cpu）→ 用**新模板 + 已记录的 digest** 重注册；镜像一个字节不动。改写记录时先读、再改、再写：只换
    `template_arn` 与 `revision_arn`，`pushed_at`、协议版本、能力与不认识的键（记录顶层与能力对象里的）照原样保留（ADR 0038
    「gherkai deploy 的 worker 镜像四步」第 4 步）。"""
    seed_backend(aws)
    caps = capabilities_for("novaact", session_warmup=False, later_key=[1])
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64], labels=image_labels("novaact", capabilities=caps)))
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    # 记录的协议版本与本命令行工具的不同（别的版本推送的；记录照样读得懂、照样重派生）：写回的是记录里的那一个，不是本命令行工具的
    before = {**_mapping(aws, "novaact", "login").value, "written_by_a_later_release": {"k": "v"},
              "worker_protocol_version": WORKER_PROTOCOL_VERSION + 1}
    aws.ssm.put_parameter(Name=path, Value=json.dumps(before), Type="String", Overwrite=True)
    new_templates = seed_backend(aws, cpu="2048")            # 模拟 cdk 换出新模板 revision
    assert new_templates["novaact"] != before["template_arn"]

    (out, text), (err, warned) = _out(), _out()
    results = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                        aws=aws, clock=_at(NOW + timedelta(days=3)), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    after = _mapping(aws, "novaact", "login")
    # 同一个 family 里：第 1 个 revision 是原模板，第 2 个是推送注册的，第 3 个是新模板，重派生注册的是第 4 个（前缀、region 与账号
    # 取本模块的 PREFIX、REGION 与 ACCOUNT）
    family = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker"
    assert results == [workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "3" * 64, revision_arn=f"{family}:4")]
    assert text() == (f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:4"
                      f"（旧配置 {PREFIX}novaact-worker:2 已标记待清理）")
    assert (before["revision_arn"], new_templates["novaact"]) == (f"{family}:2", f"{family}:3")
    assert after == {**before, "template_arn": f"{family}:3", "revision_arn": f"{family}:4"}
    assert list(after.value) == list(before)
    td = aws.ecs.describe_task_definition(taskDefinition=after.value["revision_arn"])["taskDefinition"]
    assert td["cpu"] == "2048", "重派生的意义就在于让既有 variant 跟上模板的新配置"
    assert td["containerDefinitions"][0]["image"].endswith(f"@{before['digest']}")
    assert _tags(aws, before["revision_arn"])[names.TAG_RETIRED_AT] == (NOW + timedelta(days=3)).isoformat()


def test_rederive_skips_when_template_arn_is_unchanged(aws):
    """模板没变、所指 revision 为 ACTIVE：不注册，记录逐字不变、没有写 SSM。"""
    seed_backend(aws)
    _push(aws, FakeContainer())
    before = _revisions(aws, "novaact")
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    raw = aws.ssm.get_parameter(Name=path)["Parameter"]["Value"]
    ssm = Spy(aws.ssm)
    (out, text), (err, warned) = _out(), _out()
    results = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=names.ENGINES, version=VERSION,
                                        aws=workers.Aws(ssm=ssm, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb), clock=_at(NOW), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    assert (results, text(), _revisions(aws, "novaact")) == ([], "各 variant 的 worker 运行配置已是最新，无需更新", before)
    assert "put_parameter" not in ssm.calls
    assert aws.ssm.get_parameter(Name=path)["Parameter"]["Value"] == raw


def test_rederive_covers_every_record_regardless_of_the_pushing_release_version(aws):
    """重派生遍历这个引擎的全部对应关系记录、不按发行版本筛（ADR 0038「`gherkai deploy` 的 worker 镜像四步」第 4 步）：
    别的发行版本推送的 variant 同样换到新模板。读不懂的记录不改写；别的根下的参数（1.5 之前按发行版本命名的
    `worker-image/`）不读、不碰。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]), version="1.3.0")              # 另一个发行版本推的
    _push(aws, FakeContainer(digests=["sha256:" + "2" * 64]), variant="base")
    broken = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "broken"))
    aws.ssm.put_parameter(Name=broken, Value="{ 这不是 JSON", Type="String")
    old_root = names.ssm_path(PREFIX, "worker-image/novaact/1.4.9-login")
    old_value = json.dumps(_mapping(aws, "novaact", "login").value)
    aws.ssm.put_parameter(Name=old_root, Value=old_value, Type="String")
    new_templates = seed_backend(aws, cpu="2048")
    (out, text), (err, warned) = _out(), _out()
    results = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=names.ENGINES, version=VERSION,
                                        aws=aws, clock=_at(NOW), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    # revision 号按注册的先后：:1 与 :4 是先后两个模板，:2、:3 是两次推送注册的，重派生按记录的先后注册 :5、:6
    assert (results, text()) == (
        [workers.PushOutcome(engine="novaact", variant="base", digest="sha256:" + "2" * 64, revision_arn=_novaact_revision(5)),
         workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "1" * 64, revision_arn=_novaact_revision(6))],
        f"novaact/base 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:5（旧配置 {PREFIX}novaact-worker:3 已标记待清理）\n"
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:6（旧配置 {PREFIX}novaact-worker:2 已标记待清理）")
    for variant in ("base", "login"):
        assert _mapping(aws, "novaact", variant).value["template_arn"] == new_templates["novaact"]
    assert aws.ssm.get_parameter(Name=broken)["Parameter"]["Value"] == "{ 这不是 JSON"
    assert aws.ssm.get_parameter(Name=old_root)["Parameter"]["Value"] == old_value


def test_rederive_registers_nothing_for_a_record_without_a_protocol_version_next_to_one_it_rederives(aws):
    """同一前缀下一条读得懂、模板已换的 login 与一条缺 `worker_protocol_version` 的 weird（读不懂，模板同样是旧的）：重派生只为 login
    注册一个 revision、写进 login 的记录，family 的 ACTIVE revision 只多这一个；weird 逐字不变，不为它注册（ADR 0038「gherkai deploy 的
    worker 镜像四步」第 4 步：读不懂的记录不改写，也不为它注册）。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]))
    _push(aws, FakeContainer(digests=["sha256:" + "2" * 64]), variant="weird")
    weird = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "weird"))
    record = _mapping(aws, "novaact", "weird").value
    del record["worker_protocol_version"]
    raw = json.dumps(record)
    aws.ssm.put_parameter(Name=weird, Value=raw, Type="String", Overwrite=True)
    new_templates = seed_backend(aws, cpu="2048")
    active_before = set(_revisions(aws, "novaact"))
    ecs = HookedEcs(aws.ecs)
    (out, text), (err, warned) = _out(), _out()
    results = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                        aws=workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), clock=_at(NOW), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    # weird 不注册、不报：重派生只为 login 注册 :5（:1 与 :4 是先后两个模板，:2、:3 是两次推送注册的）
    assert (results, text()) == (
        [workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "1" * 64, revision_arn=_novaact_revision(5))],
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:5（旧配置 {PREFIX}novaact-worker:2 已标记待清理）")
    login = _mapping(aws, "novaact", "login").value
    assert ecs.registered == [login["revision_arn"]] and login["template_arn"] == new_templates["novaact"]
    assert set(_revisions(aws, "novaact")) - active_before == {login["revision_arn"]}
    assert aws.ssm.get_parameter(Name=weird)["Parameter"]["Value"] == raw


def test_rederive_enumerates_ssm_once_and_reads_the_template_once_per_engine(aws):
    """重派生是「枚举一次、逐引擎筛」+「repo URI 每引擎算一次」：SSM 全量枚举次数不随引擎数增长、
    模板 describe 次数不随 variant 数翻倍。

    **只断输出照不出这两条**——逐引擎重走枚举 / 逐 variant 重读模板，结果一模一样，只是多打 AWS 调用
    （枚举要翻页，每页 10 条）。
    """
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]))
    _push(aws, FakeContainer(digests=["sha256:" + "2" * 64]), variant="base")
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64]), engine="midscene")
    new_templates = seed_backend(aws, cpu="2048")             # cdk 换出新模板 → 三个 variant 全部待重派生

    ssm_spy, ecs_counter = Spy(aws.ssm), CountingEcs(aws.ecs)
    counted = workers.Aws(ssm=ssm_spy, ecs=ecs_counter, ecr=aws.ecr, ddb=aws.ddb)
    (out, text), (err, warned) = _out(), _out()
    results = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=names.ENGINES, version=VERSION,
                                        aws=counted, clock=_at(NOW), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    midscene = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}midscene-worker"
    assert (results, text()) == (
        [workers.PushOutcome(engine="novaact", variant="base", digest="sha256:" + "2" * 64, revision_arn=_novaact_revision(5)),
         workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "1" * 64, revision_arn=_novaact_revision(6)),
         workers.PushOutcome(engine="midscene", variant="login", digest="sha256:" + "3" * 64, revision_arn=f"{midscene}:4")],
        f"novaact/base 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:5（旧配置 {PREFIX}novaact-worker:3 已标记待清理）\n"
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:6（旧配置 {PREFIX}novaact-worker:2 已标记待清理）\n"
        f"midscene/login 的 worker 运行配置已按本次部署更新为 {PREFIX}midscene-worker:4（旧配置 {PREFIX}midscene-worker:2 已标记待清理）")
    assert ssm_spy.calls.count("get_parameters_by_path") == 1, \
        f"全量枚举应只执行一次（两个引擎共用），实际 {ssm_spy.calls.count('get_parameters_by_path')} 次"
    # 每引擎：取 repo URI 读模板一次 + 每个新 revision 从模板复制一次（不扫 family：重派生不复用已有的 revision）
    assert ecs_counter.described.count(new_templates["novaact"]) == 3, ecs_counter.described
    assert ecs_counter.described.count(new_templates["midscene"]) == 2, ecs_counter.described


def test_deploy_says_the_warnings_of_its_image_steps_on_standard_error(aws):
    """deploy 改了模板（cpu）、login 的记录还指着旧模板派生的 revision，cdk 之后的镜像步骤里摘除 `gherkai:retired-at` 一律失败
    （`UntagResource` 抛出 Throttling）：各处只警告，部署照常以 0 结束（ADR 0041 决策三：警告是诊断，同一句在各处落在同一条流）。
    摘除失败出在三处：第 2 步把两个引擎的 base 写进映射之后（novaact 的第 4 个、midscene 的第 3 个 revision）；第 4 步重派生跳过两条
    已是新模板的 base 记录时；重派生给 login 注册第 5 个 revision、写进映射之后（被替换的第 2 个照常记下退休时刻）。从命令行入口执行，
    整份出口比对：标准输出是三步做成的结果，标准错误依次是 cdk 之前的那一句、两个同步标题各自之后的警告与重派生的三句警告。前缀
    调用时现读。"""
    seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "3" * 64])) == _push_ok("login", "sha256:" + "3" * 64, 2)
    seed_backend(aws, cpu="2048")     # 模拟 cdk 换出新模板：novaact 的第 3 个、midscene 的第 2 个 revision
    c = FakeContainer()
    ecs = HookedEcs(aws.ecs, untag_error=RuntimeError("Throttling"))
    novaact, midscene = f"{PREFIX}novaact-worker", f"{PREFIX}midscene-worker"
    base = {e: f"ghcr.io/zhiyanliu/gherkai-worker-{e}:{VERSION}" for e in ("novaact", "midscene")}
    assert _deploy_steps(container=c, aws=workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb), clock=_at(NOW)) == Exit(0, (
        "默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）\n"
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {novaact}:5（旧配置 {novaact}:2 已标记待清理）\n"), (
        _before_cdk(c)
        + f"\n== 基础镜像同步 novaact：{base['novaact']} ==\n" + _retired_at_not_removed(f"{novaact}:4")
        + f"\n== 基础镜像同步 midscene：{base['midscene']} ==\n" + _retired_at_not_removed(f"{midscene}:3")
        + _retired_at_not_removed(f"{novaact}:4") + _retired_at_not_removed(f"{novaact}:5")
        + _retired_at_not_removed(f"{midscene}:3")))
    assert _tags(aws, _novaact_revision(2))[names.TAG_RETIRED_AT] == NOW.isoformat()


def test_interrupted_rederive_registers_again_when_executed_again(aws):
    """重派生中断在注册与写映射之间，重新执行时再注册一个、不沿用上次注册的那个（ADR 0038 deploy 第 4 步，被拒方案「孤儿复用」）。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64]))
    before = _mapping(aws, "novaact", "login").value
    seed_backend(aws, cpu="2048")
    # revision 号按注册的先后：:1 与 :3 是先后两个模板，:2 是推送注册的，中断那次注册 :4
    family = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker"
    broken = workers.Aws(ssm=_failing_mapping_put(aws), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb)
    (out, text), (err, warned) = _out(), _out()
    assert outcome(workers.rederive_variants, target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=broken,
                   clock=_at(NOW), out=out, err=err) == Raised(RuntimeError, "模拟中断：写映射之前进程被结束")
    assert warned() == ""   # 诊断出口上没有任何一句
    # 中断在写映射之前：一句都没有报出，映射不变
    assert (text(), _mapping(aws, "novaact", "login"), _revisions(aws, "novaact")) == (
        "", before, [f"{family}:{n}" for n in (1, 2, 3, 4)])

    (out, text), (err, warned) = _out(), _out()
    # 重新执行再注册一个（:5）、写进映射，不沿用中断那次注册的 :4；说明只有更新的那一句
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                     aws=aws, clock=_at(NOW), out=out, err=err) == [
        workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "3" * 64, revision_arn=f"{family}:5")]
    assert warned() == ""   # 诊断出口上没有任何一句
    # 记录换成新模板派生的 :5，其余各项照旧
    assert (text(), _mapping(aws, "novaact", "login")) == (
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:5（旧配置 {PREFIX}novaact-worker:2 已标记待清理）",
        {**before, "template_arn": f"{family}:3", "revision_arn": f"{family}:5"})


def test_revision_left_by_an_interrupted_rederive_is_backfilled_and_reclaimed_after_the_quiet_period(aws):
    """重派生中断在注册与写映射之间、重新执行之后，上次注册的那一批从未进入映射，由之后的清理补打、满静默期后回收
    （ADR 0038 deploy 第 4 步与「候选与静默期起点」段）。串起的步骤：

    1. deploy 改了模板，重派生为 login 注册 R1，写映射时中断：映射仍指向原 revision R0，R1 不带 `gherkai:retired-at`。
    2. 重新执行重派生：新注册 R2 写进映射，给 R0 打 tag；R1 不被沿用，重派生也不给它打 tag。
    3. 之后的一趟清理：R1 不在任何映射里、没有 tag、注册时刻早于本趟读映射的时刻，补打（值为本趟的时刻）、本趟留下。
    4. 补打之后未满静默期的一趟：R1 留下，不发注销请求；R0 按替换时打的值先到期、被回收。
    5. 补打满静默期之后的一趟：R1 被回收，R2 仍在映射里、仍为 ACTIVE。

    守的是：中断留下的那一批经清理的补打进入回收，静默期从补打的时刻起算。真实 ECS 返回的 `registeredAt` 是真实时刻、
    晚于注入的时钟，清理一侧的描述按注入的时钟覆盖这个字段（moto 不返回它）。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64]))
    before = _mapping(aws, "novaact", "login").value
    seed_backend(aws, cpu="2048")
    interrupted = HookedEcs(aws.ecs)
    broken = workers.Aws(ssm=_failing_mapping_put(aws), ecs=interrupted, ecr=aws.ecr, ddb=aws.ddb)
    (out, text), (err, warned) = _out(), _out()
    assert outcome(workers.rederive_variants, target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=broken,
                   clock=_at(NOW), out=out, err=err) == Raised(RuntimeError, "模拟中断：写映射之前进程被结束")
    assert warned() == ""   # 诊断出口上没有任何一句
    [left] = interrupted.registered
    # 中断在写映射之前：一句都没有报出，映射不变
    assert (text(), _mapping(aws, "novaact", "login")) == ("", before)
    assert names.TAG_RETIRED_AT not in _tags(aws, left)

    rederived_at = NOW + timedelta(minutes=5)
    again = HookedEcs(aws.ecs)
    (out, text), (err, warned) = _out(), _out()
    [result] = workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                         aws=workers.Aws(ssm=aws.ssm, ecs=again, ecr=aws.ecr, ddb=aws.ddb),
                                         clock=_at(rederived_at), out=out, err=err)
    assert warned() == ""   # 诊断出口上没有任何一句
    # 新注册的是 :5（:1 与 :3 是先后两个模板，:2 是推送注册的，:4 是中断那次注册的）；说明只有更新的那一句
    assert text() == (f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:5"
                      f"（旧配置 {PREFIX}novaact-worker:2 已标记待清理）")
    assert again.registered == [result.revision_arn] and result.revision_arn != left
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == result.revision_arn
    assert again.tagged == [before["revision_arn"]], again.tagged
    assert _tags(aws, before["revision_arn"])[names.TAG_RETIRED_AT] == rederived_at.isoformat()
    assert names.TAG_RETIRED_AT not in _tags(aws, left) and left in _revisions(aws, "novaact")

    cleaner = HookedEcs(aws.ecs, registered_at=NOW)
    backfilled_at = NOW + timedelta(minutes=10)
    swept, _ = _cleanup(aws, backfilled_at, ecs=cleaner)
    assert swept.deleted == () and cleaner.tagged == [left], cleaner.tagged
    assert _tags(aws, left)[names.TAG_RETIRED_AT] == backfilled_at.isoformat()
    assert any(a == left and "本次记录退休时刻" in why for a, why in swept.kept), swept

    swept, _ = _cleanup(aws, backfilled_at + workers.RETIRE_QUIET_PERIOD - timedelta(minutes=1), ecs=cleaner)
    assert left not in cleaner.deregistered and left in _revisions(aws, "novaact")
    assert any(a == left and "静默期" in why for a, why in swept.kept), swept
    assert swept.deleted == (before["revision_arn"],), swept

    swept, _ = _cleanup(aws, backfilled_at + workers.RETIRE_QUIET_PERIOD + timedelta(minutes=1), ecs=cleaner)
    assert swept.deleted == (left,), swept
    assert left not in _revisions(aws, "novaact")
    assert _mapping(aws, "novaact", "login").value["revision_arn"] == result.revision_arn
    assert result.revision_arn in _revisions(aws, "novaact")


def test_rederive_reregisters_when_the_mapped_revision_is_no_longer_active(aws):
    """模板没变、映射所指的 revision 已注销：按映射缺失处理，按映射里记录的 digest 新注册、替换映射，已不是 ACTIVE 的
    旧 revision 不打 `gherkai:retired-at`；`pushed_at` 保留（ADR 0038 deploy 第 4 步）。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64]))
    before = _mapping(aws, "novaact", "login").value
    aws.ecs.deregister_task_definition(taskDefinition=before["revision_arn"])
    (out, text), (err, warned) = _out(), _out()
    # 模板仍是 :1，已注销的是推送注册的 :2，新注册 :3；记录只换 revision
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                     aws=aws, clock=_at(NOW), out=out, err=err) == [
        workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "3" * 64, revision_arn=_novaact_revision(3))]
    assert warned() == ""   # 诊断出口上没有任何一句
    assert (text(), _mapping(aws, "novaact", "login")) == (
        f"novaact/login 原用的 worker 运行配置 {PREFIX}novaact-worker:2 未能确认仍可用（可能已注销或已删除），"
        f"已按记录的镜像重新注册为 {PREFIX}novaact-worker:3",
        {**before, "revision_arn": _novaact_revision(3)})
    assert names.TAG_RETIRED_AT not in _tags(aws, before["revision_arn"])


def test_rederive_with_a_changed_template_does_not_tag_a_replaced_revision_that_is_no_longer_active(aws):
    """deploy 改了模板、映射所指的旧 revision 已注销：重派生替换映射之后不对它发打标请求，输出也不说它已标记待清理。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "3" * 64]))
    before = _mapping(aws, "novaact", "login").value
    aws.ecs.deregister_task_definition(taskDefinition=before["revision_arn"])
    new_templates = seed_backend(aws, cpu="2048")
    ecs = HookedEcs(aws.ecs)
    (out, text), (err, warned) = _out(), _out()
    # 已注销的是推送注册的 :2，新模板是 :3，重派生注册 :4；说明里没有「已标记待清理」那半句
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION,
                                     aws=workers.Aws(ssm=aws.ssm, ecs=ecs, ecr=aws.ecr, ddb=aws.ddb),
                                     clock=_at(NOW), out=out, err=err) == [
        workers.PushOutcome(engine="novaact", variant="login", digest="sha256:" + "3" * 64, revision_arn=_novaact_revision(4))]
    assert warned() == ""   # 诊断出口上没有任何一句
    assert (text(), _mapping(aws, "novaact", "login")) == (
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:4",
        {**before, "template_arn": new_templates["novaact"], "revision_arn": _novaact_revision(4)})
    assert before["revision_arn"] not in ecs.tagged, ecs.tagged


def test_rederive_skip_removes_a_stale_retired_at_and_does_not_read_the_template(aws):
    """模板没变、所指 revision 为 ACTIVE（deploy 重新运行的常态）→ 跳过，确认 ACTIVE 之后摘一次 `gherkai:retired-at`；
    模板一次都不读：判定只用映射里记的模板 ARN 与所指 revision 的状态。"""
    templates = seed_backend(aws)
    _push(aws, FakeContainer())
    arn = _mapping(aws, "novaact", "login").value["revision_arn"]
    _retire_now(aws, arn, NOW)
    counter = CountingEcs(aws.ecs)
    (out, text), (err, warned) = _out(), _out()
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=names.ENGINES, version=VERSION,
                                     aws=workers.Aws(ssm=aws.ssm, ecs=counter, ecr=aws.ecr, ddb=aws.ddb),
                                     clock=_at(NOW), out=out, err=err) == []
    assert warned() == ""   # 诊断出口上没有任何一句
    assert text() == "各 variant 的 worker 运行配置已是最新，无需更新"
    assert counter.described == [arn], f"只该读映射所指的 revision：{counter.described}"
    assert templates["novaact"] not in counter.described
    assert names.TAG_RETIRED_AT not in _tags(aws, arn)


def test_run_deploy_steps_reports_a_missing_container_engine_as_exit_1(aws):
    """cdk 已成功、机器上没有容器引擎 → 退出码 1 + 「stack 已生效」与装好之后重新运行的办法（不是退出码 2：账户已被改过）。"""
    seed_backend(aws)
    c = FakeContainer(probe_error="找不到容器引擎 `docker`")
    # 与部署四步别的失败同一句收尾（ADR 0038「四步的失败语义」），不预告重新执行的结果。整份输出逐字比：cdk 之前那一次探活只警告，
    # 两句都在标准错误上，标准输出为空
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(1, "", (
        f"{_before_cdk(c)}找不到容器引擎 `docker`\n同步基础镜像要 pull/push，deploy 的机器需要容器引擎。\n"
        f"{_steps_unfinished_said()}\n"))


def test_deploy_steps_are_idempotent(aws):
    """四步重新运行收敛：第二趟不该多出任何 revision（同二元组查重 + 指针不动 + 无需重派生）。"""
    seed_backend(aws)
    c = FakeContainer(digests=["sha256:" + "4" * 64, "sha256:" + "5" * 64,
                               "sha256:" + "4" * 64, "sha256:" + "5" * 64])
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(
        0, _FIRST_DEPLOY_DONE, _before_cdk(c) + _synced_titles())
    first = {e: _revisions(aws, e) for e in names.ENGINES}
    # 第二趟：两个引擎的 base 都跳过注册（结果，各自点名引擎），默认指针照原样保留
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW + timedelta(minutes=1))) == Exit(0, (
        _skipped("base", 2) + _skipped("base", 2, engine="midscene")
        + "已保留默认 worker 镜像 variant `base`（部署不改动已有的默认设置）\n各 variant 的 worker 运行配置已是最新，无需更新\n"),
        _before_cdk(c) + _synced_titles())
    assert {e: _revisions(aws, e) for e in names.ENGINES} == first


class _PullFailsFor(FakeContainer):
    """拉取 `engine` 的基础镜像时失败（容器引擎的原话是「模拟 GHCR 拉取失败」），别的引擎照常。"""

    def __init__(self, engine: str, **kw):
        super().__init__(**kw)
        self.failing = engine

    def pull(self, ref, *, platform=None):
        super().pull(ref, platform=platform)
        if f"gherkai-worker-{self.failing}:" in ref:
            raise ContainerError("模拟 GHCR 拉取失败")


def _digest_change(engine: str, previous: str, new: str) -> str:
    """同步基础镜像时 ECR 里的 tag base 原已存在、摘要变了时标准输出上的那一行：以引擎与 variant 开头，只读标准输出也分得清是哪个引擎。"""
    return (f"{engine}/base：tag base 原已存在，原 digest {previous[:19]} → 新 digest {new[:19]}（重推同名 variant 放行；运行中 run "
            "手里的旧 revision 按 digest 指着旧镜像层、不受影响）\n")


def test_deploy_syncing_both_bases_over_existing_tags_names_the_engine_in_each_result_line(aws):
    """deploy 同步两个引擎的基础镜像，ECR 里两个仓库的 tag base 都原已存在：标准输出上的两行 digest 变化各自以引擎开头（同步的标题在
    标准错误上，只读标准输出也分得清是哪个引擎）；之后是第 3、4 步的结果。整份出口比对。"""
    seed_backend(aws)
    previous = {e: _put_image_with_tag(aws, "base", engine=e) for e in ("novaact", "midscene")}
    new = {"novaact": "sha256:" + "4" * 64, "midscene": "sha256:" + "5" * 64}
    c = FakeContainer(digests=[new["novaact"], new["midscene"]])
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(0, (
        _digest_change("novaact", previous["novaact"], new["novaact"])
        + _digest_change("midscene", previous["midscene"], new["midscene"]) + _FIRST_DEPLOY_DONE),
        _before_cdk(c) + _synced_titles())


def test_deploy_steps_failing_after_cdk_leave_only_what_was_done_on_standard_output(aws):
    """cdk 成功之后同步 midscene 的基础镜像时拉取失败：以退出码 1 结束；标准输出只有失败之前已经做成的结果（novaact 的 digest 变化那一行），
    两个标题、失败的说明与收尾句都在标准错误上（ADR 0041 决策三）。整份出口比对。"""
    seed_backend(aws)
    previous = _put_image_with_tag(aws, "base", engine="novaact")
    new = "sha256:" + "4" * 64
    c = _PullFailsFor("midscene", digests=[new])
    ref = f"ghcr.io/zhiyanliu/gherkai-worker-midscene:{VERSION}"
    assert _deploy_steps(version=VERSION, container=c, aws=aws, clock=_at(NOW)) == Exit(
        1, _digest_change("novaact", previous, new),
        f"{_before_cdk(c)}{_synced_titles()}拉不到 midscene 的基础镜像 {ref}：模拟 GHCR 拉取失败\n{_steps_unfinished_said()}\n")


# --------------------------------------------------------------------------- list-workers

VARIANT_COLUMNS = ["variant", "digest", "推送时间（本地）", "worker 协议版本", "支持的测试目标", "会话预热", "revision"]


def _put_record(aws, engine: str, variant: str, record) -> None:
    """直接写一条对应关系记录（不经推送）：用来摆出推送写不出的记录，例如协议版本与后端不同、能力对象不合命令行工具的约定。"""
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key(engine, variant)), Type="String",
                          Value=record if isinstance(record, str) else json.dumps(record), Overwrite=True)


def test_list_workers_text_lists_each_variant_once_under_its_engine(aws, monkeypatch):
    """示范：从命令行入口执行 `gherkai deploy list-workers` 的人读形态（ADR 0038「命令族」节 list-workers 条），本机时区是东八区。表头
    依次是前缀、后端的 worker 协议版本、后端记下的发行版本与默认指针；每个（引擎，variant）恰好一行，列为 variant（默认的以 * 标出）、
    digest、推送时间（推送时的时钟读数换算到本机时区）、镜像的 worker 协议版本、支持的测试目标、是否支持会话预热、revision，没有 tag
    列；读不懂的记录不占一行；没有 variant 的引擎明说，不留空白。出口整份比对：退出码 0、整个标准输出逐行与逐格、标准错误为空；
    `workers.make_aws` 按这条命令的 region 建一次句柄，整份请求序列都是读：数据版本、默认指针、全部记录各一次，两个 family 的
    revision 各列举一次、逐个描述，最后为表头读一次版本戳。"""
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "6" * 64]), set_default=True)
    caps = capabilities_for("novaact", session_warmup=True, targets=[
        {"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 3600}])
    _push(aws, FakeContainer(digests=["sha256:" + "7" * 64], labels=image_labels("novaact", capabilities=caps)), variant="base")
    _put_record(aws, "novaact", "broken", "{ 这不是 JSON")
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, tz="Asia/Shanghai", shells=shells_of(aws))
    requests = aws_requests(monkeypatch)
    got = rig.run(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION])
    seen = list(requests)
    deploy = f"gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …"
    push = (f"gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} <镜像> --engine midscene "
            "--variant <名>")
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant login（表中以 * 标出）",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["base", "sha256:777777777777", "2026-09-08 20:00:00", str(P), "桌面网页、Android 网页、Android 应用（会话上限 60 分钟）",
             "支持", f"{PREFIX}novaact-worker:3"],
            ["login *", "sha256:666666666666", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:2"],
        ]),
        "",
        f"== midscene（family {PREFIX}midscene-worker，ECR repo {PREFIX}midscene-worker）==",
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{push}` 推一个）",
    ], "")
    family = {e: f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}{e}-worker" for e in ("novaact", "midscene")}
    assert (rig.aws_built, seen) == ([(REGION, None)], [
        _ssm_get("data-versions"), _ssm_get("worker-default"), _enumerate_variants(),
        _list_td("novaact"), *[_describe_td(f"{family['novaact']}:{n}") for n in (1, 2, 3)],
        _list_td("midscene"), _describe_td(f"{family['midscene']}:1"),
        _ssm_get("version"),
    ])


@pytest.mark.parametrize("stamp, shown", [
    pytest.param("1.5.2", "后端记下的发行版本：1.5.2", id="recorded"),
    pytest.param("unknown", "后端记下的发行版本：未知", id="recorded_unknown"),
    pytest.param(None, "后端没有记下发行版本", id="not_recorded"),
])
def test_list_workers_header_states_what_the_version_stamp_read_gave(aws, stamp, shown):
    """表头里后端记下的发行版本另读一次版本戳（ADR 0037 决策 7「版本戳另读」）：读到的值原样写，部署时取不到而写下的 `unknown` 写
    「未知」，参数不存在写后端没有记下；退出码不随它变。"""
    seed_backend(aws, stamp=stamp)
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    {shown}    默认 variant （未初始化——运行一次 gherkai deploy --provider {PROVIDER}"
        f" --prefix {PREFIX} --region {REGION} …）",
        "",
        *_no_variant_lines("novaact"),
        "",
        *_no_variant_lines("midscene"),
    ], "")


def test_list_workers_header_says_when_the_version_stamp_cannot_be_read(aws, local_time_is_east8):
    """读版本戳出错（这里是没有读权限）：表头写未能读取后端记下的发行版本并带原错误，不写成没有记下；照常列出，退出码 0。本机时区
    固定为东八区（推送时间一格按它换算）。"""
    from botocore.exceptions import ClientError

    seed_backend(aws)
    digest = "sha256:" + "0" * 63 + "1"   # 替身推送的第一份摘要
    assert _push(aws, FakeContainer()) == _push_ok("login", digest, 2)
    stamp_path = f"/{PREFIX}backend/version"

    class _StampDenied:
        def __init__(self, inner):
            self._inner = inner

        def get_parameter(self, **kw):
            if kw["Name"] == stamp_path:
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "GetParameter")
            return self._inner.get_parameter(**kw)

        def __getattr__(self, item):
            return getattr(self._inner, item)

    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION],
                         aws=workers.Aws(ssm=_StampDenied(aws.ssm), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb))
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    未能读取后端记下的发行版本：An error occurred (AccessDeniedException) when calling "
        f"the GetParameter operation: not allowed    默认 variant （未初始化——运行一次 gherkai deploy --provider {PROVIDER} --prefix {PREFIX}"
        f" --region {REGION} …）",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["login", "sha256:000000000000", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:2"]]),
        "",
        *_no_variant_lines("midscene"),
    ], "")


def test_list_workers_reads_the_version_stamp_only_for_the_text_form(aws):
    """后端记下的发行版本只进文本形态的表头：文本形态另读一次版本戳，`--json` 不读；两种形态都只读一次数据版本参数，后端的 worker
    协议版本取自那一次。"""
    seed_backend(aws)
    stamp, data_versions = f"/{PREFIX}backend/version", f"/{PREFIX}backend/data-versions"
    pointer = f"/{PREFIX}backend/worker-default"   # 默认指针：两种形态都读
    reading = ReadingSsm(aws.ssm)
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION],
                         aws=workers.Aws(ssm=reading, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb))
    assert (got.code, parse_output(got.out), got.err, reading.reads) == (0, [
        _list_workers_header(), "", *_no_variant_lines("novaact"), "", *_no_variant_lines("midscene")], "",
        [data_versions, pointer, stamp])
    reading = ReadingSsm(aws.ssm)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION],
                         aws=workers.Aws(ssm=reading, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb))
    assert (got.code, json_doc(got.out), got.err, reading.reads) == (0, _listing_doc(), "", [data_versions, pointer])


def _variant_listing(header: str, rows: list[list[str]]) -> list:
    """list-workers 人读输出逐段解析之后的整份内容（`parse_output`）：表头一行，novaact 一段是一张 variant 表（各行的格依次见
    `VARIANT_COLUMNS`），midscene 一段还没有 variant。前缀与区域调用时现读。"""
    return [header, "", f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
            Table(VARIANT_COLUMNS, rows), "", *_no_variant_lines("midscene")]


def test_list_workers_marks_protocol_versions_and_interprets_capabilities_only_under_its_own(aws, local_time_is_east8):
    """命令行工具与后端的协议版本不同时 list-workers 照常列出（它只比接口版本）：表头写后端的协议版本；镜像的协议版本与后端不同的那一格
    标出；能力各列只在记录里的协议版本与命令行工具的相同时解读，与后端相同而与命令行工具不同的记录，能力对象即使合命令行工具的约定
    也显示 `-`（ADR 0038「命令族」节 list-workers 条）。本机时区固定为东八区（推送时间一格按它换算）。"""
    seed_backend(aws, data_versions=_protocol_plus_one())
    _put_record(aws, "novaact", "cli-side", _record("novaact", worker_protocol_version=P))
    _put_record(aws, "novaact", "backend-side",
                _record("novaact", worker_protocol_version=P + 1, capabilities=capabilities_for("novaact", session_warmup=True)))
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, _variant_listing(
        f"prefix {PREFIX}    后端的 worker 协议版本 {P + 1}    后端记下的发行版本：{VERSION}    默认 variant （未初始化——运行一次 "
        f"gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …）", [
            ["backend-side", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", str(P + 1), "-", "-", f"{PREFIX}novaact-worker:7"],
            ["cli-side", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", f"{P}（与后端不同）", "桌面网页", "不支持",
             f"{PREFIX}novaact-worker:7"],
        ]), "")


def test_list_workers_marks_a_record_newer_than_the_backend_as_different(aws, local_time_is_east8):
    """镜像的协议版本比后端的新（后端 P、记录 P+5）：这一格同样标出与后端不同；它与命令行工具也不同，能力各列不解读。本机时区固定为
    东八区（推送时间一格按它换算）。"""
    seed_backend(aws)
    _put_record(aws, "novaact", "newer", _record("novaact", worker_protocol_version=P + 5))
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, _variant_listing(_list_workers_header(), [
        ["newer", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", f"{P + 5}（与后端不同）", "-", "-", f"{PREFIX}novaact-worker:7"]]), "")


@pytest.mark.parametrize("caps", [
    pytest.param(capabilities_for("novaact", later={"x": 1}), id="unknown_top_level_key"),
    pytest.param(capabilities_for("novaact", targets=[{"device": "desktop", "ui_kinds": ["web"], "note": "x"}]),
                 id="unknown_key_in_a_target"),
])
def test_list_workers_interprets_capabilities_with_keys_it_does_not_know(aws, caps, local_time_is_east8):
    """协议版本相同、能力对象合约定而带着命令行工具不认识的键（顶层的，或目标条目里的）：照常解读，不显示 `-`（读的一方忽略不认识的键，
    ADR 0038「镜像标注」段「读出」）。本机时区固定为东八区（推送时间一格按它换算）。"""
    seed_backend(aws)
    _put_record(aws, "novaact", "later", _record("novaact", capabilities=caps))
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, _variant_listing(_list_workers_header(), [
        ["later", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:7"]]), "")


_ABSENT = object()   # 给记录的某个键：记录里没有这个键


@contextlib.contextmanager
def _local_zone(zone: str):
    """本机时区在这段之内固定为 `zone`（`TZ` 加 `time.tzset`），之后复原。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", zone)
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def local_time_is_east8():
    """本机时区固定为 UTC+8（`Asia/Shanghai`）：换算到 UTC 与换算到本机时区的结果在任何执行测试的机器上都不同，断言看得出是哪一种。"""
    with _local_zone("Asia/Shanghai"):
        yield


@pytest.fixture
def local_zone(request):
    """本机时区固定为参数给出的时区（间接参数化）。东八区与 UTC 各执行一组：只换算到 UTC、或固定加八小时的写法，总有一组对不上；
    推送时间一格另加一个有夏令时的时区，整个时区只用一个偏移换算的写法在冬、夏两个时刻里总有一个对不上。"""
    with _local_zone(request.param):
        yield request.param


def _list_workers_entry(aws, monkeypatch, *argv: str, ecs=None) -> Exit:
    """从命令行入口执行 `gherkai deploy list-workers --prefix <PREFIX> --region <REGION> <argv>`（`_command`）：本机发行版本是 VERSION，
    给出 `ecs` 时把这个替身壳换进命令建出的 AWS 句柄。返回整份出口（退出码，标准输出，标准错误）。"""
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION, *argv],
                         aws=workers.Aws(ssm=aws.ssm, ecs=ecs or aws.ecs, ecr=aws.ecr, ddb=aws.ddb))
    return got


_NO_PUSHED_AT = object()   # 记录里没有 pushed_at 这个键
def _list_workers_header() -> str:
    """list-workers 人读输出的第一行：本模块摆出的后端（`seed_backend` 的缺省）没有初始化默认指针。前缀与区域现读本模块的值。"""
    return (f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    "
            f"默认 variant （未初始化——运行一次 gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …）")


def _no_variant_lines(engine: str) -> list[str]:
    """list-workers 人读输出里还没有任何 variant 的引擎那一段（前面空一行）的引擎行与提示行。"""
    return [f"== {engine}（family {PREFIX}{engine}-worker，ECR repo {PREFIX}{engine}-worker）==",
            f"  （还没有任何 variant——`gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …` 会同步基础镜像，或用 "
            f"`gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} <镜像> --engine {engine} --variant <名>` "
            "推一个）"]


# 有夏令时的本机时区，写成 POSIX 的规则串、不依赖系统里的时区数据库：美国太平洋时间，标准时 UTC-8，三月第二个周日到十一月第一个
# 周日为夏令时 UTC-7
_PACIFIC = "PST8PDT,M3.2.0,M11.1.0"

# list-workers 推送时间一格的各种记录：（记录里的 pushed_at，东八区下那一格，UTC 下那一格，太平洋时间下那一格）
PUSHED_AT_CELLS = {
    "absent": (_NO_PUSHED_AT, "-", "-", "-"),
    "blank": ("   ", "-", "-", "-"),
    "control": ("a\nb\x1b[2J", "a\\nb\\x1b[2J", "a\\nb\\x1b[2J", "a\\nb\\x1b[2J"),   # 换行与控制字符写成转义，一格还是一行
    "east8": ("2026-09-08T08:09:14.961520+08:00", "2026-09-08 08:09:14", "2026-09-08 00:09:14", "2026-09-07 17:09:14"),
    # 换算到本机时区之后越出可表示的范围：东八区下原样给出，UTC 与太平洋时间下照常换算
    "edge": ("9999-12-31T23:59:59+00:00", "9999-12-31T23:59:59+00:00", "9999-12-31 23:59:59", "9999-12-31 15:59:59"),
    "empty": ("", "-", "-", "-"),
    # 不带时区：不是推送写的，原样给出
    "naive": ("2026-09-29T07:09:14", "2026-09-29T07:09:14", "2026-09-29T07:09:14", "2026-09-29T07:09:14"),
    "null": (None, "-", "-", "-"),
    "number": (5, "-", "-", "-"),
    "other_blank": ("\t　", "-", "-", "-"),   # 制表符、全角空格这类空白同样是没有记下
    # 冬、夏各一次推送：偏移取那个时刻在本机时区里的，太平洋时间下这两格与 UTC 差的不是同一个偏移
    "summer": ("2026-07-15T12:00:00+00:00", "2026-07-15 20:00:00", "2026-07-15 12:00:00", "2026-07-15 05:00:00"),
    # 到秒，不足一秒的部分舍去
    "utc": ("2026-09-29T07:09:59.999999+00:00", "2026-09-29 15:09:59", "2026-09-29 07:09:59", "2026-09-29 00:09:59"),
    "winter": ("2026-01-15T12:00:00+00:00", "2026-01-15 20:00:00", "2026-01-15 12:00:00", "2026-01-15 04:00:00"),
    "words": ("昨天", "昨天", "昨天", "昨天"),
}


@pytest.mark.parametrize("local_zone", [pytest.param("Asia/Shanghai", id="east8"), pytest.param("UTC", id="utc"),
                                        pytest.param(_PACIFIC, id="pacific")], indirect=True)
def test_list_workers_writes_the_push_time_in_the_local_zone_or_as_recorded(aws, monkeypatch, local_zone):
    """推送时间一格与云端提交、doctor 说明里的推送时刻同一条规则（ADR 0037 决策 7「说明的要点」表「提交：镜像的协议版本不同」一行，
    写法见 ADR 0047「渲染面单点」条）：带时区的时刻按那个时刻在本机时区里的偏移换算、写到秒；没有记下（没有这个键、null、不是字符串、
    空串、只含空白）写 `-`；别的串（不带时区、不是时刻、换算之后越出可表示的范围）原样给出，其中的换行与控制字符写成转义、不把表打乱。
    表头一列写「推送时间（本地）」，与 list-runs 放时刻的表头同一种标法。本机时区东八区、UTC 与有夏令时的太平洋时间各一组。从部署命令的入口执行，整份标准输出逐行比（表格
    比各格），标准错误为空，退出码 0；`--json` 里每个 variant 的 `pushed_at` 是记录里的原串（不是字符串的记为空串），不换算。"""
    seed_backend(aws)
    for variant, (recorded, *_) in PUSHED_AT_CELLS.items():
        rec = {k: v for k, v in _record("novaact").items() if k != "pushed_at"}
        if recorded is not _NO_PUSHED_AT:
            rec["pushed_at"] = recorded
        _put_record(aws, "novaact", variant, rec)
    column = {"Asia/Shanghai": 1, "UTC": 2, _PACIFIC: 3}[local_zone]
    shown = {v: cells[column] for v, cells in PUSHED_AT_CELLS.items()}
    got = _list_workers_entry(aws, monkeypatch)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        _list_workers_header(),
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(["variant", "digest", "推送时间（本地）", "worker 协议版本", "支持的测试目标", "会话预热", "revision"],
              [[v, "sha256:aaaaaaaaaaaa", shown[v], str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:7"] for v in sorted(shown)]),
        "",
        *_no_variant_lines("midscene"),
    ], "")
    got = _list_workers_entry(aws, monkeypatch, "--json")
    # 每个 variant 一项，除 pushed_at 之外都是写下的记录；pushed_at 是记录里的原串，不是字符串的记为空串
    listed = {"absent": "", "blank": "   ", "control": "a\nb\x1b[2J", "east8": "2026-09-08T08:09:14.961520+08:00",
              "edge": "9999-12-31T23:59:59+00:00", "empty": "", "naive": "2026-09-29T07:09:14", "null": "",
              "number": "", "other_blank": "\t　", "summer": "2026-07-15T12:00:00+00:00",
              "utc": "2026-09-29T07:09:59.999999+00:00", "winter": "2026-01-15T12:00:00+00:00", "words": "昨天"}
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(
        novaact=[{"variant": v, "tag": v, **_record("novaact"), "pushed_at": listed[v]} for v in sorted(listed)]), "")


@pytest.mark.parametrize("width", [80, 100, 111])
def test_list_workers_keeps_every_identifier_whole_in_a_narrow_terminal(aws, monkeypatch, width, local_time_is_east8):
    """终端比表窄（ADR 0047「表格里的标识列不折断、也不截断」）：表按放得下标识列的宽度输出，revision 一格整条是映射里的那一个（编号是
    两位数，截掉末位就成了别的 revision），与带标记的默认 variant 同在一行；支持的测试目标一列在，表头与内容都不丢字。整份出口比对：
    标识各列整格相等（解析时不折行的列，格里多出的换行即比不上）；只有支持的测试目标一列可以在格内折行，按去掉换行之后的文字比。表之后
    是 12 次推送依次替换下来的 11 个 revision 的待清理行（本机时区固定为东八区）。"""
    from gherkai_runtime import textui

    seed_backend(aws)
    container = FakeContainer()   # 一个替身推送 12 次：每次的 digest 不同，各注册一个 revision（模板占第 1 个，12 次推送占第 2 到 13 个）
    for i in range(12):
        pointer = "默认指针已设为 login（提交时不给 --worker-variant 即用它）\n" if i == 0 else ""
        warned = _not_on_the_other_engine("login", "midscene") if i == 0 else ""
        assert _push(aws, container, set_default=i == 0) == _push_ok(
            "login", "sha256:" + f"{i + 1:064x}", i + 2, out=pointer, err=warned)
    number = _mapping(aws, "novaact", "login").value["revision_arn"].rpartition(":")[2]
    assert number == "13", number
    monkeypatch.setattr(textui, "output_width", lambda: width)
    got = _list_workers(version=VERSION, aws=aws)

    def unfolded(text: str):
        return matching(f"<去掉格内折行之后是 {text!r}>", lambda cell: cell.replace("\n", "") == text)

    columns = [unfolded(c) if c == "支持的测试目标" else c for c in VARIANT_COLUMNS]
    assert typed((got.code, parse_output(got.out), got.err)) == typed((0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant login（表中以 * 标出）", "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(columns, [["login *", f"sha256:{'0' * 12}", "2026-09-08 20:00:00", str(P), unfolded("桌面网页"), "不支持",
                         f"{PREFIX}novaact-worker:{number}"]]),
        *[f"  待清理 {PREFIX}novaact-worker:{n}  已退休 2026-09-08 20:00:00（variant login）" for n in range(2, 13)],
        "", *_no_variant_lines("midscene")], ""))


@pytest.mark.parametrize("caps", [
    pytest.param({"targets": [{"device": "desktop", "ui_kinds": ["web"]}]}, id="no_engine"),
    pytest.param(capabilities_for("midscene"), id="engine_of_another_record"),
    pytest.param({"engine": "novaact"}, id="no_targets"),
    pytest.param(capabilities_for("novaact", targets=[{"device": "desktop", "ui_kinds": ["app"]}]), id="target_outside_the_contract"),
    pytest.param(capabilities_for("novaact", session_warmup="yes"), id="warmup_not_boolean"),
])
def test_list_workers_shows_dashes_for_capabilities_outside_its_contract(aws, caps, local_time_is_east8):
    """协议版本相同而记录里的能力对象不合命令行工具自己的约定：这一行的能力各列显示 `-`，协议版本照常显示（与后端相同、不标出）；别的
    行照常解读；`--json` 原样带出这个能力对象，不校验。本机时区固定为东八区（推送时间一格按它换算）。"""
    seed_backend(aws)
    _put_record(aws, "novaact", "good", _record("novaact"))
    _put_record(aws, "novaact", "odd", _record("novaact", capabilities=caps))
    deploy = f"gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …"
    push = (f"gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} <镜像> --engine midscene "
            "--variant <名>")
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    # 两条记录各占一行（不按 variant 收拢：多列一行同样照得出）；两条都指向 _record 缺省的 revision :7
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant （未初始化——运行一次 {deploy}）",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["good", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:7"],
            ["odd", "sha256:aaaaaaaaaaaa", "2026-09-08 20:00:00", str(P), "-", "-", f"{PREFIX}novaact-worker:7"],
        ]),
        "",
        f"== midscene（family {PREFIX}midscene-worker，ECR repo {PREFIX}midscene-worker）==",
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{push}` 推一个）",
    ], "")
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(
        novaact=[{"variant": v, "tag": v, **_record("novaact", **extra)} for v, extra in (("good", {}), ("odd", {"capabilities": caps}))]),
        "")


def test_list_workers_lists_every_variant_regardless_of_the_release_version(aws):
    """list-workers 列各引擎的全部 variant（ADR 0038「命令族」节 list-workers 条）：不按执行它的、或推送时的发行版本筛；
    tag 即 variant 名；读不懂的记录与别的根下的参数不列。"""
    templates = seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "1" * 64]), version="1.3.0") == _push_ok("login", "sha256:" + "1" * 64, 2)
    assert _push(aws, FakeContainer(digests=["sha256:" + "2" * 64]), variant="base") == _push_ok("base", "sha256:" + "2" * 64, 3)
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.worker_variant_key("novaact", "broken")),
                          Value="{ 这不是 JSON", Type="String")
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, "worker-image/novaact/1.4.9-old"),
                          Value=json.dumps(_mapping(aws, "novaact", "login").value), Type="String")
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws, version="1.3.0")
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(novaact=[
        {"variant": v, "tag": v, **_record("novaact", revision=_novaact_revision(n), template=templates["novaact"], digest=digest)}
        for v, n, digest in (("base", 3, "sha256:" + "2" * 64), ("login", 2, "sha256:" + "1" * 64))]), "")


def test_list_workers_marks_retired_and_orphan_revisions(aws, local_time_is_east8):
    """人读形态在各引擎的表之后逐行列出待清理的 revision：被重推替换下来、带退休时刻的那一个写已退休与退休时刻（换算到本机时区，这里固定
    为东八区），没有任何对应关系记录引用的写孤儿与注册时刻（服务没有返回注册时刻时写 ?）。整份出口比对：读到的内容都在标准输出上，
    标准错误为空。孤儿的注册时刻经钩子壳去掉（moto 本来就不返回它），真实账户上同样摆得出。"""
    templates = seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "a" * 64, "sha256:" + "b" * 64]))
    old = _mapping(aws, "novaact", "login").value["revision_arn"]
    _push(aws, FakeContainer(digests=["sha256:" + "b" * 64]))          # 重推 → old 退休
    repo_uri = f"{REGISTRY}/{PREFIX}novaact-worker"
    orphan = workers._register_revision(aws.ecs, template_arn=templates["novaact"], engine="novaact",
                                        image_ref=f"{repo_uri}@sha256:{'c' * 64}", digest="sha256:" + "c" * 64,
                                        variant="stray", version=VERSION, target=_target(), provider=PROVIDER)
    hooked = workers.Aws(ssm=aws.ssm, ecs=HookedEcs(aws.ecs, registered_at={orphan: NO_REGISTERED_AT}), ecr=aws.ecr, ddb=aws.ddb)
    got = _list_workers(version=VERSION, aws=hooked)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        _list_workers_header(), "", f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["login", "sha256:bbbbbbbbbbbb", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:3"]]),
        f"  待清理 {PREFIX}novaact-worker:2  已退休 2026-09-08 20:00:00（variant login）",
        f"  待清理 {PREFIX}novaact-worker:4  孤儿：没有任何对应关系记录引用（variant stray，注册于 ?）",
        "", *_no_variant_lines("midscene")], "")
    assert (old, orphan) == (_novaact_revision(2), _novaact_revision(4))


def test_list_workers_compares_only_the_interface_version(aws):
    """list-workers 开头只比云端后端接口版本（ADR 0037 决策 7「各入口比什么」）：接口版本不同以退出码 2 结束、不读别的资源，部署
    前端交来的 `unknown` 在说明里写「未知」；只有协议版本不同时照常列出。"""
    seed_backend(aws, data_versions=_interface_plus_one())
    i = LOCAL_DV[names.BACKEND_INTERFACE_FIELD]
    for version, shown in ((VERSION, f"gherkai {VERSION} "), (names.UNKNOWN_RELEASE_VERSION, "gherkai 未知")):
        assert _list_workers(version=version, aws=aws) == Exit(2, "", (
            f"本机 {shown}与这个云端后端（前缀 {PREFIX}，区域 {REGION}）的云端后端接口版本不同：本机 {i}，后端记下的是 {i + 1}"
            f"（后端记下的发行版本：{VERSION}）。没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}\n"))
    seed_backend(aws, data_versions=_protocol_plus_one())
    got = _list_workers(version=VERSION, aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P + 1}    后端记下的发行版本：{VERSION}    "
        f"默认 variant （未初始化——运行一次 gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …）",
        "", *_no_variant_lines("novaact"), "", *_no_variant_lines("midscene")], "")


def test_no_cli_version_is_handled_like_the_unknown_one_the_frontend_passes(aws):
    """直接调用时 `cli_version=None` 与前端取不到发行版本时交来的 `names.UNKNOWN_RELEASE_VERSION` 同样处理：血缘 tag
    `gherkai:version` 是同一个值，list-workers 的两种输出相同，都不出现 `None`。"""
    seed_backend(aws)
    container = FakeContainer()   # 一个替身推两次：两次推送的 digest 不同，各注册自己的 revision

    def push(variant, cli_version):
        (out, data), (err, diag) = _out(), _out()
        assert workers.push_worker("acme:img", engine="novaact", variant=variant, cli_version=cli_version,
                                   target=_target(), provider=PROVIDER, container=container, aws=aws, clock=_at(NOW), out=out,
                                   err=err) == 0
        return _tags(aws, _mapping(aws, "novaact", variant).value["revision_arn"])[names.TAG_VERSION], (data(), diag())

    def listing(cli_version):
        shown = []
        for as_json in (False, True):
            (out, data), (err, diag) = _out(), _out()
            assert workers.list_workers(target=_target(), provider=PROVIDER, cli_version=cli_version, aws=aws, out=out, err=err,
                                        as_json=as_json) == 0
            shown.append((data(), diag()))
        return shown

    tag, pushed = push("a", None)
    assert (tag, push("b", names.UNKNOWN_RELEASE_VERSION)[0]) == (names.UNKNOWN_RELEASE_VERSION,) * 2
    body, doc = listing(None)
    assert not any("None" in text for text in (*pushed, *body, *doc))
    assert listing(names.UNKNOWN_RELEASE_VERSION) == [body, doc]


def test_data_versions_read_failure_exits_2_without_a_traceback(aws):
    """读数据版本参数本身失败（无凭证、无权限）→ 退出码 2 + 一句点名参数与区域的说明，不吐 botocore 的堆栈（实际运行中遇到过：
    没有凭证时 `gherkai deploy list-workers` 直接吐 `NoCredentialsError` 的堆栈）。push-worker 同样。"""
    from types import SimpleNamespace

    from botocore.exceptions import NoCredentialsError

    class _BrokenSsm:
        meta = SimpleNamespace(region_name=REGION)

        def get_parameter(self, **kw):
            raise NoCredentialsError()

    broken = workers.Aws(ssm=_BrokenSsm(), ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb)
    said = (f"在区域 {REGION} 读取 /{PREFIX}backend/data-versions（这个后端记下的数据版本）失败：{NoCredentialsError()}。"
            "请核对前缀、凭证、权限与区域后重新执行。\n")
    assert _list_workers(version=VERSION, aws=broken) == Exit(2, "", said)
    c = FakeContainer()
    assert _push(broken, c, variant="v") == Exit(2, "", said)
    assert c.calls == []


@pytest.mark.parametrize("argv", [pytest.param([], id="text"), pytest.param(["--json"], id="json")])
def test_list_workers_reports_unreachable_aws_without_a_traceback(argv):
    """建不出 client（这里用不存在的 profile 名）→ 退出码 2 + 一句可读的说明，不吐 botocore 堆栈。人读形态与 `--json` 都是标准输出
    为空、这一句在标准错误上（ADR 0041 决策三：诊断走标准错误，带不带 `--json` 一样）。整份出口比对。

    `boto3.session.Session(profile_name=...)` 对不存在的 profile 在**构造期**就抛 `ProfileNotFound`，配不出
    region 则要等到 `session.client(...)` 解析 endpoint 才抛——两者都发生在本模块自身的 `try` 之前，故建句柄
    本身必须被包住（不接 `aws=` 的真实调用路径才走到这里，所以这条不摆后端；moto 只为让漏出去的请求到不了真实端点）。

    断言范围是**本层**：命令入口那一层还有更早的一口（解析 prefix/region/profile 时读 profile config 也会抛
    同类异常），归 `cli.Provider._resolve_target_or_report`，其用例在 provider 测试里。这里给出了 `--region`，解析目标不读 profile
    的配置，失败出在建句柄这一层。
    """
    from botocore.exceptions import ProfileNotFound

    with mock_aws():
        got, _rig = _command(["deploy", "list-workers", *argv, "--prefix", PREFIX, "--region", REGION,
                              "--profile", "definitely-not-a-profile"], aws=None)
    # 转述的原错误：现场构造 botocore 的同一个异常取它的文字
    assert got == Exit(2, "", (f"连不上 AWS：{ProfileNotFound(profile='definitely-not-a-profile')}\n"
                               "需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n"))


def test_push_worker_reports_unreachable_aws_on_standard_error():
    """push-worker 建不出 client（不存在的 profile 名，同上条）：从命令行入口执行，以退出码 2 结束，标准输出为空，「连不上 AWS」那一句在
    标准错误上（ADR 0041 决策三：诊断走标准错误，与 list-workers 同一句、同一条流）；容器引擎没有用到。整份出口比对。"""
    from botocore.exceptions import ProfileNotFound

    c = FakeContainer()
    with mock_aws():
        got, _rig = _command(["deploy", "push-worker", "acme:img", "--engine", "novaact", "--variant=login", "--prefix", PREFIX,
                              "--region", REGION, "--profile", "definitely-not-a-profile"], aws=None, container=c)
    assert (got, c.calls) == (Exit(2, "", (f"连不上 AWS：{ProfileNotFound(profile='definitely-not-a-profile')}\n"
                                          "需要可用的凭证与 region（--region / AWS_REGION / --profile）。\n")), [])


def test_push_worker_says_an_unavailable_container_engine_on_standard_error(aws):
    """数据版本比得上之后容器引擎探活失败（机器上没有容器引擎）：从命令行入口执行 push-worker，以退出码 2 结束，标准输出为空，标准错误
    恰是探活给出的那一句（ADR 0041 决策三：诊断走标准错误）。容器引擎只被探活了一次，没有打 tag、推送；没有注册 revision，SSM 里只有
    布置下的参数。整份出口比对。"""
    templates = seed_backend(aws)
    c = FakeContainer(probe_error="找不到容器引擎 `docker`")
    assert (_push(aws, c), c.calls) == (Exit(2, "", "找不到容器引擎 `docker`\n"), [("probe",)])
    assert (_revisions(aws, "novaact"), _stored(aws)) == ([templates["novaact"]], _seeded(templates))


@pytest.mark.parametrize("argv", [pytest.param([], id="text"), pytest.param(["--json"], id="json")])
def test_list_workers_says_a_read_failure_on_standard_error_with_or_without_json(aws, monkeypatch, argv):
    """接口版本比得上之后列 revision 被拒：从命令行入口执行，以退出码 2 结束，标准输出为空（表头与 `--json` 文档都没有写出），读不到
    worker 镜像状态的那一句在标准错误上；人读形态与 `--json` 落在同一条流上（ADR 0041 决策三：诊断走标准错误，带不带 `--json`
    一样）。整份出口比对。"""
    seed_backend(aws)
    ecs = HookedEcs(aws.ecs, list_error=_client_error("AccessDeniedException"))
    assert _list_workers_entry(aws, monkeypatch, *argv, ecs=ecs) == Exit(2, "", (
        "读不到 worker 镜像状态（SSM/ECS）：An error occurred (AccessDeniedException) when calling the Op operation: "
        "AccessDeniedException\n"))


def test_list_workers_says_when_the_default_pointer_is_missing(aws):
    """默认指针缺失：表头写未初始化与请人执行的部署命令；两个引擎都还没有 variant。整份出口比对。"""
    seed_backend(aws)
    got = _list_workers(version=VERSION, aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        _list_workers_header(), "", *_no_variant_lines("novaact"), "", *_no_variant_lines("midscene")], "")


@pytest.mark.parametrize("value", [" login ", "login\n", "   "])
def test_list_workers_shows_a_default_pointer_that_is_not_a_valid_name_as_read(aws, value, local_time_is_east8):
    """默认指针读到的值整串经 variant 名校验：带首尾空白或只含空白的不是合法的 variant 名，表头带引号原样写出并说明，紧接着一行写明读到的
    值为什么不合法、由谁写入，不标出任何行；`--json` 原样带出读到的值。本机时区固定为东八区（推送时间一格按它换算）。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "6" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, names.WORKER_DEFAULT_KEY), Value=value, Type="String",
                          Overwrite=True)
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant {value!r}（不是合法的 variant 名）",
        f"后端的默认 worker variant 指针（SSM /{PREFIX}backend/worker-default）读到的值不能用作 variant 名。variant 名不合法：{value!r}。"
        f"{_TAG_FORM}这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["login", "sha256:666666666666", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:2"]]),
        "",
        *_no_variant_lines("midscene"),
    ], "")
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(default_variant=value, novaact=[
        {"variant": "login", "tag": "login",
         **_record("novaact", revision=_novaact_revision(2), template=templates["novaact"], digest=digest)}]), "")


@pytest.mark.parametrize("value", list(_POINTER_FORMS))
def test_list_workers_says_who_writes_a_default_pointer_that_is_not_a_variant_name(aws, value):
    """从命令行入口执行 `gherkai deploy list-workers`，默认指针读到的是带前导空格的 base 或保留名 latest：表头带引号原样写出、标明不是
    合法的 variant 名，紧接着一行写明参数、读到的值与应有的形态与由谁写入；名为 base 的 variant 不以 * 标出。整份出口比：退出码 0、
    整个标准输出逐行与逐格、标准错误为空。后端记下的 worker 协议版本与 base 那条对应关系记录里的都按这里写出的 7 摆放（记录直接写入、
    不经推送），表头与表格里的协议版本不取本机的值；记录里的能力对象不合约定（设备 tv），能力两列不论协议版本是否与本机相同都不解读、
    写 -。"""
    templates = seed_backend(aws, data_versions={**LOCAL_DV, names.WORKER_PROTOCOL_FIELD: 7})
    _put_record(aws, "novaact", "base", {
        "template_arn": templates["novaact"], "revision_arn": f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker:1",
        "digest": "sha256:" + "6" * 64, "pushed_at": "2026-09-08T12:00:00+00:00", "worker_protocol_version": 7,
        "capabilities": {"engine": "novaact", "targets": [{"device": "tv", "ui_kinds": ["web"]}]}})
    aws.ssm.put_parameter(Name=f"/{PREFIX}backend/worker-default", Value=value, Type="String", Overwrite=True)
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, tz="Asia/Shanghai", shells=shells_of(aws))
    got = rig.run(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION])
    deploy = f"gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …"
    push = (f"gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} <镜像> --engine midscene "
            "--variant <名>")
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 7    后端记下的发行版本：{VERSION}    默认 variant {value!r}（不是合法的 variant 名）",
        _pointer_facts(value),
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["base", "sha256:666666666666", "2026-09-08 20:00:00", "7", "-", "-", f"{PREFIX}novaact-worker:1"]]),
        "",
        f"== midscene（family {PREFIX}midscene-worker，ECR repo {PREFIX}midscene-worker）==",
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{push}` 推一个）",
    ], "")


def test_list_workers_enumerates_ssm_once_for_all_engines(aws, local_time_is_east8):
    """`list-workers` 的全量枚举（待清理对账用的映射集 + 各引擎的 variant）只执行一次、两个引擎共用。

    **只断输出照不出这条**——逐引擎重走一遍枚举，列出来的东西一模一样，只是多花几趟分页
    （`GetParametersByPath` 每页 10 条）。
    """
    seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "6" * 64]), set_default=True)
    _push(aws, FakeContainer(digests=["sha256:" + "7" * 64]), engine="midscene")
    spy = Spy(aws.ssm)
    got = _list_workers(version=VERSION, aws=workers.Aws(ssm=spy, ecs=aws.ecs, ecr=aws.ecr, ddb=aws.ddb))
    n = spy.calls.count("get_parameters_by_path")
    assert n == 1, f"全量枚举应只执行一次（两个引擎共用），实际 {n} 次"
    # 枚举一次不等于少列东西：两个引擎的 variant 都在（本机时区固定为东八区，推送时间一格按它换算）
    def section(engine: str, digest: str) -> list:
        return [f"== {engine}（family {PREFIX}{engine}-worker，ECR repo {PREFIX}{engine}-worker）==",
                Table(VARIANT_COLUMNS, [["login *", f"sha256:{digest * 12}", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持",
                                         f"{PREFIX}{engine}-worker:2"]])]

    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant login（表中以 * 标出）",
        "", *section("novaact", "6"), "", *section("midscene", "7")], "")


def _json_shape_backend(aws) -> tuple:
    """list-workers 两种形态共用的一套记录：后端的 worker 协议版本是 7，novaact 有 a（默认指针，推送时刻带东八区偏移与不足一秒的部分）、
    b（协议版本与后端不同、能力不合约定）、c（缺能力、读不懂），midscene 有 m；记录都带一个读方不认识的键。返回（novaact 第 n 号 revision 的
    ARN 的拼法，midscene 那一条的 ARN）。family 名按「前缀 + 引擎 + -worker」在这里写出；前缀、区域与账号现读本模块的值（真实账户装置会
    改写它们）。"""
    seed_backend(aws, data_versions={**LOCAL_DV, names.WORKER_PROTOCOL_FIELD: 7})
    novaact_arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}novaact-worker:{{}}".format
    midscene_arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}midscene-worker:4"
    record = {"template_arn": "arn:tpl", "pushed_at": "2026-09-08T12:00:00+00:00", "note": "读方不认识的键"}
    _put_record(aws, "novaact", "a", {**record, "pushed_at": "2026-09-29T15:09:59.9+08:00", "revision_arn": novaact_arn(5),
                                      "digest": "sha256:" + "a" * 64, "worker_protocol_version": 7, "capabilities": _CAPS_A})
    _put_record(aws, "novaact", "b", {**record, "revision_arn": novaact_arn(6), "digest": "sha256:" + "b" * 64,
                                      "worker_protocol_version": 9, "capabilities": _CAPS_B})
    _put_record(aws, "novaact", "c", {**record, "revision_arn": novaact_arn(7), "digest": "sha256:" + "c" * 64,
                                      "worker_protocol_version": 7})
    _put_record(aws, "midscene", "m", {**record, "revision_arn": midscene_arn, "digest": "sha256:" + "d" * 64,
                                       "worker_protocol_version": 7, "capabilities": {"engine": "midscene", "targets": []}})
    aws.ssm.put_parameter(Name=f"/{PREFIX}backend/worker-default", Value="a", Type="String", Overwrite=True)
    return novaact_arn, midscene_arn


_CAPS_A = {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "future_key": {"nested": [1, 2]}}
_CAPS_B = {"engine": "novaact", "targets": [{"device": "tv", "ui_kinds": ["web"]}], "session_warmup": "yes"}


def test_list_workers_json_is_one_document_with_each_record_as_read(aws, monkeypatch):
    """示范：从命令行入口执行 `gherkai deploy list-workers --json`（ADR 0041 决策三、ADR 0038「命令族」节 list-workers 条）。整个标准输出
    是一个 JSON 文档：顶层是前缀、后端的 worker 协议版本（命令开头读到的那一次）、默认指针与各引擎，不带发行版本；每个 variant 带记录里
    的协议版本与能力对象的原样（不认识的键、不合命令行工具约定的取值、与后端不同的协议版本都照样带出），推送时刻是记录里的原串（不换算），
    读不懂的记录不列。出口整份比对：退出码 0、文档按取值与字面量相等、标准错误为空；版本号是 JSON 的整数。整份请求序列都是读：
    数据版本、默认指针、全部记录各一次，两个 family 的 revision 各列举一次、逐个描述（这里各只有模板那一个），不读版本戳。"""
    novaact_arn, midscene_arn = _json_shape_backend(aws)
    rig = DeployRig(release=VERSION, entry_point=PROVIDER, tz=AS_ARRANGED, shells=shells_of(aws))
    requests = aws_requests(monkeypatch)
    got = rig.run(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION])
    seen = list(requests)

    def variant(name, arn, digest, protocol, caps, pushed_at="2026-09-08T12:00:00+00:00"):
        return {"variant": name, "tag": name, "digest": digest, "pushed_at": pushed_at, "revision_arn": arn,
                "template_arn": "arn:tpl", "worker_protocol_version": protocol, "capabilities": caps}

    assert (got.code, json_doc(got.out), got.err) == (0, {
        "prefix": PREFIX, "backend_worker_protocol_version": 7, "default_variant": "a",
        "engines": {
            "novaact": {"family": f"{PREFIX}novaact-worker", "ecr_repo": f"{PREFIX}novaact-worker", "pending_cleanup": [],
                        "variants": [variant("a", novaact_arn(5), "sha256:" + "a" * 64, 7, _CAPS_A,
                                             pushed_at="2026-09-29T15:09:59.9+08:00"),
                                     variant("b", novaact_arn(6), "sha256:" + "b" * 64, 9, _CAPS_B)]},
            "midscene": {"family": f"{PREFIX}midscene-worker", "ecr_repo": f"{PREFIX}midscene-worker", "pending_cleanup": [],
                         "variants": [variant("m", midscene_arn, "sha256:" + "d" * 64, 7, {"engine": "midscene", "targets": []})]},
        },
    }, "")
    midscene_template = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{PREFIX}midscene-worker:1"
    assert seen == [_ssm_get("data-versions"), _ssm_get("worker-default"), _enumerate_variants(),
                    _list_td("novaact"), _describe_td(novaact_arn(1)), _list_td("midscene"), _describe_td(midscene_template)]


def test_list_workers_text_writes_the_pushed_time_in_the_local_zone_to_the_second(aws, local_time_is_east8):
    """同一份记录的文本形态：推送时间一格是换算到本机时区（固定为东八区）、到秒的时刻（a 是默认 variant，带标记）。三条记录的协议版本
    都与命令行工具的不同，能力各列不解读；缺能力的 c 读不懂、不列。"""
    _json_shape_backend(aws)
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 7    后端记下的发行版本：{VERSION}    默认 variant a（表中以 * 标出）",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["a *", "sha256:aaaaaaaaaaaa", "2026-09-29 15:09:59", "7", "-", "-", f"{PREFIX}novaact-worker:5"],
            ["b", "sha256:bbbbbbbbbbbb", "2026-09-08 20:00:00", "9（与后端不同）", "-", "-", f"{PREFIX}novaact-worker:6"],
        ]),
        "",
        f"== midscene（family {PREFIX}midscene-worker，ECR repo {PREFIX}midscene-worker）==",
        Table(VARIANT_COLUMNS, [
            ["m", "sha256:dddddddddddd", "2026-09-08 20:00:00", "7", "-", "-", f"{PREFIX}midscene-worker:4"]]),
    ], "")


def test_list_workers_json_help_names_the_top_level_keys(aws):
    """`list-workers --json` 的帮助里列出的顶层键与真实输出的顶层键相同（次序也相同）。"""
    import argparse

    from gherkai_deploy_aws.cli import Provider

    parser = argparse.ArgumentParser(prog="gherkai deploy")
    Provider().add_arguments(parser)
    [subs] = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    [json_help] = [a.help for a in subs.choices["list-workers"]._actions if "--json" in a.option_strings]
    named = re.fullmatch(r"输出机器可读 JSON（(.+)）", json_help).group(1).split("/")
    seed_backend(aws)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    doc = json_doc(got.out)
    assert (got.code, doc, got.err) == (0, _listing_doc(), "")
    assert named == list(doc.value)   # 整份比对不看键的先后，这里另核顶层键的先后


def test_list_workers_lists_only_revisions_outside_every_mapping(aws, local_time_is_east8):
    """待清理条目只列不在任何对应关系记录里、带血缘 tags 的 revision（ADR 0038「命令族」节 list-workers 条）：仍在某条记录里的
    不列，即使它带着 `gherkai:retired-at`（下一趟清理会摘掉那个 tag）；带这个 tag 的为 `retired`、`retired_at` 即 tag 值，
    还没有的为 `orphan`、`retired_at` 为 null。各条键集相同，不带 `still_mapped`。本机时区固定为东八区（人读形态的时刻按它换算）。"""
    templates = seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "4" * 64])) == _push_ok("login", "sha256:" + "4" * 64, 2)
    mapped = _mapping(aws, "novaact", "login").value["revision_arn"]
    _retire_now(aws, mapped, NOW - timedelta(hours=3))                   # 摆出「仍在映射里却带着 tag」，还没有清理摘掉它
    retired = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(minutes=10), variant="base",
                                digest="sha256:" + "a" * 64)
    orphan = _register_unmapped(aws, templates, digest="sha256:" + "c" * 64, variant="stray")
    # 两条待清理的注册时刻经钩子壳去掉（moto 本来就不返回它），真实账户上同样摆得出
    hooked = workers.Aws(ssm=aws.ssm, ecs=HookedEcs(aws.ecs, registered_at={retired: NO_REGISTERED_AT, orphan: NO_REGISTERED_AT}),
                         ecr=aws.ecr, ddb=aws.ddb)
    # revision 号按注册的先后：:1 是模板，:2 是推送注册、仍在映射里的，:3、:4 是另行注册的两个
    assert (mapped, retired, orphan) == (_novaact_revision(2), _novaact_revision(3), _novaact_revision(4))
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=hooked)
    # 待清理恰为这两条（不按 revision 收拢：多列一条同样照得出），各条键集相同、不带 still_mapped；仍在映射里的 :2 不列
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(
        novaact=[{"variant": "login", "tag": "login", "digest": "sha256:" + "4" * 64,
                  "pushed_at": NOW.isoformat(), "revision_arn": mapped, "template_arn": templates["novaact"],
                  "worker_protocol_version": P, "capabilities": capabilities_for("novaact")}],
        pending=[{"revision_arn": retired, "reason": "retired", "variant": "base",
                  "retired_at": (NOW - timedelta(minutes=10)).isoformat(), "registered_at": None},
                 {"revision_arn": orphan, "reason": "orphan", "variant": "stray", "retired_at": None, "registered_at": None}]), "")

    deploy = f"gherkai deploy --provider {PROVIDER} --prefix {PREFIX} --region {REGION} …"
    push = (f"gherkai deploy --provider {PROVIDER} push-worker --prefix {PREFIX} --region {REGION} <镜像> --engine midscene "
            "--variant <名>")
    got, _rig = _command(["deploy", "list-workers", "--prefix", PREFIX, "--region", REGION], aws=hooked)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        f"prefix {PREFIX}    后端的 worker 协议版本 {P}    后端记下的发行版本：{VERSION}    默认 variant （未初始化——运行一次 {deploy}）",
        "",
        f"== novaact（family {PREFIX}novaact-worker，ECR repo {PREFIX}novaact-worker）==",
        Table(VARIANT_COLUMNS, [
            ["login", "sha256:444444444444", "2026-09-08 20:00:00", str(P), "桌面网页", "不支持", f"{PREFIX}novaact-worker:2"]]),
        f"  待清理 {PREFIX}novaact-worker:3  已退休 2026-09-08 19:50:00（variant base）",
        f"  待清理 {PREFIX}novaact-worker:4  孤儿：没有任何对应关系记录引用（variant stray，注册于 ?）",
        "",
        f"== midscene（family {PREFIX}midscene-worker，ECR repo {PREFIX}midscene-worker）==",
        f"  （还没有任何 variant——`{deploy}` 会同步基础镜像，或用 `{push}` 推一个）",
    ], "")


_WEST7 = timezone(timedelta(hours=-7))


@pytest.mark.parametrize("local_zone, retired_shown, stray_registered, lost_registered", [
    pytest.param("Asia/Shanghai", "2026-09-09 02:50:05", "2026-09-08 07:30:15", "2026-09-08 16:02:03", id="east8"),
    pytest.param("UTC", "2026-09-08 18:50:05", "2026-09-07 23:30:15", "2026-09-08 08:02:03", id="utc"),
], indirect=["local_zone"])
def test_list_workers_writes_pending_cleanup_times_in_the_local_zone(aws, monkeypatch, local_zone, retired_shown,
                                                                     stray_registered, lost_registered):
    """待清理一行里的时刻（ADR 0038「命令族」节 list-workers 条；写法见 ADR 0047「渲染面单点」条）：「已退休 <时刻>」的
    `gherkai:retired-at` 与「注册于 <时刻>」的注册时刻读得出带时区的时刻时换算到本机时区、写到秒；退休时刻读不成带时区的时刻时原样
    给出；服务没有返回注册时刻时写「注册于 ?」。从部署命令的入口执行，整份标准输出逐行比，标准错误为空，退出码 0；`--json` 的
    `retired_at` 是 tag 的原值，`registered_at` 是服务返回的时刻的 ISO 写法（没有返回时为 null），都不换算。注册时刻由钩子壳给出或
    去掉（moto 不返回 `registeredAt`，真实 ECS 返回的是真实的注册时刻）。"""
    templates = seed_backend(aws)
    retired = _unmapped_retired(aws, templates, retired_at=datetime(2026, 9, 8, 11, 50, 5, tzinfo=_WEST7), variant="old",
                                digest="sha256:" + "1" * 64)
    naive = _register_unmapped(aws, templates, digest="sha256:" + "2" * 64, variant="odd")
    aws.ecs.tag_resource(resourceArn=naive, tags=[{"key": names.TAG_RETIRED_AT, "value": "2026-09-08T11:50:00"}])
    stray = _register_unmapped(aws, templates, digest="sha256:" + "3" * 64, variant="stray")
    lost = _register_unmapped(aws, templates, digest="sha256:" + "4" * 64, variant="lost")
    bare = _register_unmapped(aws, templates, digest="sha256:" + "5" * 64, variant="bare")
    ecs = HookedEcs(aws.ecs, registered_at={
        retired: datetime(2026, 9, 8, 4, 0, tzinfo=timezone.utc), naive: datetime(2026, 9, 8, 4, 10, tzinfo=timezone.utc),
        stray: datetime(2026, 9, 7, 23, 30, 15, 961520, tzinfo=timezone.utc), lost: datetime(2026, 9, 8, 1, 2, 3, tzinfo=_WEST7),
        bare: NO_REGISTERED_AT})

    # 一行里的 revision 是 ARN 里 `task-definition/` 之后的 `<family>:<编号>`；模板之后依次注册的五个 revision 编号是 2 到 6
    got = _list_workers_entry(aws, monkeypatch, ecs=ecs)
    assert (got.code, parse_output(got.out), got.err) == (0, [
        _list_workers_header(),
        "",
        *_no_variant_lines("novaact"),
        f"  待清理 {PREFIX}novaact-worker:2  已退休 {retired_shown}（variant old）",
        f"  待清理 {PREFIX}novaact-worker:3  已退休 2026-09-08T11:50:00（variant odd）",
        f"  待清理 {PREFIX}novaact-worker:4  孤儿：没有任何对应关系记录引用（variant stray，注册于 {stray_registered}）",
        f"  待清理 {PREFIX}novaact-worker:5  孤儿：没有任何对应关系记录引用（variant lost，注册于 {lost_registered}）",
        f"  待清理 {PREFIX}novaact-worker:6  孤儿：没有任何对应关系记录引用（variant bare，注册于 ?）",
        "",
        *_no_variant_lines("midscene"),
    ], "")
    got = _list_workers_entry(aws, monkeypatch, "--json", ecs=ecs)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(pending=[
        {"revision_arn": _novaact_revision(2), "reason": "retired", "variant": "old",
         "retired_at": "2026-09-08T11:50:05-07:00", "registered_at": "2026-09-08T04:00:00+00:00"},
        {"revision_arn": _novaact_revision(3), "reason": "retired", "variant": "odd",
         "retired_at": "2026-09-08T11:50:00", "registered_at": "2026-09-08T04:10:00+00:00"},
        {"revision_arn": _novaact_revision(4), "reason": "orphan", "variant": "stray", "retired_at": None,
         "registered_at": "2026-09-07T23:30:15.961520+00:00"},
        {"revision_arn": _novaact_revision(5), "reason": "orphan", "variant": "lost", "retired_at": None,
         "registered_at": "2026-09-08T01:02:03-07:00"},
        {"revision_arn": _novaact_revision(6), "reason": "orphan", "variant": "bare", "retired_at": None, "registered_at": None},
    ]), "")


def test_list_workers_counts_references_with_the_same_algorithm_as_the_cleanup_pass(aws):
    """待清理条目的引用集合与清理 pass 同一份算法：只被 `worker-variant/` 根下形态不合的参数引用的 revision（路径少一段、多一段、
    variant 名不合法、内容读不懂）在清理里算被引用，这里也不列为孤儿；这些参数本身不列为 variant。"""
    templates = seed_backend(aws)
    arns = {}
    for i, key in enumerate(STRAY_RECORD_KEYS):
        arns[key] = _register_unmapped(aws, templates, digest="sha256:" + str(i + 1) * 64, variant="stray")
        _put_stray_record(aws, key, arns[key])
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(), "")
    outcome, _ = _cleanup(aws, NOW, ecs=HookedEcs(aws.ecs, registered_at=NOW - timedelta(days=1)))
    assert not set(arns.values()) & {a for a, _why in outcome.kept}, "清理同样不把它们当作孤儿"


# `revision_arn` 不是非空字符串的几种 JSON 值：数组、对象、数字、布尔、null、空串
NOT_NON_EMPTY_STRINGS = (["arn:aws:ecs:us-east-1:123456789012:task-definition/gherkai-novaact-worker:9"],
                         {"arn": "x"}, 5, True, None, "")
# 取不到 `revision_arn` 的整个参数值：JSON 数组、数字、JSON 字符串（都不是对象），以及没有 `revision_arn` 键的对象
NO_REVISION_ARN_VALUES = {"array": ["arn:aws:ecs:us-east-1:123456789012:task-definition/gherkai-novaact-worker:9"],
                          "number": 5, "string": "arn:aws:ecs:us-east-1:123456789012:task-definition/gherkai-novaact-worker:9",
                          "no_revision_key": {"digest": "sha256:" + "7" * 64, "template_arn": "arn:tpl"}}


def _value_id(v) -> str:
    return "empty" if v == "" else type(v).__name__


@pytest.mark.parametrize("revision", NOT_NON_EMPTY_STRINGS, ids=_value_id)
def test_mapped_arn_yields_only_a_non_empty_string_revision_arn(revision):
    """`revision_arn` 不是非空字符串的参数不产出引用，与不是 JSON、不是对象、没有这个键同样处理（ADR 0038「SSM 参数与命名真源」节
    「对应关系记录的读写」段：取得到 `revision_arn` 的才算引用）。"""
    assert list(workers._mapped_arn(json.dumps({"revision_arn": revision}))) == []
    for value in NO_REVISION_ARN_VALUES.values():
        assert list(workers._mapped_arn(json.dumps(value))) == [], value
    assert list(workers._mapped_arn(json.dumps({"revision_arn": "arn:r"}))) == ["arn:r"]


def _record_with_revision(revision):
    """返回一个函数：由 `seed_backend` 的结果给出 `revision_arn` 取给定值、其余五个键齐全（模板是当前模板）的记录。"""
    return lambda templates: {**_record("novaact", template=templates["novaact"], digest="sha256:" + "7" * 64),
                              "revision_arn": revision}


@pytest.mark.parametrize("value_for", [
    *(pytest.param(_record_with_revision(r), id=_value_id(r)) for r in NOT_NON_EMPTY_STRINGS),
    *(pytest.param(lambda _templates, v=v: v, id=name) for name, v in NO_REVISION_ARN_VALUES.items()),
])
def test_a_parameter_that_references_no_revision_breaks_neither_listing_nor_cleanup(aws, value_for):
    """`worker-variant/` 根下有参数取不到被引用的 revision（`revision_arn` 不是非空字符串，或整个值不是对象、没有这个键）：路径合
    形态的那条按读不懂跳过，列出与重派生都不含它，推送同名 variant 按映射缺失整条换新；路径不合形态的同样不算引用。list-workers
    照常列出别的 variant，清理不整趟放弃：已退休满静默期、没有被引用的 revision 照常回收。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "0" * 63 + "1"   # 替身推送的第一份摘要
    assert _push(aws, FakeContainer()) == _push_ok("login", digest, 2)
    retired = _unmapped_retired(aws, templates, retired_at=NOW - timedelta(hours=3), variant="old")
    for key in ("novaact/weird", "misfiled"):
        aws.ssm.put_parameter(Name=names.ssm_path(PREFIX, f"{names.WORKER_VARIANT_ROOT_KEY}/{key}"), Type="String",
                              Value=json.dumps(value_for(templates)))
    assert workers.read_mapping(aws.ssm, prefix=PREFIX, engine="novaact", variant="weird") is None
    # 已退休的是第 3 个 revision；它的注册时刻经钩子壳去掉（moto 本来就不返回它），真实账户上同样摆得出
    assert retired == _novaact_revision(3)
    hooked = workers.Aws(ssm=aws.ssm, ecs=HookedEcs(aws.ecs, registered_at={retired: NO_REGISTERED_AT}), ecr=aws.ecr, ddb=aws.ddb)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=hooked)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(
        novaact=[{"variant": "login", "tag": "login",
                  **_record("novaact", revision=_novaact_revision(2), template=templates["novaact"], digest=digest)}],
        pending=[{"revision_arn": retired, "reason": "retired", "variant": "old", "retired_at": "2026-09-08T09:00:00+00:00",
                  "registered_at": None}]), "")
    (out, rederived), (err, warned) = _out(), _out()
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=aws,
                                     clock=_at(NOW), out=out, err=err) == []
    assert warned() == ""   # 诊断出口上没有任何一句
    assert rederived() == "各 variant 的 worker 运行配置已是最新，无需更新"
    outcome, said = _cleanup(aws, NOW)
    assert (outcome.deleted, said) == ((retired,), (f"清理：回收 1 个 revision（{PREFIX}novaact-worker:3）", "")), outcome
    got = _push(aws, FakeContainer(), variant="weird")
    # 新注册的 revision 号不写死：moto 会重用刚被回收的编号，真实 ECS 不会（推送的整份出口用写进记录的那一个 revision 拼出）
    arn = _mapping(aws, "novaact", "weird").value["revision_arn"]
    assert isinstance(arn, str)
    assert got == Exit(0, f"\n✓ novaact / variant weird\n  tag       weird\n  digest    {digest}\n  revision  {arn}\n",
                       _submit_with("weird"))


@pytest.mark.parametrize("digest", NOT_NON_EMPTY_STRINGS, ids=_value_id)
def test_a_record_whose_digest_is_not_a_non_empty_string_is_unreadable(aws, digest):
    """`digest` 不是非空字符串的记录读不懂（它拼进镜像引用与血缘 tag；判据与提交时读记录同一条）：列出不含它，重派生不改写它、
    不拿它注册 revision，即使记录的模板与当前模板不同；推送同名 variant 按映射缺失整条换新。"""
    templates = seed_backend(aws)
    old = _register_unmapped(aws, templates, digest="sha256:" + "8" * 64, variant="weird")
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "weird"))
    raw = json.dumps({**_record("novaact", revision=old, template=templates["novaact"] + "-old"), "digest": digest})
    aws.ssm.put_parameter(Name=path, Value=raw, Type="String")
    assert workers.read_mapping(aws.ssm, prefix=PREFIX, engine="novaact", variant="weird") is None
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(), "")
    (out, rederived), (err, warned) = _out(), _out()
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=aws,
                                     clock=_at(NOW), out=out, err=err) == []
    assert warned() == ""   # 诊断出口上没有任何一句
    assert rederived() == "各 variant 的 worker 运行配置已是最新，无需更新"
    assert aws.ssm.get_parameter(Name=path)["Parameter"]["Value"] == raw
    # 按映射缺失处理：新注册的第 3 个 revision 写进整条换新的记录（第 2 个是摆下的那一个，仍在）
    pushed = "sha256:" + "0" * 63 + "1"   # 替身推送的第一份摘要
    assert _push(aws, FakeContainer(), variant="weird") == _push_ok("weird", pushed, 3)
    assert (_mapping(aws, "novaact", "weird"), _revisions(aws, "novaact")) == (
        _record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest=pushed),
        [_novaact_revision(1), _novaact_revision(2), _novaact_revision(3)])


@pytest.mark.parametrize("template", [["arn:tpl"], {"arn": "tpl"}, 5, True], ids=lambda v: type(v).__name__)
def test_a_record_whose_template_arn_is_not_a_string_is_listed_and_rederived(aws, template):
    """`template_arn` 只与当前模板比较、不进任何请求：不是字符串的非空值不使记录读不懂（提交时的解析经同一处判据，同样只看它在不在、
    是否为空）。这条记录照常列出，它与当前模板不相等，重派生按当前模板与记录的 digest 重新注册，记录改写成当前模板。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "0" * 63 + "1"   # 替身推送的第一份摘要
    assert _push(aws, FakeContainer()) == _push_ok("login", digest, 2)
    record = _mapping(aws, "novaact", "login").value
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    aws.ssm.put_parameter(Name=path, Value=json.dumps({**record, "template_arn": template}), Type="String",
                          Overwrite=True)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(novaact=[
        {"variant": "login", "tag": "login", **_record("novaact", revision=_novaact_revision(2), template=template, digest=digest)}]), "")
    (out, text), (err, warned) = _out(), _out()
    # 推送注册的是 :2（:1 是模板），重派生注册 :3、记录改写成当前模板
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=aws,
                                     clock=_at(NOW), out=out, err=err) == [
        workers.PushOutcome(engine="novaact", variant="login", digest=record["digest"], revision_arn=_novaact_revision(3))]
    assert warned() == ""   # 诊断出口上没有任何一句
    assert (text(), _mapping(aws, "novaact", "login")) == (
        f"novaact/login 的 worker 运行配置已按本次部署更新为 {PREFIX}novaact-worker:3（旧配置 {PREFIX}novaact-worker:2 已标记待清理）",
        {**record, "template_arn": templates["novaact"], "revision_arn": _novaact_revision(3)})


_ABSENT = object()


@pytest.mark.parametrize("template", [[], {}, False, 0, "", None, _ABSENT],
                         ids=["empty_list", "empty_dict", "false", "zero", "empty", "null", "absent"])
def test_a_record_whose_template_arn_is_empty_or_absent_is_skipped_by_listing_and_rederive(aws, template):
    """`template_arn` 缺席或是空数组、空对象、false、0、空串、null 的记录读不懂：列出不含它，重派生跳过它、不按当前模板重新注册，
    记录原样不变。"""
    seed_backend(aws)
    assert _push(aws, FakeContainer()) == _push_ok("login", "sha256:" + "0" * 63 + "1", 2)
    record = _mapping(aws, "novaact", "login").value
    del record["template_arn"]
    if template is not _ABSENT:
        record["template_arn"] = template
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    raw = json.dumps(record)
    aws.ssm.put_parameter(Name=path, Value=raw, Type="String", Overwrite=True)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(), "")
    (out, rederived), (err, warned) = _out(), _out()
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=aws,
                                     clock=_at(NOW), out=out, err=err) == []
    assert warned() == ""   # 诊断出口上没有任何一句
    assert rederived() == "各 variant 的 worker 运行配置已是最新，无需更新"
    assert aws.ssm.get_parameter(Name=path)["Parameter"]["Value"] == raw


def _unreadable(kind: str, record: dict) -> dict:
    """在一条读得懂的记录上做出读不懂的那一种（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）。"""
    record = dict(record)
    family_revision = _revision_arn("novaact", 7).rpartition("/")[2]          # `<family>:<编号>`
    if kind.startswith("no_"):
        del record[kind[3:]]
        return record
    value = {
        "protocol_zero": ("worker_protocol_version", 0), "protocol_negative": ("worker_protocol_version", -1),
        "protocol_true": ("worker_protocol_version", True), "protocol_string": ("worker_protocol_version", "2"),
        "protocol_float": ("worker_protocol_version", 2.0), "protocol_null": ("worker_protocol_version", None),
        "capabilities_array": ("capabilities", [{"engine": "novaact"}]), "capabilities_string": ("capabilities", "{}"),
        "capabilities_null": ("capabilities", None),
        "revision_family_and_number": ("revision_arn", family_revision),
        "revision_family_only": ("revision_arn", family_revision.rpartition(":")[0]),
        "revision_of_another_engine": ("revision_arn", _revision_arn("midscene", 7)),
        "revision_without_number": ("revision_arn", _revision_arn("novaact", 7).rpartition(":")[0]),
    }[kind]
    record[value[0]] = value[1]
    return record


# 记录的文本按标准 JSON 读不成的几种（与能力标注同一种读法，ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）：在一条读得懂的
# 记录的 JSON 文本上，末尾的 `}` 之前接上的那一段
NON_STANDARD_RECORD_TEXT = {
    "nan_in_an_unknown_key": ', "later": NaN', "infinity_nested": ', "later": [1, {"k": Infinity}]',
    "negative_infinity": ', "later": -Infinity', "nan_overridden_by_a_later_key": ', "later": NaN, "later": 1',
    "overflowing_number": ', "later": 1e400', "lone_surrogate_in_a_value": ', "later": "\\ud800"',
    "lone_surrogate_in_a_key": ', "\\udc00": 1',
}


def _record_text(kind: str, record: dict) -> str:
    """一条读不懂的记录写进参数的原值：`NON_STANDARD_RECORD_TEXT` 里的几种改在文本上，其余经 `_unreadable` 改在对象上。"""
    if kind in NON_STANDARD_RECORD_TEXT:
        return json.dumps(record)[:-1] + NON_STANDARD_RECORD_TEXT[kind] + "}"
    return json.dumps(_unreadable(kind, record))


UNREADABLE_KINDS = ("no_worker_protocol_version", "protocol_zero", "protocol_negative", "protocol_true", "protocol_string",
                    "protocol_float", "protocol_null", "no_capabilities", "capabilities_array", "capabilities_string",
                    "capabilities_null", "revision_family_and_number", "revision_family_only", "revision_of_another_engine",
                    "revision_without_number", *NON_STANDARD_RECORD_TEXT)


@pytest.mark.parametrize("kind", UNREADABLE_KINDS)
def test_an_unreadable_record_is_not_listed_not_rederived_and_replaced_whole_by_a_push(aws, kind):
    """缺协议版本或它不是正整数（布尔值不算）、缺能力或它不是 JSON 对象、`revision_arn` 不是本引擎 family 的完整 revision ARN（只写
    `<family>:<编号>`、裸的 family 名、别的引擎的、不带编号的）的记录读不懂，判据与提交时读记录同一处：列出不含它；重派生不改写它，
    即使记录的模板与当前模板不同；推送同名 variant 按映射缺失、整条换新，写出的是六个键、原记录里的键一个不留。记录的文本按标准 JSON
    读不成的（有 NaN 一类字面量、超出双精度浮点数范围的数字或不成对的代理项，在任何位置）同样读不懂。"""
    templates = seed_backend(aws)
    old = _register_unmapped(aws, templates, digest="sha256:" + "8" * 64)
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    good = _record("novaact", revision=old, template=templates["novaact"] + "-old", digest="sha256:" + "8" * 64,
                   kept_only_by_a_rewrite="x")
    raw = _record_text(kind, good)
    aws.ssm.put_parameter(Name=path, Value=raw, Type="String")
    assert workers.read_mapping(aws.ssm, prefix=PREFIX, engine="novaact", variant="login") is None
    assert compose.parse_worker_variant_record(json.dumps(good), prefix=PREFIX, engine="novaact") is not None  # 对照：原样读得懂
    # 未进映射的是第 2 个 revision。记录的 `revision_arn` 写坏的那几种不再指着它，它列为孤儿（注册时刻经钩子壳去掉，moto 本来就不返回它，
    # 真实账户上同样摆得出）；别的几种仍取得到指着它的 `revision_arn`，它算被引用、不列
    assert old == _novaact_revision(2)
    hooked = workers.Aws(ssm=aws.ssm, ecs=HookedEcs(aws.ecs, registered_at={old: NO_REGISTERED_AT}), ecr=aws.ecr, ddb=aws.ddb)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=hooked)
    orphan = {"revision_arn": old, "reason": "orphan", "variant": "login", "retired_at": None, "registered_at": None}
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(pending=[orphan] if kind.startswith("revision_") else []), "")
    (out, rederived), (err, warned) = _out(), _out()
    assert workers.rederive_variants(target=_target(), provider=PROVIDER, engines=("novaact",), version=VERSION, aws=aws,
                                     clock=_at(NOW), out=out, err=err) == []
    assert warned() == ""   # 诊断出口上没有任何一句
    assert rederived() == "各 variant 的 worker 运行配置已是最新，无需更新"
    assert aws.ssm.get_parameter(Name=path)["Parameter"]["Value"] == raw
    # 推送按映射缺失处理、不跳过注册：新注册的第 3 个 revision 写进整条换新的六个键，第 2 个仍在
    assert _push(aws, FakeContainer(digests=["sha256:" + "8" * 64])) == _push_ok("login", "sha256:" + "8" * 64, 3)
    assert (_mapping(aws, "novaact", "login"), _revisions(aws, "novaact")) == (
        {"template_arn": templates["novaact"], "revision_arn": _novaact_revision(3), "digest": "sha256:" + "8" * 64,
         "pushed_at": "2026-09-08T12:00:00+00:00", "worker_protocol_version": P, "capabilities": capabilities_for("novaact")},
        [_novaact_revision(1), _novaact_revision(2), _novaact_revision(3)])


_SAME_IMAGE_UNREADABLE = (*(k for k in UNREADABLE_KINDS if not k.startswith("revision_")), "revision_short_form_of_the_same")


@pytest.mark.parametrize("kind", _SAME_IMAGE_UNREADABLE)
def test_a_push_of_the_same_image_does_not_keep_an_unreadable_record_of_it(aws, kind):
    """记录的模板是当前模板、digest 与这次推送的相同、所指 revision 仍为 ACTIVE，只是协议版本或能力读不懂、`revision_arn` 写成
    同一个 revision 的 `<family>:<编号>`，或记录的文本按标准 JSON 读不成：推送照样按映射缺失处理（ADR 0038「push-worker 流程」步 5），不跳过注册，新注册一个
    revision，记录整条换新，协议版本与能力取自这次读出的标注、推送时刻是这一次的。这样的记录若被沿用，提交时一直读不懂，按说明重推
    这个镜像也换不掉它。"""
    templates = seed_backend(aws)
    digest = "sha256:" + "8" * 64
    assert _push(aws, FakeContainer(digests=[digest])) == _push_ok("login", digest, 2)
    first = _mapping(aws, "novaact", "login").value
    if kind == "revision_short_form_of_the_same":
        raw = json.dumps({**first, "revision_arn": first["revision_arn"].rpartition("/")[2], "kept_only_by_a_rewrite": "x"})
    else:
        raw = _record_text(kind, {**first, "kept_only_by_a_rewrite": "x"})
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    aws.ssm.put_parameter(Name=path, Value=raw, Type="String", Overwrite=True)
    # 不跳过注册：新注册的第 3 个 revision 写进整条换新的记录，第 2 个仍在
    assert _push(aws, FakeContainer(digests=[digest]), now=NOW + timedelta(minutes=5)) == _push_ok("login", digest, 3)
    assert (_mapping(aws, "novaact", "login"), _revisions(aws, "novaact")) == (
        {"template_arn": templates["novaact"], "revision_arn": _novaact_revision(3), "digest": digest,
         "pushed_at": "2026-09-08T12:05:00+00:00", "worker_protocol_version": P, "capabilities": capabilities_for("novaact")},
        [_novaact_revision(1), _novaact_revision(2), _novaact_revision(3)])


def test_a_push_of_a_new_image_replaces_a_readable_record_whole(aws):
    """推送换了镜像是整条换新（ADR 0038「push-worker 流程」步 7）：原记录里读方不认识的键不带进新记录，协议版本与能力取自这次的标注。"""
    templates = seed_backend(aws)
    assert _push(aws, FakeContainer(digests=["sha256:" + "1" * 64])) == _push_ok("login", "sha256:" + "1" * 64, 2)
    path = names.ssm_path(PREFIX, names.worker_variant_key("novaact", "login"))
    aws.ssm.put_parameter(Name=path, Value=json.dumps({**_mapping(aws, "novaact", "login").value, "extra": 1}), Type="String",
                          Overwrite=True)
    caps = capabilities_for("novaact", session_warmup=True)
    assert _push(aws, FakeContainer(digests=["sha256:" + "2" * 64], labels=image_labels("novaact", capabilities=caps))) == _push_ok(
        "login", "sha256:" + "2" * 64, 3)
    # 六个键，新注册的第 3 个 revision；原记录里的 extra 不在其中
    assert _mapping(aws, "novaact", "login") == _record("novaact", revision=_novaact_revision(3), template=templates["novaact"],
                                                        digest="sha256:" + "2" * 64, capabilities=caps)


# 契约页的切节与键名提取规则同 cli/tests/test_cli_json_contract.py 的 `_sections` 与 `_documented_keys`（同源复制，改一处须同步另一处）。
# 不从那里导入：两个测试目录都不是 Python 包，且那个模块导入 gherkai_cli，而本包是 CLI 的可选依赖，不反过来依赖 CLI。
CONTRACT_DOC = Path(__file__).resolve().parents[2] / "docs" / "internals" / "cli-json-contract.md"


def _sections() -> dict[str, str]:
    """契约页按 `## ` 标题切节：键是标题里 `gherkai` 之后的命令名（`run`、`list-deterministic`、`deploy list-workers`…，
    到第一个占位、省略号或选项为止），值是该节全文（含其下的 `###` 子节）。第一个 `## ` 之前的头部与通则不属于任何命令。"""
    sections: dict[str, str] = {}
    for chunk in re.split(r"^## ", CONTRACT_DOC.read_text(encoding="utf-8"), flags=re.M)[1:]:
        heading = chunk.partition("\n")[0]
        hit = re.match(r"`gherkai ([a-z][a-z-]*(?: [a-z][a-z-]*)*)", heading)
        assert hit, f"契约页的节标题应形如「`gherkai <命令> … --json`」，现为 {heading!r}：改标题，或改这里的切法"
        assert hit.group(1) not in sections, f"契约页有两节的命令名都是 {hit.group(1)!r}"
        sections[hit.group(1)] = chunk
    return sections


def _documented_keys(text: str) -> set[str]:
    """一段文档里以反引号写出的键名。合法书写形态：`key`、`a` / `b`（一格两个键）、`engines.<engine>.family`（取路径末段）、
    `jobs[]`（数组键，比对时去掉 `[]`）。"""
    keys = set()
    for token in re.findall(r"`([A-Za-z_][A-Za-z0-9_.<>/ \[\]]*?)`", text):
        for part in re.split(r"\s*/\s*", token):
            keys.add(part.split(".")[-1].rstrip("[]"))
    return keys


def test_list_workers_json_keys_match_contract_doc(aws):
    """`--json` 字段契约护栏（ADR 0041 决策五，与 cli/tests/test_cli_json_contract.py 读同一份文档）：从真实输出递归收集全部键名，
    逐个断言出现在契约页「`gherkai deploy list-workers --json`」一节里（以反引号写出）；别节写过的同名键不计入本节。
    样例含 variant 与退休 revision，键才收得全。`capabilities` 是原样带出的记录内容，它本身要写进契约页，它以下的键不属本契约：
    收集到它就停止下钻（契约页头部登记的不向下递归的节点之一）。样例的能力对象带着契约页没写的键，停止下钻失效时本用例变红。"""
    templates = seed_backend(aws)
    _push(aws, FakeContainer(digests=["sha256:" + "6" * 64]), set_default=True)
    assert _push(aws, FakeContainer(digests=["sha256:" + "7" * 64])) == _push_ok("login", "sha256:" + "7" * 64, 3)
    # 第一次推送注册的第 2 个 revision 已退休、待清理；它的注册时刻经钩子壳去掉（moto 本来就不返回它），真实账户上同样摆得出
    hooked = workers.Aws(ssm=aws.ssm, ecs=HookedEcs(aws.ecs, registered_at={_novaact_revision(2): NO_REGISTERED_AT}), ecr=aws.ecr,
                         ddb=aws.ddb)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=hooked)
    assert (got.code, json_doc(got.out), got.err) == (0, _listing_doc(
        default_variant="login",
        novaact=[{"variant": "login", "tag": "login",
                  **_record("novaact", revision=_novaact_revision(3), template=templates["novaact"], digest="sha256:" + "7" * 64)}],
        pending=[{"revision_arn": _novaact_revision(2), "reason": "retired", "variant": "login", "retired_at": "2026-09-08T12:00:00+00:00",
                  "registered_at": None}]), "")
    doc = json_doc(got.out).value
    opaque = {"capabilities"}

    def leaf_keys(o, acc=None):
        acc = set() if acc is None else acc
        if isinstance(o, dict):
            for k, v in o.items():
                acc.add(k)
                if k not in opaque:
                    leaf_keys(v, acc)
        elif isinstance(o, list):
            for v in o:
                leaf_keys(v, acc)
        return acc

    documented = _documented_keys(_sections()["deploy list-workers"])
    missing = sorted(k for k in leaf_keys(doc) if k not in documented and k not in {"novaact", "midscene"})  # 引擎名是键、非契约字段
    assert not missing, (f"[deploy list-workers] 这些键出现在真实输出里、契约页「deploy list-workers」一节没写：{missing}——改 "
                         "docs/internals/cli-json-contract.md 的对应节")


def test_list_workers_contract_doc_has_a_row_for_exactly_the_top_level_keys(aws):
    """契约页「`gherkai deploy list-workers --json`」一节表格里登记顶层键的行，恰好覆盖真实输出的顶层键：上一条只核输出的键在本节
    以反引号出现过，只在别的行里被提到、没有自己那一行的键照不出；登记了却已不输出的键（如删去的顶层 `version`）也照不出。
    登记顶层键的行是第一列首个键名不带 `.` 的行，这一格里写出的键都是顶层键。"""
    seed_backend(aws)
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=aws)
    doc = json_doc(got.out)
    assert (got.code, doc, got.err) == (0, _listing_doc(), "")
    registered: set[str] = set()
    for line in _sections()["deploy list-workers"].splitlines():
        if not line.startswith("| `"):
            continue
        keys = re.findall(r"`([^`]+)`", line.split("|")[1])
        if "." not in keys[0]:
            registered.update(keys)
    assert registered == set(doc.value)


def test_pending_cleanup_is_json_serializable_with_real_registered_at(monkeypatch):
    """真 AWS 的 DescribeTaskDefinition 带 registeredAt（datetime），moto 不带——`--json` 曾因此 TypeError 而单测照不出。
    _pending_cleanup 把它转成 ISO 串，doc 可直接 json.dumps；在映射里的不列，无血缘 tags 的不列。"""
    from types import SimpleNamespace

    revs = [workers.RevisionInfo(arn="arn:r/1", tags={names.TAG_VARIANT: "login", names.TAG_DIGEST: "sha256:a",
                                                        names.TAG_RETIRED_AT: "2026-09-08T07:00:00+00:00"},
                                 registered_at=datetime(2026, 9, 8, 6, 0, tzinfo=timezone.utc)),
            workers.RevisionInfo(arn="arn:r/2", tags={names.TAG_VARIANT: "stray", names.TAG_DIGEST: "sha256:b"},
                                 registered_at=datetime(2026, 9, 8, 6, 30, tzinfo=timezone.utc)),
            workers.RevisionInfo(arn="arn:r/3", tags={names.TAG_RETIRED_AT: "2026-09-08T07:00:00+00:00"})]
    monkeypatch.setattr(workers, "scan_family", lambda ecs, family: revs)
    items = workers._pending_cleanup(aws=SimpleNamespace(ecs=None), family="f", mapped=set())  # scan_family 已替换，ecs 不被真用
    assert [i["reason"] for i in items] == ["retired", "orphan"]
    assert items[0]["registered_at"] == "2026-09-08T06:00:00+00:00"
    json.dumps(items)  # 不抛
    mapped_items = workers._pending_cleanup(aws=SimpleNamespace(ecs=None), family="f", mapped={"arn:r/1"})
    assert [i["revision_arn"] for i in mapped_items] == ["arn:r/2"]


def test_list_workers_json_sends_diagnostics_to_err_sink(aws):
    """--json 下 stdout 只留一个 JSON 文档：数据版本比不上的说明 / 读失败诊断走 err（stderr），stdout 为空，整个标准错误恰是比不上的那
    一句。比不上时在读别的资源之前结束：SSM 只读了数据版本参数与放进说明的版本戳各一次（没有枚举对应关系记录），ECS、ECR 与 DynamoDB
    一次都没有调用。"""
    seed_backend(aws, data_versions=_interface_plus_one())
    reading = ReadingSsm(aws.ssm)
    spies = workers.Aws(ssm=Spy(reading), ecs=Spy(aws.ecs), ecr=Spy(aws.ecr), ddb=Spy(aws.ddb))
    got, _rig = _command(["deploy", "list-workers", "--json", "--prefix", PREFIX, "--region", REGION], aws=spies)
    i = LOCAL_DV[names.BACKEND_INTERFACE_FIELD]
    assert got == Exit(2, "", (
        f"本机 gherkai {VERSION} 与这个云端后端（前缀 {PREFIX}，区域 {REGION}）的云端后端接口版本不同：本机 {i}，后端记下的是 {i + 1}"
        f"（后端记下的发行版本：{VERSION}）。没有读写这个后端的任何 run 记录。数据版本相同的两方才能一起使用。\n"))
    assert spies.ssm.calls == ["get_parameter", "get_parameter"]
    assert reading.reads == [f"/{PREFIX}backend/data-versions", f"/{PREFIX}backend/version"]
    assert (spies.ecs.calls, spies.ecr.calls, spies.ddb.calls) == ([], [], [])

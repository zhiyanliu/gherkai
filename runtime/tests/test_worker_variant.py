"""worker variant 解析（ADR 0038「运行时与 preflight」）：variant 名 → 各引擎的 task-def revision ARN。

**证据边界（CLAUDE.md「绿≠对」）**：本文件用 moto 验的是**解析逻辑与 miss 分支**——SSM 键怎么拼、三环校验的
每一环 miss 都抛同一句说明、以及「任何 miss 都不回落」。moto 之外的真实行为不在此列：
真 `RunTask` 吃显式 revision ARN 起得来、ECR `describe_images` 对真 digest 的行为、push 后 digest 与
`describe-images` 一致——都要真账号（本机无 AWS 凭证），归 ADR 0038「实测项」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from gherkai_runtime import compose, names

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome  # noqa: E402

_PREFIX = "t-"
_REGION = "eu-west-1"  # 调用方解析出的 region：与环境变量里的不同，说明里的部署命令带的是调用方给的这个


def _miss(engine: str, variant: str, profile: str = "") -> str:
    """存在性一项任一环缺失时的整句说明（ADR 0037 决策 7「说明的要点」表「提交：变体缺失」一行）：几种缺失是同一句。推送的命令带
    部署 provider 名与调用方解析出的前缀、region 与 profile（`profile` 是命令里 region 之后的那一段，没有解析出 profile 时为空），前缀与
    参数路径里的同一个；引擎与变体填这次的值，镜像留作占位（ADR 0041 决策六「照抄的部署命令」一条）。"""
    return (f"没有读到变体 {variant} 在 {engine} 上的有效登记（/{_PREFIX}backend/worker-variant/{engine}/{variant}）。"
            f"请部署方用 gherkai deploy --provider aws push-worker --prefix {_PREFIX} --region {_REGION}{profile} <镜像> "
            f"--engine {engine} --variant {variant} 推送这个变体，或改用另一个已推送的变体提交。")


def _invalid_name(value: str) -> str:
    """variant 名校验对不合形态的名字给的整句（`value` 按 repr 写进去）。"""
    return (f"variant 名不合法：{value!r}。variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、"
            "`.` 与 `-`，总长不超过 128 个字符。")


_RESERVED_NAME = "`latest` 是保留名，不能用作 variant 名，请换一个名字。"


def _invalid_default(sentence: str) -> str:
    """默认指针读到的值不能用作 variant 名时的整句：`sentence` 是 variant 名校验给的那一句。"""
    return (f"后端的默认 worker variant 指针（SSM /{_PREFIX}backend/worker-default）读到的值不能用作 variant 名。{sentence}"
            "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。")


def _describe_failed(code: str) -> Raised:
    """描述 revision 的请求抛出的、错误码为 code 的 ClientError（`_client_error` 做出的那一种）。"""
    return Raised(ClientError, f"An error occurred ({code}) when calling the DescribeTaskDefinition operation: x")


# 前缀 t- 下 novaact 的 task-def family 按 ACTIVE 列举的请求参数
_ACTIVE_LISTING = {"familyPrefix": "t-novaact-worker", "status": "ACTIVE"}


@pytest.fixture(autouse=True)
def _fake_aws_creds(monkeypatch, _no_real_aws_credentials):
    """硬隔离：假凭证 + 固定 region，绝不误连真 AWS（同 core/tests/conftest.py 的套装）。排在共用的凭证隔离（去掉宿主的全部 `AWS_`
    环境变量）之后，假凭证不被它去掉。"""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture
def aws():
    """moto 下的 ssm / ecs / ecr 三个 client（本 ADR 解析路径要读的全部 AWS 面）。"""
    import boto3
    from moto import mock_aws

    with mock_aws():
        yield {
            "ssm": boto3.client("ssm", region_name="us-east-1"),
            "ecs": boto3.client("ecs", region_name="us-east-1"),
            "ecr": boto3.client("ecr", region_name="us-east-1"),
        }


def _register_revision(ecs, engine: str) -> str:
    """注册一个 task-def revision（模拟 push-worker 第 6 步的产物），返回其 ARN。"""
    resp = ecs.register_task_definition(
        family=names.task_def_name(_PREFIX, engine),
        containerDefinitions=[{"name": names.container_name(engine),
                               "image": "repo@sha256:deadbeef", "memory": 512}],
    )
    return resp["taskDefinition"]["taskDefinitionArn"]


def _push_image(ecr, engine: str, tag: str) -> str:
    """在 moto ECR 里建仓库 + 推一个镜像，返回其 digest（模拟 push-worker 第 4 步取到的 manifest digest）。"""
    repo = names.ecr_repo_name(_PREFIX, engine)
    try:
        ecr.create_repository(repositoryName=repo)
    except ecr.exceptions.RepositoryAlreadyExistsException:
        pass
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"mediaType": "application/vnd.docker.container.image.v1+json",
                   "size": 7023, "digest": "sha256:" + "a" * 64},
        "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip",
                    "size": 32654, "digest": "sha256:" + tag.encode().hex().ljust(64, "b")[:64]}],
    }
    resp = ecr.put_image(repositoryName=repo, imageTag=tag, imageManifest=json.dumps(manifest))
    return resp["image"]["imageId"]["imageDigest"]


def _capabilities(engine: str) -> dict:
    return {"engine": engine, "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "session_warmup": True}


def _record(engine: str, *, revision_arn: str, digest: str) -> dict:
    """推送写出的六个键的记录。"""
    return {"template_arn": f"arn:aws:ecs:us-east-1:1:task-definition/tpl-{engine}:1", "revision_arn": revision_arn,
            "digest": digest, "pushed_at": "2026-09-08T00:00:00Z", "worker_protocol_version": 2,
            "capabilities": _capabilities(engine)}


def _seed(aws, *, variant: str, engines=("novaact",), set_default: bool = True) -> dict[str, dict]:
    """把一个 variant 完整落到 SSM + ECS + ECR（即 push-worker 走完八步后的稳态；ECR 里的 tag 即 variant 名）。返回各引擎的记录。"""
    out: dict[str, dict] = {}
    for engine in engines:
        digest = _push_image(aws["ecr"], engine, variant)
        revision_arn = _register_revision(aws["ecs"], engine)
        rec = _record(engine, revision_arn=revision_arn, digest=digest)
        aws["ssm"].put_parameter(
            Name=names.ssm_path(_PREFIX, names.worker_variant_key(engine, variant)),
            Value=json.dumps(rec), Type="String", Overwrite=True)
        out[engine] = rec
    if set_default:
        aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.WORKER_DEFAULT_KEY),
                                 Value=variant, Type="String", Overwrite=True)
    return out


def _resolution(engine: str, variant: str, rec: dict) -> compose.WorkerResolution:
    """推送写下的记录 rec 解析出的结果：revision、digest、协议版本、能力与推送时刻都取自这条记录。"""
    return compose.WorkerResolution(engine=engine, variant=variant, revision_arn=rec["revision_arn"], digest=rec["digest"],
                                    worker_protocol_version=rec["worker_protocol_version"], capabilities=rec["capabilities"],
                                    pushed_at=rec["pushed_at"])


def _resolve(aws, **kw):
    kw.setdefault("prefix", _PREFIX)
    kw.setdefault("region", _REGION)
    kw.setdefault("variant", None)
    kw.setdefault("engines", ["novaact"])
    return compose.resolve_worker_variant(ssm=aws["ssm"], ecs=aws["ecs"], ecr=aws["ecr"], **kw)


# ---- 正常路径 ----
def test_variant_none_uses_default_pointer(aws):
    """不给 variant → 取部署级默认指针（ADR 0038「默认指针」）；解析结果带 digest 供打印。"""
    recs = _seed(aws, variant="base")
    assert _resolve(aws) == {"novaact": _resolution("novaact", "base", recs["novaact"])}


def test_resolution_carries_the_protocol_version_capabilities_and_push_time_of_the_record(aws):
    """解析结果带出同一次读到的记录里的协议版本、能力（原样，含不认识的键）与推送时刻（ADR 0038「运行时与 preflight」节协议版本与
    能力两项：提交与 doctor 拿它们比与核）；记录里不认识的键不影响解析。"""
    recs = _seed(aws, variant="base")
    rec = {**recs["novaact"], "worker_protocol_version": 9, "capabilities": {**_capabilities("novaact"), "later": [1]},
           "pushed_at": "2026-10-01T08:00:00+00:00", "written_by_a_later_release": True}
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.worker_variant_key("novaact", "base")),
                             Value=json.dumps(rec), Type="String", Overwrite=True)
    assert _resolve(aws) == {"novaact": compose.WorkerResolution(
        engine="novaact", variant="base", revision_arn=recs["novaact"]["revision_arn"], digest=recs["novaact"]["digest"],
        worker_protocol_version=9, capabilities={**_capabilities("novaact"), "later": [1]}, pushed_at="2026-10-01T08:00:00+00:00")}


_ABSENT = object()   # 记录里没有 pushed_at 这个键


@pytest.mark.parametrize("pushed_at", [_ABSENT, None, 5, ["x"]], ids=["absent", "null", "number", "array"])
def test_a_push_time_that_is_not_a_string_is_carried_as_none(aws, pushed_at):
    """推送时刻只用于说明：没有这个键或不是字符串时解析照常、带出 None，不使记录读不懂，其余五个键齐全的记录照常解析到它登记的
    revision；协议版本不同时的说明因此写没有记下推送时刻。"""
    from gherkai_runtime import data_versions

    recs = _seed(aws, variant="base")
    rec = {k: v for k, v in recs["novaact"].items() if k != "pushed_at"}
    if pushed_at is not _ABSENT:
        rec["pushed_at"] = pushed_at
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.worker_variant_key("novaact", "base")),
                             Value=json.dumps(rec), Type="String", Overwrite=True)
    r = _resolve(aws)["novaact"]
    assert r == compose.WorkerResolution(
        engine="novaact", variant="base", revision_arn=recs["novaact"]["revision_arn"], digest=recs["novaact"]["digest"],
        worker_protocol_version=2, capabilities=_capabilities("novaact"), pushed_at=None)
    assert data_versions.variant_image_mismatch(r, backend=3) == (
        "变体 base 在 novaact 上的镜像的 worker 协议版本是 2，后端记下的是 3（没有记下这个镜像的推送时刻）")


def test_explicit_variant_ignores_default_pointer(aws):
    """显式 `--worker-variant` 走该 variant，与默认指针无关（默认指针只是缺省值）。"""
    _seed(aws, variant="base")
    recs = _seed(aws, variant="login", set_default=False)  # 默认仍是 base
    assert _resolve(aws, variant="login") == {"novaact": _resolution("novaact", "login", recs["novaact"])}


def test_multi_engine_resolves_each(aws):
    """一个 run 一个 variant 名、跨引擎同名（ADR 0038）——按本 run 用到的引擎逐个解析。"""
    recs = _seed(aws, variant="base", engines=("novaact", "midscene"))
    assert _resolve(aws, engines=["novaact", "midscene"]) == {
        "novaact": _resolution("novaact", "base", recs["novaact"]), "midscene": _resolution("midscene", "base", recs["midscene"])}


def test_unused_engine_not_probed(aws):
    """只探本 run 用到的引擎（对齐既有 task-def preflight 判据）——另一引擎没镜像也不拦。"""
    recs = _seed(aws, variant="base", engines=("novaact",))  # midscene 完全没推过
    assert _resolve(aws, engines=["novaact"]) == {"novaact": _resolution("novaact", "base", recs["novaact"])}


# ---- miss 分支：任一环缺 → 抛，**绝不回落** ----
def test_missing_default_pointer_hints_deploy(aws):
    """默认指针不存在（部署没走过 worker 镜像初始化）→ 提示运行 `gherkai deploy`，不猜 `base`。"""
    _seed(aws, variant="base", set_default=False)
    got = outcome(_resolve, aws)
    # 请部署方执行的部署命令带部署 provider 名与调用方解析出的前缀与 region（ADR 0041 决策六「照抄的部署命令」一条）；
    # 还没轮到任何引擎，异常的 variant 与 engine 都是 None
    assert (got, got.error.variant, got.error.engine) == (Raised(compose.WorkerVariantError, (
        f"后端没有 worker 默认 variant 指针（SSM /{_PREFIX}backend/worker-default）——这个部署还没走过 worker 镜像交付的初始化。"
        f"请部署方运行一次 `gherkai deploy --provider aws --prefix {_PREFIX} --region {_REGION} …`（会把基础镜像同步成 `base` 并把"
        f"默认指针初始化为它），或提交时用 `--worker-variant <名>` 显式指定。")), None, None)


def test_missing_default_pointer_hint_carries_the_resolved_profile(aws):
    """调用方解析出了 profile 时，默认指针缺失与变体缺失两句里的部署命令都带上它；以连字符开头的写成 `--profile=值`（ADR 0041
    决策六「照抄的部署命令」一条：解析出了就带）。"""
    _seed(aws, variant="base", set_default=False)
    assert outcome(_resolve, aws, profile="-ops") == Raised(compose.WorkerVariantError, (
        f"后端没有 worker 默认 variant 指针（SSM /{_PREFIX}backend/worker-default）——这个部署还没走过 worker 镜像交付的初始化。"
        f"请部署方运行一次 `gherkai deploy --provider aws --prefix {_PREFIX} --region {_REGION} --profile=-ops …`（会把基础镜像同步成"
        f" `base` 并把默认指针初始化为它），或提交时用 `--worker-variant <名>` 显式指定。"))
    assert outcome(_resolve, aws, variant="login", profile="-ops") == Raised(
        compose.WorkerVariantError, _miss("novaact", "login", " --profile=-ops"))


def test_missing_record_states_the_unregistered_variant_and_two_ways_out(aws):
    """SSM 无该（引擎，variant）的对应关系记录 → 陈述没有读到有效登记、点名参数路径，给推送与改用另一个已推送的变体两条
    出路（不点名 `base`，不加数据版本不合的固定话），**不回落默认 variant**。"""
    _seed(aws, variant="base")  # 默认 base 存在
    got = outcome(_resolve, aws, variant="login")  # login 没推过
    assert (got, got.error.engine, got.error.variant) == (
        Raised(compose.WorkerVariantError, _miss("novaact", "login")), "novaact", "login")


def test_resolution_reads_the_record_keyed_by_engine_and_variant_only(aws):
    """记录键只由（引擎，variant）构成、不带发行版本：别的键下的同名记录（如 1.5 之前按发行版本命名的旧根）不被读取。"""
    recs = _seed(aws, variant="login", set_default=False)
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, "worker-image/novaact/1.4.9-base"),
                             Value=json.dumps(recs["novaact"]), Type="String", Overwrite=True)
    assert _resolve(aws, variant="login") == {"novaact": _resolution("novaact", "login", recs["novaact"])}
    assert outcome(_resolve, aws, variant="base") == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


def test_inactive_revision_is_a_miss(aws):
    """映射在、但 revision 已被清理注销（INACTIVE）→ miss（INACTIVE 不能再起新 task），不回落 family。"""
    recs = _seed(aws, variant="base")
    aws["ecs"].deregister_task_definition(taskDefinition=recs["novaact"]["revision_arn"])
    # 状态判支（Describe 仍成功、只是 status=INACTIVE）：同一句
    assert outcome(_resolve, aws) == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


class _DescribedAs:
    """包装一个 moto ecs client：`describe_task_definition` 返回 moto 的响应，只把其中修订的 `status` 换成给定的值，其余方法照常
    转发。moto 注销修订之后状态只有 INACTIVE，得不到别的非 ACTIVE 状态。"""

    def __init__(self, inner, status: str):
        self._inner, self._status = inner, status

    def describe_task_definition(self, **kw):
        resp = self._inner.describe_task_definition(**kw)
        return {**resp, "taskDefinition": {**resp["taskDefinition"], "status": self._status}}

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_revision_in_a_non_active_state_is_a_miss(aws):
    """修订描述得到、状态不是 ACTIVE 也不是 INACTIVE（真实账户上发起删除之后观察到 DELETE_IN_PROGRESS，ADR 0038 实测项 11）：
    同样是缺失、同一句说明，不接纳提交。"""
    _seed(aws, variant="base")
    assert outcome(compose.resolve_worker_variant, prefix=_PREFIX, region=_REGION, variant=None, engines=["novaact"],
                   ssm=aws["ssm"], ecs=_DescribedAs(aws["ecs"], "DELETE_IN_PROGRESS"), ecr=aws["ecr"]) == Raised(
        compose.WorkerVariantError, _miss("novaact", "base"))


def test_digest_not_in_ecr_is_a_miss(aws):
    """映射与 revision 都在、但 ECR 里按 digest 找不到镜像 → miss。

    不拦的后果：RunTask 会拖到 Fargate 启动期才 `manifest unknown`（正是 preflight 存在的理由）。
    """
    revision_arn = _register_revision(aws["ecs"], "novaact")
    aws["ecr"].create_repository(repositoryName=names.ecr_repo_name(_PREFIX, "novaact"))
    rec = _record("novaact", revision_arn=revision_arn, digest="sha256:" + "0" * 64)
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.worker_variant_key("novaact", "base")),
                             Value=json.dumps(rec), Type="String", Overwrite=True)
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.WORKER_DEFAULT_KEY),
                             Value="base", Type="String", Overwrite=True)
    assert outcome(_resolve, aws) == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


def test_deleted_revision_is_a_miss(aws):
    """映射里的 revision 根本不可 Describe（本引擎 family 里从未注册过的编号；真实 ECS 对从未注册过的 revision 返回 ClientException，
    ADR 0038 实测项 11）→ miss。"""
    recs = _seed(aws, variant="base")
    family = names.task_def_name(_PREFIX, "novaact")
    rec = dict(recs["novaact"], revision_arn=f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:99")
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.worker_variant_key("novaact", "base")),
                             Value=json.dumps(rec), Type="String", Overwrite=True)
    assert outcome(_resolve, aws) == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


def test_missing_ecr_repository_is_a_miss(aws):
    """ECR 仓库整个不在（RepositoryNotFoundException）也是「找不到镜像」这一种 miss，重推同名 variant 即恢复。"""
    _seed(aws, variant="base")
    aws["ecr"].delete_repository(repositoryName=names.ecr_repo_name(_PREFIX, "novaact"), force=True)
    assert outcome(_resolve, aws) == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


class _NoImageDetails:
    """包一个 moto ecr client：`describe_images` 不抛错、返回空的 `imageDetails`，其余方法照常转发。moto 按不存在的 digest
    查询时抛 `ImageNotFoundException`，走不到这一种缺失。"""

    def __init__(self, inner):
        self._inner = inner

    def describe_images(self, **_kw):
        return {"imageDetails": []}

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_empty_image_details_is_a_miss(aws):
    """ECR 按 digest 查询没有报错、但 `imageDetails` 为空 → 同样是「找不到镜像」这一种 miss、同一句说明，不接纳提交。"""
    _seed(aws, variant="base")
    assert outcome(compose.resolve_worker_variant, prefix=_PREFIX, region=_REGION, variant=None, engines=["novaact"],
                   ssm=aws["ssm"], ecs=aws["ecs"], ecr=_NoImageDetails(aws["ecr"])) == Raised(
        compose.WorkerVariantError, _miss("novaact", "base"))


class _Failing:
    """包一个 moto client，让指定方法抛给定异常（模拟提交者缺只读权限、限流或网络故障），其余方法照常转发。"""

    def __init__(self, inner, method: str, exc: Exception):
        self._inner, self._method, self._exc = inner, method, exc

    def __getattr__(self, name):
        if name == self._method:
            def _raise(**_kw):
                raise self._exc
            return _raise
        return getattr(self._inner, name)


def _client_error(code: str, op: str):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, op)


@pytest.mark.parametrize("client, method, op", [
    ("ecs", "describe_task_definition", "DescribeTaskDefinition"),
    ("ecr", "describe_images", "DescribeImages"),
])
@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException"])
def test_access_errors_are_not_misses(aws, client, method, op, code):
    """权限不足 / 限流不是「资源不在」：原样抛 ClientError，由入口按凭证 / region / 权限诊断。

    翻成 WorkerVariantError 会附上「请部署方推送该 variant」的指引，把缺只读权限的提交者引去重推镜像、原地绕圈。
    """
    _seed(aws, variant="base")
    clients = {**aws, client: _Failing(aws[client], method, _client_error(code, op))}
    got = outcome(compose.resolve_worker_variant, prefix=_PREFIX, region=_REGION, variant=None, engines=["novaact"], **clients)
    # 入口前端靠 is_botocore_error 归到「凭证 / region / 权限」分支
    assert (got, compose.is_botocore_error(got.error)) == (
        Raised(ClientError, f"An error occurred ({code}) when calling the {op} operation: x"), True)


def test_network_error_on_ecr_is_not_a_miss(aws):
    """连不上端点（BotoCoreError，无错误码）同样原样抛。"""
    _seed(aws, variant="base")
    clients = {**aws, "ecr": _Failing(aws["ecr"], "describe_images",
                                      EndpointConnectionError(endpoint_url="https://api.ecr.us-east-1.amazonaws.com"))}
    assert outcome(compose.resolve_worker_variant, prefix=_PREFIX, region=_REGION, variant=None, engines=["novaact"],
                   **clients) == Raised(EndpointConnectionError,
                                        'Could not connect to the endpoint URL: "https://api.ecr.us-east-1.amazonaws.com"')


class _FailingEcs:
    """moto 的 ecs client：描述一律抛 `describe_error`；`list_error` 非 None 时列举也抛它，否则列举照常转发。
    `requests` 按先后记下每次描述与列举请求（操作名与参数，请求发出即记，不论成败）。"""

    def __init__(self, inner, *, describe_error: Exception, list_error: Exception | None = None):
        self._inner, self._describe_error, self._list_error = inner, describe_error, list_error
        self.requests: list[tuple[str, dict]] = []

    def describe_task_definition(self, **kw):
        self.requests.append(("DescribeTaskDefinition", kw))
        raise self._describe_error

    def list_task_definitions(self, **kw):
        self.requests.append(("ListTaskDefinitions", kw))
        if self._list_error is not None:
            raise self._list_error
        return self._inner.list_task_definitions(**kw)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _resolve_with_ecs(aws, ecs):
    return compose.resolve_worker_variant(prefix=_PREFIX, region=_REGION, variant=None, engines=["novaact"],
                                          ssm=aws["ssm"], ecs=ecs, ecr=aws["ecr"])


# `_seed` 落下的 novaact 记录所指的那一个 revision（moto 的账号、us-east-1，family 的第一个 revision）的描述请求与它之后的 ACTIVE 列举请求
_DESCRIBE_SEEDED = ("DescribeTaskDefinition",
                    {"taskDefinition": "arn:aws:ecs:us-east-1:123456789012:task-definition/t-novaact-worker:1"})
_LIST_ACTIVE = ("ListTaskDefinitions", _ACTIVE_LISTING)


def _describe_error(kind: str) -> Exception:
    """描述请求的几类错误：三种带错误码的 `ClientError`，与一个连不上端点的 `BotoCoreError`（没有错误码）。"""
    if kind == "network":
        return EndpointConnectionError(endpoint_url="https://ecs.us-east-1.amazonaws.com")
    return _client_error(kind, "DescribeTaskDefinition")


@pytest.mark.parametrize("kind", ["AccessDeniedException", "ThrottlingException", "ServerException", "network"])
def test_describe_errors_other_than_client_exception_are_raised_without_listing(aws, kind):
    """描述报访问被拒、限流、服务端错误或连不上端点：错误含义明确，原错误原样抛出，描述请求只发一次、不发列举请求。描述被拒时
    提交者看到的是缺描述权限，不会被随后一次列举的结果盖住（ADR 0038「缺失的判定口径」）。"""
    _seed(aws, variant="base")
    describe_error = _describe_error(kind)
    ecs = _FailingEcs(aws["ecs"], describe_error=describe_error)
    got = outcome(_resolve_with_ecs, aws, ecs)
    expected = (Raised(EndpointConnectionError, 'Could not connect to the endpoint URL: "https://ecs.us-east-1.amazonaws.com"')
                if kind == "network" else _describe_failed(kind))
    assert (got, got.error is describe_error, ecs.requests) == (expected, True, [_DESCRIBE_SEEDED])


def test_client_exception_on_a_revision_still_listed_as_active_is_not_a_miss(aws):
    """描述报 `ClientException`、而这个 revision 仍在 family 的 ACTIVE revision 里：这个码也可能表示权限等其它客户端
    错误，描述失败另有原因，列举核对之后原错误原样抛出，不翻成「请推送该 variant」的 miss（ADR 0038「缺失的判定口径」）。"""
    _seed(aws, variant="base")
    describe_error = _client_error("ClientException", "DescribeTaskDefinition")
    ecs = _FailingEcs(aws["ecs"], describe_error=describe_error)
    got = outcome(_resolve_with_ecs, aws, ecs)
    assert (got, got.error is describe_error, ecs.requests) == (
        _describe_failed("ClientException"), True, [_DESCRIBE_SEEDED, _LIST_ACTIVE])


def test_listing_failure_after_a_describe_client_exception_is_not_a_miss(aws):
    """描述报 `ClientException`、列举 ACTIVE revision 被拒：无从核对 revision 是否仍被列出，抛出列举的错误，不翻成 miss。"""
    _seed(aws, variant="base")
    list_error = _client_error("AccessDeniedException", "ListTaskDefinitions")
    ecs = _FailingEcs(aws["ecs"], describe_error=_client_error("ClientException", "DescribeTaskDefinition"),
                      list_error=list_error)
    got = outcome(_resolve_with_ecs, aws, ecs)
    assert (got, got.error is list_error, ecs.requests) == (
        Raised(ClientError, "An error occurred (AccessDeniedException) when calling the ListTaskDefinitions operation: x"), True,
        [_DESCRIBE_SEEDED, _LIST_ACTIVE])


def test_client_exception_on_a_revision_missing_from_the_active_list_is_a_miss(aws):
    """描述报 `ClientException`、列举成功而其中没有这个 revision（已注销，描述也读不到）：按未确认可用判为 miss，提示推送。"""
    recs = _seed(aws, variant="base")
    arn = recs["novaact"]["revision_arn"]
    aws["ecs"].deregister_task_definition(taskDefinition=arn)
    ecs = _FailingEcs(aws["ecs"], describe_error=_client_error("ClientException", "DescribeTaskDefinition"))
    assert (outcome(_resolve_with_ecs, aws, ecs), ecs.requests) == (
        Raised(compose.WorkerVariantError, _miss("novaact", "base")), [_DESCRIBE_SEEDED, _LIST_ACTIVE])


def test_revision_deleted_by_cleanup_is_a_miss(aws):
    """映射所指的 revision 已被注销并删除（清理回收之后的形态）：moto 下描述报 `ClientException`，本次 ACTIVE 列举
    未发现它 → miss，提示推送。真实账户的一次观察中，发起删除后仍能描述该 revision、返回状态为 `DELETE_IN_PROGRESS`，那时
    由状态判为不可用；这条用例守的是描述报 `ClientException` 之后的列举这一支（ADR 0038 实测项 11）。"""
    recs = _seed(aws, variant="base")
    arn = recs["novaact"]["revision_arn"]
    aws["ecs"].deregister_task_definition(taskDefinition=arn)
    aws["ecs"].delete_task_definitions(taskDefinitions=[arn])
    assert outcome(_resolve, aws) == Raised(compose.WorkerVariantError, _miss("novaact", "base"))


class _PagedListing:
    """描述一律报 `ClientException`；列举按 `pages` 分页返回（最后一页不带 `nextToken`）。`requests` 按先后记下每次描述与列举请求
    （操作名与参数）。"""

    def __init__(self, pages: list[list[str]]):
        self._pages = pages
        self.requests: list[tuple[str, dict]] = []

    def describe_task_definition(self, **kw):
        self.requests.append(("DescribeTaskDefinition", kw))
        raise _client_error("ClientException", "DescribeTaskDefinition")

    def list_task_definitions(self, **kw):
        self.requests.append(("ListTaskDefinitions", kw))
        index = int(kw.get("nextToken") or 0)
        resp = {"taskDefinitionArns": self._pages[index]}
        if index + 1 < len(self._pages):
            resp["nextToken"] = str(index + 1)
        return resp


_FAMILY_ARN = "arn:aws:ecs:us-east-1:123456789012:task-definition/gherkai-novaact-worker"


def test_listing_is_read_past_the_first_page_before_a_revision_counts_as_unlisted():
    """列举分页时读完全部页才下结论：这个 revision 在第二页里即原错误抛出，不当成未列出；各页都没有才返回 None。
    同前缀的另一个 family 的 revision 不算（按完整 ARN 比较）。"""
    target = f"{_FAMILY_ARN}:7"
    # 描述一次，之后两页的列举请求：第一页不带 nextToken，第二页带第一页给出的那个
    two_pages = [("DescribeTaskDefinition", {"taskDefinition": target}),
                 ("ListTaskDefinitions", {"familyPrefix": "gherkai-novaact-worker", "status": "ACTIVE"}),
                 ("ListTaskDefinitions", {"familyPrefix": "gherkai-novaact-worker", "status": "ACTIVE", "nextToken": "1"})]
    ecs = _PagedListing([[f"{_FAMILY_ARN}-x:7", f"{_FAMILY_ARN}:5"], [target]])
    assert (outcome(compose.describe_revision_or_none_if_unlisted, ecs, target), ecs.requests) == (
        _describe_failed("ClientException"), two_pages)

    ecs = _PagedListing([[f"{_FAMILY_ARN}-x:7", f"{_FAMILY_ARN}:5"], [f"{_FAMILY_ARN}:6"]])
    assert (compose.describe_revision_or_none_if_unlisted(ecs, target), ecs.requests) == (None, two_pages)


@pytest.mark.parametrize("arn", [
    "not-an-arn:task-definition/f:7",
    "arn:aws:ecs:us-east-1:123456789012:task-definition/f",
    "arn:aws:ecs::123456789012:task-definition/f:7",
    "arn:aws:s3:us-east-1:123456789012:task-definition/f:7",
    "x" + _FAMILY_ARN + ":7",
])
def test_malformed_revision_arn_is_not_listed_and_the_describe_error_is_raised(arn):
    """映射里的 revision ARN 不是完整的任务定义 revision ARN（如被手工改坏，只有后缀像）：描述报 `ClientException` 时不列举，
    原错误原样抛出，不返回 None。"""
    ecs = _PagedListing([[]])
    assert (outcome(compose.describe_revision_or_none_if_unlisted, ecs, arn), ecs.requests) == (
        _describe_failed("ClientException"), [("DescribeTaskDefinition", {"taskDefinition": arn})])


@pytest.mark.parametrize(("arn", "family"), [
    ("arn:aws-cn:ecs:cn-north-1:123456789012:task-definition/gherkai-novaact-worker:3", "gherkai-novaact-worker"),
    ("arn:aws-us-gov:ecs:us-gov-west-1:123456789012:task-definition/Team_a-b_worker:12", "Team_a-b_worker"),
])
def test_well_formed_revision_arn_in_other_partitions_is_listed(arn, family):
    """其它分区（`aws-cn`、`aws-us-gov`）与 family 名里带连字符、下划线的完整 ARN 照常列举核对：按它的 family 列 ACTIVE
    revision，未列出返回 None，仍被列出时原错误抛出。"""
    requests = [("DescribeTaskDefinition", {"taskDefinition": arn}),
                ("ListTaskDefinitions", {"familyPrefix": family, "status": "ACTIVE"})]
    ecs = _PagedListing([[]])
    assert (compose.describe_revision_or_none_if_unlisted(ecs, arn), ecs.requests) == (None, requests)

    ecs = _PagedListing([[arn]])
    assert (outcome(compose.describe_revision_or_none_if_unlisted, ecs, arn), ecs.requests) == (
        _describe_failed("ClientException"), requests)


def test_one_engine_missing_fails_whole_resolution(aws):
    """一个 run 一个 variant 名、某引擎缺该 variant 即严格失败（ADR 0038）——不给「另一引擎凑合运行」的静默路径。"""
    _seed(aws, variant="base", engines=("novaact",))
    got = outcome(_resolve, aws, engines=["novaact", "midscene"])
    assert (got, got.error.engine) == (Raised(compose.WorkerVariantError, _miss("midscene", "base")), "midscene")


class _NoCalls:
    """一调用即失败的句柄：读不懂的记录不交给 ECS 与 ECR 的请求。"""

    def __getattr__(self, name):
        raise AssertionError(f"读不懂的记录不该走到 {name}")


def _unreadable(kind: str, rec: dict) -> str:
    """在一条读得懂的记录上做出读不懂的那一种，返回参数的原值（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）。"""
    family = names.task_def_name(_PREFIX, "novaact")
    full = f"arn:aws:ecs:us-east-1:123456789012:task-definition/{family}:1"
    raw = {"not_json": "{不是 JSON", "array": json.dumps([rec]), "deep": "[" * 100000}.get(kind)
    if raw is not None:
        return raw
    if kind in _NON_STANDARD_TEXT:
        return json.dumps(rec)[:-1] + _NON_STANDARD_TEXT[kind] + "}"
    rec = dict(rec)
    if kind == "template_null":
        return json.dumps({**rec, "template_arn": None})
    key, value = {
        "no_protocol": ("worker_protocol_version", None), "protocol_zero": ("worker_protocol_version", 0),
        "protocol_true": ("worker_protocol_version", True), "protocol_string": ("worker_protocol_version", "2"),
        "protocol_float": ("worker_protocol_version", 2.0),
        "no_capabilities": ("capabilities", None), "capabilities_array": ("capabilities", []),
        "capabilities_string": ("capabilities", "{}"),
        "revision_family_and_number": ("revision_arn", f"{family}:1"), "revision_family_only": ("revision_arn", family),
        "revision_of_another_engine": ("revision_arn", full.replace("novaact", "midscene")),
        "revision_without_number": ("revision_arn", full.rpartition(":")[0]),
        "revision_list": ("revision_arn", [full]), "revision_empty": ("revision_arn", ""),
        "digest_number": ("digest", 5), "digest_empty": ("digest", ""), "no_digest": ("digest", None),
        "no_template": ("template_arn", None), "template_empty": ("template_arn", ""),
    }[kind]
    if value is None:
        del rec[key]
    else:
        rec[key] = value
    return json.dumps(rec)


# 记录的文本按标准 JSON 读不成的几种（与能力标注同一种读法，ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）：在一条读得懂的
# 记录的 JSON 文本上，末尾的 `}` 之前接上的那一段
_NON_STANDARD_TEXT = {
    "nan_in_an_unknown_key": ', "later": NaN', "infinity_nested": ', "later": [1, {"k": Infinity}]',
    "negative_infinity": ', "later": -Infinity', "nan_overridden_by_a_later_key": ', "later": NaN, "later": 1',
    "overflowing_number": ', "later": 1e400', "lone_surrogate_in_a_value": ', "later": "\\ud800"',
    "lone_surrogate_in_a_key": ', "\\udc00": 1',
}

UNREADABLE = ("not_json", "array", "deep", "no_protocol", "protocol_zero", "protocol_true", "protocol_string", "protocol_float",
              "no_capabilities", "capabilities_array", "capabilities_string", "revision_family_and_number",
              "revision_family_only", "revision_of_another_engine", "revision_without_number", "revision_list",
              "revision_empty", "digest_number", "digest_empty", "no_digest", "no_template", "template_empty", "template_null",
              *_NON_STANDARD_TEXT)


@pytest.mark.parametrize("kind", UNREADABLE)
def test_an_unreadable_record_is_the_same_miss_as_a_missing_one(aws, kind):
    """记录读不懂（不是 JSON 对象；`revision_arn` 不是本引擎 family 的完整 revision ARN——只写 `<family>:<编号>` 或裸的 family 名的，
    交给 ECS 会被解析成那个编号或最新的 ACTIVE revision；`digest` 不是非空字符串；`template_arn` 缺席、为空或为 null；协议版本缺席或
    不是正整数；能力缺席或不是对象；文本按标准 JSON 读不成：任何位置有 NaN 一类字面量、超出双精度浮点数范围的数字或不成对的代理项）：
    提交时按这个引擎没有可用的镜像处理，与记录缺失同一句说明（ADR 0038「运行时与 preflight」节存在性一项）；读不懂的值不交给 ECS 与
    ECR 的请求。"""
    recs = _seed(aws, variant="base")
    path = names.ssm_path(_PREFIX, names.worker_variant_key("novaact", "base"))
    aws["ssm"].put_parameter(Name=path, Value=_unreadable(kind, recs["novaact"]), Type="String", Overwrite=True)
    got = outcome(compose.resolve_worker_variant, prefix=_PREFIX, region=_REGION, variant="base", engines=["novaact"],
                  ssm=aws["ssm"], ecs=_NoCalls(), ecr=_NoCalls())
    assert (got, got.error.engine, got.error.variant) == (
        Raised(compose.WorkerVariantError, _miss("novaact", "base")), "novaact", "base")


def test_the_shared_criterion_reads_a_record_as_written(aws):
    """读得懂的记录：`parse_worker_variant_record` 给出各字段，`data` 是整个对象（含不认识的键，重派生在它上面改写）。"""
    rec = _record("novaact", revision_arn=f"arn:aws:ecs:us-east-1:1:task-definition/{names.task_def_name(_PREFIX, 'novaact')}:3",
                  digest="sha256:" + "1" * 64)
    rec["later"] = {"k": 1}
    got = compose.parse_worker_variant_record(json.dumps(rec), prefix=_PREFIX, engine="novaact")
    assert got == compose.WorkerVariantRecord(data=rec, template_arn=rec["template_arn"], revision_arn=rec["revision_arn"],
                                              digest=rec["digest"], pushed_at=rec["pushed_at"], worker_protocol_version=2,
                                              capabilities=rec["capabilities"])
    assert compose.parse_worker_variant_record(json.dumps(rec), prefix=_PREFIX, engine="midscene") is None


class _NoReads:
    """一读即失败的句柄：非法 variant 名要在读任何 AWS 之前拦下。"""

    def __getattr__(self, name):
        raise AssertionError(f"非法 variant 名不该走到 AWS 读（{name}）")


@pytest.mark.parametrize("bad", ["bad/name", "latest", "v" * 129])
def test_invalid_variant_name_is_rejected_by_the_shared_check_before_any_read(bad):
    """显式给的非法 variant 名在 `names.validate_variant` 这一处抛 ValueError（与推送方同一处校验），不拼进记录键、不读 AWS。"""
    assert outcome(compose.resolve_worker_variant, prefix=_PREFIX, variant=bad, engines=["novaact"],
                   ssm=_NoReads(), ecs=_NoReads(), ecr=_NoReads()) == Raised(
        ValueError, _RESERVED_NAME if bad == "latest" else _invalid_name(bad))


def test_invalid_default_pointer_is_rejected_by_the_shared_check(aws):
    """默认指针本身是个非法名（部署侧手工写坏）：同一处校验抛 ValueError，不拿它拼记录键。"""
    _seed(aws, variant="base")
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.WORKER_DEFAULT_KEY),
                             Value="latest", Type="String", Overwrite=True)
    got = outcome(_resolve, aws)
    assert (got, isinstance(got.error, ValueError)) == (Raised(compose.WorkerDefaultInvalid, _invalid_default(_RESERVED_NAME)), True)


@pytest.mark.parametrize("value", ["login\n", " login ", "   "])
def test_default_pointer_is_validated_as_read_without_stripping(aws, value):
    """默认指针读到的原值整串交给同一处校验：`login` 已登记有效镜像，带首尾空白或只含空白的指针仍抛 ValueError，不解析成
    `login`（只含空白的也不当作指针缺失）。"""
    _seed(aws, variant="login")
    aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.WORKER_DEFAULT_KEY),
                             Value=value, Type="String", Overwrite=True)
    got = outcome(_resolve, aws)
    assert (got, isinstance(got.error, ValueError)) == (
        Raised(compose.WorkerDefaultInvalid, _invalid_default(_invalid_name(value))), True)


def test_explicit_invalid_variant_is_rejected_before_any_client_is_built(monkeypatch):
    """显式给的非法名是不读 AWS 的入参校验：没有注入句柄时，在建任何 AWS client 之前拒绝（不先报 profile 或区域的问题）。"""
    built: list[str] = []

    def no_client(kind):
        def make(*, region, profile):
            built.append(kind)
            raise AssertionError(f"非法 variant 名不该走到建 {kind} client")
        return make

    for kind in ("ssm", "ecs", "ecr"):
        monkeypatch.setattr(compose, f"_make_{kind}_client", no_client(kind))
    assert (outcome(compose.resolve_worker_variant, prefix=_PREFIX, variant="bad/name", engines=["novaact"]), built) == (
        Raised(ValueError, _invalid_name("bad/name")), [])


def test_read_worker_default_missing_is_none_and_a_value_is_returned_as_read(aws):
    """默认指针缺失 → None（不抛）：调用方各自决定怎么报（解析函数抛带指引的错、日志只是点名）。读到的值原样返回、不去空白，
    只有参数不存在才是缺失。"""
    assert compose.read_worker_default(prefix=_PREFIX, ssm=aws["ssm"]) is None
    for value in ("  login  ", "   "):
        aws["ssm"].put_parameter(Name=names.ssm_path(_PREFIX, names.WORKER_DEFAULT_KEY),
                                 Value=value, Type="String", Overwrite=True)
        assert compose.read_worker_default(prefix=_PREFIX, ssm=aws["ssm"]) == value


# ---- build_fargate_engines：映射外的引擎装空占位项、一用即抛（不 KeyError、不回落 family）----
def test_engine_absent_from_mapping_gets_throwing_placeholder(monkeypatch):
    import gherkai_core.adapters.fargate_engine as fe

    monkeypatch.setattr(fe, "FargateEngine", lambda **kw: ("fake", kw["task_definition"]))
    engines = compose.build_fargate_engines(
        run_id="r1", cluster="c", events_table="ev", bucket="b", report_dir="runs",
        network_config={"subnets": ["s"]},
        worker_task_defs={"novaact": "arn:aws:ecs:us-east-1:1:task-definition/t-novaact-worker:7"},
        ecs=object(), s3=object(),
    )
    assert engines["novaact"] == ("fake", "arn:aws:ecs:us-east-1:1:task-definition/t-novaact-worker:7")
    # 没解析的引擎恒在册（resolver 语义不变），但真去起它才抛——且抛的是带指引的结构化异常
    for call in (lambda: engines["midscene"].start_scope(object()),
                 lambda: engines["midscene"].run_scope(object())):
        with pytest.raises(compose.WorkerVariantError) as e:
            call()
        assert "midscene" in str(e.value)


def test_worker_task_defs_is_required():
    """漏传 worker_task_defs → TypeError（不静默缺省成 family 名，ADR 0038 不变量做成硬约束）。"""
    assert outcome(compose.build_fargate_engines, run_id="r1", cluster="c", events_table="ev", bucket="b",
                   report_dir="runs", network_config={"subnets": ["s"]}, ecs=object(), s3=object()) == Raised(
        TypeError, "build_fargate_engines() missing 1 required keyword-only argument: 'worker_task_defs'")


def test_never_falls_back_to_healthy_default_when_requested_variant_broken(aws):
    """请求的 variant 坏了而默认 variant 健在 → **仍然抛**（ADR 0038 被拒方案「variant 缺失时静默回落默认」）。

    这是「不回落」这条最容易被实现悄悄破掉的形状：手边正好有一个可运行的默认 variant，回落一下 run 就绿了——
    但那等于替使用方换了 step 集，判定结果不再是他声明的那套。
    """
    _seed(aws, variant="base")  # 默认 base 完整健康
    recs = _seed(aws, variant="login", set_default=False)
    aws["ecs"].deregister_task_definition(taskDefinition=recs["novaact"]["revision_arn"])  # 弄坏 login
    got = outcome(_resolve, aws, variant="login")
    # 报的是他要的那个，没偷偷换成 base
    assert (got, got.error.variant) == (Raised(compose.WorkerVariantError, _miss("novaact", "login")), "login")

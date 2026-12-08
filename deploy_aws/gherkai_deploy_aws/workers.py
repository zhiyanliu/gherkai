"""worker 镜像交付的云端半边（ADR 0038）：`push-worker` 八步 / `list-workers` / `gherkai deploy` 的四步 + 清理 pass，以及协议版本
要变的部署在 cdk 之前对基础镜像同步的前提核对（`base_image_precondition`）。

**归属**：全部云端写操作（推 ECR、注册 task-def revision、写 SSM 指针）都是**部署变更**，故住
`gherkai-deploy-aws`、不住 CLI 本体（ADR 0038「命令族」）。镜像**构建**不在这里、也不在任何 gherkai 命令里
（定制镜像的 Dockerfile 模板见 `docs/user-guide/cloud-backend.md`）——被拒方案「gherkai 拥有定制镜像的构建」。

## 概念一句话（细节见 ADR 0038「概念模型」）

一个 **variant** 就是一套具名确定性 step 集、也就是一个定制镜像，ECR 里的 tag 即 variant 名（不带发行版本）。每个
（引擎，variant）一条对应关系记录 `worker-variant/<engine>/<variant>`，指向一个 task-def **revision**（从 deploy 登记的
**模板** revision 复制、镜像栏换成 `repo@sha256:<digest>`）。run 起 task 时用的是 revision（不可变快照），故重推同名
variant 不会把运行中的 run 换掉镜像。

## 正确性支点（改这个文件前先读）

- **digest 只取自推送输出，标注从打好 tag 的目标引用读**：见 `container` 模块头两条事实；推送之前依次核存在、架构、两个镜像标注与
  记录大小，都在推送与任何 ECS 调用之前（`_push_one`）。
- **幂等靠每步先查再做**：`RegisterTaskDefinition` 不幂等，故以（模板 ARN、digest）二元组查重，且只在映射所指的
  revision 仍为 ACTIVE 时跳过注册；SSM 写是覆盖语义；ECR push 同 digest 天然无操作。中断在注册与写映射之间时，
  重新执行会再注册一个，不从 family 里复用未被映射的 revision（ADR 0038 被拒方案「孤儿复用」），上次注册的那个
  由清理 pass 在静默期之后回收。于是一个 revision 进入映射只有一条路：发起注册的那条命令把它写进自己那条映射。
- **`gherkai:retired-at` 表示 revision 从何时起不被任何映射引用，静默期一律从它起算**：替换映射的一步在写映射
  之后现读时钟打，清理 pass 给缺这个 tag 的孤儿补打；仍在映射里的由写映射一方与清理 pass 摘除（ADR 0038「不变量」
  清理 pass 条「候选与静默期起点」「打 tag 与写映射的交错」两段）。时刻一律经注入的时钟函数现读，不用命令开始时的时刻。
- **删 revision 前**：不在任何对应关系记录（`worker-variant/*`）里、tag 满 `RETIRE_QUIET_PERIOD`、runs 表索引就绪且引用快照里
  没有未到终态的 run 引用它，且注销之前的映射重读与最后核对都通过（`cleanup_pass`）。
  `DeregisterTaskDefinition` 让 revision 再也起不了新 task（且注销后最多 10 分钟才生效），detached run 逐 job
  起 task——删早了剩余 job 全起不来（ADR 0038 被拒方案「重派生/重推后立即删旧 revision」）。

## 退出码

`push-worker` / `list-workers` 的部署方可修的失败 → **2**（对齐 provider 既有前置口径）。
`gherkai deploy` 的四步失败 → **1** 且提示 stack 已生效、排除原因后可以重新执行 `gherkai deploy`（`_steps_unfinished`；ADR 0038
「四步的失败语义」：不预告重新执行的结果）——cdk 已经改了账户，压成 2 会让人以为什么都没发生。后三步开头重读数据版本、与本次比不上
时同样是 **1**，说明是这一句的例外：陈述两边的值与后三步都没有做，不给重新执行的提示（`run_deploy_steps`）。cdk 之前的基础镜像
前提核对不定退出码，只给出不成的那一项的说明，由 deploy 的 provider 以退出码 2 结束（这时账户没有改动）。
"""
from __future__ import annotations

import base64
from gherkai_runtime.textui import local_time_text, render_table  # 表格与人读时刻的渲染单点（ADR 0047）
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from gherkai_core.wire import UnreadableJsonValue, read_record_json
from gherkai_runtime import data_versions

from gherkai_deploy_aws import names
from gherkai_deploy_aws.container import TARGET_PLATFORM, ContainerError, LocalImageNotFound, PushDigestNotFound

EXIT_OK = 0
EXIT_FAILED = 1        # cdk 成功、四步失败（账户已被改动，见模块头「退出码」）
EXIT_PRECONDITION = 2  # 部署方可修的前置/校验失败

# 基础镜像同步进 ECR 的那份固定叫 `base`（ADR 0038「概念模型」），也是默认指针的初始值。
BASE_VARIANT = "base"
# 发布方 CI 发布的基础镜像（ADR 0037 决策 5；`<engine>` + `:<版本>`）。**运行时不直接拉它**——task-def 只指
# 使用方自己账号的 ECR（被拒方案「task-def 指向 GHCR 直接拉基础镜像」），这里只在 deploy 的基础镜像同步里 pull 一次。
GHCR_BASE_IMAGE = "ghcr.io/zhiyanliu/gherkai-worker-{engine}"

# 退休静默期（ADR 0038「清理 pass」）：覆盖「提交侧 preflight 刚解析成某 revision、definition 尚未落库」的窗口
# 与「注销后最多 10 分钟该限制才生效」的 AWS 延迟。宁可滞留（ACTIVE 但无人引用，无害）也不早删。
RETIRE_QUIET_PERIOD = timedelta(hours=1)

# `DescribeTaskDefinition` 回来的**只读字段**——`RegisterTaskDefinition` 不收它们（ADR 0038 步 6 逐字列出）。
# 其余字段（含 `runtimePlatform` / `cpu` / `memory` / 两个 role / 日志配置）**原样带走**：模板承载的正是
# 「只有部署后才存在或全局固定」的那些值。`deregisteredAt` 不在列——它只出现在 INACTIVE revision 上，而模板恒 ACTIVE。
_READ_ONLY_TASK_DEF_KEYS = (
    "taskDefinitionArn", "revision", "status", "requiresAttributes",
    "compatibilities", "registeredAt", "registeredBy",
)


class WorkerCommandError(Exception):
    """部署方可修的失败（`str(exc)` 即给人看的整句）。**退出码归调用方**：push-worker 给退出码 2、deploy 四步给退出码 1。"""


# ---------------------------------------------------------------------------
# boto3 句柄（惰性；`--help` 与纯逻辑测试不该为此拉 boto3）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Aws:
    """本模块用到的四个 client。**组合根注入**（测试直接塞 moto client），同 compose 的 `_make_*` 惯例。"""

    ssm: object
    ecs: object
    ecr: object
    ddb: object


def make_aws(*, region=None, profile=None) -> Aws:
    """建四个 client（同一 session/region/profile 解析链，与 provider 其余命令一致）。"""
    import boto3

    session = boto3.session.Session(profile_name=profile, region_name=region)
    return Aws(ssm=session.client("ssm"), ecs=session.client("ecs"),
               ecr=session.client("ecr"), ddb=session.client("dynamodb"))


def deploy_command(target, verb: str | None = None, rest: str | None = None, *, provider: str) -> str:
    """部署命令（`deploy`、`push-worker`、`list-workers`）在说明里给出的 `gherkai deploy` 一族命令。`--provider` 带 `provider`，即前端
    交给这个 provider 的 `args.provider`（选中它的 entry point 名，不是 `Provider.name`，ADR 0037 决策 6 的 provider 契约）；定位的
    一段带这条命令解析出的前缀、region 与 profile（`target` 是这条命令的 `compose.CloudTarget`；部署命令不读项目配置文件，profile
    取自命令行选项或环境变量，解析出了就带）。拼法在 `compose.deploy_command`（ADR 0041 决策六「照抄的部署命令」一条）。本模块与
    deploy 的 provider 给出的各条说明都经这里。"""
    from gherkai_runtime import compose

    return compose.deploy_command(verb, rest, provider=provider, prefix=target.prefix, region=target.region,
                                  profile=target.profile)


def _to_stderr(text: str) -> None:
    """诊断出口的缺省：写到标准错误，写的那一刻取 `sys.stderr`（ADR 0041 决策三「往终端写字的办法是一张名单」）。"""
    print(text, file=sys.stderr)


def _connect(*, region, profile, err) -> Aws | None:
    """建四个 client；失败（profile 名不存在 / 配不出 region / 缺凭证配置）→ 往诊断出口 `err` 打一句、返 None（调用点归退出码）。

    必须包住整个 `make_aws`、不是只包 client 调用：不存在的 profile 名在 `boto3.session.Session(...)` **构造期**
    就抛 `ProfileNotFound`，配不出 region 则要到 `session.client(...)` 解析 endpoint 时才抛 `NoRegionError`；
    留在入口 `try` 之外就成裸 traceback（同 `cli._guard_vpc_spec` 的口径：这类对部署方是「先修凭证」）。

    **本钩子不是唯一的一口**：更早一步——把 prefix/region/profile 解析成 target——也能抛同类异常（未给
    region 时解析会回落读 profile config），那一步归 `cli.Provider._resolve_target_or_report`，排在本钩子之前。
    """
    try:
        return make_aws(region=region, profile=profile)
    except Exception as exc:
        err(f"连不上 AWS：{exc}\n需要可用的凭证与 region（--region / AWS_REGION / --profile）。")
        return None


def _error_code(exc: Exception) -> str | None:
    """botocore `ClientError` 的 `Error.Code`（非 ClientError → None）。

    鸭子类型、**不 import botocore**：本模块不该为读一个错误码把 botocore 变成 import 期依赖
    （同 `cli._error_code` 的处理；三行的东西不值得跨模块借私名）。
    """
    resp = getattr(exc, "response", None)
    if not isinstance(resp, dict):
        return None
    return resp.get("Error", {}).get("Code")


# ---------------------------------------------------------------------------
# SSM 读写（三族参数的真源表见 ADR 0038「SSM 参数与命名真源」）
# ---------------------------------------------------------------------------

def _read_ssm(ssm, path: str) -> str | None:
    """读一个参数 → 读到的原值；`ParameterNotFound` → None（缺失是正常分叉，由调用点给专属提示）。

    值不去空白，也不把任何读到的值当作参数不存在：只有 `ParameterNotFound` 是不存在，读到什么由调用点按什么判（同提交侧读后端
    参数的 `gherkai_runtime.compose._ssm_get`）。"""
    try:
        resp = ssm.get_parameter(Name=path)
    except Exception as exc:
        if _error_code(exc) == "ParameterNotFound":
            return None
        raise
    return resp["Parameter"]["Value"]


def _put_ssm(ssm, path: str, value: str) -> None:
    """写一个 String 参数（覆盖语义——「最后写者赢」，孤儿由清理 pass 回收，ADR 0038 不变量）。

    整条换新：写下的是调用方给的整份值，不读原值。对应关系记录的重派生由调用方先读后写、自己带回不认识的键
    （ADR 0037 决策 7「写的一方」）。"""
    ssm.put_parameter(Name=path, Value=value, Type="String", Overwrite=True)


@dataclass(frozen=True)
class ImageMapping:
    """一条读得懂的对应关系记录 `worker-variant/<engine>/<variant>`：字段取自 runtime 一处的解析（`compose.parse_worker_variant_record`，
    读得懂的判据只在那里），加上从参数路径反推的 engine 与 variant。`data` 是读到的整个 JSON 对象（含不认识的键），重派生在它上面
    改写（`_rederived_record`）；`pushed_at` 不是字符串时为空串（只用于列出）。

    `engine` 是记录的身份位（从参数路径反推）；当前调用方都已自带 engine（`engine_mappings` 用它做过滤后才构造），
    故该字段暂无读点、**有意保留**。
    """

    engine: str
    variant: str
    template_arn: object
    revision_arn: str
    digest: str
    pushed_at: str
    worker_protocol_version: int
    capabilities: Mapping
    data: Mapping


def _mapping_path(prefix: str, engine: str, variant: str) -> str:
    return names.ssm_path(prefix, names.worker_variant_key(engine, variant))


def _record_json(record: Mapping) -> str:
    """对应关系记录写进 SSM 的字符串。写出与推送之前的大小核对（`_record_size_problem`）都经这里：两处用同一个序列化，算出的字符数
    就是将要写出的。"""
    return json.dumps(record, ensure_ascii=False)


def _ssm_chars(value: str) -> int:
    """SSM 给参数值计的字符数：按 UTF-16 的码元计，基本多文种平面之外的一个字符计两个（ADR 0038「push-worker 流程」步 2 的实测）。"""
    return len(value.encode("utf-16-le")) // 2


def _pushed_record(*, template_arn: str, revision_arn: str, digest: str, pushed_at: str, worker_protocol_version: int,
                   capabilities: Mapping) -> dict:
    """推送写出的整条记录，六个键（ADR 0038「push-worker 流程」步 7）：`worker_protocol_version` 与 `capabilities` 取自推送之前从目标
    引用读出的两个镜像标注，`capabilities` 是能力标注里那个对象的原样。推送换了镜像是整条换新，不带原记录里的任何键。"""
    return {"template_arn": template_arn, "revision_arn": revision_arn, "digest": digest, "pushed_at": pushed_at,
            "worker_protocol_version": worker_protocol_version, "capabilities": capabilities}


def _rederived_record(mapping: ImageMapping, *, template_arn: str, revision_arn: str) -> dict:
    """重派生改写的记录：在读到的原记录上只换 `template_arn` 与 `revision_arn`，`pushed_at`、`worker_protocol_version`、`capabilities`
    与不认识的键照原样保留（ADR 0038「gherkai deploy 的 worker 镜像四步」第 4 步：镜像一个字节不动，标注也不变）。"""
    return {**mapping.data, "template_arn": template_arn, "revision_arn": revision_arn}


def _parse_mapping(prefix: str, engine: str, variant: str, raw: str) -> ImageMapping | None:
    """参数的原值 → `ImageMapping`；读不懂 → None（**不抛**：一条坏参数不该让 list-workers 或清理 pass 全瘫）。

    读得懂的判据在 `compose.parse_worker_variant_record`（与提交时读记录同一处）。参数路径末段不是合法的 variant 名（不是推送写下的，
    如手工建的参数）同样读不懂：列出方与推送方经同一处校验（`names.validate_variant`），列不出、也不改写它。列出与重派生跳过读不懂
    的记录，推送按映射缺失处理、整条换新。"""
    from gherkai_runtime import compose

    try:
        names.validate_variant(variant)
    except ValueError:
        return None
    record = compose.parse_worker_variant_record(raw, prefix=prefix, engine=engine)
    if record is None:
        return None
    return ImageMapping(
        engine=engine, variant=variant, template_arn=record.template_arn, revision_arn=record.revision_arn,
        digest=record.digest, pushed_at=record.pushed_at or "", worker_protocol_version=record.worker_protocol_version,
        capabilities=record.capabilities, data=record.data,
    )


def read_mapping(ssm, *, prefix: str, engine: str, variant: str) -> ImageMapping | None:
    """点读一条对应关系记录（缺失或读不懂 → None）。"""
    raw = _read_ssm(ssm, _mapping_path(prefix, engine, variant))
    return _parse_mapping(prefix, engine, variant, raw) if raw is not None else None


def _iter_variant_params(ssm, prefix: str):
    """枚举 `worker-variant/` 根下的全部参数（**所有引擎、所有 variant，不论路径形态**）→ `(相对于根的键, value)`，
    键形如 `<engine>/<variant>`。

    `GetParametersByPath(Recursive=True)` 单页最多 10 条、**必须翻页**（ADR 0038「SSM 参数与命名真源」末句）；
    漏翻页的后果是清理 pass 把翻到第二页的 variant 判成孤儿、静默删掉别人在用的 revision。
    这里不按路径形态筛：清理对账要看根下的每一个参数（`_referenced_arns`），列出与重派生只取路径合（引擎，variant）形态的
    （`engine_mappings`），两者使用同一次枚举的结果。
    """
    root = names.ssm_path(prefix, names.WORKER_VARIANT_ROOT_KEY)
    token = None
    while True:
        kwargs = {"Path": root, "Recursive": True}
        if token:
            kwargs["NextToken"] = token
        resp = ssm.get_parameters_by_path(**kwargs)
        for param in resp.get("Parameters") or []:
            yield param["Name"][len(root):].strip("/"), param.get("Value") or ""
        token = resp.get("NextToken")
        if not token:
            return


def engine_mappings(params, *, prefix: str, engine: str) -> list[ImageMapping]:
    """某引擎的全部对应关系记录（按 variant 名排序；读不懂的按 `_parse_mapping` 的口径丢掉、不抛）。

    **接收一次枚举好的 `(键, value)` 序列**（`list(_iter_variant_params(ssm, prefix))`）、自己不枚举：枚举与
    筛选分开，是为让**一次** `_iter_variant_params`（要翻页、且跨全部引擎）供多个引擎的筛选与清理对账使用——逐引擎各走一遍
    全量枚举会把 `GetParametersByPath` 的翻页次数乘上引擎数。
    只取路径合 `<engine>/<variant>` 形态的：少一段时 variant 为空、多一段时 variant 带 `/`，都过不了 `_parse_mapping` 里的
    variant 名校验。
    """
    out: list[ImageMapping] = []
    for key, raw in params:
        eng, _, variant = key.partition("/")
        if eng != engine:
            continue
        mapping = _parse_mapping(prefix, eng, variant, raw)
        if mapping is not None:
            out.append(mapping)
    return sorted(out, key=lambda m: m.variant)


def read_default_variant(ssm, prefix: str) -> str | None:
    """默认指针（部署级一个；缺失 → None）。读到的值原样返回、不去空白（`_read_ssm`）：用作 variant 名的一方整串经
    `compose.check_worker_default` 核，与提交时解析默认指针同一处校验。"""
    return _read_ssm(ssm, names.ssm_path(prefix, names.WORKER_DEFAULT_KEY))


# ---------------------------------------------------------------------------
# task-def family 侧（血缘 tags 是退休/孤儿判定的唯一账本，ADR 0038：不进 SSM）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RevisionInfo:
    """family 里的一个 ACTIVE revision + 它的 tags。"""

    arn: str
    tags: dict[str, str] = field(default_factory=dict)
    registered_at: datetime | None = None

    @property
    def has_lineage(self) -> bool:
        """带血缘 tags 吗？—— **模板 revision 与任何手工注册的 revision 都没有**，故它们永不进清理候选。"""
        return bool(self.tags.get(names.TAG_VARIANT) and self.tags.get(names.TAG_DIGEST))


def _describe_revision(ecs, arn: str) -> tuple[dict, dict[str, str]]:
    """`DescribeTaskDefinition(include=["TAGS"])` → (taskDefinition, tags dict)。"""
    return _split_described(ecs.describe_task_definition(taskDefinition=arn, include=["TAGS"]))


def _split_described(resp: dict) -> tuple[dict, dict[str, str]]:
    """`DescribeTaskDefinition(include=["TAGS"])` 的响应 → (taskDefinition, tags dict)。"""
    tags = {t["key"]: t["value"] for t in (resp.get("tags") or [])}
    return resp["taskDefinition"], tags


def scan_family(ecs, family: str) -> list[RevisionInfo]:
    """family 的全部 ACTIVE revision（带 tags）。

    两个坑：**`familyPrefix` 是前缀匹配**（`gherkai-novaact-worker` 也会命中 `gherkai-novaact-worker-x`）→ 用
    describe 回来的 `family` 逐条核对；**必须翻页**（`nextToken`）——漏翻页会把翻到第二页的 revision 判成
    「不存在」，于是重复注册 + 漏清理。
    """
    out: list[RevisionInfo] = []
    token = None
    while True:
        kwargs = {"familyPrefix": family, "status": "ACTIVE"}
        if token:
            kwargs["nextToken"] = token
        resp = ecs.list_task_definitions(**kwargs)
        for arn in resp.get("taskDefinitionArns") or []:
            td, tags = _describe_revision(ecs, arn)
            if td.get("family") != family:
                continue
            out.append(RevisionInfo(arn=arn, tags=tags, registered_at=_parse_ts(td.get("registeredAt"))))
        token = resp.get("nextToken")
        if not token:
            return out


def _parse_ts(value) -> datetime | None:
    """tag 里的 ISO 串 / boto3 回来的 datetime → aware datetime；空、读不懂或不带时区的串 → None。

    串经 `serialize.instant_from_iso` 读（记录里的时刻只有这一处解析）：本包写进 tag 与映射的时刻都出自带时区的时钟，不带时区的串
    不是本包写的，与读不懂的值同样按没有处理。boto3 回来的 datetime 不是解析出的值，缺时区时按 UTC 补上（AWS 返回的时刻是 UTC）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    from gherkai_core.serialize import instant_from_iso

    try:
        return instant_from_iso(str(value))
    except ValueError:
        return None


def _lineage_tags(*, variant: str, version: str, digest: str, template_arn: str) -> list[dict[str, str]]:
    """注册时打的四个血缘 tag（ADR 0038 步 6）——清理对账、`list-workers`、重派生判定全看它们。"""
    return [
        {"key": names.TAG_VARIANT, "value": variant},
        {"key": names.TAG_VERSION, "value": version},
        {"key": names.TAG_DIGEST, "value": digest},
        {"key": names.TAG_TEMPLATE, "value": template_arn},
    ]


def _register_revision(ecs, *, template_arn: str, engine: str, image_ref: str, digest: str,
                       variant: str, version: str, target, provider: str) -> str:
    """从**模板 revision** 复制出一个新 revision（镜像栏是 `image_ref`）+ 打血缘 tags → 新 revision ARN。

    **永远从模板复制、不抄「最近一次」revision**（ADR 0038 被拒方案）：最近一次可能是别人某个 variant 的、
    或模板改过后已过期。只读字段见 `_READ_ONLY_TASK_DEF_KEYS`，其余原样（`runtimePlatform` 因此自动继承 X86_64）。
    `target` 是发起这次注册的命令的 `compose.CloudTarget`，`provider` 是前端交来的 entry point 名，两者只用在说明里给出的部署命令
    （`deploy_command`）。
    """
    td, _ = _describe_revision(ecs, template_arn)
    payload = {k: v for k, v in td.items() if k not in _READ_ONLY_TASK_DEF_KEYS}
    wanted = names.container_name(engine)  # container 名是 RunTask 逐字匹配的硬契约（ADR 0033）
    containers = payload.get("containerDefinitions") or []
    hit = [c for c in containers if c.get("name") == wanted]
    if not hit:
        raise WorkerCommandError(
            f"模板 revision {template_arn} 里没有名为 {wanted!r} 的 container——container 名是 RunTask 逐字匹配的"
            f"硬契约。模板不该被手工改过；重新运行 `{deploy_command(target, rest='…', provider=provider)}` 让 stack 重建模板。"
        )
    for c in hit:
        c["image"] = image_ref  # `repo@sha256:<digest>`——按 digest 引用（被拒方案「revision 按 tag 引用镜像」）
    resp = ecs.register_task_definition(
        **payload,
        tags=_lineage_tags(variant=variant, version=version, digest=digest, template_arn=template_arn),
    )
    return resp["taskDefinition"]["taskDefinitionArn"]


def _utc_now() -> datetime:
    """缺省的时钟函数（本机时钟，aware UTC）。打 tag 的时刻一律经可注入的时钟函数现读，测试据此守时刻的先后。"""
    return datetime.now(timezone.utc)


def _tag_retired_at(ecs, arn: str, *, clock) -> None:
    """给 `arn` 打 `gherkai:retired-at`，值在紧邻 `TagResource` 请求之前现读时钟（ADR 0038「不变量」清理 pass 条
    「时钟（实装要求）」段）：读时钟与发出请求之间不插入其它远程调用。异常原样抛给调用方。"""
    value = clock().isoformat()
    ecs.tag_resource(resourceArn=arn, tags=[{"key": names.TAG_RETIRED_AT, "value": value}])


def _untag_retired_at(ecs, arn: str) -> None:
    """无条件摘除 `arn` 上的 `gherkai:retired-at`（不先读它带不带；对不带的 revision 摘除成功返回、不改变它，真实账户上
    核过，ADR 0038 步 7 与实测项 11）。异常原样抛给调用方。"""
    ecs.untag_resource(resourceArn=arn, tagKeys=[names.TAG_RETIRED_AT])


def _clear_retired_at_after_mapping(ecs, arn: str, *, err) -> None:
    """写映射的一方摘除自己写进映射的 revision 上的 `gherkai:retired-at`：步 7 与重派生写映射成功之后、步 5 与重派生的
    跳过分支确认 ACTIVE 之后（ADR 0038「不变量」清理 pass 条「打 tag 与写映射的交错」段）。失败只警告：之后的清理 pass
    见到「仍在映射里却带着这个 tag」会再摘一次。警告写到诊断出口 `err`。"""
    try:
        _untag_retired_at(ecs, arn)
    except Exception as exc:
        err(f"警告：未能去掉在用 revision {_short_arn(arn)} 上的退休时刻（{exc}）。"
            f"不影响本次结果，之后 push-worker 或 gherkai deploy 末尾的清理会再去掉它。")


def _retire(ecs, arn: str, *, clock, err) -> None:
    """给被替换的旧 revision 打 `gherkai:retired-at`（**本次不删**，回收归清理 pass）。只在写映射成功之后调用，
    时刻在紧邻打 tag 的请求之前现读，于是值不早于它离开这条映射（ADR 0038 步 8）。

    打不上（无权限、限流等）只警告：回收不依赖这一步打上，它已不在映射里，之后的清理 pass 按孤儿给它补打、
    从补打的时刻起算静默期。警告写到诊断出口 `err`。
    """
    try:
        _tag_retired_at(ecs, arn, clock=clock)
    except Exception as exc:
        err(f"警告：给被替换的旧 revision 记录退休时刻失败（{arn}）：{exc}\n"
            f"     不影响本次结果：它已不在映射里，之后的清理会补记退休时刻，满 {_hours(RETIRE_QUIET_PERIOD)}后回收。")


def _is_active(ecs, arn: str) -> bool:
    """映射所指的 revision 仍为 ACTIVE 吗？（ADR 0038 步 5、重派生的跳过判据，与替换之前判断旧 revision 要不要打 tag。）

    返回 False 的只有两种情形：描述成功且状态不是 ACTIVE；或描述报 `ClientException`、而本次列举该 family 的 ACTIVE
    revision 未发现它（`compose.describe_revision_or_none_if_unlisted`，与提交侧 preflight「缺失的判定口径」同一判据），
    这时按本次未确认可用处理。后者不证明 revision 已被注销或删除：它若只是尚未出现在列举结果里，调用方会多注册一个
    revision，被替换的这个不打 tag，之后由清理 pass 按孤儿补打、满静默期后回收。其余读失败（描述报其余错误，如权限不足、
    限流、网络，这时不列举；描述报 `ClientException` 而它仍被列出；列举本身失败）原样抛出、命令失败——翻成缺失会让缺
    只读权限的部署方每次都新注册一个 revision。
    """
    from gherkai_runtime import compose

    resp = compose.describe_revision_or_none_if_unlisted(ecs, arn)
    return resp is not None and (resp.get("taskDefinition") or {}).get("status") == "ACTIVE"


def _register_unretired(ecs, *, template_arn: str, engine: str, image_ref: str, digest: str,
                        variant: str, version: str, target, provider: str) -> str:
    """注册一个 revision，并在写映射之前再读一次：仍为 ACTIVE 且不带 `gherkai:retired-at` 才返回它的 ARN（ADR 0038 步 6）。

    不满足即重新注册一个、同样再读；第二次仍不满足时抛 `WorkerCommandError`（至多重新注册一次）。「不满足」含带着这个
    tag、已不是 ACTIVE，以及未确认可用（判据同 `_is_active`：描述报 `ClientException` 且本次 ACTIVE 列举未发现它，这不
    证明它已被注销或删除）；其余读失败原样抛出。出现的情形包括注册之后长时间停留、恰有一趟清理在注册之后读映射并给它
    补打，以及刚注册的 revision 尚未出现在查询结果里（这时会额外注册一个 revision）；被补打或额外注册的那个从未进入
    映射，满静默期后由清理照常回收。再读只看到那一刻的状态，其余交错由写映射之后的摘除与清理的最后核对处理（ADR 0038
    「不变量」清理 pass 条「注册与回收的竞争」段）。
    """
    from gherkai_runtime import compose

    for _attempt in range(2):
        arn = _register_revision(ecs, template_arn=template_arn, engine=engine, image_ref=image_ref,
                                 digest=digest, variant=variant, version=version, target=target, provider=provider)
        resp = compose.describe_revision_or_none_if_unlisted(ecs, arn, include=["TAGS"])
        if resp is None:
            continue
        td, tags = _split_described(resp)
        if td.get("status") == "ACTIVE" and names.TAG_RETIRED_AT not in tags:
            return arn
    raise WorkerCommandError(
        f"连续两次未能确认刚注册的 {engine}/{variant} revision 可用且未被标记为待清理，映射没有改动。"
        f"revision 可能已被标记为待清理、已注销或已删除，也可能尚未在查询结果中可见；请稍后重新执行这条命令。"
    )


# ---------------------------------------------------------------------------
# 清理 pass（ADR 0038「不变量」清理 pass 条）：映射引用 + 静默期 + 运行中 run 引用，机会式、无定时任务
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CleanupOutcome:
    """一次 pass 的结果：删掉的 revision + 留到下次的（ARN、原因）。**生产调用点（push-worker / deploy 末步）
    只看 pass 自己打的输出、丢弃本返回值**；它存在是为让测试直接断言各道判定，不必去解析打印文本。
    `list-workers` 不走这里——它是只读命令，待清理条目由 `_pending_cleanup` 现扫 family 产出机读行、文本渲染在
    `list_workers`（ADR 0038：清理 pass 机会式、由 push-worker/deploy 触发，无定时任务）。
    """

    deleted: tuple[str, ...] = ()
    kept: tuple[tuple[str, str], ...] = ()


def _reference_index_problem(ddb, table: str) -> str | None:
    """就绪检查（ADR 0038「不变量」清理 pass 条「引用检查」段②）：引用快照所读的状态分组索引 `IndexStatus` 为 `ACTIVE` 才放行。

    返回 None 即就绪；否则返回一句产品语言的原因，调用方据此留下全部候选并警告。缺失、`CREATING`、`UPDATING`、
    `DELETING` 与 `DescribeTable` 本身失败一律不放行：清理误判会让 run 后续的 job 起不来，跳过一趟只是让 revision
    多留到下一趟；也不依靠「`Query` 一个建立中的索引会报错」这一没有实测过的行为。
    """
    index = names.RUNS_STATUS_GROUP_GSI
    try:
        resp = ddb.describe_table(TableName=table)
    except Exception as exc:
        return f"读取运行记录表 {table} 的状态失败（{exc}）"
    for gsi in (resp.get("Table") or {}).get("GlobalSecondaryIndexes") or []:
        if gsi.get("IndexName") == index:
            status = gsi.get("IndexStatus")
            return None if status == "ACTIVE" else f"运行记录表的索引 {index} 尚未就绪（当前状态 {status or '未知'}）"
    return f"运行记录表上没有索引 {index}"


def _live_reference_snapshot(ddb, table: str) -> set[str]:
    """引用快照（ADR 0038「不变量」清理 pass 条「引用检查」段③）：未到终态的 run 引用的 revision ARN 全集。

    每趟一次、与候选数无关：对状态分组索引的 `live` 分组做一次 `Query`，只取 `worker_task_def_arns`，按
    `LastEvaluatedKey` 翻页读完、在内存里求并集。非终态 run 共用这一个分组（分组由 core 的 `status_group` 派生，
    ADR 0030 决定六），`pending` 换到 `running` 不改变索引键，所以一次查询就覆盖全部非终态，不按状态分区逐个读。
    不加过滤：过滤在读取之后才应用、不减少读量（被拒方案「对每个候选 revision 逐个 `Query` 并以 `contains` 过滤」）。
    **走 GSI 的 Query、绝不 Scan**：runs 表 `RETAIN`、无 TTL、随历史单调增长（被拒方案「清理靠全表 Scan runs 表」）。
    属性缺失的 item（本机后端 / 旧 definition）不贡献 ARN，语义即「未引用」。任何一页失败即原样抛出，调用方留下全部候选。
    """
    referenced: set[str] = set()
    token = None
    while True:
        kwargs = {
            "TableName": table,
            "IndexName": names.RUNS_STATUS_GROUP_GSI,
            "KeyConditionExpression": "#g = :g",
            # 属性名一律走命名真源、不写字面量
            "ExpressionAttributeNames": {"#g": names.STATE_STATUS_GROUP_ATTR, "#w": names.STATE_WORKER_TASK_DEF_ARNS_ATTR},
            "ExpressionAttributeValues": {":g": {"S": names.STATUS_GROUP_LIVE}},
            "ProjectionExpression": "#w",
        }
        if token:
            kwargs["ExclusiveStartKey"] = token
        resp = ddb.query(**kwargs)
        for item in resp.get("Items") or []:
            for entry in (item.get(names.STATE_WORKER_TASK_DEF_ARNS_ATTR) or {}).get("L") or []:
                if entry.get("S"):
                    referenced.add(entry["S"])
        token = resp.get("LastEvaluatedKey")
        if not token:
            return referenced


def _referenced_arns(params) -> set[str]:
    """一次枚举（`_iter_variant_params`）里的全部参数所引用的 revision ARN 集合。

    根下的每一个参数都算，不论路径形态（少一段、多一段、variant 名不合法）与内容读不读得懂：值是 JSON 对象且其中的
    `revision_arn` 是非空字符串（`_mapped_arn`），它所指的 revision 就算被引用（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段：这条记录仍指着
    那个 revision，宁滞留不早删）。清理 pass 的两次读（`_mapped_arns`）与 list-workers 的待清理条目用的都是这一份算法，
    同一个 revision 不会在清理里算被引用、在列出里标成孤儿。
    """
    return {a for _key, raw in params for a in _mapped_arn(raw)}


def _mapped_arns(ssm, prefix: str) -> set[str]:
    """清理 pass 读映射的一步：枚举一次 `worker-variant/` 根下的全部参数，取它们引用的 revision ARN（`_referenced_arns`）。
    第一次读与注销之前的重读都经这里；枚举失败原样抛出。"""
    return _referenced_arns(_iter_variant_params(ssm, prefix))


def _skip_reclaim_warning(reason: str) -> str:
    return (f"警告：{reason}，无法确认哪些旧的 worker revision 仍在使用，这次没有回收旧的 revision；"
            f"下次 push-worker 或 gherkai deploy 会再试。")


@dataclass(frozen=True)
class _Mature:
    """成熟候选：判定成熟时读到的 `gherkai:retired-at` 原值随身带着，供注销之前的最后核对逐字比较。"""

    arn: str
    retired_at_raw: str


def cleanup_pass(*, prefix: str, engines, ssm, ecs, ddb, clock=None, out=print, err=_to_stderr) -> CleanupOutcome:
    """回收不被任何映射引用的 revision（**机会式**：`push-worker` 末步与 `gherkai deploy` 第四步末各执行一次）。

    次序按 ADR 0038「不变量」清理 pass 条的「候选与静默期起点」与「引用检查」两段：
    1. 读映射之前记下时刻 t1，读全部对应关系记录；读不全即整趟放弃（见下）。
    2. 逐引擎列 family，对每个带血缘 tags 的 ACTIVE revision 分类：在任一映射里的不是候选，带着 `gherkai:retired-at`
       就摘掉；不在映射里、还没有这个 tag 的，`registeredAt` 早于 t1 才补打（值在紧邻请求之前现读）、本趟留下，
       取不到或不早于 t1 的本趟不打；tag 满 `RETIRE_QUIET_PERIOD` 的是成熟候选，未满的留下。
    3. 没有成熟候选就不读 runs 表；有则先做就绪检查，再取一次引用快照。
    4. 本趟补打过或有成熟候选时重读一次映射：补打过的已在映射里即摘掉；成熟候选已在映射里的不注销、摘掉 tag。
    5. 其余成熟候选逐个最后核对：tag 与判定成熟时逐字相同、仍为 ACTIVE，才紧接着注销并删除。

    **不抛**：清理是收尾动作，失败不该把一次成功的 push/deploy 变成失败。就绪检查、快照或重读失败时全部候选留下并
    打一行警告；单个 revision 注销或删除失败只记进 `kept`（不打印），其中注销前就失败的下次 pass 会重试，已注销、
    删除未完成的则不会再被扫到。
    两个出口（ADR 0041 决策三「哪些是数据」）：回收了哪些 revision 是结果，写到 `out`（缺省标准输出）；警告写到 `err`（缺省标准错误）。
    """
    clock = clock or _utc_now
    # t1：开始读映射之前的本机时刻，只用于「registeredAt 早于 t1 才补打」这道附加条件（ADR 0038「打 tag 与写映射的交错」段末）。
    t1 = clock()
    # **枚举映射失败就整趟放弃**（不是「当作没有映射继续」）：候选判据是「不在任何映射里」，读不全映射会把
    # 别人在用的 revision 全判成孤儿并补打，一小时后的下一趟就会批量回收。
    try:
        mapped = _mapped_arns(ssm, prefix)
    except Exception as exc:
        err(f"警告：读不全 worker 镜像映射（{exc}）——本次跳过清理"
            f"（读不全就分不清哪些还在用，宁可不清也不误删）。")
        return CleanupOutcome()
    # 静默期的比较用读完映射之后现读的时刻：不晚于实际时刻，算出的已过时长不会偏大。
    now = clock()
    kept: list[tuple[str, str]] = []
    tagged: list[str] = []          # 本趟补打过的（含 TagResource 报错的：报错不说明服务端没有打上）
    mature: list[_Mature] = []
    for engine in engines:
        family = names.task_def_name(prefix, engine)
        try:
            revisions = scan_family(ecs, family)
        except Exception as exc:
            err(f"警告：清理旧 revision 时列不出 {family} 的 revision：{exc}（留到下次清理）")
            continue
        for rev in revisions:
            if not rev.has_lineage:
                continue  # 模板 / 手工注册的 revision 永不进候选
            raw = rev.tags.get(names.TAG_RETIRED_AT)
            if rev.arn in mapped:
                if raw is not None:
                    # 仍在映射里却带着 tag：交错留下的，一律摘掉（失败留到下一趟）
                    _try_untag(ecs, rev.arn)
                continue
            retired_at = _parse_ts(raw)
            if retired_at is None:
                # 还没有 tag（读不懂的值同样按没有处理，补打只会把起点推后，偏保守）
                if rev.registered_at is None or rev.registered_at >= t1:
                    kept.append((rev.arn, "未被映射引用，注册时刻取不到或不早于本次读取映射，本次不记录退休时刻"))
                    continue
                tagged.append(rev.arn)
                try:
                    _tag_retired_at(ecs, rev.arn, clock=clock)
                except Exception as exc:
                    kept.append((rev.arn, f"未被映射引用，记录退休时刻失败：{exc}"))
                    continue
                kept.append((rev.arn, "未被映射引用，本次记录退休时刻，满静默期之后回收"))
                continue
            if now - retired_at < RETIRE_QUIET_PERIOD:
                kept.append((rev.arn, f"已退休，未满 {_hours(RETIRE_QUIET_PERIOD)} 静默期"))
                continue
            mature.append(_Mature(arn=rev.arn, retired_at_raw=raw))
    if not mature and not tagged:
        return CleanupOutcome(kept=tuple(kept))

    runs_table = names.default_name(prefix, names.BASE_RUNS_TABLE)
    referenced: set[str] | None = None   # None 即就绪检查或快照没有通过：全部成熟候选留下
    if mature:
        problem = _reference_index_problem(ddb, runs_table)
        if problem is None:
            try:
                referenced = _live_reference_snapshot(ddb, runs_table)
            except Exception as exc:
                problem = f"查询运行记录表失败（{exc}）"
        if problem is not None:
            err(_skip_reclaim_warning(problem))

    # 映射重读：补打与快照都完成之后、注销之前，两件事共用这一次读（ADR 0038「候选与静默期起点」段的「重读」）
    try:
        mapped_again = _mapped_arns(ssm, prefix)
    except Exception as exc:
        # 重读失败：本趟补打的全部摘掉（下一趟重打，回收晚一趟），成熟候选全部留下
        for arn in tagged:
            _try_untag(ecs, arn)
        kept.extend((m.arn, "已退休，重新读取映射失败") for m in mature)
        if mature or tagged:
            err(_skip_reclaim_warning(f"重新读取 worker 镜像映射失败（{exc}）"))
        return CleanupOutcome(kept=tuple(kept))
    for arn in tagged:
        if arn in mapped_again:
            _try_untag(ecs, arn)
    # 成熟候选已在映射里的不注销、摘掉 tag：与就绪检查和快照的结果无关，任何一趟见到「仍在映射里却带着这个 tag」都摘
    unmapped: list[_Mature] = []
    for cand in mature:
        if cand.arn in mapped_again:
            _try_untag(ecs, cand.arn)
            kept.append((cand.arn, "已退休，但已重新被映射引用"))
        else:
            unmapped.append(cand)
    if referenced is None:
        kept.extend((m.arn, "已退休，本次无法确认是否仍有未到终态的 run 引用") for m in unmapped)
        return CleanupOutcome(kept=tuple(kept))

    deleted: list[str] = []
    for cand in unmapped:
        if cand.arn in referenced:
            kept.append((cand.arn, "已退休，仍有未到终态的 run 引用"))
            continue
        changed = _final_check(ecs, cand, err=err)
        if changed is not None:
            kept.append((cand.arn, f"已退休，{changed}"))
            continue
        # 最后核对与注销请求之间不插入其它远程调用（ADR 0038「引用检查」段⑤）。注销之后 revision 即为 INACTIVE，
        # 而 `scan_family` 只列 ACTIVE：删除这一步没完成的，后续 pass 不会再扫到它（起不了新 task、不产生费用，
        # 只是残留）。故原因串要分清「注销前就失败、下次 pass 重试」与「已注销、删除未完成」。
        deregistered = False
        try:
            ecs.deregister_task_definition(taskDefinition=cand.arn)
            deregistered = True
            resp = ecs.delete_task_definitions(taskDefinitions=[cand.arn])
        except Exception as exc:
            why = "已注销、删除未完成" if deregistered else "本次回收失败"
            kept.append((cand.arn, f"已退休，{why}：{exc}"))
            continue
        # 批量 API 的逐项失败放在 `failures` 里、不抛异常——不读它就会把没删掉的也算成回收
        failures = resp.get("failures") or []
        if failures:
            kept.append((cand.arn, f"已退休，已注销、删除未完成：{_failure_text(failures)}"))
            continue
        deleted.append(cand.arn)
    if deleted:
        out(f"清理：回收 {len(deleted)} 个 revision（" + "、".join(_short_arn(a) for a in deleted) + "）")
    return CleanupOutcome(deleted=tuple(deleted), kept=tuple(kept))


def _final_check(ecs, cand: _Mature, *, err) -> str | None:
    """注销之前的最后核对（ADR 0038「不变量」清理 pass 条「引用检查」段⑤）：再读一次，`gherkai:retired-at` 与判定成熟时
    逐字相同、且仍为 ACTIVE 才返回 None（放行注销）；否则往诊断出口 `err` 打一行警告、返回写进 `kept` 的原因。

    它只看得到核对时刻已可见的改动：替换的一步给一个仍带着早先 `gherkai:retired-at` 的 revision 写入新时刻、或补打的一趟
    摘掉自己的 tag，在核对之前可见时这一趟不注销；核对之后的改动不在它能识别的范围内（残余风险的总括）。
    """
    short = _short_arn(cand.arn)
    try:
        td, tags = _describe_revision(ecs, cand.arn)
    except Exception as exc:
        err(f"警告：读取 {short} 的当前状态失败（{exc}），这次不回收它；之后的清理会重新判断。")
        return f"注销之前读取失败：{exc}"
    current = tags.get(names.TAG_RETIRED_AT)
    if current is None:
        detail = "退休时刻已被去掉"
    elif current != cand.retired_at_raw:
        detail = "退休时刻已改变"
    elif td.get("status") != "ACTIVE":
        detail = "已不是 ACTIVE"
    else:
        return None
    err(f"警告：{short} 在这次清理期间有变化（{detail}），这次不回收它；之后的清理会按届时的状态重新判断。")
    return f"注销之前核对时{detail}"


def _try_untag(ecs, arn: str) -> None:
    """清理 pass 内的摘除：失败不打印、留到下一趟（ADR 0038「候选与静默期起点」段：「失败留到下一趟」）。"""
    try:
        _untag_retired_at(ecs, arn)
    except Exception:
        pass


def _mapped_arn(raw: str):
    """一个参数的值 → 它引用的 revision ARN：值是 JSON 对象且 `revision_arn` 是非空字符串即产出，不看别的键与参数路径；
    不是 JSON、不是对象，或 `revision_arn` 缺失、为空、不是字符串（数组、对象、数字、布尔、null）→ 不产出。这里不用记录的标准 JSON
    读法（`wire.read_record_json`）：带 NaN 一类字面量、超出双精度浮点数范围的数字或不成对的代理项的参数，取得到 `revision_arn` 照样
    产出，同样是宁滞留不早删（ADR 0038「SSM 参数与命名真源」节「对应关系记录的读写」段）。

    整数字面量不转成数（`_integer_not_read`）：位数超出解释器整数位数上限的整数同样不妨碍取 `revision_arn`。嵌套层数超出解析器可读
    范围的参数取不到 `revision_arn`、不产出（同一段：取不到的不算引用）。

    **不产出** 有安全含义：那个参数保护不了任何 revision，它原本所指的会被判成孤儿。可接受——
    映射由本模块写、坏到连字符串形态的 `revision_arn` 都取不出说明有人手改过 SSM；而静默期 + 运行中 run 引用检查仍然拦着。
    这样的参数也不让清理整趟放弃或让 list-workers 失败：读不成的各种情形（含嵌套过深时解析器的递归上限）都在这里接住、不产出，
    引用集合只收字符串（`_referenced_arns`）。
    """
    try:
        data = json.loads(raw, parse_int=_integer_not_read)
    except (ValueError, RecursionError):
        return
    if isinstance(data, dict) and isinstance(data.get("revision_arn"), str) and data["revision_arn"]:
        yield data["revision_arn"]


def _integer_not_read(_literal: str) -> None:
    """交给 `_mapped_arn` 里 `json.loads` 的 `parse_int`：整数字面量读成 None、不转成数。对账只取 `revision_arn` 这个字符串，整数的值
    用不到；转成数时位数超出解释器整数位数上限的整数让整个参数读不成，它指着的 revision 会被判成孤儿。读成 None 而不是原文：取值是整数的
    `revision_arn` 仍不是字符串，照样不产出。"""
    return None


def _failure_text(failures) -> str:
    """`DeleteTaskDefinitions` 的 `failures`（每项 `arn` / `reason` / `detail`）→ 一句原因（多项以「；」连接）。"""
    parts = []
    for f in failures:
        text = str(f.get("reason") or "未给出原因")
        if f.get("detail"):
            text += f"（{f['detail']}）"
        parts.append(text)
    return "；".join(parts)


def _hours(delta: timedelta) -> str:
    return f"{int(delta.total_seconds() // 3600)} 小时"


def _short_arn(arn: str) -> str:
    """`…:task-definition/gherkai-novaact-worker:7` → `gherkai-novaact-worker:7`（表格/日志用）。"""
    return arn.rsplit("/", 1)[-1] if "/" in arn else arn


# ---------------------------------------------------------------------------
# push-worker 八步
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PushOutcome:
    """一次「推一个引擎的一个 variant」的结果（deploy 的基础镜像同步复用同一条路径、同一个结果类型）。

    **不带 `template_arn`**（同 `gherkai_runtime.compose.WorkerResolution` 的取舍）：消费侧无人读，
    「从哪个模板派生」由 `gherkai deploy list-workers` 从 SSM/血缘 tags 直读展示。也不另带 ECR tag：tag 即 `variant`。
    `engine` 是本条结果的引擎身份位（`sync_base` / `rederive_variants` 返回的是跨引擎平铺 list，靠它区分归属）；
    当前 `push_worker` 的成功输出用的是自己的局部 engine，故该字段暂无读点、**有意保留**。
    """

    engine: str
    variant: str
    digest: str
    revision_arn: str


@dataclass(frozen=True)
class _EcrCredentials:
    """`ecr:GetAuthorizationToken` 一次取得的仓库地址与登录凭据（ADR 0038「push-worker 流程」步 2 取地址、步 3 用同一次的结果登录）。"""

    registry: str
    username: str
    password: str


def _ecr_credentials(aws: Aws) -> _EcrCredentials:
    """取 ECR 的仓库地址与登录凭据（只读、不改动账户）。

    令牌是 base64 的 `user:password`（ECR 恒 `AWS:<token>`，12 小时有效、重新运行即重取、幂等）。
    registry host 取 `proxyEndpoint`——**不用 STS 拼 `<account>.dkr.ecr.<region>`**：授权响应里已经带着权威值，
    少一个 API、少一个「account/region 从哪来」的分叉。
    """
    resp = aws.ecr.get_authorization_token()
    data = (resp.get("authorizationData") or [None])[0]
    if not data or not data.get("authorizationToken") or not data.get("proxyEndpoint"):
        raise WorkerCommandError("ECR 授权响应里没有令牌/registry（ecr:GetAuthorizationToken）——检查凭证与 region。")
    try:
        decoded = base64.b64decode(data["authorizationToken"]).decode("utf-8")
    except Exception as exc:
        raise WorkerCommandError(f"ECR 授权令牌解不开（base64）：{exc}") from exc
    user, _, password = decoded.partition(":")
    registry = data["proxyEndpoint"].removeprefix("https://").removeprefix("http://").rstrip("/")
    return _EcrCredentials(registry=registry, username=user, password=password)


def _tag_digest(ecr, repo: str, tag: str) -> str | None:
    """ECR 里某 tag 当前指向的 digest（不存在 → None）。**必须在 push 之前问**——push 之后 tag 已指向新 digest，
    「原 digest → 新 digest」就再也打印不出来了（ADR 0038 步 4「tag 可变，replace 与否交给使用方」）。"""
    try:
        resp = ecr.describe_images(repositoryName=repo, imageIds=[{"imageTag": tag}])
    except Exception as exc:
        # 只吞这两个码（tag 从未推过 / repo 还没建）——**不吞 None 码**：那会把任何编程错误也变成「没有旧 digest」。
        if _error_code(exc) in ("ImageNotFoundException", "RepositoryNotFoundException"):
            return None
        raise
    details = resp.get("imageDetails") or []
    return details[0].get("imageDigest") if details else None


def _template_arn(aws: Aws, *, target, provider: str, engine: str) -> str:
    """读该引擎的模板 revision ARN（缺 → 让人先 `gherkai deploy`：它由 **stack 资源**写、随 cdk 事务）。

    读到的原值（`_read_ssm` 不去空白）整串核：须是这个引擎 family（`names.task_def_name`）的任务定义 revision ARN，形态判断与
    提交侧描述 revision 时同一处（`compose._task_def_family_of`）；不是即抛 `WorkerCommandError`。push-worker 与基础镜像同步
    （`_push_one`）、重派生（`rederive_variants`）都经这里取模板，且在 inspect、推送与任何 ECR、ECS 调用之前取：同一个值在这几条
    路径上判定相同；形态不合的值（不是这个引擎 family 的 revision ARN）不会等到推送之后才在描述模板时失败（那时 ECR 里的 tag 已
    指向新镜像，对应关系记录却没有写），也不会被原样记进对应关系记录的 `template_arn`。这里只核形态、不调用 ECS（ADR 0038
    「push-worker 流程」步 2：推送之前的远程调用只有 SSM 点读与取仓库地址）：形态合格而所指的 revision 已不存在，或区域、账号
    不是本后端的值，仍要到推送之后描述模板时才失败。`target` 是这条命令的 `compose.CloudTarget`：前缀取自它，参数缺失时说明里的
    部署命令也按它带上定位的一段，`--provider` 带前端交来的 `provider`（`deploy_command`）。"""
    from gherkai_runtime import compose

    prefix = target.prefix
    path = names.ssm_worker_template_path(prefix, engine)  # 与 stack 的写侧同一个 helper，不重拼
    arn = _read_ssm(aws.ssm, path)
    if arn is None:
        raise WorkerCommandError(
            f"读不到 {engine} 的 worker task-def 模板（SSM {path}）："
            f"这个参数由 stack 随 `gherkai deploy` 的 cdk 事务写入。\n"
            f"出路：先运行 `{deploy_command(target, rest='…', provider=provider)}`（本 prefix 的后端可能还没部署，"
            f"或上次部署用的 CLI 版本还没有 worker 镜像机制）。"
        )
    family = names.task_def_name(prefix, engine)
    if compose._task_def_family_of(arn) != family:
        raise WorkerCommandError(
            f"{engine} 的 worker task-def 模板参数（SSM {path}）读到的值不是这个引擎的 worker 模板：{arn!r}，"
            f"应是 family {family} 的 task-def revision ARN（形如 arn:aws:ecs:<区域>:<账号>:task-definition/{family}:<编号>）。\n"
            f"这个参数由 stack 随 `gherkai deploy` 的 cdk 事务写入，通常是被手工改过。"
            f"出路：把它改回 stack 写入的那个 revision ARN 之后重新执行。"
        )
    return arn


# 推送之前核对记录大小时，这时还没有的三个值按各自形态的最大长度计（ADR 0038「push-worker 流程」步 2）：digest 是 `sha256:` 加 64 位
# 十六进制；revision ARN 是模板 ARN 换上最长的 revision 编号（ECS 的 revision 编号是 32 位有符号整数）；推送时刻是带时区、到微秒的
# ISO 串（`_utc_now().isoformat()` 的形态）。
_LONGEST_DIGEST = "sha256:" + "f" * 64
_LONGEST_REVISION_NUMBER = str(2 ** 31 - 1)
_LONGEST_PUSHED_AT = datetime.max.replace(tzinfo=timezone.utc).isoformat()
# SSM 标准参数的值至多这么多个字符，不按字节数计；字符数的计法见 `_ssm_chars`（ADR 0038「push-worker 流程」步 2 的实测）
SSM_STANDARD_VALUE_MAX_CHARS = 4096
# 说明里引用标注原值时至多带这么多个字节，截在字符边界
_LABEL_EXCERPT_BYTES = 200
_DECIMAL_POSITIVE = re.compile(r"[1-9][0-9]*")


def _local_image_missing(image: str) -> str:
    return (f"本地找不到镜像 {image!r}：push-worker 只推已经构建好的镜像，不替你 build。\n"
            f"定制镜像的 Dockerfile 模板见 https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md 。")


def _label_head(value: str) -> str:
    """标注原值的前 `_LABEL_EXCERPT_BYTES` 个字节，截在字符边界。"""
    return value.encode("utf-8")[:_LABEL_EXCERPT_BYTES].decode("utf-8", errors="ignore")


def _label_excerpt(value: str) -> str:
    """说明里引用一个标注原值的写法：前一段（`_label_head`）加引号。"""
    return repr(_label_head(value))


def _image_labels(image: str, labels: Mapping[str, str], *, engine: str, cli_release: str | None,
                  compared: "data_versions.DataVersionsComparison") -> tuple[int, dict]:
    """从将要校验的那个引用读到的标注里取出镜像的 worker 协议版本与能力对象（推送与 deploy 在 cdk 之后的同步读目标引用，deploy 在
    cdk 之前核前提时读拉下来的基础镜像，`base_image_precondition`），按 ADR 0038「镜像标注」段「读出」一段的次序校验，任一项不合即抛
    `WorkerCommandError`（说明只陈述事实，结尾是「没有推送这个镜像」）。

    协议版本标注的三项排在能力标注各项之前：协议版本标注的名字跨版本不变，能力标注的名字不在约定之内，协议版本不同的一方可能读不到
    能力标注，那时报的应是协议版本不同。能力对象的取值经与本机读能力自述同一处的契约校验（`compose.capability_violations`），说明在
    这里按推送的情形拼：缺必有键在前，其次是引擎与推送给的不同（ADR 写定的那一句，不是数据版本不合、不加固定话），再次是已知键的取值。
    协议版本标注是十进制正整数的写法（没有前导零），与本机的值按十进制串比，不做整数转换：超过解释器整数位数上限的串转换时抛错，它是
    一个与本机不同的协议版本，说明里镜像一侧的取值是原值的前一段（`_label_head`）。
    能力标注的文本按标准 JSON 读（`wire.read_record_json`，与对应关系记录同一种读法）：NaN 一类字面量按不是 JSON 对象处理；文法合法而
    读不成的三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）说明照实写是哪一种，排在契约校验之前，契约校验的说明里回显的
    取值因此不会带着不成对的代理项。
    `image` 是使用者给的本地引用（部署同步时是拉下来的基础镜像），说明里引用它；`engine` 是推送给的引擎（部署同步时是所同步的引擎）；
    `compared` 是这条命令开头那一次数据版本比较，命令行工具与后端两侧的协议版本都取自它。deploy 在 cdk 之前核基础镜像时
    （`base_image_precondition`）后端可能没有记下或读不懂数据版本，那时后端一侧没有值，说明里不写它。"""
    from gherkai_core.data_versions import gherkai_release
    from gherkai_runtime import compose

    protocol_key, caps_key = names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION, names.IMAGE_LABEL_WORKER_CAPABILITIES
    raw_version = labels.get(protocol_key)
    if raw_version is None:
        raise WorkerCommandError(
            f"镜像 {image} 的元数据里没有 worker 协议版本标注（{protocol_key}），读不出镜像的 worker 协议版本。gherkai 发布的"
            f"基础镜像带这个标注，以它为 FROM 构建的镜像会继承。没有推送这个镜像。")
    if _DECIMAL_POSITIVE.fullmatch(raw_version) is None:
        raise WorkerCommandError(
            f"镜像 {image} 的 worker 协议版本标注（{protocol_key}）是 {_label_excerpt(raw_version)}，不是十进制正整数，读不出镜像的"
            f" worker 协议版本。没有推送这个镜像。")
    local = compared.local[names.WORKER_PROTOCOL_FIELD]
    if raw_version != str(local):
        backend = compared.backend.values
        raise WorkerCommandError(data_versions.push_image_mismatch_message(
            image=image, image_version=_label_head(raw_version), cli_version=cli_release, local=local,
            backend=None if backend is None else backend[names.WORKER_PROTOCOL_FIELD]))
    image_version = local
    raw_caps = labels.get(caps_key)
    if raw_caps is None:
        raise WorkerCommandError(
            f"镜像 {image} 的元数据里没有能力标注（{caps_key}），读不出镜像的能力。gherkai 发布的基础镜像带这个标注，以它为 FROM"
            f" 构建的镜像会继承。没有推送这个镜像。")
    try:
        caps = read_record_json(raw_caps)
    except UnreadableJsonValue as exc:
        # 文法合法而读不成的三种照实说是哪一种（ADR 0038「概念模型」节下「镜像标注」段校验规则末项）：读出的对象原样记进对应关系记录，
        # 写不回标准 JSON 的 UTF-8 文本时记录与 list-workers --json 的输出就不是标准 JSON，或在算记录大小、写记录时以编码错误失败
        raise WorkerCommandError(f"镜像 {image} 的能力标注（{caps_key}）里{exc}。没有推送这个镜像。") from exc
    except ValueError:
        caps = None
    if not isinstance(caps, dict):
        raise WorkerCommandError(f"镜像 {image} 的能力标注（{caps_key}）不是 JSON 对象。没有推送这个镜像。")
    violations = compose.capability_violations(caps, engine=engine)
    missing = [v for v in violations if v.rule is compose.CapabilityRule.MISSING]
    wrong_engine = [v for v in violations if v.rule is compose.CapabilityRule.WRONG_ENGINE]
    if wrong_engine and not missing:
        found = wrong_engine[0].found
        shown = found if isinstance(found, str) else json.dumps(found, ensure_ascii=False)
        raise WorkerCommandError(f"镜像 {image} 的能力标注写的引擎是 {shown}，这次推送给的是 {engine}。没有推送这个镜像。")
    if violations:
        listed = missing or violations
        raise WorkerCommandError(
            f"镜像 {image} 的能力标注（{caps_key}）不合本机 {gherkai_release(cli_release, '的')} worker 协议版本 {local} 的约定："
            + "；".join(v.describe() for v in listed) + "。没有推送这个镜像。")
    return image_version, caps


def _record_size_problem(image: str, *, path: str, template_arn: str, worker_protocol_version: int,
                         capabilities: Mapping) -> str | None:
    """按推送写出的形态（`_pushed_record` 经 `_record_json`）算出对应关系记录的大小，这时还没有的 digest、revision ARN 与推送时刻按
    各自形态的最大长度计；超过 SSM 标准参数的上限时给一句说明，否则为 None。过大的记录会让写记录那一步在 revision 注册之后才失败
    （ADR 0038「push-worker 流程」步 2）。"""
    longest = _pushed_record(
        template_arn=template_arn, revision_arn=f"{template_arn.rpartition(':')[0]}:{_LONGEST_REVISION_NUMBER}",
        digest=_LONGEST_DIGEST, pushed_at=_LONGEST_PUSHED_AT, worker_protocol_version=worker_protocol_version,
        capabilities=capabilities)
    size = _ssm_chars(_record_json(longest))
    if size <= SSM_STANDARD_VALUE_MAX_CHARS:
        return None
    caps_size = _ssm_chars(_record_json(capabilities))
    return (f"推送之后要写下的对应关系记录（{path}）至多有 {size} 个字符，超过 SSM 标准参数的上限 {SSM_STANDARD_VALUE_MAX_CHARS}"
            f" 个字符；其中镜像 {image} 的能力标注（{names.IMAGE_LABEL_WORKER_CAPABILITIES}）里的对象占 {caps_size} 个字符。"
            f"没有推送这个镜像。")


def _push_one(image: str, *, engine: str, variant: str, target, provider: str, version: str,
              compared: "data_versions.DataVersionsComparison", container, aws: Aws, clock, out, err) -> PushOutcome:
    """ADR 0038「push-worker 流程」步 2-8 的实现。步 1 的 variant 名校验在 push-worker 命令的入口（`cli.Provider.push_worker`），
    开头的数据版本比对在 `push_worker` 开头；deploy 的基础镜像同步与重派生共用本函数 / `_register_revision`，开头那一项比对归 deploy
    自己（ADR 0037 决策 7「各入口比什么」表 push-worker 一行），所以这里不读数据版本参数，`compared` 是调用方开头那一次比较的结果
    （比镜像的协议版本标注要用两侧的值）。`variant` 是核过的名字（push-worker 的入口核过；基础镜像同步给的是常量 `BASE_VARIANT`），
    ECR 里的 tag 即它，这里不再核。`version` 是执行这次推送的 gherkai 的发行版本（取不到时为 `names.UNKNOWN_RELEASE_VERSION`），
    只作血缘 tag 与说明里的事实。`target` 是发起推送的命令的 `compose.CloudTarget`，`provider` 是前端交来的 entry point 名（说明里给出的
    部署命令用它，`deploy_command`）。

    步 2 的次序：取仓库地址与登录凭据 → 把本地引用打成目标引用 → 对目标引用 inspect → 存在、架构、两个镜像标注 → 记录大小；这些都在
    推送与任何 ECS 调用之前，此前的远程调用只有 SSM 点读（数据版本参数在调用方、模板参数在这里）与取地址的那一次。步 3 再读原 digest、
    用同一份凭据登录，步 4 推送并从推送输出取 digest。

    两个出口（ADR 0041 决策三「哪些是数据」）：做成了什么（tag 原已存在时 digest 的变化、跳过注册）写到 `out`，每一行以引擎与 variant
    开头，deploy 同步两个引擎的 base 时只读 `out` 也分得清是哪一个；过程说明与警告写到 `err`。"""
    prefix = target.prefix
    tag = variant  # ECR 里的 tag 即 variant 名
    repo = names.ecr_repo_name(prefix, engine)
    template_arn = _template_arn(aws, target=target, provider=provider, engine=engine)

    # 步 2：取地址 → 打成目标引用 → 对目标引用 inspect（读到的就是将要推送的那一份，被拒方案「读本地引用的标注、再按名字打 tag 与推送」）
    creds = _ecr_credentials(aws)
    repo_uri = f"{creds.registry}/{repo}"
    pushed_ref = f"{repo_uri}:{tag}"
    try:
        container.tag(image, pushed_ref)
    except LocalImageNotFound as exc:
        raise WorkerCommandError(_local_image_missing(image)) from exc
    info = container.inspect(pushed_ref)
    if not info.exists:
        raise WorkerCommandError(_local_image_missing(image))
    if not info.matches_target_platform():
        if info.multi_platform:
            raise WorkerCommandError(
                f"镜像 {image!r} 在本机是多平台索引，但没有 linux/amd64 的内容可推（worker 固定 linux/amd64，云端 worker 任务是 X86_64）。\n"
                f"重 build 时只构建这一个平台：docker build --platform linux/amd64 -t {image} .\n"
                f"（容器引擎用的是 containerd 镜像存储：多平台镜像只有拉取或构建到本机的平台才有内容。）"
            )
        raise WorkerCommandError(
            f"镜像 {image!r} 的平台是 {info.platform}，worker 固定 linux/amd64（云端 worker 任务是 X86_64）。\n"
            f"重 build 时带上平台：docker build --platform linux/amd64 -t {image} .\n"
            f"（arm Mac 上漏 `--platform` 的后果本来要拖到 Fargate 启动期 `exec format error` 才暴露，"
            f"这里提前拦下。）"
        )
    worker_protocol_version, capabilities = _image_labels(image, info.labels, engine=engine,
                                                          cli_release=_shown_release(version), compared=compared)
    too_big = _record_size_problem(image, path=_mapping_path(prefix, engine, variant), template_arn=template_arn,
                                   worker_protocol_version=worker_protocol_version, capabilities=capabilities)
    if too_big:
        raise WorkerCommandError(too_big)

    previous_digest = _tag_digest(aws.ecr, repo, tag)  # 步 3：必须在 push 之前问
    container.login(creds.registry, creds.username, creds.password)

    # 步 4：推送，digest 的唯一来源是推送输出（推送以非零退出码失败即抛错，走不到这里）
    try:
        digest = container.push(pushed_ref)
    except PushDigestNotFound as exc:
        raise WorkerCommandError(f"{exc}没有注册 revision，也没有写对应关系记录。") from exc
    if previous_digest and previous_digest != digest:
        out(f"{engine}/{variant}：tag {tag} 原已存在，原 digest {names.short_digest(previous_digest)} → 新 digest "
            f"{names.short_digest(digest)}（重推同名 variant 放行；运行中 run 手里的旧 revision 按 digest 指着旧镜像层、不受影响）")

    # 步 5：查重。只在（模板 ARN、digest）二元组一致**且**映射所指的 revision 仍为 ACTIVE 时跳过注册；记录缺失或读不懂按映射缺失
    # 处理（`read_mapping`）；其余一律新注册，不从 family 里复用未被映射的 revision（ADR 0038 步 5 与被拒方案「孤儿复用」）
    mapping = read_mapping(aws.ssm, prefix=prefix, engine=engine, variant=variant)
    # 映射所指的 revision 是否仍为 ACTIVE：既是跳过的条件之一，也决定新注册之后要不要给它打 tag——未确认仍为 ACTIVE
    # 的不打（ADR 0038「不变量」清理 pass 条「注册与回收的竞争」段其三），二元组不一致的分支同样如此
    old_active = mapping is not None and _is_active(aws.ecs, mapping.revision_arn)
    if mapping and mapping.template_arn == template_arn and mapping.digest == digest:
        if old_active:
            # 跳过分支不经过步 7：此前某次交错留下的 tag 在这里就摘，不等到命令末尾的清理
            _clear_retired_at_after_mapping(aws.ecs, mapping.revision_arn, err=err)
            out(f"{engine}/{variant}：映射已指向用当前模板与本 digest 注册的 {_short_arn(mapping.revision_arn)}，跳过注册")
            return PushOutcome(engine=engine, variant=variant, digest=digest,
                               revision_arn=mapping.revision_arn)
        err(f"{engine}/{variant}：未能确认映射所指的 {_short_arn(mapping.revision_arn)} 仍可用"
            f"（可能已注销或已删除），重新注册一个")

    # 步 6：从模板注册新 revision（镜像栏按 digest 引用），写映射之前再读一次
    revision_arn = _register_unretired(aws.ecs, template_arn=template_arn, engine=engine,
                                       image_ref=f"{repo_uri}@{digest}", digest=digest,
                                       variant=variant, version=version, target=target, provider=provider)
    # 步 7：整条换新，两个标注读出的值记进记录
    record = _pushed_record(template_arn=template_arn, revision_arn=revision_arn, digest=digest,
                            pushed_at=clock().isoformat(), worker_protocol_version=worker_protocol_version,
                            capabilities=capabilities)
    _write_mapping_and_retire(aws, prefix=prefix, engine=engine, variant=variant, record=record,
                              replaced=mapping.revision_arn if old_active else None, clock=clock, err=err)
    return PushOutcome(engine=engine, variant=variant, digest=digest,
                       revision_arn=revision_arn)


def _write_mapping_and_retire(aws: Aws, *, prefix: str, engine: str, variant: str, record: Mapping,
                              replaced: str | None, clock, err) -> None:
    """步 7 与步 8（push-worker 与重派生共用）：写映射 → 立即摘除写进映射的 revision 上的 `gherkai:retired-at` →
    给被替换的旧 revision 打 tag。

    `record` 是要写出的整条记录：推送是整条换新的那一条（`_pushed_record`），重派生是在原记录上改写的那一条（`_rederived_record`）。
    `replaced` 为 None 即没有要退休的旧 revision（映射原本缺失，或未确认所指的 revision 仍为 ACTIVE：这样的不打，
    ADR 0038「不变量」清理 pass 条「注册与回收的竞争」段其三）。打 tag 的时刻在写映射成功之后、紧邻请求之前现读，
    于是不早于旧 revision 离开这条映射（同条「时钟（实装要求）」段）。摘除与打 tag 失败时的警告写到诊断出口 `err`。
    """
    revision_arn = record["revision_arn"]
    _put_ssm(aws.ssm, _mapping_path(prefix, engine, variant), _record_json(record))
    _clear_retired_at_after_mapping(aws.ecs, revision_arn, err=err)
    if replaced and replaced != revision_arn:
        _retire(aws.ecs, replaced, clock=clock, err=err)


def push_worker(image: str, *, engine: str, variant: str, set_default: bool = False,
                cli_version: str | None, target, provider: str, container,
                aws: Aws | None = None, clock=None, out=print, err=_to_stderr) -> int:
    """`gherkai deploy push-worker <本地镜像> --engine <e> --variant <v> [--set-default]` → 退出码。

    八步见 ADR 0038「push-worker 流程」。**一次一个引擎**（两引擎镜像本就分别 build，被拒方案「一次收两个引擎」）。
    `clock` 是时钟函数（缺省本机时钟）：推送时间与退休时刻在用到的那一刻现读，不用命令开始时的时刻。
    `cli_version` 为 None 时与前端取不到发行版本时交来的值同样处理（`_cli_release`）。`target` 是 provider 解析出的
    `compose.CloudTarget`：前缀、region 与 profile 都取自它，说明里给出的部署命令也按它带上定位的一段；`provider` 是前端交来的
    entry point 名，那些命令的 `--provider` 带它（`deploy_command`）。
    `variant` 是命令的入口（`cli.Provider.push_worker`）核过的名字：那是不读 AWS 的入参校验，排在选容器引擎与解析 `target` 之前，
    推送路径上只核这一处。
    两个出口（ADR 0041 决策三「哪些是数据」）：做成了什么写到 `out`（缺省标准输出），即推送与注册的结果、默认指针的改写、清理回收的
    revision 与末尾点名引擎、variant、tag、digest 与 revision 的那一块；命令为什么停下、警告、过程说明与给读者的下一步（末尾「提交时用
    --worker-variant」那一句）写到 `err`（缺省标准错误）。
    """
    prefix = target.prefix
    cli_version = _cli_release(cli_version)
    if aws is None:
        aws = _connect(region=target.region, profile=target.profile, err=err)
        if aws is None:
            return EXIT_PRECONDITION
    clock = clock or _utc_now

    # 步 1：开头读一次数据版本参数，先比云端后端接口版本，再用同一次读数比本命令行工具自己的 worker 协议版本（ADR 0037 决策 7
    # 「各入口比什么」，ADR 0038「push-worker 流程」步 1）；比不上即以退出码 2 结束，没有放行的选项
    compared = _interface_gate(prefix=prefix, cli_version=cli_version, ssm=aws.ssm, err=err)
    if isinstance(compared, int):
        return compared
    mismatch = compared.mismatch(names.WORKER_PROTOCOL_FIELD)
    if mismatch is not None:
        err(data_versions.push_mismatch_message(mismatch, cli_version=_shown_release(cli_version),
                                                release=_backend_release(prefix, aws.ssm)))
        return EXIT_PRECONDITION
    # 容器引擎探活排在数据版本比对之后：数据版本比不上的部署方要处理的是版本，不该先被要求装容器引擎
    probe = container.probe()
    if probe:
        err(probe)
        return EXIT_PRECONDITION

    try:
        result = _push_one(image, engine=engine, variant=variant, target=target, provider=provider, version=cli_version,
                           compared=compared, container=container, aws=aws, clock=clock, out=out, err=err)
        if set_default:
            _set_default(aws, target=target, provider=provider, variant=variant, engine=engine, out=out, err=err)
    except (WorkerCommandError, ContainerError) as exc:
        err(str(exc))
        return EXIT_PRECONDITION
    except Exception as exc:  # 凭证/权限/region/网络：对部署方是「先修凭证」，与前置同一类、不该抛 traceback
        err(f"AWS 调用失败：{exc}\n需要部署方权限（向 worker 镜像 ECR 仓库推送所需的 ecr:BatchCheckLayerAvailability/"
            f"InitiateLayerUpload/UploadLayerPart/CompleteLayerUpload/PutImage，另需 ecr:GetAuthorizationToken/DescribeImages、"
            f"ecs:RegisterTaskDefinition/ListTaskDefinitions/DescribeTaskDefinition/TagResource/UntagResource、"
            f"iam:PassRole、SSM 读写 /{prefix}backend/*、运行记录表的 DescribeTable 与索引 Query），以及可用的凭证/region。")
        return EXIT_PRECONDITION
    cleanup_pass(prefix=prefix, engines=names.ENGINES, ssm=aws.ssm, ecs=aws.ecs, ddb=aws.ddb,
                 clock=clock, out=out, err=err)
    out(f"\n✓ {engine} / variant {result.variant}\n"
        f"  tag       {result.variant}\n"
        f"  digest    {result.digest}\n"
        f"  revision  {result.revision_arn}")
    err(f"提交时用 --worker-variant {result.variant}")
    return EXIT_OK


def _interface_gate(*, prefix: str, cli_version: str, ssm, err):
    """push-worker 与 list-workers 开头的第一项 AWS 读：读一次后端记下的数据版本，比云端后端接口版本（ADR 0037 决策 7「各入口比什么」
    表首行）。比得上时返回这一次的比较结果：push-worker 用同一次读数接着比协议版本，list-workers 从同一次读数取后端的 worker 协议版本、
    写进表头与 `--json`，都不另读（ADR 0038「命令族」节「前置」条）；否则给一句说明、返回退出码 2。

    读与比、说明都与云端各命令开头同一处（`gherkai_runtime.data_versions`）：读不到数据版本、读不懂、接口版本不同各一句，另读一次版本戳
    放进说明；读参数本身失败（凭证、权限、网络）给点名参数与区域的那一句。说明里的区域取这个 ssm client 实际所在的区域。说明都写到
    诊断出口 `err`。"""
    try:
        compared = data_versions.compare_with_backend(prefix=prefix, region=ssm.meta.region_name, ssm=ssm)
    except data_versions.DataVersionsReadError as exc:
        err(str(exc))
        return EXIT_PRECONDITION
    if compared.mismatch(names.BACKEND_INTERFACE_FIELD) is not None:
        err(data_versions.interface_problem_message(compared, cli_version=_shown_release(cli_version),
                                                   release=_backend_release(prefix, ssm)))
        return EXIT_PRECONDITION
    return compared


def _backend_release(prefix: str, ssm) -> "data_versions.BackendRelease":
    """另读一次后端版本戳（ADR 0037 决策 7「版本戳另读」）：接口版本比不上时放进说明；list-workers 比得上时也读它，后端记下的发行版本
    写进文本形态的表头。"""
    return data_versions.read_backend_release(prefix=prefix, region=ssm.meta.region_name, ssm=ssm)


def _cli_release(cli_version: str | None) -> str:
    """`push_worker` 与 `list_workers` 开头的一步：命令行工具自己的发行版本归成一个值。前端取不到时交来的是
    `names.UNKNOWN_RELEASE_VERSION`（`cli.Provider._cli_version`）；直接调用时给的 None 与空串同样归成它，之后血缘 tag
    `gherkai:version` 与输出用的都是归好的值。"""
    return cli_version or names.UNKNOWN_RELEASE_VERSION


def _shown_release(cli_version: str) -> str | None:
    """说明里命令行工具一侧的发行版本（收 `_cli_release` 归好的值）：`names.UNKNOWN_RELEASE_VERSION` 按取不到处理，给 None，
    说明里写「未知」（ADR 0037 决策 6「版本戳」）。"""
    return None if cli_version == names.UNKNOWN_RELEASE_VERSION else cli_version


def _set_default(aws: Aws, *, target, provider: str, variant: str, engine: str, out, err) -> None:
    """`--set-default`：写默认指针 + **没有读到该 variant 在其它引擎上的有效登记时警告不拦**（ADR 0038 步 7）。

    不硬要求每个引擎都有（被拒方案「`--set-default` 硬要求 variant 在每个引擎都存在」）：与 preflight
    「按本 run 用到的引擎判」同一判据，单引擎团队不该被逼着凭空推另一个引擎的镜像。
    有效登记只看对应关系记录本身：记录在、读得懂（`read_mapping`），不另核 revision 与 ECR 镜像。警告只陈述读到的、
    不预告提交时的结果，那几项由提交时的存在性核对判（ADR 0038「运行时与 preflight」节）。警告里的推送命令带前端交来的 provider 名与
    这条 push-worker 的定位的一段（`deploy_command`）。默认指针已设为什么写到 `out`，警告写到 `err`。
    """
    prefix = target.prefix
    _put_ssm(aws.ssm, names.ssm_path(prefix, names.WORKER_DEFAULT_KEY), variant)
    out(f"默认指针已设为 {variant}（提交时不给 --worker-variant 即用它）")
    for other in names.ENGINES:
        if other == engine:
            continue
        if read_mapping(aws.ssm, prefix=prefix, engine=other, variant=variant) is None:
            push = deploy_command(target, "push-worker", f"<镜像> --engine {other} --variant {variant}", provider=provider)
            err(f"警告：没有读到 variant `{variant}` 在 {other} 上的有效登记。"
                f"\n     要在 {other} 上使用这个 variant，用 {push} 推送。")


# ---------------------------------------------------------------------------
# `gherkai deploy` 的 worker 镜像四步（第 1 步是 stack 资源；后三步 + 清理在这里）
# ---------------------------------------------------------------------------

def sync_base(*, target, provider: str, engines, version: str, compared: "data_versions.DataVersionsComparison", container,
              aws: Aws, clock, out, err) -> list[PushOutcome]:
    """第 2 步：从 GHCR 拉当前版本基础镜像、走 push-worker 同一条内部路径推成 variant `base`（ECR 里的 tag 即 `base`）。

    同一条路径即推送之前在目标引用上读出并校验两个镜像标注（能力标注里的引擎须是所同步的那个引擎）、digest 取自推送输出、记录里记下
    协议版本与能力（`_push_one`）；不做 push-worker 开头那一项比对，`compared` 是部署后三步开头那一次比较的结果（ADR 0038「gherkai
    deploy 的 worker 镜像四步」第 2 步）。标注不合、拉取失败都抛出，由 `run_deploy_steps` 按「四步的失败语义」以退出码 1 结束。
    协议版本要变的部署在 cdk 之前已核过一次拉取与标注（`base_image_precondition`），这里照旧拉取、在目标引用上校验。

    **非纯发行版（`.dev`/`.post`/本地段）没有 GHCR 基础镜像**——那些版本由 tag 之后的 commit 派生、不可能发布
    （ADR 0037 决策 2b），拉必然失败；取不到发行版本时（`version` 为 `names.UNKNOWN_RELEASE_VERSION`，例如直接从源码执行）
    同样没有可取的那一份。此时打一条明确警告、**跳过本步继续第 3/4 步**：contributor 在自己的 dev 树上部署是正常用法，
    把 deploy 变成硬失败会逼他们绕过命令手工推。两种情形的原因不同，警告各说各的（ADR 0038「`gherkai deploy` 的 worker
    镜像四步」第 2 步）；取不到时版本写「未知」、不显示字面量（ADR 0037 决策 7 总则 2）。说明里给出的部署命令带前端交来的 provider
    名与这次 deploy 的定位的一段（`deploy_command`）。
    跳过时的警告与每个引擎的同步标题是诊断与过程，写到 `err`；推送的结果经 `_push_one` 写到 `out`。
    """
    from gherkai_runtime import compose

    if not compose.is_pure_release(version):
        if version == names.UNKNOWN_RELEASE_VERSION:
            reason, lead = "CLI 版本未知（取不到发行版本，例如直接从源码执行）", "从源码执行时要能运行"
        else:
            reason, lead = f"CLI 版本 {version} 不是纯发行版（含 .dev/.post/本地段）", "dev 版要能运行"
        push = deploy_command(target, "push-worker", f"<镜像> --engine <e> --variant {BASE_VARIANT}", provider=provider)
        err(f"警告：{reason}——GHCR 上不存在对应基础镜像，跳过基础镜像同步。\n"
            f"     {lead}：本地 build 一份镜像后 `{push}`（默认指针缺失时会初始化为 base；已设为别的 variant 时，提交时用 "
            f"`--worker-variant base`，或推那个同名 variant）。")
        return []
    results = []
    for engine in engines:
        ref = _base_image_ref(engine, version)
        err(f"\n== 基础镜像同步 {engine}：{ref} ==")
        _pull_base_image(container, engine=engine, ref=ref)
        results.append(_push_one(ref, engine=engine, variant=BASE_VARIANT, target=target, provider=provider, version=version,
                                 compared=compared, container=container, aws=aws, clock=clock, out=out, err=err))
    return results


def _base_image_ref(engine: str, version: str) -> str:
    """这次部署的发行版本在 GHCR 上的那一份基础镜像（发行版本在这里是取哪一份的缺省，ADR 0038「`gherkai deploy` 的 worker 镜像
    四步」第 2 步）。"""
    return f"{GHCR_BASE_IMAGE.format(engine=engine)}:{version}"


def _pull_base_image(container, *, engine: str, ref: str) -> None:
    """拉基础镜像的 linux/amd64 那一份（cdk 之前的前提核对与 cdk 之后的同步共用）。失败抛 `WorkerCommandError`，说明只给出拉的是哪一份
    与容器引擎的原话，不断定原因：可能是这个版本的基础镜像还没有发布，也可能是出网、限流或鉴权，命令分不清；也不预告重新执行的结果
    （ADR 0038「四步的失败语义」）。"""
    try:
        container.pull(ref, platform=TARGET_PLATFORM)
    except ContainerError as exc:
        raise WorkerCommandError(f"拉不到 {engine} 的基础镜像 {ref}：{exc}") from exc


def base_image_precondition(*, engines, version: str, compared: "data_versions.DataVersionsComparison", container,
                            err=_to_stderr) -> str | None:
    """deploy 在调用 cdk 之前核基础镜像同步的两项前提（ADR 0038「`gherkai deploy` 的 worker 镜像四步」第 2 步，ADR 0037 决策 7
    「`deploy` 入口的检查」）：容器引擎可用；每个引擎的基础镜像拉得到，拉下来之后对这个引用 `inspect`，按推送同一处规则校验两个镜像
    标注（`_image_labels`，能力标注里的引擎须是所同步的那个引擎）。都成立给 None；按先后有一项不成即停，给出那一项的说明：容器引擎或
    拉取的原话，或标注哪里不合，不断定原因。只用容器引擎拉取与读取，不调用 AWS、不打 tag、不登录、不推送，不改动账户。

    读的是拉下来的那个引用：打成目标引用要先取仓库地址，那是一次 AWS 调用，这里不需要它。这里核的是前提，推成 `base` 的那一份由
    cdk 之后的同步照旧经推送流程再拉一次、在目标引用上再校验一次（`sync_base`），不依赖两次拉到同一份内容：已发行版本的基础镜像可以
    重新构建、推到同一个 tag 上（ADR 0037 决策 8「tag 触发全链」③）。部署对镜像做的事不因这项核对而变（ADR 0038「与版本升级的
    交互」）。`compared` 是 deploy 入口检查的那一次比较（后端的协议版本与本次的不同，或没有记下、读不懂），比镜像的协议版本标注要用
    它；`version` 是这次部署的纯发行版本。拉取每个引擎的基础镜像之前经 `err` 给一行标题（过程，写到标准错误）。"""
    probe = container.probe()
    if probe:
        return probe
    for engine in engines:
        ref = _base_image_ref(engine, version)
        err(f"\n== 核对基础镜像 {engine}：{ref} ==")
        try:
            _pull_base_image(container, engine=engine, ref=ref)
            info = container.inspect(ref)
            if not info.exists:
                return f"拉下 {engine} 的基础镜像 {ref} 之后，本机读不到这个镜像。"
            _image_labels(ref, info.labels, engine=engine, cli_release=_shown_release(version), compared=compared)
        except (WorkerCommandError, ContainerError) as exc:
            return str(exc)
    return None


def init_default_pointer(*, target, provider: str, aws: Aws, out, err) -> str:
    """第 3 步：默认指针缺失 → `base`；**已存在则不动**（ADR 0038「默认指针不自动重置」——它记的是团队意图，
    升级时重置回 base 会抹掉它，被拒方案有专条）。缺失只指参数不存在：读到的任何值都算已存在（`read_default_variant` 不去空白）。
    已存在的值整串经 `compose.check_worker_default` 核（与提交时解析默认指针、doctor 的默认 variant 一行、list-workers 表头同一处
    校验，说明的事实部分也是同一句：点名参数、读到的值与应有的形态、由谁写入）：不合法时照样不改写，说明之后接重设的命令，不称它为
    variant；重设的命令带前端交来的 provider 名与这次 deploy 的定位的一段（`deploy_command`）。初始化或保留了哪个值写到 `out`，不合法
    时的警告写到 `err`。"""
    from gherkai_runtime import compose

    prefix = target.prefix
    current = read_default_variant(aws.ssm, prefix)
    if current is not None:
        try:
            compose.check_worker_default(prefix, current)
        except compose.WorkerDefaultInvalid as exc:
            reset = deploy_command(target, "push-worker", "<镜像> --engine <e> --variant <名> --set-default", provider=provider)
            err(f"警告：{exc}\n     部署不改动已有的默认设置，这个值照原样保留。要重设，用 {reset}。")
            return current
        out(f"已保留默认 worker 镜像 variant `{current}`（部署不改动已有的默认设置）")
        return current
    _put_ssm(aws.ssm, names.ssm_path(prefix, names.WORKER_DEFAULT_KEY), BASE_VARIANT)
    out(f"默认 worker 镜像 variant 初始化为 `{BASE_VARIANT}`（官方基础镜像，未定制）")
    return BASE_VARIANT


def rederive_variants(*, target, provider: str, engines, version: str, aws: Aws, clock, out, err) -> list[PushOutcome]:
    """第 4 步：用**当前模板 + 映射里记录的 digest** 重注册需要更新的 variant 的 revision（镜像一个字节不动）。

    为何必须（ADR 0038 被拒方案「deploy 改模板后不重派生既有 variant」）：revision 是不可变快照、无继承——
    deploy 调了 cpu / stopTimeout 后，旧 variant 会一直以旧配置运行直到有人想起来重推。幂等。
    跳过的判据同 push-worker 步 5：映射记录的模板 ARN 与当前模板一致、且所指 revision 仍为 ACTIVE 才跳过，并在确认之后
    摘一次 `gherkai:retired-at`；未能确认所指 revision 仍为 ACTIVE 时按映射缺失处理、新注册，且不给它打 tag。**不在 family 里
    匹配已有的 revision**（被拒方案「孤儿复用」）：中断在注册与写映射之间时，重新执行再注册一批，前一批由清理回收。
    改写记录时先读、再改、再写（`_rederived_record`）：只换模板与 revision，`pushed_at`（它记的是镜像推上去的时刻）、协议版本、能力与
    不认识的键照原样保留，重派生没碰镜像；读不懂的记录不改写（`engine_mappings` 不给出它）。`target` 是这次 deploy 的
    `compose.CloudTarget`，`provider` 是前端交来的 entry point 名（说明里给出的部署命令用它，`deploy_command`）。
    各 variant 更新成了什么、无需更新写到 `out`；摘除与打 tag 失败时的警告写到 `err`。
    """
    prefix = target.prefix
    results: list[PushOutcome] = []
    # 全部对应关系记录只枚举一次（要翻页），各引擎的筛选共用：每个引擎只改自己那些记录，故这份快照与逐引擎重读等价。
    # 遍历的是这个引擎的全部记录，不按发行版本筛（ADR 0038「`gherkai deploy` 的 worker 镜像四步」第 4 步）。
    params = list(_iter_variant_params(aws.ssm, prefix))
    for engine in engines:
        template_arn = _template_arn(aws, target=target, provider=provider, engine=engine)
        # repo URI 只依赖（模板，引擎），故**每引擎至多算一次**、到第一个需要注册的 variant 才算：放进循环会让
        # 待重派生的每个 variant 多打一次模板 describe，整个引擎无事可做时连这一次也不打。
        repo_uri: str | None = None
        for mapping in engine_mappings(params, prefix=prefix, engine=engine):
            # 同 push-worker 步 5：既是跳过的条件之一，也决定替换之后要不要给旧 revision 打 tag（未确认仍为 ACTIVE 的不打）
            old_active = _is_active(aws.ecs, mapping.revision_arn)
            if mapping.template_arn == template_arn and old_active:
                _clear_retired_at_after_mapping(aws.ecs, mapping.revision_arn, err=err)
                continue
            if repo_uri is None:
                repo_uri = _repo_uri_from_template(aws.ecs, template_arn=template_arn, engine=engine, target=target,
                                                   provider=provider)
            new_arn = _register_unretired(aws.ecs, template_arn=template_arn, engine=engine,
                                          image_ref=f"{repo_uri}@{mapping.digest}", digest=mapping.digest,
                                          variant=mapping.variant, version=version, target=target, provider=provider)
            _write_mapping_and_retire(aws, prefix=prefix, engine=engine, variant=mapping.variant,
                                      record=_rederived_record(mapping, template_arn=template_arn, revision_arn=new_arn),
                                      replaced=mapping.revision_arn if old_active else None, clock=clock, err=err)
            if old_active:
                out(f"{engine}/{mapping.variant} 的 worker 运行配置已按本次部署更新为 {_short_arn(new_arn)}"
                    f"（旧配置 {_short_arn(mapping.revision_arn)} 已标记待清理）")
            elif mapping.template_arn == template_arn:
                out(f"{engine}/{mapping.variant} 原用的 worker 运行配置 {_short_arn(mapping.revision_arn)} 未能确认仍可用"
                    f"（可能已注销或已删除），已按记录的镜像重新注册为 {_short_arn(new_arn)}")
            else:
                out(f"{engine}/{mapping.variant} 的 worker 运行配置已按本次部署更新为 {_short_arn(new_arn)}")
            results.append(PushOutcome(engine=engine, variant=mapping.variant,
                                       digest=mapping.digest, revision_arn=new_arn))
    if not results:
        out("各 variant 的 worker 运行配置已是最新，无需更新")
    return results


def _repo_uri_from_template(ecs, *, template_arn: str, engine: str, target, provider: str) -> str:
    """模板 container 的镜像栏 → 本引擎的 ECR repo URI（`<registry>/<repo>`）。

    重派生**不推镜像、不登录**，故 registry host 只能从这里学：模板的镜像栏是 CDK 建的 `<repo-uri>:latest`
    占位（ADR 0038「模板 revision」）。`:` 只在最后一段（ECR host 无端口）才是 tag 分隔符，故按最后一个 `/` 之后找。
    `target` 与 `provider` 只用在取不到时说明里给出的部署命令（`deploy_command`）。
    """
    td, _ = _describe_revision(ecs, template_arn)
    wanted = names.container_name(engine)
    for c in td.get("containerDefinitions") or []:
        if c.get("name") != wanted:
            continue
        ref = str(c.get("image") or "")
        ref = ref.split("@", 1)[0]                       # 万一模板已是 digest 形态
        head, _, last = ref.rpartition("/")
        return f"{head}/{last.split(':', 1)[0]}" if head else last.split(":", 1)[0]
    raise WorkerCommandError(
        f"模板 revision {template_arn} 里没有名为 {wanted!r} 的 container，取不到 ECR repo——"
        f"重新运行 `{deploy_command(target, rest='…', provider=provider)}`。")


def _steps_unfinished(target, *, provider: str) -> str:
    """cdk 之后三步没有做完时的收尾句（ADR 0038「四步的失败语义」）：陈述 stack 已生效，排除原因后可以重新执行；不预告重新执行
    会做到哪一步、结果怎样——原因没有排除时（如模板参数被改动过）重新执行仍会在同一处结束。重新执行的命令带前端交来的 provider 名
    与这次 deploy 的定位的一段（`deploy_command`）。"""
    return ("stack 已生效；worker 镜像步骤未完成。排除上面的原因之后可以重新执行 "
            f"`{deploy_command(target, rest='…', provider=provider)}`。")


def run_deploy_steps(*, target, provider: str, version: str, container, engines=None,
                     aws: Aws | None = None, clock=None, out=print, err=_to_stderr) -> int:
    """`gherkai deploy` 的 worker 镜像第 2/3/4 步 + 清理 pass（第 1 步是 stack 资源、随 cdk 事务）。

    **不经 push-worker 开头的数据版本比对**，开头另读一次数据版本参数（建连之后、容器引擎探活之前），与本次的三个常量比（ADR 0037
    决策 7「`deploy` 入口的检查」末条）：cdk 成功之后参数就是本次的值，比得上；比不上（通常是检查之后另有一次部署改了后端，说明不
    断定原因）时后三步与清理都不做，接着做会把与后端协议版本不同的镜像推成 `base`。比不上时的说明不给重新执行的提示（ADR 0038
    「四步的失败语义」写明的例外），读取本身失败时接共用的收尾句。
    失败 → 以退出码 1 结束且点明「stack 已生效」：cdk 已经改了账户，退出码 2（即什么都没发生）会误导。
    两个出口（ADR 0041 决策三「哪些是数据」）：各步做成了什么写到 `out`（缺省标准输出），失败的说明、警告与各步的标题写到 `err`（缺省
    标准错误），所以某一步失败时标准输出上只有失败之前已经做成的结果。`target` 是这次 deploy 的 `compose.CloudTarget`（与 cdk 用的同一个），
    `provider` 是前端交来的 entry point 名（说明里给出的部署命令用它，`deploy_command`），`version` 是这次部署的发行版本。
    """
    from gherkai_runtime import compose

    if aws is None:
        aws = _connect(region=target.region, profile=target.profile, err=err)
        if aws is None:
            # 本函数只在 cdk 成功之后执行，故按本函数契约（见 docstring）给退出码 1 并点明 stack 已生效：
            # 账户已被改动，退出码 2（即什么都没发生）会误导。
            err(_steps_unfinished(target, provider=provider))
            return EXIT_FAILED
    clock = clock or _utc_now
    engines = tuple(engines or names.ENGINES)

    region = aws.ssm.meta.region_name
    try:
        compared = data_versions.compare_with_backend(prefix=target.prefix, region=region, ssm=aws.ssm)
    except data_versions.DataVersionsReadError as exc:
        err(f"{exc.fact}\n{_steps_unfinished(target, provider=provider)}")
        return EXIT_FAILED
    if compared.mismatches:
        err(data_versions.deploy_after_cdk_message(compared, cli_version=_shown_release(version),
                                                   release=_backend_release(target.prefix, aws.ssm)))
        return EXIT_FAILED

    # 容器引擎只有第 2 步（同步基础镜像 pull/push）用；非纯发行版本步会整步跳过（见 `sync_base`），此时不探活——
    # contributor 在没装 docker 的机器上 deploy dev 版，第 3/4 步照样收敛，不为用不到的东西给退出码 1。
    # （纯发行版则 deploy 的机器必须有容器引擎；「免容器引擎的 registry 直拷」是 ADR 0038 重议闸门里的加法。）
    if compose.is_pure_release(version):
        probe = container.probe()
        if probe:
            err(f"{probe}\n同步基础镜像要 pull/push，deploy 的机器需要容器引擎。\n{_steps_unfinished(target, provider=provider)}")
            return EXIT_FAILED
    try:
        sync_base(target=target, provider=provider, engines=engines, version=version, compared=compared,
                  container=container, aws=aws, clock=clock, out=out, err=err)
        init_default_pointer(target=target, provider=provider, aws=aws, out=out, err=err)
        rederive_variants(target=target, provider=provider, engines=engines, version=version, aws=aws, clock=clock, out=out,
                          err=err)
    except Exception as exc:  # 含 AWS 侧异常：cdk 已改过账户，一律归「四步失败」这一类、不抛 traceback
        err(f"{exc}\n{_steps_unfinished(target, provider=provider)}")
        return EXIT_FAILED
    cleanup_pass(prefix=target.prefix, engines=engines, ssm=aws.ssm, ecs=aws.ecs, ddb=aws.ddb, clock=clock, out=out, err=err)
    return EXIT_OK


# ---------------------------------------------------------------------------
# list-workers
# ---------------------------------------------------------------------------

def list_workers(*, target, provider: str, cli_version: str | None, engines=None,
                 aws: Aws | None = None, out=print, err=_to_stderr, as_json: bool = False) -> int:
    """按引擎列全部 variant，每个（引擎，variant）一行：digest、推送时间、镜像的 worker 协议版本与能力、revision；加上默认指针与
    待清理、孤儿 revision。

    列出的是每个引擎的全部对应关系记录，不按发行版本筛（ADR 0038「命令族」节 list-workers 条）；读不懂的记录不列（判据与提交、重派生
    同一处，`compose.parse_worker_variant_record`）。开头比云端后端接口版本（`_interface_gate`），不比命令行工具自己的协议版本（ADR 0037
    决策 7「各入口比什么」）；那一次读到的后端 worker 协议版本进表头与 `--json`，不另读。人读表里镜像的协议版本与后端的不同时在那一格
    标出；能力各列经 `compose.record_capability_labels` 解读，记录里的协议版本与命令行工具的不同、或能力对象不合命令行工具的约定时
    显示 `-`。`--json` 原样带出记录里的协议版本与能力对象，不解读也不校验。后端记下的发行版本只在文本形态的表头里，所以只在文本形态
    另读一次版本戳（ADR 0037 决策 7「版本戳另读」），它的读数不影响退出码。
    `cli_version` 只用于接口版本比不上时的说明；为 None 时与前端取不到发行版本时交来的值同样处理（`_cli_release`）。`target` 是
    provider 解析出的 `compose.CloudTarget`，人读输出里给出的部署命令按它带上定位的一段，`--provider` 带前端交来的 `provider`
    （`deploy_command`）。
    两个出口（ADR 0041 决策三）：读到的内容（`--json` 文档，或人读的表头、表头之下对默认指针的说明、各引擎的表与待清理各行）写到
    `out`；连不上 AWS、接口版本比不上与读失败的说明写到 `err`，带不带 `--json` 一样。
    """
    prefix = target.prefix
    cli_version = _cli_release(cli_version)
    engines = tuple(engines or names.ENGINES)
    if aws is None:
        aws = _connect(region=target.region, profile=target.profile, err=err)
        if aws is None:
            return EXIT_PRECONDITION
    compared = _interface_gate(prefix=prefix, cli_version=cli_version, ssm=aws.ssm, err=err)
    if isinstance(compared, int):
        return compared
    # 接口版本比得上即读到了三个值（后端没有记下或读不懂时三个号都比不上，已在上面结束）
    backend_protocol = compared.backend.values[names.WORKER_PROTOCOL_FIELD]
    try:
        default = read_default_variant(aws.ssm, prefix)
        # `worker-variant/` 根下的全部参数只枚举一次（GetParametersByPath 每页 10 条要翻页）：孤儿对账用的 `mapped` 与
        # 各引擎的筛选共用这一份物化结果；`mapped` 与清理 pass 经同一个函数算出（`_referenced_arns`），不按路径形态筛
        params = list(_iter_variant_params(aws.ssm, prefix))
        mapped = _referenced_arns(params)
        doc: dict = {"prefix": prefix, "backend_worker_protocol_version": backend_protocol, "default_variant": default,
                     "engines": {}}
        for engine in engines:
            family = names.task_def_name(prefix, engine)
            mappings = engine_mappings(params, prefix=prefix, engine=engine)
            doc["engines"][engine] = {
                "family": family, "ecr_repo": names.ecr_repo_name(prefix, engine),
                "variants": [{"variant": m.variant, "tag": m.variant, "digest": m.digest, "pushed_at": m.pushed_at,
                              "revision_arn": m.revision_arn, "template_arn": m.template_arn,
                              "worker_protocol_version": m.worker_protocol_version, "capabilities": m.capabilities}
                             for m in mappings],
                "pending_cleanup": _pending_cleanup(aws, family=family, mapped=mapped),
            }
    except Exception as exc:  # 读侧命令：连不上/没权限也别抛 traceback（同 provider 其余读侧的口径）
        err(f"读不到 worker 镜像状态（SSM/ECS）：{exc}")
        return EXIT_PRECONDITION
    if as_json:  # 机读形态（ADR 0041 决策三）：同一份 doc、不另拼
        out(json.dumps(doc, ensure_ascii=False, indent=2))
        return EXIT_OK
    release = data_versions.backend_release_fact(_backend_release(prefix, aws.ssm))
    shown_default, default_note = _default_variant_text(default, target, provider=provider)
    out(f"prefix {prefix}    后端的 worker 协议版本 {backend_protocol}    {release}    默认 variant {shown_default}")
    if default_note is not None:
        out(default_note)
    for engine, info in doc["engines"].items():
        out(f"\n== {engine}（family {info['family']}，ECR repo {info['ecr_repo']}）==")
        variants = info["variants"]
        if not variants:
            push = deploy_command(target, "push-worker", f"<镜像> --engine {engine} --variant <名>", provider=provider)
            out(f"  （还没有任何 variant——`{deploy_command(target, rest='…', provider=provider)}` 会同步基础镜像，或用 `{push}` 推一个）")
        else:
            rows = [_variant_row(engine, v, default=default, backend_protocol=backend_protocol) for v in variants]
            out(render_table(_VARIANT_COLUMNS, rows, wrap=(_VARIANT_COLUMNS.index("支持的测试目标"),)))
        # 待清理条目分已退休与孤儿两类、字段不同，不构成同结构的清单，按 ADR 0047 保持逐行输出、不手工对齐列。
        for item in info["pending_cleanup"]:
            if item["reason"] == "retired":
                out(f"  待清理 {_short_arn(item['revision_arn'])}  已退休 {_pending_time_text(item['retired_at'])}"
                    f"（variant {item['variant']}）")
            else:
                registered = item["registered_at"]
                out(f"  待清理 {_short_arn(item['revision_arn'])}  孤儿：没有任何对应关系记录引用"
                    f"（variant {item['variant']}，注册于 {'?' if registered is None else _pending_time_text(registered)}）")
    return EXIT_OK


def _pending_time_text(recorded: str) -> str:
    """待清理一行里的时刻（`--json` 那一项里的 ISO 串）：读得出带时区的时刻时换算到本机时区（`textui.local_time_text`，人读输出里的
    时刻都是这一种写法），读不成时原样给出。读法与清理 pass 读 `gherkai:retired-at` 同一处（`_parse_ts`）。"""
    instant = _parse_ts(recorded)
    return (local_time_text(instant) if instant is not None else None) or recorded


def _pending_cleanup(aws: Aws, *, family: str, mapped: set) -> list[dict]:
    """待清理条目：带血缘 tags、不在任何对应关系记录里的 ACTIVE revision，判据与清理 pass 的候选判据是同一份
    （`mapped` 是 `worker-variant/` 根下全部参数引用的 revision ARN 集合，调用方经 `_referenced_arns` 算一次）。
    列出来才可解释「为什么 family 里 revision 比 variant 多」。
    机读行 {revision_arn, reason: retired|orphan, variant, retired_at, registered_at}；文本渲染在 list_workers。

    `reason` 是 retired / orphan 闭集（ADR 0038「命令族」节 list-workers 条）：带 `gherkai:retired-at` 的为 retired，
    `retired_at` 即静默期的起点，替换映射时打上的与清理 pass 补打的不区分；还没有这个 tag 的为 orphan（`retired_at`
    为 null），之后的清理在它的注册时刻早于那一趟读映射的时刻时给它补打。仍在某个映射里的 revision 不列，即使它带着
    `retired-at`：那是之后的清理会摘掉的 tag，它是在用的 revision。"""
    items: list[dict] = []
    for rev in scan_family(aws.ecs, family):
        if not rev.has_lineage or rev.arn in mapped:
            continue
        # registered_at 是 datetime → 转 ISO 串：doc 要能 json.dumps（真 AWS 返 registeredAt，moto 不返——单测照不出）
        reg = rev.registered_at.isoformat() if rev.registered_at else None
        retired_at = rev.tags.get(names.TAG_RETIRED_AT) or None
        items.append({"revision_arn": rev.arn, "reason": "retired" if retired_at else "orphan",
                      "variant": rev.tags.get(names.TAG_VARIANT, "?"), "retired_at": retired_at,
                      "registered_at": reg})
    return items


# list-workers 人读表的列（ADR 0038「命令族」节 list-workers 条）。默认 variant 在 variant 列以 ` *` 标出（表头写明）；ECR 里的 tag 就是
# variant 名，不另列。
_VARIANT_COLUMNS = ("variant", "digest", "推送时间（本地）", "worker 协议版本", "支持的测试目标", "会话预热", "revision")


def _variant_row(engine: str, v: Mapping, *, default: str | None, backend_protocol: int) -> list[str]:
    """list-workers 表里一个（引擎，variant）的一行，`v` 是 `--json` 里的那一项。镜像的协议版本与后端的不同时在那一格标出；能力各列
    不解读时（`compose.record_capability_labels` 给 None）显示 `-`。只陈述记录里的事实，不预告用它提交会怎样。"""
    from gherkai_runtime import compose

    protocol = v["worker_protocol_version"]
    labels = compose.record_capability_labels(protocol, v["capabilities"], engine=engine)
    return [v["variant"] + (" *" if v["variant"] == default else ""), names.short_digest(v["digest"]),
            compose.pushed_at_label(v["pushed_at"]), str(protocol) if protocol == backend_protocol else f"{protocol}（与后端不同）",
            labels.targets if labels else "-", labels.session_warmup if labels else "-", _short_arn(v["revision_arn"])]


def _default_variant_text(default: str | None, target, *, provider: str) -> tuple[str, str | None]:
    """list-workers 表头里的默认 variant → （表头里的那一段，紧接表头另起一行的说明或 None）。读到的值整串经
    `compose.check_worker_default` 核（与提交时解析默认指针、doctor 的默认 variant 一行、部署第 3 步同一处校验）：不合法的值在表头里
    带引号原样写出、标明不是合法的 variant 名，另起的一行是那一处校验给出的事实（参数路径、读到的值与应有的形态、由谁写入），表里也
    没有以 * 标出的行（标出按名字逐字相等）。指针缺失时请人执行的部署命令带前端交来的 provider 名与这条 list-workers 的定位的一段
    （`deploy_command`）。"""
    from gherkai_runtime import compose

    if default is None:
        return f"（未初始化——运行一次 {deploy_command(target, rest='…', provider=provider)}）", None
    try:
        compose.check_worker_default(target.prefix, default)
    except compose.WorkerDefaultInvalid as exc:
        return f"{default!r}（不是合法的 variant 名）", str(exc)
    return f"{default}（表中以 * 标出）", None



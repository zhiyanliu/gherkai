"""BackendStack 合成断言测试（ADR 0033/0037 决策 6）：纯本地 synth、不碰 AWS。

用 CDK assertions.Template 断言关键契约——尤其**与 cli 侧命名/schema 的单一事实源对齐点**（ADR 0033 护栏）：
表/桶/task-def 名、events TTL 属性、container 名不带 prefix、SSM 路径（含 version / data-versions / vpc 取值 /
worker-template 四族部署戳，以及带合法项目 ARN 时的 device-farm-project）、Device Farm 授权按 context 有无与形态（ADR 0051 决策 10）。
防未来改 stack 时漂移。
运行：uv run pytest（根或 deploy_aws/ 下皆可）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import aws_cdk as cdk
from aws_cdk.assertions import Template, Match
import pytest

from gherkai_deploy_aws import names
from gherkai_deploy_aws.stack import BackendStack
from advancer_grants import ENGINES, RESERVED_PREFIXES, advancer_denials, advancer_grants, condition_text
from synth_fixture import ACCOUNT, REGION, STAMP_VERSION, make_stack as _make_stack, make_template as _template

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, frames_elided, outcome, process_exit, typed, worker_env  # noqa: E402

# Device Farm 夹具（ADR 0051 决策 10、ADR 0033 task role 权限表）：期望值一律写字面量、不经 names 推导——推导函数本身也在被测之列。
# 区域段是 us-west-2，而夹具的后端区域 REGION 是 us-east-1：二者不同，才能反证 stack 没有拿 self.region 拼 Device Farm ARN。
DF_PROJECT_ID = "0f1e2d3c-4b5a-4978-8796-a5b4c3d2e1f0"
DF_PROJECT_ARN = f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:project:{DF_PROJECT_ID}"
DF_SESSION_PREFIX = f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:session:{DF_PROJECT_ID}/*"
DF_INTERACTIVE_RESOURCE = names.device_farm_interactive_endpoint_resource(DF_PROJECT_ARN)
DF_DEVICE_ANY = "arn:aws:devicefarm:us-west-2::device:*"
DF_CONTEXT = {"device_farm_project": DF_PROJECT_ARN}
# 「不启用设备支持」的两种 context：键缺省，或命令给的「待建立」占位（ADR 0037 决策 6：两者在 stack 里等价）
NO_DF_CONTEXTS = [
    pytest.param(None, id="absent"),
    pytest.param({"device_farm_project": names.DEVICE_FARM_PROJECT_PENDING}, id="pending"),
]


def _unique_by(items, key) -> dict:
    """按 `key` 取出的名字收成 名字 → 项；两项同名时抛出 ValueError，不让后一项盖掉前一项（同名的两个资源部署时才被拒）。"""
    collected: dict = {}
    for item in items:
        name = key(item)
        if name in collected:
            raise ValueError(f"模板里有两项同名：{name!r}")
        collected[name] = item
    return collected


def _ssm_params(t: Template) -> dict[str, dict]:
    """模板里全部 SSM 参数：Name → Properties（两个参数同名时抛出，见 `_unique_by`）。Name 恒是字面量（路径由 prefix 纯推导、无 token）。"""
    return _unique_by((p["Properties"] for p in t.find_resources("AWS::SSM::Parameter").values()), lambda props: props["Name"])


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _role_statements(t: Template, role_hint: str) -> list[dict]:
    """某角色全部 policy 语句的原样列表；按 policy 的 Roles 引用里的逻辑 id 片段认角色（如 `TaskRoleMidscene`）。"""
    out, hit = [], False
    for p in t.find_resources("AWS::IAM::Policy").values():
        if role_hint not in json.dumps(p["Properties"].get("Roles", [])):
            continue
        hit = True
        out.extend(p["Properties"]["PolicyDocument"]["Statement"])
    assert hit, f"找不到 Roles 含 {role_hint!r} 的 policy（角色改名别让护栏静默变绿）"
    return out


def _statements_with(stmts: list[dict], action: str) -> list[dict]:
    return [st for st in stmts if action in _as_list(st.get("Action"))]


def _all_actions(t: Template) -> set[str]:
    return {a for p in t.find_resources("AWS::IAM::Policy").values()
            for st in p["Properties"]["PolicyDocument"]["Statement"] for a in _as_list(st.get("Action"))}


def _task_role_wildcard_actions(t: Template) -> set[str]:
    """两个引擎 task role 上资源维度为裸 `*` 的全部动作。"""
    return {a for hint in ("TaskRoleNovaact", "TaskRoleMidscene")
            for st in _role_statements(t, hint) if "*" in _as_list(st.get("Resource"))
            for a in _as_list(st.get("Action"))}


def test_two_dynamodb_tables_with_correct_schema():
    t = _template()
    t.resource_count_is("AWS::DynamoDB::Table", 2)
    # runs 表：PK=run_id / SK=item_type
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "TableName": "gherkai-runs",
        "KeySchema": [
            {"AttributeName": "run_id", "KeyType": "HASH"},
            {"AttributeName": "item_type", "KeyType": "RANGE"},
        ],
    })
    # events 表：PK=pk / SK=seq + TTL expires_at（ADR 0033/0024）
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "TableName": "gherkai-events",
        "KeySchema": [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "seq", "KeyType": "RANGE"},
        ],
        "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
    })


def test_events_table_seq_is_number_type():
    # seq 必须 Number（N）——core FargateEngine Query gt(int) 依赖数值比较、保序（非字符串序）
    t = _template()
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "TableName": "gherkai-events",
        "AttributeDefinitions": Match.array_with([
            {"AttributeName": "seq", "AttributeType": "N"},
        ]),
    })


def test_artifacts_bucket_private():
    t = _template()
    t.resource_count_is("AWS::S3::Bucket", 1)
    t.has_resource_properties("AWS::S3::Bucket", {
        "BucketName": "gherkai-artifacts",
        "PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "BlockPublicPolicy": True,
            "IgnorePublicAcls": True, "RestrictPublicBuckets": True,
        },
    })


def test_artifacts_bucket_job_in_lifecycle():
    # job-in 对象生命周期（ADR 0033）：桶按 tag gherkai=job-in 过期（7 天），非 key 前缀（run_id 在 key 中间、
    # 前缀 filter 框不住且会误伤 jobs/reports）。回归守卫：防误删规则 / 改成前缀过滤（会误删判定真值）/ 漏 tag filter。
    t = _template()
    t.has_resource_properties("AWS::S3::Bucket", {
        "LifecycleConfiguration": {
            "Rules": Match.array_with([
                Match.object_like({
                    "Status": "Enabled",
                    "ExpirationInDays": 7,
                    "TagFilters": [{"Key": "gherkai", "Value": "job-in"}],
                }),
            ]),
        },
    })
    # 负向护栏：该规则**不得**用 Prefix filter（前缀会误删同 <run_id>/ 下的判定真值 jobs/ 与报告 reports/）。
    for bkt in t.find_resources("AWS::S3::Bucket").values():
        for rule in bkt["Properties"].get("LifecycleConfiguration", {}).get("Rules", []):
            if rule.get("Id") == "expire-job-in":
                assert "Prefix" not in rule, f"job-in 过期规则不应用 Prefix（会误删 jobs/reports）：{rule}"


def _bucket_lifecycle_rules(t: Template) -> list[dict]:
    """模板里唯一那个桶的生命周期规则，原样按模板里的先后（不按 Id 收拢：同一个 Id 出现两次时照样是两项）。"""
    buckets = list(t.find_resources("AWS::S3::Bucket").values())
    assert len(buckets) == 1
    return buckets[0]["Properties"]["LifecycleConfiguration"]["Rules"]


@pytest.mark.parametrize("context", [None, DF_CONTEXT], ids=["no-device-farm", "device-farm"])
def test_artifacts_bucket_lifecycle_rules_are_exactly_job_in_and_apps(context):
    """产物桶的生命周期规则**全集**恰为 expire-job-in 与 expire-apps 两条（ADR 0033、ADR 0051 决策 9），与 Device Farm 项目有无无关。

    expire-apps 兑现安装包的保留承诺：按对象标签 gherkai=app 过期、E = 14 天。上传侧的复用窗口 E − R 是按这条规则推出来的，
    规则的标签与天数必须和上传侧引用的是同一组常量，否则上传侧以为还能复用的对象可能已被过期删除。
    按标签而非 `apps/` 前缀：`--report-dir` 取 `apps` 时 run 的判定真值与报告也会落在 `apps/` 下，前缀规则会把它们一起删掉。
    """
    # 两条规则都不用 Prefix（前缀会误删同一目录下的判定真值与报告）
    assert typed(_bucket_lifecycle_rules(_template(context=context))) == [
        {"Id": "expire-job-in", "Status": "Enabled", "ExpirationInDays": 7, "TagFilters": [{"Key": "gherkai", "Value": "job-in"}]},
        {"Id": "expire-apps", "Status": "Enabled", "ExpirationInDays": 14, "TagFilters": [{"Key": "gherkai", "Value": "app"}]},
    ]
    assert (BackendStack.LIFECYCLE_EXPIRE_JOB_IN, BackendStack.LIFECYCLE_EXPIRE_APPS) == ("expire-job-in", "expire-apps")
    # 与上传侧同源：上传与刷新打的标签、保留承诺的 E 取的 names 常量就是上面 expire-apps 规则里的标签与天数
    assert (typed(names.APP_OBJECT_TAG), typed(names.APP_OBJECT_EXPIRE_DAYS)) == ("gherkai=app", 14)


def test_two_task_defs_container_name_without_prefix():
    # **container 名是 {engine}-worker（不带 prefix）**——cli RunTask containerOverrides[].name 逐字匹配（ADR 0033 硬契约）。
    t = _template()
    t.resource_count_is("AWS::ECS::TaskDefinition", 2)
    for engine in ("novaact", "midscene"):
        t.has_resource_properties("AWS::ECS::TaskDefinition", {
            "Family": f"gherkai-{engine}-worker",                       # family 带 prefix
            "ContainerDefinitions": Match.array_with([
                Match.object_like({"Name": f"{engine}-worker"}),        # container 名不带 prefix
            ]),
        })


def test_task_defs_pin_linux_x86_64_runtime_platform():
    # 模板 revision 是 worker 架构的真值源（ADR 0038「架构」）：push-worker 复制它时原样带走 runtimePlatform，
    # 推送前也按 linux/amd64 校验镜像，所以两个模板都得显式带这个字段，不能靠 Fargate 的缺省行为。
    t = _template()
    task_defs = t.find_resources("AWS::ECS::TaskDefinition")
    assert len(task_defs) == 2
    for logical_id, td in task_defs.items():
        assert td["Properties"].get("RuntimePlatform") == {
            "CpuArchitecture": "X86_64", "OperatingSystemFamily": "LINUX",
        }, f"{logical_id} 的 RuntimePlatform 不对：{td['Properties'].get('RuntimePlatform')}"


def test_two_ecr_repos():
    t = _template()
    t.resource_count_is("AWS::ECR::Repository", 2)
    for engine in ("novaact", "midscene"):
        t.has_resource_properties("AWS::ECR::Repository", {"RepositoryName": f"gherkai-{engine}-worker"})


def test_runs_table_has_the_sparse_status_group_gsi():
    """runs 表按状态分组分区、`run_id` 排序的 GSI（ADR 0030 决定六）：**分区键 `status_group`、排序键 `run_id`、投影 INCLUDE
    `worker_task_def_arns`**。

    分区键取分组：`pending` 换到 `running` 时分组不变，索引项在 run 收尾之前一直在 `live` 分组。**投影必须含 revision 列表**：
    清理的引用快照取的是索引投影出的属性，不投影则引用检查静默失效（会删掉运行中 run 仍在用的 revision，detached run 剩余的
    job 都起不来）。稀疏是构造出来的：只有 STATE item 带分组属性。不用 ALL：STATE 的 `jobs` Map 随 job 数增长。投影里多出
    `status`、`jobs` 等属性都会使逐字比对失败。
    """
    t = _template()
    runs = [res["Properties"] for res in t.find_resources("AWS::DynamoDB::Table").values()
            if res["Properties"]["TableName"] == "gherkai-runs"]
    assert len(runs) == 1
    assert {"AttributeName": "status_group", "AttributeType": "S"} in runs[0]["AttributeDefinitions"]
    [gsi] = [g for g in runs[0]["GlobalSecondaryIndexes"] if g["IndexName"] == "status_group-run_id-index"]
    assert gsi == {
        "IndexName": "status_group-run_id-index",
        "KeySchema": [
            {"AttributeName": "status_group", "KeyType": "HASH"},
            {"AttributeName": "run_id", "KeyType": "RANGE"},
        ],
        "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["worker_task_def_arns"]},
    }
    # 索引名、分组属性名、live 分组值与 revision 列表属性名都是**跨组件契约**（写端在 core，清理与 list-runs 按它们查）
    # ——比字面量，防两侧各改一处
    assert (names.RUNS_STATUS_GROUP_GSI, names.STATE_STATUS_GROUP_ATTR, names.STATUS_GROUP_LIVE,
            names.STATE_WORKER_TASK_DEF_ARNS_ATTR) == (
        "status_group-run_id-index", "status_group", "live", "worker_task_def_arns")


def test_runs_table_has_exactly_the_status_group_gsi():
    """runs 表恰有上面一个 GSI（枚举型护栏，ADR 0030 决定六「runs 表只有一个 GSI」条）：以 `status` 为分区键的两个旧索引
    `status-index` 与 `status-run_id-index` 都已从部署模板删除，不顺手再加。没有索引以 `status` 为键，属性定义里也就没有 `status`。"""
    t = _template()
    runs = [res["Properties"] for res in t.find_resources("AWS::DynamoDB::Table").values()
            if res["Properties"]["TableName"] == "gherkai-runs"]
    assert len(runs) == 1
    index_names = [g["IndexName"] for g in runs[0]["GlobalSecondaryIndexes"]]
    assert index_names == ["status_group-run_id-index"]
    assert "status-index" not in index_names and "status-run_id-index" not in index_names
    assert sorted(a["AttributeName"] for a in runs[0]["AttributeDefinitions"]) == ["item_type", "run_id", "status_group"]


def test_events_table_has_no_gsi():
    """GSI 只加在 runs 表上（events 表按 pk/seq 读，加索引白花钱）——枚举型护栏，防将来顺手加错表。"""
    t = _template()
    for res in t.find_resources("AWS::DynamoDB::Table").values():
        if res["Properties"]["TableName"] == "gherkai-events":
            assert "GlobalSecondaryIndexes" not in res["Properties"]


def test_ecr_repos_have_no_lifecycle_rules_and_are_retained():
    """ECR **不设任何 lifecycle 规则**（ADR 0038 护栏，被拒方案「ECR 加 untagged 过期 lifecycle」）。

    重推同名 variant 会把旧 tag 顶成 untagged，而运行中 run 的旧 task-def revision 正按 digest 指着那一层——
    untagged 过期规则会静默删掉它，run 的后续 job 拉不到镜像。代价（永久留一层 untagged）是记在案的
    已知运行期成本，回收与 `delete-worker` 同批设计。`RETAIN` 则是防误删（destroy 不带走镜像）。
    """
    t = _template()
    repos = t.find_resources("AWS::ECR::Repository")
    assert len(repos) == 2
    for logical, res in repos.items():
        assert "LifecyclePolicy" not in res["Properties"], f"{logical} 被加了 lifecycle 规则：{res['Properties']}"
        assert res.get("DeletionPolicy") == "Retain", f"{logical} 不是 RETAIN：{res.get('DeletionPolicy')}"
        assert res.get("UpdateReplacePolicy") == "Retain", logical


_BASE_SSM_PARAMS = {
    "/gherkai-backend/version",
    "/gherkai-backend/data-versions",
    "/gherkai-backend/vpc",
    "/gherkai-backend/worker-template/novaact",
    "/gherkai-backend/worker-template/midscene",
}


@pytest.mark.parametrize("context", NO_DF_CONTEXTS)
def test_ssm_parameter_set_without_device_farm_project_is_exactly_five(context):
    """SSM 参数**全集**锁定（枚举型护栏）：部署戳 3（version / data-versions / vpc，ADR 0037 决策 6）+ 模板 revision ARN 2
    （每引擎一个，ADR 0038 四步第 1 步）。子网与安全组不进 SSM：只经环境变量注给两个推进器（ADR 0033 资源清单第 7 条与「VPC
    来源」节）。context 不带 Device Farm 项目或带「待建立」占位时，不建项目 ARN 参数（ADR 0037 决策 6：两者等价、都不报错）。

    逐条比全集、不只验「存在」——「存在」式断言照不出**漏写**（少一个参数时子集匹配仍绿），也照不出多写（没有读者的参数
    留在模板里），而这些参数每一个都有一个读侧消费者：漏了只在实际运行中才暴露（云端命令读不到数据版本 / 下次 deploy 无从
    比对 VPC / push-worker 找不到模板）。
    """
    assert set(_ssm_params(_template(context=context))) == _BASE_SSM_PARAMS


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
def test_ssm_parameter_set_with_device_farm_project_is_exactly_six(prefix):
    """带合法项目 ARN 时恰多出一条 `device-farm-project`，值逐字等于传入的 ARN（ADR 0033 资源清单第 11 条、ADR 0051 决策 10）。

    提交侧读它填设备请求、doctor 读它列未结束的会话、下次 deploy 读它核对已有项目、diff / --synth-only / destroy 取它的现值作为
    context，这几处读的都是这一条；值被改写或路径没随
    prefix 走，读侧拿到的就是别的项目或拿不到值。
    """
    params = _ssm_params(_template(prefix=prefix, context=DF_CONTEXT))
    expected_base = {path.replace("/gherkai-backend/", f"/{prefix}backend/") for path in _BASE_SSM_PARAMS}
    df_path = f"/{prefix}backend/device-farm-project"
    assert set(params) == expected_base | {df_path}
    assert params[df_path] == {"Name": df_path, "Type": "String", "Value": DF_PROJECT_ARN}


# ---- 部署戳：版本戳（ADR 0037 决策 6「版本戳」）----
def test_ssm_version_parameter_from_context():
    # 值来自 -c version=（命令传入的、运行中 CLI 的发行版本）；String 类型、路径含 prefix。
    t = _template()
    assert _ssm_params(t)["/gherkai-backend/version"] == {
        "Name": "/gherkai-backend/version", "Type": "String", "Value": STAMP_VERSION,
    }


def test_version_context_unknown_is_written_as_is():
    """取不到发行版本时命令传字面量 `unknown`，stack 照写（ADR 0037 决策 6「版本戳」）：读到它的各版本都显示为「未知」，
    所以字面量本身是跨版本的约定，期望值写字面量、不经常量推导。"""
    assert names.UNKNOWN_RELEASE_VERSION == "unknown"
    params = _ssm_params(_template(context={"version": "unknown"}))
    assert params["/gherkai-backend/version"]["Value"] == "unknown"


def test_version_context_is_required():
    # **无隐式默认**：缺 -c version= 即 synth 期 fail-fast（命令总会传入一个值，缺它只会是绕过命令直接执行 app）。
    assert outcome(BackendStack, cdk.App(), "T", prefix="gherkai-", env=cdk.Environment(account=ACCOUNT, region=REGION)) == Raised(
        ValueError,
        "缺 version context：版本戳没有隐式默认。正式路径是 `gherkai deploy`（它传自己的发行版本，取不到时传 unknown）；"
        "手工合成请显式给 -c version=<PEP 440 版本或 unknown>")


@pytest.mark.parametrize("raw", ["not a version", "Unknown", "unknown-1", "none"])
def test_version_context_must_be_pep440_or_unknown(raw):
    # 命令只传 PEP 440 版本或字面量 unknown；别的串 synth 期就拒，大小写不同的 unknown 也不放行。说明点出这两种取值，
    # 并指向只传这两种值的 gherkai deploy
    # 句末的原因是 packaging 解析版本时的原话
    assert outcome(_template, context={"version": raw}) == Raised(
        ValueError,
        f"version context 既不是合法的 PEP 440 版本，也不是 unknown：{raw!r}。`gherkai deploy` 只传这两种值；手工合成请改用其中一种。"
        f"原因：Invalid version: {raw!r}")


# ---- 部署戳：数据版本参数（ADR 0037 决策 6「数据版本参数」、决策 7「跨版本不变的约定」约定一）----
def test_data_versions_parameter_holds_the_three_installed_constants():
    """值是键恰为三个的 JSON 对象，三个值是已安装的三个常量。常量直接取自各自所在的层（core 两个、runtime 一个），不经合成它的那一个
    函数；先核它们现在的取值，参数的期望写成由这几个取值组成的字面量。"""
    from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION

    assert (typed(RUN_RECORD_FORMAT_VERSION), typed(WORKER_PROTOCOL_VERSION), typed(names.BACKEND_INTERFACE_VERSION)) == (2, 2, 1)
    assert typed(_ssm_params(_template())["/gherkai-backend/data-versions"]) == {
        "Name": "/gherkai-backend/data-versions", "Type": "String",
        "Value": '{"run_record_format":2,"worker_protocol":2,"backend_interface":1}'}


def test_data_versions_parameter_takes_each_key_from_its_own_constant(monkeypatch):
    """每个键取到的是自己那个号：三个号里现在有两个同值，比整份字典照不出这两个键对调，这里换成互不相同的三个值再比。"""
    from gherkai_deploy_aws import stack

    distinct = {"run_record_format": 11, "worker_protocol": 22, "backend_interface": 33}
    monkeypatch.setattr(stack, "local_data_versions", lambda: dict(distinct))
    assert json.loads(_ssm_params(_template())["/gherkai-backend/data-versions"]["Value"]) == distinct


def test_data_versions_parameter_value_is_serialized_deterministically():
    """序列化固定：键按 `DATA_VERSIONS_FIELDS` 的次序、分隔符不带空白，同一组常量逐字得到同一个串，不给已部署的 stack 造出
    没有意义的变更集。值也不随 context 变化：它不经 context、不设旗标。"""
    serialized = '{"run_record_format":2,"worker_protocol":2,"backend_interface":1}'
    assert _ssm_params(_template())["/gherkai-backend/data-versions"]["Value"] == serialized
    other = _template(prefix="prod-", context={"version": "unknown", "use_default_vpc": "true", **DF_CONTEXT})
    assert _ssm_params(other)["/prod-backend/data-versions"]["Value"] == serialized


def _logical_id_of_param(t: Template, path: str) -> str:
    [logical_id] = [lid for lid, res in t.find_resources("AWS::SSM::Parameter").items()
                    if res["Properties"]["Name"] == path]
    return logical_id


# 三种模板形态：资源集合各不相同（建新 VPC 时多出整套网络资源，带项目 ARN 时多出设备授权与项目 ARN 参数）
_DEPENDENCY_CONTEXTS = [
    pytest.param(None, id="new-vpc"),
    pytest.param({"use_default_vpc": "true"}, id="default-vpc"),
    pytest.param(DF_CONTEXT, id="device-farm"),
]


@pytest.mark.parametrize("context", _DEPENDENCY_CONTEXTS)
def test_version_params_are_updated_after_every_other_resource(context):
    """更新的先后（ADR 0037 决策 6「版本戳」「数据版本参数」两条）：版本戳声明依赖除数据版本参数之外的全部资源，数据版本参数
    声明依赖其余全部资源、含版本戳。两边都比全集：新加的资源漏在依赖之外（例如在建这两个参数之后才建）就在这里失败。
    依赖加在 construct 上，子树里的事件源映射、调用授权与角色策略都要在内，另逐类核一遍，免得全集比较因两边一起变空而通过。
    合成时才由 CDK 补进来的元数据资源不是后端的一部分，不在比较之内。不另核有没有资源反过来依赖这两个参数：两个参数已依赖
    其余全部资源，任何反向的依赖都成环，`Template.from_stack` 合成时就以依赖成环拒绝，走不到这里。"""
    t = _template(context=context)
    resources = {lid: res for lid, res in t.to_json()["Resources"].items() if res["Type"] != "AWS::CDK::Metadata"}
    version_id = _logical_id_of_param(t, "/gherkai-backend/version")
    data_versions_id = _logical_id_of_param(t, "/gherkai-backend/data-versions")
    version_deps = set(_as_list(resources[version_id].get("DependsOn", [])))
    data_versions_deps = set(_as_list(resources[data_versions_id].get("DependsOn", [])))
    assert version_deps == set(resources) - {version_id, data_versions_id}
    assert data_versions_deps == set(resources) - {data_versions_id}
    dep_types = {resources[lid]["Type"] for lid in version_deps}
    assert {"AWS::Lambda::EventSourceMapping", "AWS::Lambda::Permission", "AWS::Lambda::Function", "AWS::Events::Rule",
            "AWS::ECS::TaskDefinition", "AWS::SSM::Parameter", "AWS::IAM::Policy", "AWS::DynamoDB::Table"} <= dep_types


# 带固定名字的 SSM 参数 → 逻辑 ID（含构造库按 construct 路径算出的哈希后缀）
_SSM_PARAM_LOGICAL_IDS = {
    "/gherkai-backend/version": "SsmVersionB1ED7502",
    "/gherkai-backend/data-versions": "SsmDataVersions375B638A",
    "/gherkai-backend/vpc": "SsmVpcSpecA1F34B01",
    "/gherkai-backend/worker-template/novaact": "SsmWorkerTemplateNovaact3618122C",
    "/gherkai-backend/worker-template/midscene": "SsmWorkerTemplateMidsceneCBEEDAFC",
    "/gherkai-backend/device-farm-project": "SsmDeviceFarmProject9D027709",
}


def test_ssm_parameter_logical_ids_are_fixed():
    """SSM 参数都带固定名字，逻辑 ID 由构造 id 与它在 construct 树里的位置算出：改构造 id 或把它挪进子 construct，已部署的
    后端更新时 CloudFormation 把新逻辑 ID 当作新资源先建、旧的后删，新建的参数与还在的旧参数同名。逐字锁定，要改只能是有意的。"""
    t = _template(context=DF_CONTEXT)
    params = t.find_resources("AWS::SSM::Parameter")
    assert {res["Properties"]["Name"]: lid for lid, res in params.items()} == _SSM_PARAM_LOGICAL_IDS


# ---- 部署戳：生效 VPC 取值三种形态（ADR 0037 决策 6「VPC 取值持久化比对」写侧）----
def test_ssm_vpc_spec_default_dossier():
    # -c use_default_vpc=true → 取值记 "default"
    t = _template(context={"use_default_vpc": "true"})
    assert _ssm_params(t)["/gherkai-backend/vpc"]["Value"] == "default"


def test_ssm_vpc_spec_reuse_existing_records_the_id():
    # -c vpc_id=vpc-abc → 取值记那个 id 原样（下次 deploy 逐字比对）
    t = _template(context={"vpc_id": "vpc-0abc123"})
    assert _ssm_params(t)["/gherkai-backend/vpc"]["Value"] == "vpc-0abc123"


def test_ssm_vpc_spec_new_carries_created_vpc_id():
    """建新时取值记 `new:<所建 vpc-id>`——**带出 id 才可回溯核对**（ADR 0037 决策 6）。

    id 是部署期才有值的 CDK token，故模板里是 Fn::Join（"new:" + Ref(VPC)）；断言其形态而非字面值。
    """
    value = _ssm_params(_template())["/gherkai-backend/vpc"]["Value"]
    parts = value["Fn::Join"][1]
    assert parts[0] == "new:", f"取值应以 new: 起头：{value}"
    assert any(isinstance(p, dict) and "Ref" in p for p in parts), f"取值应含所建 VPC 的 Ref：{value}"


# ---- worker task-def 模板 revision ARN（ADR 0038 四步第 1 步）----
def test_ssm_worker_template_arn_per_engine_refs_task_def():
    """每引擎一个 `worker-template/<engine>` 参数，值为 task-def 的 `Ref`（**带 revision** 的 ARN）。

    `Ref` 而非拼 family 名是要点：push-worker 从它复制模板，family 名取到的是「最新 ACTIVE」——可能是别人某个
    variant 的 revision（ADR 0038 不变量）。
    """
    t = _template()
    task_defs = set(t.find_resources("AWS::ECS::TaskDefinition"))
    for engine in ("novaact", "midscene"):
        props = _ssm_params(t)[f"/gherkai-backend/worker-template/{engine}"]
        assert props["Type"] == "String"
        assert isinstance(props["Value"], dict) and "Ref" in props["Value"], f"模板参数值应是 Ref：{props}"
        assert props["Value"]["Ref"] in task_defs, f"{engine} 模板参数未指向本 stack 的 task-def：{props}"


def test_worker_template_arn_is_not_injected_into_any_lambda_env():
    """模板 revision ARN **不进任何 Lambda 的 env**（ADR 0038 被拒方案「缺字段时回落模板 revision」）。

    曾短暂注入过 `WORKER_TEMPLATE_ARNS`（0037 那批的前向口子）。撤掉的理由：模板的镜像栏是 `latest` 占位，
    在从未推过 `latest` 的全新 prefix 上根本拉不到——回落它只把错误拖到 Fargate 启动期。推进器遇上没有
    `worker_task_defs` 的 definition 按定义违约标 error、不解析默认指针、不读 SSM（下一条反向断言）。
    模板 ARN 只留在 SSM 里给部署方的 push-worker 当复制母本。
    """
    t = _template()
    for name, fn in t.find_resources("AWS::Lambda::Function").items():
        env = fn["Properties"].get("Environment", {}).get("Variables", {})
        assert "WORKER_TEMPLATE_ARNS" not in env, f"{name} 又被注了模板 ARN"
        joined = json.dumps(env, ensure_ascii=False)
        assert "worker-template" not in joined, f"{name} 的 env 里出现了模板参数路径：{env}"


def test_advancer_roles_hold_no_ssm_read():
    """两个推进器（reconciler / kicker）的角色都不读 SSM 参数：definition 缺 `worker_task_defs` 按定义违约标 error、不解析默认指针
    （ADR 0038「读侧不留兼容路径」），曾为兼容回落授的 `/{prefix}backend/*` 读权限随之撤除——最小权限，别让一份失实理由的授权留在角色上。
    作用域只盯这两个角色与读参数的两个动作，别的角色、别的 ssm 动作不在本断言之内。"""
    t = _template()
    offending = {}
    for name, policy in t.find_resources("AWS::IAM::Policy").items():
        roles = json.dumps(policy["Properties"]["Roles"])
        if not ("Reconciler" in roles or "Kicker" in roles):
            continue
        for stmt in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
            hit = [a for a in actions if a in ("ssm:GetParameter", "ssm:GetParametersByPath")]
            if hit:
                offending[name] = (hit, roles)
    assert not offending, f"推进器角色不该再读 SSM 参数：{offending}"


def _joined_refs(value) -> list[str]:
    """从模板值（Fn::Join）取出被拼接的资源 Ref 序列：Lambda env 里的逗号分隔串由分隔符夹在片段之间拼成，比 Ref 序列、
    不比 JSON。字面串（如空列表拼出的 ""）→ []。"""
    if not isinstance(value, dict):
        return []
    if "Ref" in value:  # 单个 token（没走 Join）
        return [value["Ref"]]
    parts = value["Fn::Join"][1]
    return [p["Ref"] for p in parts if isinstance(p, dict) and "Ref" in p]


def _advancer_env(t, key: str) -> dict:
    """带 `key` 这一项 env 的 Lambda → 该项的模板值。"""
    return {name: fn["Properties"]["Environment"]["Variables"][key]
            for name, fn in t.find_resources("AWS::Lambda::Function").items()
            if key in fn["Properties"].get("Environment", {}).get("Variables", {})}


def test_both_advancers_get_the_same_non_empty_worker_subnets():
    """subnet 选取（公有优先、无则回落私有）只有一处落点 `_worker_subnet_ids`，起 worker task 的只有 reconciler / kicker
    两个推进器：两者的 `SUBNETS` 必须**相同**、由 subnet 资源的 Ref 拼成且不为空（ADR 0033「VPC 来源」节）——kicker 起的首批与
    reconciler 续起的 task 要落在同一批子网，选取出错只在 RunTask 时才暴露。"""
    t = _template()
    envs = _advancer_env(t, "SUBNETS")
    assert len(envs) == 2, f"应恰有 reconciler/kicker 两个 Lambda 拿 SUBNETS，实际 {sorted(envs)}"
    refs = {name: _joined_refs(v) for name, v in envs.items()}
    first = next(iter(refs.values()))
    assert first, "SUBNETS 应是 subnet 资源 Ref 拼出来的（空表示选取逻辑坏了）"
    subnets = t.find_resources("AWS::EC2::Subnet")
    assert set(first) <= set(subnets), f"SUBNETS 引用的不是本 stack 的 subnet 资源：{first}"
    for name, r in refs.items():
        assert r == first, f"{name} 的 SUBNETS 与另一个推进器不同"


def test_both_advancers_get_the_worker_security_group():
    """worker 安全组只有本 stack 新建的 WorkerSg 一个来源：两个推进器的 `SECURITY_GROUPS` 都取它的 GroupId（ADR 0033「VPC 来源」节）。"""
    t = _template()
    envs = _advancer_env(t, "SECURITY_GROUPS")
    assert len(envs) == 2, f"应恰有 reconciler/kicker 两个 Lambda 拿 SECURITY_GROUPS，实际 {sorted(envs)}"
    sgs = t.find_resources("AWS::EC2::SecurityGroup")
    for name, v in envs.items():
        target = v.get("Fn::GetAtt") if isinstance(v, dict) else None
        assert target and target[1] == "GroupId" and target[0] in sgs, f"{name} 的 SECURITY_GROUPS 不是 worker 安全组：{v}"
    assert len({json.dumps(v, sort_keys=True) for v in envs.values()}) == 1, "两个推进器的 SECURITY_GROUPS 不同"


def test_task_role_has_events_putitem_not_runs():
    # task role 最小权限：events 表 PutItem，**不给 runs 表**（worker 绝不碰 RunState，ADR 0024；RunState 的写入方见 ADR 0034「数据模型三件套」）。
    t = _template()
    # events 表 PutItem 出现在某个 policy（两个引擎 task role 都有）
    t.has_resource_properties("AWS::IAM::Policy", {
        "PolicyDocument": {
            "Statement": Match.array_with([
                Match.object_like({
                    "Action": "dynamodb:PutItem",
                    "Resource": Match.string_like_regexp(r".*gherkai-events.*"),
                }),
            ]),
        },
    })
    # **负向护栏（契约的关键一半）**：没有任何 policy statement 的 Resource 指向 runs 表——worker 绝不碰 RunState
    # （ADR 0024；RunState 的写入方见 ADR 0034「数据模型三件套」）。遍历所有 IAM policy 的所有 statement，断言无一 Resource 命中 gherkai-runs。
    # （光验 events PutItem「存在」是假护栏：误加 runs 表写权限时子集匹配仍绿。）
    for policy in t.find_resources("AWS::IAM::Policy").values():
        for stmt in policy["Properties"]["PolicyDocument"]["Statement"]:
            res = json.dumps(stmt.get("Resource", ""))  # Resource 可能是 str / dict(Fn::Join) / list，统一序列化后搜
            assert "gherkai-runs" not in res, f"task role 不应含指向 runs 表的权限：{stmt}"


def test_task_role_resource_arns_narrowed():
    """IAM 资源 ARN 已收窄（ADR 0033）——回归护栏：防将来改回 * 或踩 account=aws 陷阱。

    收窄依据是 AWS SAR resource_types + IAM 策略模拟器实证。此测试锁定 CDK 生成的 ARN 形态，末段锁定 task role 上
    只能用 `*` 的动作全集（ADR 0033「风险收在两道」：AgentCore 2 个，拿到 Device Farm 项目时再加 `devicefarm:ListDevices`）。
    """

    t = _template()
    # 收集所有 IAM policy 的所有 statement（Resource 统一序列化后搜，容 str/list/Fn::Join）
    stmts = []
    for policy in t.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            acts = st.get("Action")
            acts = acts if isinstance(acts, list) else [acts]
            stmts.append((acts, json.dumps(st.get("Resource", ""), ensure_ascii=False)))

    def res_for(action_substr: str) -> list[str]:
        return [res for acts, res in stmts if any(action_substr in a for a in acts)]

    # ① bedrock InvokeModel → foundation-model/* + 本账户 inference-profile/*（模型是运行期选择，ADR 0044 决策 2：
    #    只改镜像 ENV 就能换模型，IaC 不 pin 具体 model-id）；仍锁死 service 与资源类型，不得是裸 *。
    invoke = res_for("bedrock:InvokeModel")
    assert invoke, "缺 bedrock:InvokeModel 权限"
    for r in invoke:
        assert "foundation-model/*" in r, f"InvokeModel 应放到 foundation-model/*（模型是运行期选择）：{r}"
        assert "inference-profile/*" in r, f"InvokeModel 应含本账户 inference-profile/*（GPT 系经跨区 profile 调用）：{r}"
        assert "project/default" in r, f"InvokeModel 应含账户默认 project（OpenAI 系模型在 bedrock-runtime 上的额外要求）：{r}"
        assert "foundation-model/qwen" not in r, f"InvokeModel 不应再 pin 具体模型（ADR 0044）：{r}"
        assert r != '"*"', "InvokeModel 不应是裸 *"

    # ② nova-act → 收窄到 workflow-definition/* 通配（definition 名段 *，不 pin 具体名——避免 IaC 跨工程耦合
    #    worker 运行期常量）；仍锁死 service/account/region，不得是裸 *。且 **不含 GetAct**（非真实 action，已删）。
    nova = res_for("nova-act:")
    assert nova, "缺 nova-act 权限"
    for r in nova:
        assert "nova-act" in r and "workflow-definition" in r, f"nova-act 未收窄到 workflow-definition ARN：{r}"
        assert r != '"*"', "nova-act 不应是裸 *"
        # 不该 pin 具体 definition 名（那是 worker 运行期概念、不该泄进 IAM）
        assert re.search(r'workflow-definition/[^*"/]', r) is None, \
            f"nova-act 不应 pin 具体 definition 名（definition 名段必须是 *）：{r}"
    all_nova_actions = {a for acts, _ in stmts for a in acts if a.startswith("nova-act:")}
    assert "nova-act:GetAct" not in all_nova_actions, "GetAct 非真实 IAM action，应已删除"

    # ③ bedrock-agentcore Start/Stop → 只对系统 browser 的具体 ARN（含 account=aws 陷阱段）。
    #    系统 browser ARN 的 account 段必须是字面量 aws（非客户账户——模拟器实证填客户账户会 implicitDeny）。
    sys_browser_seen = any("browser/aws.browser.v1" in res for _, res in stmts)
    assert sys_browser_seen, "缺系统 browser ARN"
    for action in ("bedrock-agentcore:StartBrowserSession", "bedrock-agentcore:StopBrowserSession"):
        rs = res_for(action)
        assert rs, f"缺 {action} 权限"
        for r in rs:
            assert r != '"*"', f"{action} 不应是裸 *"
            # 系统 browser 段的 account 必须是 aws、绝不是客户账户（copy-account 陷阱护栏）
            assert ":aws:browser/aws.browser.v1" in r, f"系统 browser account 段应为字面量 aws：{r}"
            assert "000000000000:browser/aws.browser.v1" not in r, "踩了 copy-account 陷阱（系统 browser 用了客户账户）"  # 000…0 是本测试 synth env 的账号（第 21 行）——断言必须用它才抓得到陷阱（曾误用真实账号字面量、synth 产物里不可能出现、断言永真失效）
    # ④ Connect×2 结构上不支持 resource-level，诚实保留 *（不因收窄而误删这条 * statement）
    for action in ("bedrock-agentcore:ConnectBrowserAutomationStream", "bedrock-agentcore:ConnectBrowserLiveViewStream"):
        rs = res_for(action)
        assert rs and all(r == '"*"' for r in rs), f"{action} 应保留 *（SAR 不支持 resource-level）：{rs}"
    # ⑤ 两个引擎起会话都不带 profile、退出时不存回（ADR 0028「Nova 会话由 worker 自己持有」）：任何 task role 都不授
    #    browser profile 动作，也不出现 browser-profile 资源——防将来顺手加回（最小权限的另一半是「不多给」）。
    all_agentcore_actions = {a for acts, _ in stmts for a in acts if a.startswith("bedrock-agentcore:")}
    for action in ("bedrock-agentcore:GetBrowserProfile", "bedrock-agentcore:ListBrowserProfiles",
                   "bedrock-agentcore:CreateBrowserProfile", "bedrock-agentcore:SaveBrowserSessionProfile"):
        assert action not in all_agentcore_actions, f"{action} 不应再授（会话不带 profile）"
    assert not any("browser-profile" in res for _, res in stmts), "不应再授 browser-profile 资源（会话不带 profile）"

    # ⑥ 只能用 `*` 的动作恰是 SAR 无资源类型的那几个（ADR 0033「风险收在两道」）：AgentCore Connect×2，拿到 Device Farm
    #    项目时加 ListDevices，共 3 个。比全集而不是查「含」——任何可收窄的动作被写成 `*`，集合就多出一项。
    connect = {"bedrock-agentcore:ConnectBrowserAutomationStream", "bedrock-agentcore:ConnectBrowserLiveViewStream"}
    assert _task_role_wildcard_actions(t) == connect
    with_df = _task_role_wildcard_actions(_template(context=DF_CONTEXT))
    assert with_df == connect | {"devicefarm:ListDevices"}, sorted(with_df)
    assert len(with_df) == 3


@pytest.mark.parametrize("context", [None, DF_CONTEXT], ids=["no-device-farm", "device-farm"])
@pytest.mark.parametrize("role_hint", ["TaskRoleNovaact", "TaskRoleMidscene"])
def test_task_roles_deny_reading_and_writing_the_definitions_prefix(role_hint, context):
    """两个 task role 各恰有一条显式拒绝：定义前缀下的全部对象上的 `s3:GetObject` 与 `s3:PutObject`（ADR 0033 task role 权限表
    「显式拒绝」行）。云端提交记录的 jobs 对象放在这个前缀下，worker 不读也不改运行定义；整桶对象的读写授权照旧在，拒绝是唯一的
    例外。前缀取命名真源的常量，与提交一侧写 jobs 对象的位置同源。"""
    assert names.DEFINITIONS_PREFIX == "definitions/"
    stmts = _role_statements(_template(context=context), role_hint)
    denies = [st for st in stmts if st["Effect"] == "Deny"]
    assert denies == [{"Action": ["s3:GetObject", "s3:PutObject"], "Effect": "Deny",
                       "Resource": "arn:aws:s3:::gherkai-artifacts/definitions/*"}]
    whole_bucket = [st for st in stmts if st["Effect"] == "Allow" and st.get("Resource") == "arn:aws:s3:::gherkai-artifacts/*"]
    assert whole_bucket and {"s3:GetObject", "s3:PutObject"} <= set(_as_list(whole_bucket[0]["Action"]))


def test_explicit_denies_are_only_on_the_task_roles_and_the_advancers_and_never_block_reading():
    """显式拒绝只在两个 task role 与两个推进器的角色上（ADR 0033 task role 权限表与「两个推进 Lambda 的执行角色」表的「显式拒绝」行）；
    推进器上的拒绝不含读：推进器要读定义前缀下的 jobs 对象（读整份运行定义），拒绝挡住读时每个 run 都读不出定义。退出观察者与 Scheduler
    执行角色上没有拒绝。"""
    t = _template(context=DF_CONTEXT)
    denies: dict[str, list[dict]] = {}  # 角色的逻辑 id（去掉哈希后缀）→ 它上面的拒绝
    for p in t.find_resources("AWS::IAM::Policy").values():
        found = [st for st in p["Properties"]["PolicyDocument"]["Statement"] if st["Effect"] == "Deny"]
        for role in p["Properties"]["Roles"] if found else ():
            denies.setdefault(_logical_base(role["Ref"]), []).extend(found)
    assert sorted(denies) == ["KickerFnServiceRole", "ReconcilerFnServiceRole", "TaskRoleMidscene", "TaskRoleNovaact"], sorted(denies)
    advancer_denied = {a for role in ("KickerFnServiceRole", "ReconcilerFnServiceRole")
                       for st in denies[role] for a in _as_list(st["Action"])}
    assert advancer_denied == {"s3:PutObject", "s3:PutObjectTagging"}, sorted(advancer_denied)


# ---- Device Farm 授权（ADR 0033 task role 权限表 devicefarm / 应用前缀各行、ADR 0051 决策 9 与 10）----
_MIDSCENE_DF_ACTIONS = {
    "devicefarm:ListDevices", "devicefarm:CreateRemoteAccessSession",
    "devicefarm:GetRemoteAccessSession", "devicefarm:StopRemoteAccessSession", "devicefarm:ListRemoteAccessSessions",
}


def test_midscene_device_farm_grants_follow_the_permission_table():
    """带项目 ARN 合成时 Midscene task role 的设备权限逐条对照 ADR 0033 的权限表。

    最要紧的两处都是「模拟器判允许、真实角色被拒」的形态：会话查询与停止必须在**同一条** statement 里同时列本项目会话前缀与
    项目 ARN（只授其一，真实角色拒绝并点名另一种）；全部 Device Farm ARN 的区域段必须是 us-west-2、不跟后端区域走。
    """
    assert REGION != "us-west-2", "夹具的后端区域须不是 us-west-2，区域段断言才能反证 stack 没用 self.region"
    stmts = _role_statements(_template(context=DF_CONTEXT), "TaskRoleMidscene")

    granted = {a for st in stmts for a in _as_list(st["Action"]) if a.startswith("devicefarm:")}
    assert granted == _MIDSCENE_DF_ACTIONS, f"设备动作应恰为权限表的 5 个：{sorted(granted)}"

    def resources_of(action: str) -> list[set[str]]:
        found = _statements_with(stmts, action)
        assert found, f"缺 {action}"
        assert all(st["Effect"] == "Allow" for st in found), f"{action} 的 statement 应为 Allow"
        return [set(_as_list(st["Resource"])) for st in found]

    # ListDevices：SAR 无资源类型，只出现在资源为 * 的 statement
    assert all(res == {"*"} for res in resources_of("devicefarm:ListDevices"))
    # 建会话：同一条列项目 ARN 与 device:*（SAR 要求 project 与 device 同时授权；设备是 AWS 公有资源，DF_DEVICE_ANY 的账户段为空）
    for res in resources_of("devicefarm:CreateRemoteAccessSession"):
        assert res == {DF_PROJECT_ARN, DF_DEVICE_ANY}, res
    # 会话查询与停止：同一条列会话前缀与项目 ARN，缺一种即失败
    for res in resources_of("devicefarm:StopRemoteAccessSession"):
        assert res == {DF_SESSION_PREFIX, DF_PROJECT_ARN}, f"Stop 须同时授会话前缀与项目 ARN：{res}"
    # Get 另有一条只授交互端点（Appium 入口）授权检查用的固定字面量 `…:project:session`（部署后实测被拒的那个资源）；Stop 不授它
    get_res = resources_of("devicefarm:GetRemoteAccessSession")
    assert sorted(map(sorted, get_res)) == sorted(map(sorted, [{DF_SESSION_PREFIX, DF_PROJECT_ARN}, {DF_INTERACTIVE_RESOURCE}])), get_res
    assert all(DF_INTERACTIVE_RESOURCE not in res for res in resources_of("devicefarm:StopRemoteAccessSession"))
    # 按名列举会话：项目 ARN
    for res in resources_of("devicefarm:ListRemoteAccessSessions"):
        assert res == {DF_PROJECT_ARN}, res

    # 全部 Device Farm ARN：分区 aws、服务 devicefarm、区域段 us-west-2
    df_arns = {r for st in stmts if any(a.startswith("devicefarm:") for a in _as_list(st["Action"]))
               for r in _as_list(st["Resource"]) if r != "*"}
    assert df_arns, "没找到任何 Device Farm 资源 ARN"
    for r in df_arns:
        assert isinstance(r, str), f"Device Farm ARN 应是字面量：{r}"
        assert r.split(":")[:4] == ["arn", "aws", "devicefarm", "us-west-2"], f"区域段应为 us-west-2：{r}"
        assert REGION not in r, f"Device Farm ARN 不应带后端区域：{r}"


def test_midscene_list_bucket_is_limited_to_the_app_prefix():
    """应用存在性检查的 `s3:ListBucket`：资源是产物桶本身，条件 `StringLike` `s3:prefix` 为 `apps/*`（ADR 0051 决策 9）。

    有它，缺失键的 HeadObject 才返回 404 而不是 403，worker 才能把「安装包已不在桶里」与权限错误分开报。条件按真实角色实测的
    形态写；缺条件等于放开整桶列举。GetObject 已由两引擎共享的整桶对象授权覆盖，这里不重复授。
    """
    stmts = _statements_with(_role_statements(_template(context=DF_CONTEXT), "TaskRoleMidscene"), "s3:ListBucket")
    assert len(stmts) == 1, stmts
    st = stmts[0]
    assert st["Effect"] == "Allow"
    assert _as_list(st["Action"]) == ["s3:ListBucket"]
    assert _as_list(st["Resource"]) == ["arn:aws:s3:::gherkai-artifacts"]
    assert set(st["Condition"]) == {"StringLike"}
    assert set(st["Condition"]["StringLike"]) == {"s3:prefix"}
    assert _as_list(st["Condition"]["StringLike"]["s3:prefix"]) == ["apps/*"]


def test_nova_task_role_gets_no_device_farm_or_list_bucket():
    """两个引擎 task role 分立（ADR 0033）：设备目标只由 Midscene 执行，Nova 的 role 带项目 ARN 合成时也零 Device Farm 动作、零 ListBucket。"""
    stmts = _role_statements(_template(context=DF_CONTEXT), "TaskRoleNovaact")
    actions = {a for st in stmts for a in _as_list(st["Action"])}
    assert not {a for a in actions if a.startswith("devicefarm:")}, sorted(actions)
    assert "s3:ListBucket" not in actions, sorted(actions)


@pytest.mark.parametrize("context", NO_DF_CONTEXTS)
def test_without_device_farm_project_no_device_grants_anywhere(context):
    """不带项目 ARN 或带「待建立」占位合成时，整个模板零 Device Farm 动作，两个 task role 都没有 ListBucket（ADR 0037 决策 6）。

    没有项目就建不了会话，授了也用不上；占位值若被当成 ARN 拼进策略，部署期才会失败。
    """
    t = _template(context=context)
    assert not {a for a in _all_actions(t) if a.startswith("devicefarm:")}
    for hint in ("TaskRoleNovaact", "TaskRoleMidscene"):
        assert not _statements_with(_role_statements(t, hint), "s3:ListBucket"), hint


@pytest.mark.parametrize("bad", [
    f"arn:aws:devicefarm:us-east-1:{ACCOUNT}:project:{DF_PROJECT_ID}",             # 区域不是 Device Farm 的区域
    f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:session:{DF_PROJECT_ID}/s/00000",     # 不是 project 资源
    "arn:aws:devicefarm:us-west-2::device:ABCDEF0123456789",
    f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:project:*",                           # 通配会让会话授权扩到全部项目
    f"arn:aws:devicefarm:us-west-2:{ACCOUNT}:project:{DF_PROJECT_ID}\n",
    "",                                                                              # 空串不等于缺省
])
def test_invalid_device_farm_project_fails_at_synth(bad):
    """非占位但形态不合法的项目 ARN 在合成期抛 ValueError（ADR 0037 决策 6）：拼错的会话前缀只会在运行期表现为 AccessDenied。"""
    assert outcome(_template, context={"device_farm_project": bad}) == Raised(
        ValueError, f"Device Farm 项目 ARN 形态不对：须形如 arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 {bad!r}")


@pytest.mark.parametrize("context", NO_DF_CONTEXTS)
def test_missing_or_pending_device_farm_project_does_not_fail(context):
    """缺省或「待建立」占位不 fail-fast（与 version 相反，ADR 0037 决策 6）：部署方没有 Device Farm 权限时照常部署、只是不启用设备支持。"""
    stack = _make_stack(context=context)
    assert stack.device_farm_project_arn is None


@pytest.mark.parametrize("arn", [DF_PROJECT_ARN, DF_PROJECT_ARN.replace(ACCOUNT, "999999999999")], ids=["same-account", "other-account"])
def test_valid_device_farm_project_is_kept_verbatim(arn):
    """合法 ARN 原样保留、原样写 SSM；不比对账户段与部署账户（ADR 0051 决策 10 的被拒方案：ARN 由 provider 在同一账户里解析得到），
    会话前缀的账户段取自项目 ARN 本身。"""
    assert _make_stack(context={"device_farm_project": arn}).device_farm_project_arn == arn
    t = _template(context={"device_farm_project": arn})
    assert _ssm_params(t)["/gherkai-backend/device-farm-project"]["Value"] == arn
    account = arn.split(":")[4]
    stops = _statements_with(_role_statements(t, "TaskRoleMidscene"), "devicefarm:StopRemoteAccessSession")
    assert stops, "带 ARN 时 Midscene role 必须有会话停止授权"
    for st in stops:
        assert f"arn:aws:devicefarm:us-west-2:{account}:session:{DF_PROJECT_ID}/*" in _as_list(st["Resource"])



def _named(t: Template, resource_type: str, name_key: str) -> set[str]:
    """某类资源在模板里的全部名字（名字属性恒是字面量：由 prefix 纯推导、无 token；两个资源同名时抛出，见 `_unique_by`）。"""
    return set(_unique_by((res["Properties"][name_key] for res in t.find_resources(resource_type).values()
                           if name_key in res.get("Properties", {})), lambda name: name))


def test_prefix_switches_whole_set():
    # 命名的核心（ADR 0033「命名：资源名由一个前缀推出」一节）：-c prefix=prod- 切整套名，container 名仍不带 prefix。
    t = _template(prefix="prod-")
    t.has_resource_properties("AWS::DynamoDB::Table", {"TableName": "prod-runs"})
    t.has_resource_properties("AWS::DynamoDB::Table", {"TableName": "prod-events"})
    t.has_resource_properties("AWS::S3::Bucket", {"BucketName": "prod-artifacts"})
    t.has_resource_properties("AWS::ECS::TaskDefinition", {
        "Family": "prod-novaact-worker",
        "ContainerDefinitions": Match.array_with([Match.object_like({"Name": "novaact-worker"})]),  # 仍不带 prefix
    })
    # 部署戳与模板参数同样随 prefix 走（路径全走 names.ssm_path，无遗漏的硬编码 gherkai-）
    assert set(_ssm_params(t)) == {
        "/prod-backend/version", "/prod-backend/data-versions", "/prod-backend/vpc",
        "/prod-backend/worker-template/novaact", "/prod-backend/worker-template/midscene",
    }
    # 事件驱动链与一次性定时触发的配套同样随 prefix 走（ADR 0033 资源清单 12.、14.、15.）
    assert _named(t, "AWS::Lambda::Function", "FunctionName") == {"prod-kicker", "prod-reconciler", "prod-exit-observer"}
    assert _named(t, "AWS::Events::Rule", "Name") == {"prod-ecs-stopped"}
    assert _named(t, "AWS::Scheduler::ScheduleGroup", "Name") == {"prod-schedules"}
    assert _named(t, "AWS::IAM::Role", "RoleName") == {"prod-timeout-scheduler"}
    # 整份模板里不留缺省前缀：IAM 资源域（如 `schedule/<group 名>/*`）、Lambda env（如 KICKER_ARN）、event pattern 这类不在名字
    # 属性上的串同样随前缀走，任何一处把缺省前缀写死都在这里照出来。查的是缺省前缀这个常量本身：缺省前缀改名之后，写死的是新名字，
    # 查的也是新名字；它现在的取值由下一句与字面量比对
    assert typed(names.DEFAULT_PREFIX) == "gherkai-"
    for context in (None, DF_CONTEXT):
        leftover = json.dumps(_template(prefix="prod-", context=context).to_json())
        assert names.DEFAULT_PREFIX not in leftover, f"prod- 前缀的模板里还有缺省前缀 {names.DEFAULT_PREFIX!r}（context={context}）"


# ---- 一次性定时触发的配套（ADR 0033 资源清单 15.、「IAM 最小权限」节）----
def test_schedule_group_is_created_and_deleted_with_the_stack():
    """专用 schedule group `{prefix}schedules` 恰有一个、随 stack 删除（不 RETAIN）：删除 group 时 Scheduler 连同其中还没有到点的
    触发一并删除，stack 删除之后不会有触发再投递到已不存在的 kicker。构造库对 L2 group 的缺省删除策略是 RETAIN，这里锁的是模板里
    实际写出的删除与替换策略，不靠缺省。名字与推进器建触发时给的 GroupName 同由命名真源推出。"""
    groups = _template().find_resources("AWS::Scheduler::ScheduleGroup")
    assert len(groups) == 1, groups
    [group] = groups.values()
    assert group["Properties"] == {"Name": "gherkai-schedules"}
    assert names.schedule_group_name("gherkai-") == "gherkai-schedules"
    assert group.get("DeletionPolicy") == "Delete", group
    assert group.get("UpdateReplacePolicy") == "Delete", group


@pytest.mark.parametrize("hint", ["ReconcilerFn", "KickerFn"])
def test_advancers_depend_on_the_schedule_group(hint):
    """两个推进 Lambda 显式依赖 schedule group：函数与 group 之间没有引用，CloudFormation 不保证两者的先后；新代码一生效就往 group
    里建触发，group 必须先在。"""
    t = _template()
    [group_id] = t.find_resources("AWS::Scheduler::ScheduleGroup")
    [fn] = [res for lid, res in t.find_resources("AWS::Lambda::Function").items() if lid.startswith(hint)]
    assert group_id in _as_list(fn.get("DependsOn", [])), fn.get("DependsOn")


def _scheduler_role(t: Template) -> dict:
    [role] = [res for res in t.find_resources("AWS::IAM::Role").values()
              if any(_as_list(st["Principal"].get("Service")) == ["scheduler.amazonaws.com"]
                     for st in res["Properties"]["AssumeRolePolicyDocument"]["Statement"])]
    return role


def test_scheduler_role_is_assumed_only_by_this_accounts_scheduler_and_only_invokes_kicker():
    """Scheduler 执行角色 `{prefix}timeout-scheduler`：信任策略恰一条，主体是 Scheduler 服务、带 `aws:SourceAccount` 条件；策略恰一条
    invoke kicker，资源是按名拼出的确定性 kicker ARN（避免角色与函数互引成环）。"""
    t = _template()
    role = _scheduler_role(t)
    assert role["Properties"]["RoleName"] == "gherkai-timeout-scheduler"
    assert names.timeout_scheduler_role_name("gherkai-") == "gherkai-timeout-scheduler"
    assert role["Properties"]["AssumeRolePolicyDocument"]["Statement"] == [{
        "Action": "sts:AssumeRole", "Effect": "Allow",
        "Principal": {"Service": "scheduler.amazonaws.com"},
        "Condition": {"StringEquals": {"aws:SourceAccount": ACCOUNT}},
    }]
    kicker = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:gherkai-kicker"
    assert _role_statements(t, "TimeoutSchedulerRole") == [{
        "Action": "lambda:InvokeFunction", "Effect": "Allow", "Resource": [kicker, f"{kicker}:*"],
    }]


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
@pytest.mark.parametrize("role_hint", ["Reconciler", "Kicker"])
def test_advancers_create_and_delete_schedules_only_in_the_schedule_group(role_hint, prefix):
    """两个推进器建与删一次性触发的资源域恰是专用 group：`schedule/{prefix}schedules/*`，一条语句覆盖 job 到点停止与 run 级两族
    （名字不带 prefix）。default group 加带 prefix 的名字是被拒方案，资源域里不再出现 default。换一个前缀再合成，资源域随之变：
    写死缺省前缀的 group 名在这里照得出。"""
    stmts = [st for st in _role_statements(_template(prefix=prefix), role_hint)
             if any(a.startswith("scheduler:") for a in _as_list(st["Action"]))]
    assert stmts == [{
        "Action": ["scheduler:CreateSchedule", "scheduler:DeleteSchedule"], "Effect": "Allow",
        "Resource": f"arn:aws:scheduler:{REGION}:{ACCOUNT}:schedule/{prefix}schedules/*",
    }]


@pytest.mark.parametrize("role_hint", ["Reconciler", "Kicker"])
def test_advancers_pass_the_scheduler_role_only_to_the_scheduler_service(role_hint):
    """推进器对 Scheduler 执行角色的 `iam:PassRole` 单独一条、带 `iam:PassedToService=scheduler.amazonaws.com`；RunTask 用的那条
    （execution role 与各 task role）不带条件，也不含 Scheduler 执行角色。两条合在一起会让条件要么挡住 RunTask、要么不作用于
    Scheduler 执行角色。"""
    t = _template()
    [sched_role_id] = [lid for lid, res in t.find_resources("AWS::IAM::Role").items()
                       if res["Properties"].get("RoleName") == "gherkai-timeout-scheduler"]
    passes = _statements_with(_role_statements(t, role_hint), "iam:PassRole")
    assert len(passes) == 2, passes
    to_scheduler = [st for st in passes if sched_role_id in json.dumps(st["Resource"])]
    assert to_scheduler == [{
        "Action": "iam:PassRole", "Effect": "Allow", "Resource": {"Fn::GetAtt": [sched_role_id, "Arn"]},
        "Condition": {"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
    }]
    [to_tasks] = [st for st in passes if st is not to_scheduler[0]]
    assert "Condition" not in to_tasks
    assert sched_role_id not in json.dumps(to_tasks["Resource"])
    assert len(_as_list(to_tasks["Resource"])) == 1 + len(names.ENGINES)  # execution role + 每引擎一个 task role


def test_execution_role_and_two_task_roles():
    # 7 role：1 execution role（共享）+ 2 task role（每引擎分立，最小权限，ADR 0033）
    #        + 3 Lambda 执行角色（退出观察者 + reconciler + kicker，CDK 自动建，ADR 0034）
    #        + 1 job timeout 的 Scheduler 执行角色（Scheduler 服务 assume 它 invoke kicker，ADR 0034「job timeout」节）。
    t = _template()
    t.resource_count_is("AWS::IAM::Role", 7)


# ---- prefix 长度上限（ADR 0033「命名」节护栏）----
# 模板里带 prefix 的每一种字面量属性与它的长度上限（字符数），键是 (资源类型, 属性)。上限是 AWS 的规定：IAM 角色名、Lambda
# 函数名、EventBridge 规则名各 64，S3 桶名 63，DynamoDB 表名、ECS 集群名、任务定义 family、安全组描述各 255，ECR 仓库名 256，
# 日志组名 512，SSM 参数名连同参数 ARN 至多 1011（这里扣去夹具区域与账户下的 ARN 前缀）。schedule group 名 64（服务一侧核过，
# ADR 0033 资源清单 15.「实测」）。
_NAME_LIMITS = {
    ("AWS::IAM::Role", "RoleName"): 64,
    ("AWS::Lambda::Function", "FunctionName"): 64,
    ("AWS::Events::Rule", "Name"): 64,
    ("AWS::S3::Bucket", "BucketName"): 63,
    ("AWS::Scheduler::ScheduleGroup", "Name"): 64,
    ("AWS::DynamoDB::Table", "TableName"): 255,
    ("AWS::ECS::Cluster", "ClusterName"): 255,
    ("AWS::ECS::TaskDefinition", "Family"): 255,
    ("AWS::EC2::SecurityGroup", "GroupDescription"): 255,
    ("AWS::ECR::Repository", "RepositoryName"): 256,
    ("AWS::Logs::LogGroup", "LogGroupName"): 512,
    ("AWS::SSM::Parameter", "Name"): 1011 - len(f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter"),
}


def _prefixed_literals(t: Template, prefix: str) -> dict[tuple[str, str], set[str]]:
    """模板里各资源顶层属性中含 `prefix` 的字面量串，按 (资源类型, 属性) 归组。不按属性名挑，含 prefix 的都收进来。"""
    out: dict[tuple[str, str], set[str]] = {}
    for res in t.to_json()["Resources"].values():
        for key, value in res.get("Properties", {}).items():
            if isinstance(value, str) and prefix in value:
                out.setdefault((res["Type"], key), set()).add(value)
    return out


def test_prefix_limit_is_derived_from_the_scheduler_role_name():
    """上限由最紧的那个资源名推出：执行角色 `{prefix}timeout-scheduler` 不超过 IAM 角色名的 64 个字符，今为 47。"""
    assert names.IAM_ROLE_NAME_MAX_LEN == 64
    assert names.prefix_max_len() == 64 - len("timeout-scheduler") == 47


@pytest.mark.parametrize("context", [None, DF_CONTEXT], ids=["no-device-farm", "device-farm"])
def test_prefix_at_length_limit_synthesizes_and_every_prefixed_name_fits(context):
    """47 个字符恰为上限：合成照常通过，执行角色名恰为 64 个字符；模板里其余带 prefix 的字面量都在各自的上限之内，说明起约束的
    确实是这个角色名。带 prefix 的属性取差集：不在上限表里的（新加了一种带 prefix 名字的资源）先失败，要补上它的上限、再核对
    上限的推导；表里有而模板里没有的同样失败，表不留空转的项。"""
    prefix = "a" * 46 + "-"
    assert len(prefix) == names.prefix_max_len() == 47
    t = _template(prefix=prefix, context=context)
    assert _named(t, "AWS::IAM::Role", "RoleName") == {f"{prefix}timeout-scheduler"}
    assert len(f"{prefix}timeout-scheduler") == 64
    found = _prefixed_literals(t, prefix)
    assert set(found) == set(_NAME_LIMITS), (
        f"上限表里没有：{sorted(set(found) - set(_NAME_LIMITS))}；模板里没有：{sorted(set(_NAME_LIMITS) - set(found))}")
    for (resource_type, key), values in found.items():
        limit = _NAME_LIMITS[(resource_type, key)]
        for value in values:
            assert len(value) <= limit, f"{resource_type}.{key} 的 {value!r} 有 {len(value)} 个字符，超过 {limit}"


@pytest.mark.parametrize("prefix, said", [
    pytest.param("a" * 47 + "-", f"前缀 '{'a' * 47}-' 有 48 个字符，超过上限 47：部署要建的 IAM 角色 '{'a' * 47}-timeout-scheduler' 由前缀"
                                 "加固定后缀组成，长度为 65 个字符，AWS 规定 IAM 角色名不能超过 64 个字符。", id="over-length"),
    pytest.param("My_env-", "前缀 'My_env-' 含不允许的字符 'M'、'_'。", id="characters"),
])
def test_prefix_against_the_rule_fails_at_synth(prefix, said, tmp_path):
    """绕过命令直接合成时，合成期按同一条取值规则拒绝。入口是真实子进程里执行本包的 CDK app（生成的 cdk.json 里 app 一项就是这条
    命令），prefix 经 context 给出、stack 名由它推出：48 个字符超限时说明给出上限、当前长度与起约束的 IAM 角色名（构造库自带的名字
    校验只说某个名字不合法，不说 prefix 的上限）；带大写与下划线时说明点出不允许的字符，先于构造库对 stack 名的校验（下划线不在它收
    的字符里，它的报错只说 stack 名不合正则）。两种都接规则本身，不写前缀取自哪一层；以回溯结束、退出码 1，标准输出为空。"""
    got = process_exit([sys.executable, "-m", "gherkai_deploy_aws.app"], cwd=tmp_path, env={
        **worker_env(), "CDK_CONTEXT_JSON": json.dumps({"prefix": prefix, "version": "1.5.0"}), "CDK_OUTDIR": str(tmp_path / "cdk.out")})
    assert (got.code, got.out, frames_elided(got.err)) == (
        1, "", f"Traceback (most recent call last):\n  <各帧>\nValueError: {said}前缀只许小写字母、数字与连字符，至多 47 个字符。\n")


# ---- stopTimeout（grace 真容器校准入口，ADR 0032）----
def test_stop_timeout_defaults_to_120s():
    # 默认 stopTimeout 为 120s（贴 Fargate 上限），两个 task-def 的 container 都带（SIGTERM→SIGKILL 宽限）。
    t = _template()
    for engine in ("novaact", "midscene"):
        t.has_resource_properties("AWS::ECS::TaskDefinition", {
            "Family": f"gherkai-{engine}-worker",
            "ContainerDefinitions": Match.array_with([
                Match.object_like({"Name": f"{engine}-worker", "StopTimeout": 120}),
            ]),
        })


def test_stop_timeout_context_override():
    # -c stop_timeout=90 覆盖默认，落到 container StopTimeout（grace 真容器校准迭代试值免改 code，ADR 0032）。
    # 用 str "90"（非 int 90）——真实 CDK `-c stop_timeout=90` 恒传字符串，测真实路径（避免测试与 CLI 分叉）。
    t = _template(context={"stop_timeout": "90"})
    t.has_resource_properties("AWS::ECS::TaskDefinition", {
        "ContainerDefinitions": Match.array_with([Match.object_like({"StopTimeout": 90})]),
    })


def test_stop_timeout_accepts_upper_boundary_120():
    # **上界含 120**（即 Fargate 硬上限，也是默认值）：走**校验路径**（显式 context "120"，非默认路径的 raw is None 短路）
    # 才真正锁住 `<= 120` 的「等于」一侧——off-by-one 改成 `< 120` 时本测试会红（默认路径测不到）。
    t = _template(context={"stop_timeout": "120"})
    t.has_resource_properties("AWS::ECS::TaskDefinition", {
        "ContainerDefinitions": Match.array_with([Match.object_like({"StopTimeout": 120})]),
    })


def test_stop_timeout_accepts_lower_boundary_1():
    # 下界含 1：锁 `1 <=` 的「等于」一侧（改成 `1 <` 时本测试红）。
    t = _template(context={"stop_timeout": "1"})
    t.has_resource_properties("AWS::ECS::TaskDefinition", {
        "ContainerDefinitions": Match.array_with([Match.object_like({"StopTimeout": 1})]),
    })


def test_stop_timeout_rejects_just_over_cap_121():
    # **刚越上界 121** fail-fast：锁定上限为 120（区分 <=120 / <=119 / <=130——180 太远、区分不了边界）。
    assert outcome(_template, context={"stop_timeout": "121"}) == Raised(
        ValueError, "stop_timeout=121s 越界：Fargate 要求 1..120s（硬上限，部署期会被 ECS 拒）")


def test_stop_timeout_rejects_over_fargate_cap():
    # 远越界（180 > grace 下限 150 > 120 硬上限）也拒——错误信息点名 Fargate 的取值范围与硬上限。
    assert outcome(_template, context={"stop_timeout": "180"}) == Raised(
        ValueError, "stop_timeout=180s 越界：Fargate 要求 1..120s（硬上限，部署期会被 ECS 拒）")


def test_stop_timeout_rejects_zero_and_negative():
    # 下界外（0 / 负数）fail-fast——stopTimeout 须 ≥1。
    for bad in ("0", "-1"):
        assert outcome(_template, context={"stop_timeout": bad}) == Raised(
            ValueError, f"stop_timeout={bad}s 越界：Fargate 要求 1..120s（硬上限，部署期会被 ECS 拒）")


def test_stop_timeout_rejects_non_integer():
    # 非整数 context 值 fail-fast（笔误如 -c stop_timeout=abc）。
    assert outcome(_template, context={"stop_timeout": "abc"}) == Raised(ValueError, "stop_timeout context 须为整数秒，得到 'abc'")


def test_stop_timeout_rejects_bool_and_float_typed_context():
    # cdk.json/编程式 context 可给原生 bool/float（非 CLI str）：True→int 子类、90.5→截断会绕过「须整数秒」意图。
    # 收紧后经 str() 归一，二者均 fail-fast（与 CLI str 路径同行为，见 _resolve_stop_timeout 注释）。
    for bad in (True, 90.5):
        assert outcome(_template, context={"stop_timeout": bad}) == Raised(ValueError, f"stop_timeout context 须为整数秒，得到 {bad!r}")


# ---- 无状态批量运行事件驱动链（ADR 0034「端到端流程」cloud + 机制一/二）----
def test_reconcile_lambdas_present():
    # 3 Lambda：退出观察者（ECS STOPPED→task_exited）+ reconciler（events Stream→推进、写终态与生成报告）
    #          + kicker（runs Stream INSERT→冷启动起首批，ADR 0034）。
    t = _template()
    t.resource_count_is("AWS::Lambda::Function", 3)


def test_events_table_has_stream():
    # events 表开 Stream（NEW_IMAGE）触发 reconciler（ADR 0034）；runs 表也开 Stream、触发 kicker
    # （见 test_runs_table_has_stream_for_kicker）——本用例只验 events 这一半。
    t = _template()
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "StreamSpecification": {"StreamViewType": "NEW_IMAGE"},
    })


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
def test_ecs_stopped_rule_matches_only_this_cluster_and_targets_only_the_exit_observer(prefix):
    """EventBridge rule `{prefix}ecs-stopped` 把 task 停止事件送给退出观察者（ADR 0033 资源清单 14.、ADR 0034 机制二）：event pattern 整份比对，
    含按本 cluster 的 clusterArn 过滤；目标恰为退出观察者一个、不改写事件，且有允许这条 rule 调用它的授权。

    退出观察者不读 runs 表、不按后台执行标记分流，凡带 run 与 scope 标识的 task 停止都写退出记录，同账户同区域里另一个前缀的部署，它的 task 同样带
    这两个标识，挡住它们的只有按 cluster 的过滤（不带这两个标识的别的负载，处理函数另会跳过）：过滤丢了，别的部署的 task 停止
    会写进本部署的 events 表、再唤醒本部署的 reconciler。目标丢了，整条退出链断开，job 只能等超时那几条路收尾。cluster ARN 写字面量、
    不经 names 推导，缺省前缀与另一个前缀各合成一次，核对它随前缀变化、与模板里 cluster 的名字一致。"""
    t = _template(prefix=prefix)
    [rule_id] = t.find_resources("AWS::Events::Rule")
    rule = t.find_resources("AWS::Events::Rule")[rule_id]["Properties"]
    assert rule["Name"] == f"{prefix}ecs-stopped"
    assert rule["EventPattern"] == {
        "source": ["aws.ecs"],
        "detail-type": ["ECS Task State Change"],
        "detail": {"lastStatus": ["STOPPED"], "clusterArn": [f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{prefix}cluster"]},
    }
    assert _named(t, "AWS::ECS::Cluster", "ClusterName") == {f"{prefix}cluster"}
    [exit_fn_id] = [lid for lid in t.find_resources("AWS::Lambda::Function") if lid.startswith("ExitObserverFn")]
    targets = rule["Targets"]
    assert len(targets) == 1 and set(targets[0]) == {"Arn", "Id"}, targets  # 不带 Input / InputTransformer：原样送出事件
    assert targets[0]["Arn"] == {"Fn::GetAtt": [exit_fn_id, "Arn"]}
    # rule 调用 Lambda 要有函数一侧的授权：主体是 EventBridge、来源限定为这条 rule
    perms = [p["Properties"] for p in t.find_resources("AWS::Lambda::Permission").values()
             if p["Properties"]["FunctionName"] == {"Fn::GetAtt": [exit_fn_id, "Arn"]}]
    assert perms == [{"Action": "lambda:InvokeFunction", "FunctionName": {"Fn::GetAtt": [exit_fn_id, "Arn"]},
                      "Principal": "events.amazonaws.com", "SourceArn": {"Fn::GetAtt": [rule_id, "Arn"]}}], perms


def test_stream_event_source_mapping_to_reconciler():
    # 2 event source mapping：events Stream→reconciler（推进主链）+ runs Stream→kicker（STATE 的新建与终态写，ADR 0034）。
    t = _template()
    t.resource_count_is("AWS::Lambda::EventSourceMapping", 2)


def test_events_stream_mapping_filters_out_ttl_removes():
    """events 表的事件源 filter 必须排除 REMOVE：events 开 TTL，过期删除同样进 Stream、不带新信息，本道不让它们
    触发推进（推进方本次读到终态即返回；各道防护各挡哪些触发见 ADR 0034 端到端流程 cloud 一节「已收尾的 run 不再推演」条）。

    形态必须是 `anything-but REMOVE`、**不是** INSERT 白名单：events 虽只 PutItem，同键重写（超时处置直写的退出
    记录被迟到的观察者以真退出码/归因重写）在 Stream 上是 MODIFY，白名单会把这类携带新归因的写入静默滤掉。
    """
    t = _template()
    events_pats = [
        f["Pattern"]
        for lid, m in t.find_resources("AWS::Lambda::EventSourceMapping").items()
        if "EventsTable" in lid
        for f in m["Properties"].get("FilterCriteria", {}).get("Filters", [])
    ]
    assert len(events_pats) == 1, f"events 事件源应恰有 1 条 filter，实际 {events_pats}"
    assert json.loads(events_pats[0]) == {"eventName": [{"anything-but": ["REMOVE"]}]}, events_pats[0]


def test_events_stream_mapping_takes_batches_of_ten_with_two_retries_from_the_latest():
    """events 表 Stream → reconciler 的映射的批大小 10、重试 2 次、起点 LATEST（ADR 0033 资源清单 13.「两个 mapping 的配置」）。一批里
    的记录逐个 run 各自处理、有失败即让整次调用失败由流重试（ADR 0054 决策九第 2 条「失败与批的隔离」），批大小与重试次数决定一次失败
    牵连多少记录、重试几次之后整批丢弃。"""
    found = [m["Properties"] for m in _template().find_resources("AWS::Lambda::EventSourceMapping").values()
             if "EventsTable" in json.dumps(m["Properties"].get("EventSourceArn"))]
    assert len(found) == 1, f"events 表应恰有一个事件源映射，实际 {len(found)}"
    mapping = found[0]
    assert (mapping["BatchSize"], mapping["MaximumRetryAttempts"], mapping["StartingPosition"]) == (10, 2, "LATEST")


def test_reconciler_can_runtask_and_passrole():
    # reconciler 权限含 ecs:RunTask + iam:PassRole（起 worker task + 传 execution/task role）。
    t = _template()
    # 找带 RunTask 的 policy（reconciler 起 worker）
    t.has_resource_properties("AWS::IAM::Policy", Match.object_like({
        "PolicyDocument": {
            "Statement": Match.array_with([
                Match.object_like({"Action": "ecs:RunTask"}),
                Match.object_like({"Action": "iam:PassRole"}),
            ]),
        },
    }))


def test_runs_table_has_stream_for_kicker():
    # runs 表开 Stream（冷启动：submit create_run 的 STATE 新建 → kicker；终态写 → kicker 清扫，ADR 0034）。两表都开 Stream。
    t = _template()
    t.resource_count_is("AWS::DynamoDB::Table", 2)
    # 至少一张表（runs）的 Stream 供kicker；events 表 Stream 供 reconciler（前面 test 已验其一）——此处验两张都开
    streams = [tbl for tbl in t.find_resources("AWS::DynamoDB::Table").values()
               if tbl["Properties"].get("StreamSpecification", {}).get("StreamViewType") == "NEW_IMAGE"]
    assert len(streams) == 2, f"runs+events 两表都应开 Stream，实际 {len(streams)}"


def _runs_table_mapping(t: Template) -> dict:
    """runs 表 Stream 上的那一个事件源映射的 Properties（按 EventSourceArn 引用的表逻辑 id 认）。"""
    found = [m["Properties"] for m in t.find_resources("AWS::Lambda::EventSourceMapping").values()
             if "RunsTable" in json.dumps(m["Properties"].get("EventSourceArn"))]
    assert len(found) == 1, f"runs 表应恰有一个事件源映射，实际 {len(found)}"
    return found[0]


def test_kicker_mapping_has_exactly_the_two_filters_of_the_resource_list():
    """runs 表 Stream → kicker 的映射恰有两条过滤、命中任一即触发，逐字锁定合成出的形态（ADR 0033 资源清单 13.）：
    ① STATE 条目的新建：`eventName` 为 INSERT、新映像的 `item_type` 为 STATE（不收 META 的新建：建 run 先写 META 再写 STATE，只收 STATE
    才保证 kicker 处理时头已在）；② 使 run 成为终态的那次写：新映像是 STATE 条目、状态分组 anything-but `live`，不约束 `eventName`。
    投影、认领与 job 状态的写都让状态分组留在 live，两条都不命中，kicker 不被推进器自己的写唤醒；过滤写宽了即自触发放大。
    两条都不看后台执行标记（ADR 0034 端到端 cloud 1b）。期望值写字面量、不经 names 推导：推导出的值在 runtime 侧与 core 写下的逐字对拍。
    批大小与重试次数同属这一条。"""
    mapping = _runs_table_mapping(_template())
    patterns = [json.loads(f["Pattern"]) for f in mapping["FilterCriteria"]["Filters"]]
    assert sorted(patterns, key=json.dumps) == sorted([
        {"eventName": ["INSERT"], "dynamodb": {"NewImage": {"item_type": {"S": ["STATE"]}}}},
        {"dynamodb": {"NewImage": {"item_type": {"S": ["STATE"]}, "status_group": {"S": [{"anything-but": ["live"]}]}}}},
    ], key=json.dumps), patterns
    assert (mapping["BatchSize"], mapping["MaximumRetryAttempts"], mapping["StartingPosition"]) == (5, 2, "LATEST")


def test_no_stream_filter_looks_at_the_background_flag():
    """两个事件源映射的过滤都不看后台执行标记（ADR 0034 端到端 cloud 1b「触发过滤不看后台执行标记」）：它只作描述。"""
    t = _template()
    for lid, m in t.find_resources("AWS::Lambda::EventSourceMapping").items():
        for f in m["Properties"].get("FilterCriteria", {}).get("Filters", []):
            assert "detached" not in f["Pattern"], (lid, f["Pattern"])


def test_no_stream_mapping_configures_a_tumbling_window():
    """两条流的事件源映射都不配置翻滚窗口：配了之后送达的事件顶层会在 `Records` 之外多出窗口与状态几个键，两个推进 Lambda 按完整
    外形认载荷（ADR 0034「推进器与触发源」第 2 条的前提），每一批都会被记为认不出、正常返回，记录随之丢失。"""
    mappings = _template().find_resources("AWS::Lambda::EventSourceMapping")
    assert len(mappings) == 2
    for lid, m in mappings.items():
        assert "TumblingWindowInSeconds" not in m["Properties"], lid


def test_advancer_timeout_and_memory_satisfy_their_two_constraints():
    """两个推进 Lambda 的超时 2 分钟、内存 256MB（ADR 0033 资源清单 12.），超时守住两条约束，调超时时这里是核对点：
    ① 小于停止认领的提前量加 300 秒：run 结束之后才启动的 task 由期限加 300 秒那一次清扫停掉，启动请求必须在那之前发出；
    ② 流调用的首次加重试（次数取自事件源映射）乘超时不超过运行期限里留给冷启动的一次性余量。
    提前量、300 秒与冷启动余量取自 core / runtime 的常量，不在这里另写数字。"""
    from gherkai_core.run_deadline import OVERDUE_MARGIN_S, STOP_START_LEAD_S
    from gherkai_runtime.deadline import STARTUP_MARGIN_S

    t = _template()
    fns = {lid: res["Properties"] for lid, res in t.find_resources("AWS::Lambda::Function").items()
           if lid.startswith(("ReconcilerFn", "KickerFn"))}
    assert len(fns) == 2, sorted(fns)
    mappings = list(t.find_resources("AWS::Lambda::EventSourceMapping").values())
    assert len(mappings) == 2
    for lid, props in fns.items():
        assert (props["Timeout"], props["MemorySize"]) == (120, 256), lid
        assert (props["Timeout"], props["MemorySize"]) == (BackendStack.ADVANCER_TIMEOUT_S, BackendStack.ADVANCER_MEMORY_MB)
        assert props["Timeout"] < STOP_START_LEAD_S + OVERDUE_MARGIN_S, lid  # ①
        [mapping] = [m["Properties"] for m in mappings if m["Properties"]["FunctionName"] == {"Ref": lid}]
        assert (mapping["MaximumRetryAttempts"] + 1) * props["Timeout"] <= STARTUP_MARGIN_S, lid  # ②


def test_reconcile_lambdas_share_per_run_concurrency_cap():
    """reconciler/kicker 的 `MAX_CONCURRENCY` 是**部署侧 per-run cap**（非并发真源——真源是 definition 的
    `max_concurrency`，推进器取 min，ADR 0034 机制四）。两个 Lambda 都起 task（kicker 起首批、reconciler 续起），
    值必须**同**——不同则「首批 N 个、续起 M 个」，同一 run 的并行度随谁触发而变。
    """
    t = _template()
    caps = {name: fn["Properties"]["Environment"]["Variables"]["MAX_CONCURRENCY"]
            for name, fn in t.find_resources("AWS::Lambda::Function").items()
            if "MAX_CONCURRENCY" in fn["Properties"].get("Environment", {}).get("Variables", {})}
    assert len(caps) == 2, f"应恰有 reconciler/kicker 两个 Lambda 拿 cap，实际 {sorted(caps)}"
    assert set(caps.values()) == {str(BackendStack.DEPLOY_SIDE_MAX_CONCURRENCY)}, f"两侧 cap 应同为类常量，实际 {caps}"


def test_exit_observer_role_holds_only_the_events_table_putitem():
    """退出观察者不读 runs 表、不按后台执行标记分流（ADR 0033 资源清单 10.）：它的执行角色上（托管的日志策略之外）恰只有 events
    表的 `PutItem` 一条，没有任何指向 runs 表的语句。比全集，读权限被顺手加回来时这里失败；授权也可能经角色上挂的托管策略或
    内联策略加回来，这两处同样锁定。"""
    t = _template()
    stmts = _role_statements(t, "ExitObserver")
    [events_table_id] = [lid for lid, res in t.find_resources("AWS::DynamoDB::Table").items()
                         if res["Properties"]["TableName"] == "gherkai-events"]
    assert stmts == [{"Action": "dynamodb:PutItem", "Effect": "Allow",
                      "Resource": {"Fn::GetAtt": [events_table_id, "Arn"]}}]
    assert not any("RunsTable" in json.dumps(st) for st in stmts)
    _assert_lambda_role_has_only_basic_execution_managed_policy(t, "ExitObserverFnServiceRole")


_LAMBDA_BASIC_EXECUTION = {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"},
                                             ":iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]]}


def _assert_lambda_role_has_only_basic_execution_managed_policy(t: Template, role_prefix: str) -> None:
    """Lambda 执行角色上托管策略恰为写日志用的 AWSLambdaBasicExecutionRole 一项，角色上没有内联策略，模板里也没有挂到它上的
    客户托管策略：角色的授权只经它自己的 DefaultPolicy，`_role_statements` 比的全集才是全集。"""
    [(role_id, role)] = [(lid, res) for lid, res in t.find_resources("AWS::IAM::Role").items() if lid.startswith(role_prefix)]
    assert set(role["Properties"]) == {"AssumeRolePolicyDocument", "ManagedPolicyArns"}, sorted(role["Properties"])
    assert role["Properties"]["ManagedPolicyArns"] == [_LAMBDA_BASIC_EXECUTION]
    attached = [lid for lid, mp in t.find_resources("AWS::IAM::ManagedPolicy").items() if role_id in json.dumps(mp)]
    assert not attached, f"{role_id} 上另挂了客户托管策略：{attached}"


def test_exit_observer_env_is_only_the_events_table_and_region():
    """退出观察者的环境变量恰为 events 表名与 region：不带 runs 表名，也不带推进器才用的桶、集群与前缀（ADR 0033 资源清单 10.）。"""
    t = _template()
    [fn] = [res for lid, res in t.find_resources("AWS::Lambda::Function").items() if lid.startswith("ExitObserverFn")]
    assert fn["Properties"]["Environment"]["Variables"] == {"EVENTS_TABLE": "gherkai-events", "REGION": REGION}


def _events_table_actions(t: Template, role_hint: str) -> set[str]:
    """某角色对 events **表**（不含其 Stream）的全部授权动作。Stream 语句另算：那是事件源订阅，不是表数据面。"""
    out: set[str] = set()
    hit = False
    for _lid, p in t.find_resources("AWS::IAM::Policy").items():
        if role_hint not in json.dumps(p["Properties"].get("Roles", [])):
            continue
        hit = True
        for st in p["Properties"]["PolicyDocument"]["Statement"]:
            rj = json.dumps(st.get("Resource"))
            if "EventsTable" not in rj or "StreamArn" in rj:
                continue
            acts = st.get("Action")
            out.update(acts if isinstance(acts, list) else [acts])
    assert hit, f"找不到 Roles 含 {role_hint!r} 的 policy（角色改名别让护栏静默变绿）"
    return out


def test_exit_observer_can_only_putitem_on_events_table():
    """退出观察者对 events 表**只 PutItem**：events 是 append-only 的判定真值日志，观察者只追加 task_exited、
    不该能改/删（ADR 0033 资源清单「exit-observer 只需 events 表写（PutItem）」+「动作维度全最小」）。

    断言动作**集合相等**（不是「含 PutItem」）——CDK 的 grant_write_data 会连带
    BatchWriteItem/UpdateItem/DeleteItem/DescribeTable，只查「含」照不出这条。
    """
    acts = _events_table_actions(_template(), "ExitObserver")
    assert acts == {"dynamodb:PutItem"}, f"events 表授权面应恰是 PutItem，实际 {sorted(acts)}"


def _advancer_stmts(t: Template, role_hint: str) -> set[str]:
    """某推进器执行角色上的全部 policy 语句（规范化成可比字符串）。剔掉 event source mapping 自动加的 Stream 读语句——
    两个推进器订阅的表不同（runs vs events），这是它们**唯一**的合法权限差异（触发源，见 stack._advancer_function docstring）。"""
    out, hit = set(), False
    for _lid, p in t.find_resources("AWS::IAM::Policy").items():
        if role_hint not in json.dumps(p["Properties"].get("Roles", [])):
            continue
        hit = True
        for st in p["Properties"]["PolicyDocument"]["Statement"]:
            if "StreamArn" in json.dumps(st.get("Resource"), ensure_ascii=False):
                continue
            out.add(json.dumps(st, sort_keys=True, ensure_ascii=False))
    assert hit, f"找不到 Roles 含 {role_hint!r} 的 policy（角色改名别让护栏静默变绿）"
    return out


def test_reconciler_and_kicker_have_the_same_permission_face():
    """两个推进器**权限面同一份**（ADR 0034：同一套装配与权限，只换 handler 与触发源）。按角色归属逐条比对——曾各写一段、
    单侧摘掉 RunTask/PassRole/Scheduler 四条全量测试仍绿（既有断言不按角色归属、任一 policy 命中即过）。"""
    t = _template()
    rec, kick = _advancer_stmts(t, "Reconciler"), _advancer_stmts(t, "Kicker")
    assert rec and rec == kick, f"仅 reconciler：{rec - kick}\n仅 kicker：{kick - rec}"


# ---- 推进器执行角色的授权全集（ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表；资源清单 10.）----
def _logical_base(logical_id: str) -> str:
    """逻辑 id 去掉构造库加的 8 位哈希后缀（`RunsTable9D121A51` 记作 `RunsTable`），授权全集按它记资源、不随哈希变化。"""
    return re.sub(r"[0-9A-F]{8}$", "", logical_id)


def _resource_label(res) -> str:
    """把策略里的资源写成可读的标签：字面量 ARN 原样；`Fn::GetAtt [X, Arn]` 记作 `X`，取别的属性记作 `X.属性`；
    无分隔符的 `Fn::Join` 逐段拼接（`ArtifactsBucket/*`）。别的写法直接失败，不让认不出的资源混进比较。"""
    if isinstance(res, str):
        return res
    if "Fn::GetAtt" in res:
        logical_id, attr = res["Fn::GetAtt"]
        return _logical_base(logical_id) if attr == "Arn" else f"{_logical_base(logical_id)}.{attr}"
    if "Fn::Join" in res and res["Fn::Join"][0] == "":
        return "".join(_resource_label(part) for part in res["Fn::Join"][1])
    raise AssertionError(f"认不出的资源写法：{res}")


def _grants(t: Template, role_hint: str) -> dict[str, set[tuple[str, str, str]]]:
    """某角色全部策略语句按效果（`Allow`、`Deny`）展开成 (动作, 资源标签, 条件) 的集合；条件按 JSON 写出，没有条件记空串。两种效果
    恒有键（没有拒绝时为空集）；别的效果或写法（`NotAction`、`NotResource`）直接失败。"""
    out: dict[str, set[tuple[str, str, str]]] = {"Allow": set(), "Deny": set()}
    for st in _role_statements(t, role_hint):
        assert st["Effect"] in out and {"Action", "Resource"} <= set(st), f"{role_hint} 上出现了认不出的语句：{st}"
        cond = condition_text(st.get("Condition"))
        for action in _as_list(st["Action"]):
            for res in _as_list(st["Resource"]):
                out[st["Effect"]].add((action, _resource_label(res), cond))
    return out


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
@pytest.mark.parametrize("role_hint, trigger_table", [("Reconciler", "EventsTable"), ("Kicker", "RunsTable")])
def test_advancer_role_grants_are_exactly_the_listed_set(role_hint, trigger_table, prefix):
    """推进器执行角色的「动作 × 资源 × 条件」逐条与清单（`advancer_grants` 与 `advancer_denials`，即 ADR 0033「IAM 最小权限」节「两个推进
    Lambda 的执行角色」表）比全集，允许与显式拒绝各比一次：多授、少授与少拒都在这里失败。触发源（事件源映射自动加的 Stream 读与
    ListStreams）单独核对、只订阅各自那张表；角色上只挂写日志的托管策略一项。用构造库的读写授权集时，没有 code 路径用到的动作（含删除）
    在「多授」里列出；ECS 的动作不限定 cluster 时同样。moto 不校验 IAM，行为级测试照不出缺权限：runs 表没有条件写时后端推进不了任何
    run；桶上没有列举权限时缺键被读成拒绝访问；缺 ListTasks 或 StopTask 时 job 到点停止与清扫找不到或停不了 task。这些只能在合成模板的
    授权面上断；有用例经两个 handler 走到的路径上发出的调用都在清单里，由 `test_lambda_handlers.py` 的调用记录核对。"""
    t = _template(prefix=prefix)
    by_effect = _grants(t, role_hint)
    assert by_effect["Deny"] == set(advancer_denials()), \
        f"多拒：{sorted(by_effect['Deny'] - set(advancer_denials()))}\n少拒：{sorted(set(advancer_denials()) - by_effect['Deny'])}"
    grants = by_effect["Allow"]
    trigger = {g for g in grants if g[1].endswith(".StreamArn") or g[0] == "dynamodb:ListStreams"}
    assert trigger == {(a, f"{trigger_table}.StreamArn", "") for a in
                       ("dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator")} \
        | {("dynamodb:ListStreams", "*", "")}, sorted(trigger)
    rest = grants - trigger
    listed = advancer_grants(region=REGION, account=ACCOUNT, prefix=prefix)
    missing = {g: listed[g] for g in set(listed) - rest}
    assert rest == set(listed), f"多授：{sorted(rest - set(listed))}\n少授：{sorted(missing.items())}"
    _assert_lambda_role_has_only_basic_execution_managed_policy(t, f"{role_hint}FnServiceRole")


def _sorted_statements(stmts: list[dict]) -> list[dict]:
    """语句按 JSON 排序，各语句里成列表的资源也排序：比的是授了什么，不是构造库排列资源的次序。"""
    normalized = [{**st, "Resource": sorted(st["Resource"])} if isinstance(st.get("Resource"), list) else st for st in stmts]
    return sorted(normalized, key=lambda st: json.dumps(st, sort_keys=True))


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
@pytest.mark.parametrize("role_hint", ["Reconciler", "Kicker"])
def test_advancer_ecs_grants_are_limited_to_this_cluster(role_hint, prefix):
    """推进器的 ECS 授权恰为三条语句（ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表）：RunTask 的资源是两个 task-def family 的
    全部 revision、带条件 `ArnEquals` `ecs:cluster` 为本 cluster 的 ARN；DescribeTasks 与 StopTask 的资源是本 cluster 的 task
    （`task/{prefix}cluster/*`，不带条件）；ListTasks 的资源是 `*`、带与 RunTask 同一个条件。不带限定时，RunTask 能把 worker 起在别的
    cluster 里（那里的 task 本 cluster 的退出观察链看不到，推进器也列不出、停不了），StopTask 能停账户里任何 cluster 的 task。换一个前缀
    再合成，资源与条件随之变：写死缺省前缀的 cluster 名在这里照得出。期望值写字面量。"""
    stmts = [st for st in _role_statements(_template(prefix=prefix), role_hint)
             if any(a.startswith("ecs:") for a in _as_list(st["Action"]))]
    in_cluster = {"ArnEquals": {"ecs:cluster": f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{prefix}cluster"}}
    assert _sorted_statements(stmts) == _sorted_statements([
        {"Action": "ecs:RunTask", "Effect": "Allow", "Condition": in_cluster,
         "Resource": [f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{prefix}{e}-worker:*" for e in ("novaact", "midscene")]},
        {"Action": ["ecs:DescribeTasks", "ecs:StopTask"], "Effect": "Allow",
         "Resource": f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{prefix}cluster/*"},
        {"Action": "ecs:ListTasks", "Effect": "Allow", "Resource": "*", "Condition": in_cluster},
    ]), stmts


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
@pytest.mark.parametrize("role_hint", ["Reconciler", "Kicker"])
def test_advancer_roles_deny_writing_the_definitions_and_app_prefixes(role_hint, prefix):
    """推进器的角色恰有一条显式拒绝（ADR 0033「两个推进 Lambda 的执行角色」表「显式拒绝」行）：定义前缀与应用前缀下的全部对象上的
    `s3:PutObject` 与 `s3:PutObjectTagging`。整桶对象的读写照旧，拒绝是写的唯一例外；读不在拒绝之内（读定义前缀下的 jobs 对象是推进的
    前提）。两个前缀取命名真源的常量，与写这两处的一方同源；对两个前缀逐个核对拒绝的资源。期望值写字面量。"""
    assert (names.DEFINITIONS_PREFIX, names.APP_OBJECT_PREFIX) == ("definitions/", "apps/") == tuple(RESERVED_PREFIXES)
    stmts = _role_statements(_template(prefix=prefix), role_hint)
    [deny] = [st for st in stmts if st["Effect"] == "Deny"]
    assert sorted(_as_list(deny["Action"])) == ["s3:PutObject", "s3:PutObjectTagging"], deny
    assert "Condition" not in deny, deny
    labels = [_resource_label(r) for r in _as_list(deny["Resource"])]
    for reserved in ("definitions/", "apps/"):
        assert f"ArtifactsBucket/{reserved}*" in labels, (reserved, labels)
    assert len(labels) == 2, labels
    [whole_bucket] = [st for st in stmts if st["Effect"] == "Allow"
                      and [_resource_label(r) for r in _as_list(st["Resource"])] == ["ArtifactsBucket/*"]]
    assert sorted(_as_list(whole_bucket["Action"])) == ["s3:GetObject", "s3:PutObject", "s3:PutObjectTagging"], whole_bucket


# ---- 授权清单与 ADR 的表逐行一致（ADR 0033「IAM 最小权限」节「护栏」一条①）----
_ADR_0033 = Path(__file__).resolve().parents[2] / "docs" / "adr" / "0033-iac-aws-backend-and-composition-wiring.md"
_ADVANCER_TABLE_HEADING = "**两个推进 Lambda 的执行角色**"


def _adr_advancer_rows() -> list[tuple[str, str]]:
    """ADR 0033「两个推进 Lambda 的执行角色」表的各数据行：（动作列, 目标资源列）。找不到表时直接失败。"""
    lines = _ADR_0033.read_text(encoding="utf-8").splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(_ADVANCER_TABLE_HEADING)), None)
    assert start is not None, f"ADR 0033 里找不到以 {_ADVANCER_TABLE_HEADING} 开头的段落"
    rows: list[tuple[str, str]] = []
    for line in lines[start + 1:]:
        if not line.startswith("|"):
            if rows:
                break
            continue
        if line.startswith(("| 动作", "|---")):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        rows.append((cells[0], cells[1]))
    assert rows, "ADR 0033 的推进器授权表是空的"
    return rows


def _adr_advancer_grants(*, region: str, account: str, prefix: str) -> dict[str, set[tuple[str, str, str]]]:
    """把 ADR 的表换成清单的形态：效果（`Allow`、`Deny`）→（动作, 资源标签, 条件）的集合。

    动作列以「显式拒绝」开头的行是 `Deny`，其余是 `Allow`；动作取动作列里写成 `服务:动作` 的代码片段。资源取资源列里条件之前（「条件」
    二字之前）的全部代码片段，占位（`{prefix}`、`{region}`、`{account}`）换成取值，`{engine}` 按两个引擎展开；表与执行角色按 `named` 认成
    清单的资源标签，产物桶与桶里的对象记 `ArtifactsBucket` 与 `ArtifactsBucket/<键的写法>`，其余 ARN 与 `*` 原样；「同上」沿用上一行，两个
    task role 与 execution role 那一行按文字认。条件从两列的文字里认：资源列的「`ecs:cluster` 为本 cluster 的 ARN（`…`）」与动作列的
    `iam:PassedToService=…`。认不出的写法直接失败：表的写法改了，这里随之改。"""
    def fill(text: str) -> str:
        return text.replace("{prefix}", prefix).replace("{region}", region).replace("{account}", account)

    named = {f"{prefix}runs": ["RunsTable"], f"{prefix}events": ["EventsTable"],
             f"{prefix}timeout-scheduler": ["TimeoutSchedulerRole"]}
    bucket = f"arn:aws:s3:::{prefix}artifacts"
    task_roles = "task execution role 与两个引擎的 task role"
    out: dict[str, set[tuple[str, str, str]]] = {"Allow": set(), "Deny": set()}
    previous: list[str] | None = None
    for action_cell, resource_cell in _adr_advancer_rows():
        effect = "Deny" if action_cell.startswith("显式拒绝") else "Allow"
        actions = re.findall(r"`([a-z0-9-]+:[A-Za-z]+)`", action_cell)
        assert actions, f"认不出动作：{action_cell}"
        if resource_cell.startswith("同上"):
            assert previous is not None, f"第一行不能写同上：{resource_cell}"
            resources = previous
        elif resource_cell.startswith(task_roles):
            resources = ["TaskExecutionRole"] + [f"TaskRole{e.capitalize()}" for e in ENGINES]
        else:
            tokens = [fill(t) for t in re.findall(r"`([^`]+)`", resource_cell.split("条件", 1)[0])]
            assert tokens, f"认不出资源：{resource_cell}"
            resources = []
            for token in tokens:
                if token in named:
                    resources += named[token]
                elif token == bucket or token.startswith(f"{bucket}/"):
                    resources.append("ArtifactsBucket" + token[len(bucket):])
                elif "{engine}" in token:
                    resources += [token.replace("{engine}", e) for e in ENGINES]
                elif token.startswith("arn:") or token == "*":
                    resources.append(token)
                else:
                    pytest.fail(f"认不出资源的写法：{token}（{resource_cell}）")
        condition: dict = {}
        if in_cluster := re.search(r"`ecs:cluster` 为本 cluster 的 ARN（`([^`]+)`）", resource_cell):
            condition = {"ArnEquals": {"ecs:cluster": fill(in_cluster.group(1))}}
        elif passed := re.search(r"`iam:PassedToService=([^`]+)`", action_cell):
            condition = {"StringEquals": {"iam:PassedToService": passed.group(1)}}
        out[effect] |= {(a, r, condition_text(condition)) for a in actions for r in resources}
        previous = resources
    return out


def test_the_advancer_grant_list_follows_the_adr_table():
    """授权清单（`advancer_grants` 与 `advancer_denials`，测试一侧唯一的一份）恰是 ADR 0033「两个推进 Lambda 的执行角色」表列的允许与显式
    拒绝，按差集逐项核对：清单与合成模板由 `test_advancer_role_grants_are_exactly_the_listed_set` 比全集，这里补上清单与 ADR 之间的一段，
    三者之一单独改了即失败（例如 code 新用到一种调用，stack 与清单同改了、ADR 的表没有跟上）。"""
    adr = _adr_advancer_grants(region=REGION, account=ACCOUNT, prefix="gherkai-")
    for effect, listed in (("Allow", set(advancer_grants(region=REGION, account=ACCOUNT, prefix="gherkai-"))),
                           ("Deny", set(advancer_denials()))):
        assert listed, effect
        assert adr[effect] == listed, \
            f"{effect} 只在 ADR 的表里：{sorted(adr[effect] - listed)}\n只在清单里：{sorted(listed - adr[effect])}"

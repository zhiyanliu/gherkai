"""资源命名（ADR 0033「命名：资源名由一个前缀推出」一节）——共享部分**直接 import 产品本体 `gherkai_runtime.names`（真同源）**。

曾因「CDK 独立工程、不能 import 当时的 `cli` 包（今 `gherkai_cli`）」在此复刻命名函数（双写、靠对拍测试防漂移）；组合根共享层
抽为平级包（今 `runtime/gherkai_runtime`）后（ADR 0016「演进」节），命名纯函数移入零依赖的
`gherkai_runtime.names`，本文件退成「re-export + provider 特有常量」的薄壳——复刻消除，护栏测试转为结构性保证。

**本模块零 `aws_cdk` 依赖**：`cli.py`（provider 命令面，绝不 import aws_cdk——jsii import 即起 node 子进程，
ADR 0037 决策 6）与 `stack.py`（CDK 侧）共用它，故此处只放纯字符串推导。
"""
from __future__ import annotations

# 共享命名真源（re-export 保 stack.py/tests 既有引用不动）
from gherkai_runtime.names import (  # noqa: F401
    APP_OBJECT_EXPIRE_DAYS,
    APP_OBJECT_PREFIX,
    APP_OBJECT_TAG,
    BACKEND_INTERFACE_FIELD,
    BACKEND_INTERFACE_VERSION,
    BACKEND_VERSION_KEY,
    BASE_CLUSTER,
    BASE_BUCKET,
    BASE_EVENTS_TABLE,
    BASE_EXIT_OBSERVER_LAMBDA,
    BASE_KICKER_LAMBDA,
    BASE_RECONCILER_LAMBDA,
    BASE_RUN_TIMER_SCHEDULE,
    BASE_RUNS_TABLE,
    BASE_SCHEDULE_GROUP,
    BASE_TIMEOUT_SCHEDULER_ROLE,
    DATA_VERSIONS_FIELDS,
    DATA_VERSIONS_KEY,
    DEFAULT_PREFIX,
    DEFINITIONS_PREFIX,
    DEVICE_FARM_PROJECT_KEY,
    DEVICE_FARM_PROJECT_PENDING,
    DEVICE_FARM_REGION,
    ENGINES,
    IAM_ROLE_NAME_MAX_LEN,
    IMAGE_LABEL_WORKER_CAPABILITIES,
    IMAGE_LABEL_WORKER_PROTOCOL_VERSION,
    RUN_RECORD_FORMAT_FIELD,
    RUN_TIMER_KINDS,
    RUNS_ITEM_TYPE_ATTR,
    RUNS_STATE_ITEM,
    RUNS_STATUS_GROUP_GSI,
    SCHEDULE_NAME_DIGEST_LEN,
    STATE_STATUS_GROUP_ATTR,
    STATE_WORKER_TASK_DEF_ARNS_ATTR,
    STATUS_GROUP_LIVE,
    TAG_DIGEST,
    TAG_RETIRED_AT,
    TAG_TEMPLATE,
    TAG_VARIANT,
    TAG_VERSION,
    UNKNOWN_RELEASE_VERSION,
    VPC_KEY,
    WORKER_DEFAULT_KEY,
    WORKER_PROTOCOL_FIELD,
    WORKER_VARIANT_ROOT_KEY,
    container_name,
    default_name,
    device_farm_interactive_endpoint_resource,
    device_farm_session_arn_prefix,
    ecr_repo_name,
    job_timeout_schedule_name,
    short_digest,
    prefix_max_len,
    run_timer_schedule_name,
    schedule_group_name,
    ssm_path,
    task_def_name,
    timeout_scheduler_role_name,
    validate_device_farm_project_arn,
    validate_prefix,
    validate_variant,
    worker_template_key,
    worker_variant_key,
)


# Lambda asset 构建目录的落点 env——**命令进程 → cdk 起的 app 进程之间的管道**（`cli.Provider._invoke_cdk` 写、
# `stack.BackendStack._build_lambda_asset` 读）。放在本模块是因为两侧唯一的共同 import 就是它（`cli.py` 不能
# import `stack.py`：那会拉起 aws_cdk/jsii 的 node 子进程）。
# **不做成 CDK context**：它是管道、不是设计参数，混进 context 会破坏「flag 面与 context 配置项全集相等」这条对齐
# （ADR 0037 决策 6）。缺它（直接运行 cdk synth）→ app 侧自建 mkdtemp。
LAMBDA_ASSET_DIR_ENV = "GHERKAI_LAMBDA_ASSET_DIR"


def stack_name(prefix: str) -> str:
    """CloudFormation stack 名（即 `app.py` 给 `BackendStack` 的 construct id，CDK 据此定 stack 名）。

    **两个消费者必须恒等**：`app.py` 建 stack 用它；`cli.py` 的 VPC 取值三态比对用它 `DescribeStacks`
    探「stack 是否已存在」（ADR 0037 决策 6 三态①）。任一侧单独改推导 → 要么部署出第二套 stack、要么
    三态误判成「真首次部署」而放行了错的取值 —— 故收在此一处。
    **公式不得变更**：现网已部署的 stack 就叫这个名，改推导等于换 stack（旧 stack 遗留、新 stack 与旧资源撞名）。
    """
    return f"BackendStack-{prefix.rstrip('-') or 'default'}"


def ssm_version_path(prefix: str) -> str:
    """版本戳的 SSM 路径（ADR 0037 决策 6「版本戳」）：值是执行部署的 gherkai 的发行版本，只作事实，取不到时为
    `UNKNOWN_RELEASE_VERSION`。"""
    return ssm_path(prefix, BACKEND_VERSION_KEY)


def ssm_data_versions_path(prefix: str) -> str:
    """数据版本参数的 SSM 路径（ADR 0037 决策 6「数据版本参数」）：stack 写它，命令行工具与部署命令按同一个键
    `ssm_path(prefix, DATA_VERSIONS_KEY)` 读。名字属跨版本不变的约定（ADR 0037 决策 7「跨版本不变的约定」约定一）。"""
    return ssm_path(prefix, DATA_VERSIONS_KEY)


def ssm_vpc_path(prefix: str) -> str:
    """生效 VPC 取值的 SSM 路径（ADR 0037 决策 6「VPC 取值持久化比对，三态齐全」）。

    值形态三种：`default` / `new:<所建 vpc-id>` / `<复用的 vpc-id>`——`new` 取值也存出所建 vpc-id 使其可回溯核对。
    比对逻辑（含 `new:` 前缀匹配）在 `cli.vpc_spec_matches`，与本路径同一批语义、别在别处重写。
    """
    return ssm_path(prefix, VPC_KEY)


def ssm_device_farm_project_path(prefix: str) -> str:
    """云端 Device Farm 项目 ARN 的 SSM 路径（ADR 0051 决策 10、ADR 0033 资源清单第 11 条）。

    写者是 stack 资源：值由 `deploy` 在 cdk 之前找回或建立项目后经 context 传入，随部署事务同生死、随 `destroy` 删除；项目本身不归
    stack 管理，`destroy` 保留。provider 的 deploy 读它核对已有项目，diff / --synth-only / destroy 读它的现值作为 context；提交侧与 doctor 经 `ssm_path(prefix, DEVICE_FARM_PROJECT_KEY)` 读同一个键。
    """
    return ssm_path(prefix, DEVICE_FARM_PROJECT_KEY)


def ssm_worker_template_path(prefix: str, engine: str) -> str:
    """引擎 worker task-def **模板 revision ARN** 的 SSM 路径（ADR 0038「SSM 参数与命名真源」第 1 行）。

    写者是 stack 资源（随 `gherkai deploy` 的 cdk 事务同生死、回滚不留错值），值取 CDK 内
    `taskDefinition.taskDefinitionArn`（`AWS::ECS::TaskDefinition` 的 `Ref` 返回带 revision 的 ARN）。
    `push-worker` 永远从它复制模板，不抄「最近一次」revision。
    """
    return ssm_path(prefix, worker_template_key(engine))

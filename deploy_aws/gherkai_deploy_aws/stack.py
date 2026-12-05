"""BackendStack（ADR 0033）：`--backend cloud` 需要的全部 AWS 资源。

一套 stack 建齐（可按 prefix 多实例化，多环境 prod-/stage-）：
- DynamoDB：{prefix}runs（控制面/RunStore，只带一个稀疏 GSI：按状态分组分区、以 run_id 排序的 status_group-run_id-index，
  供 worker revision 清理的引用检查（ADR 0038）与 list-runs（ADR 0041 决策七）共用，ADR 0030 决定六）
  + {prefix}events（events-out，开 expires_at TTL）；两表均开 Stream（NEW_IMAGE）供事件驱动链
- S3：{prefix}artifacts（Result/Report/job-in/artifact-upload，按 prefix key 分片；桶根下另有提交记录的 jobs 对象
  definitions/ 与设备目标的安装包 apps/）+ lifecycle 规则 expire-job-in（按对象 tag gherkai=job-in 7 天过期）与 expire-apps（按对象 tag gherkai=app
  14 天过期，ADR 0051 决策 9）
- ECS：{prefix}cluster + 2 task-def（novaact/midscene，各自镜像/task role）
- ECR：2 repo（承各 variant 的 worker 镜像；由 `gherkai deploy push-worker` 推，synth 不触发 docker build；
  **无 lifecycle 规则**，见 _one_task_def）
- Lambda/事件驱动链（见 _reconcile_lambdas）：{prefix}exit-observer / {prefix}reconciler /
  {prefix}kicker 三 Function + EventBridge rule {prefix}ecs-stopped + 两表 Stream 的 event source mapping
  （都带 filter：events 表那条排除 TTL 过期删除（anything-but REMOVE），kicker 那条有两条过滤，只收 STATE 条目的新建与
  使 run 成为终态的那次写）+ 一次性定时触发的专用 schedule group {prefix}schedules（触发本身由推进器运行期建，不归 stack）
- IAM：每引擎一个 task role（最小权限，对定义前缀 definitions/ 下的对象显式拒绝读写；拿到 Device Farm 项目 ARN 时 Midscene 的
  另加设备与应用前缀权限，见 _grant_midscene_devices）+ 共享 execution role + 3 个 Lambda 执行角色（两个推进器的授权按动作 × 资源
  逐项写出，起、描述、停止与列举 task 限定在本 cluster，对定义前缀与应用前缀下的对象显式拒绝写，见 _advancer_function）+ 一次性定时
  触发的 Scheduler 执行角色 {prefix}timeout-scheduler
- VPC + worker 安全组 WorkerSg：子网与安全组 ID 经环境变量注给两个推进器 Lambda（起 worker task 的只有它们），不写进 SSM
- SSM 部署戳（**stack 资源、非命令事后 put_parameter**——与部署事务同生死、回滚不留错值，ADR 0037 决策 6；每次部署整条写下，
  属整条换新，同篇决策 7「写的一方」）：
  /{prefix}backend/version（版本戳：执行这次部署的 gherkai 的发行版本，只作事实，取不到时为 unknown）、
  /{prefix}backend/data-versions（数据版本参数：合成时取自已安装的三个数据版本常量，ADR 0037 决策 6、7；这两个参数在整次
  更新的末尾才变，见 _ssm_version_params）、
  /{prefix}backend/vpc（生效 VPC 取值，供下次 deploy 三态比对）、
  /{prefix}backend/worker-template/<engine>（task-def 模板 revision ARN，ADR 0038 四步第 1 步）、
  /{prefix}backend/device-farm-project（云端 Device Farm 项目 ARN，只在 context 带合法 ARN 时建，ADR 0051 决策 10；
  项目本身由 `gherkai deploy` 在 cdk 之前找回或建立、不归本 stack 管理）

命名走 `names`（re-export 产品本体 `gherkai_runtime.names`，与 cli compose 真同源，ADR 0033 护栏）。
context 配置项由 `gherkai deploy` 拼给（见 app.py 头 / ADR 0037 决策 6），本文件只读不定 flag 面。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from aws_cdk import (
    Stack,
    RemovalPolicy,
    CfnOutput,
    Duration,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_ecr as ecr,
    aws_iam as iam,
    aws_ssm as ssm,
    aws_logs as logs,
    aws_lambda as lambda_,
    aws_events as events,
    aws_events_targets as targets,
    aws_lambda_event_sources as lambda_sources,
    aws_scheduler as scheduler,
)
from constructs import Construct
from gherkai_runtime.data_versions import local_data_versions

from gherkai_deploy_aws import names


def _data_versions_value() -> str:
    """数据版本参数的值：已安装的这一组包的三个数据版本，序列化成 JSON 对象（ADR 0037 决策 6「数据版本参数」）。

    序列化是确定的：键按 `names.DATA_VERSIONS_FIELDS` 的次序、分隔符不带空白。同一组常量每次合成都得到同一个串，不给已部署的
    stack 造出没有意义的变更集；读方只按 JSON 解析，键序与空白不影响它读出的值。
    """
    versions = local_data_versions()
    return json.dumps({field: versions[field] for field in names.DATA_VERSIONS_FIELDS}, separators=(",", ":"))


class BackendStack(Stack):
    # Fargate 平台对 container stopTimeout 的硬上限（SIGTERM→SIGKILL 宽限）。ECS 部署期会拒 >120s（对 EC2 launch
    # type 无此限、对 Fargate 有）；此常量供 synth 期 fail-fast，别等到 deploy 时才失败（Nova grace 下限 150s>120s 冲突的根源，见 ADR 0032）。
    FARGATE_STOP_TIMEOUT_MAX_S = 120
    # 部署侧 per-run 并发 cap（**非真源**：真源是 definition 的 max_concurrency，推进器取 min，ADR 0034 机制四）。task 计入
    # 部署方账单，故部署方保留总量控制权、钳住提交侧声明。reconciler 与 kicker 两个推进器**必须同值**（首批与续起并行度
    # 一致）——单点在此，两个推进器共用同一份 advancer_env（同值由结构保证，不靠人对齐）。
    # 取 20：提交侧默认 4，cap 只在提交者明确要更高并发时起作用；单 run 20 个 Fargate task 远在账户配额之内，真正的
    # 天花板是模型服务的速率限制（并发高了 5xx/限流更常见），那是 worker 重试面的事、不由 cap 兜。
    DEPLOY_SIDE_MAX_CONCURRENCY = 20
    # 两个推进 Lambda（reconciler / kicker）的超时（秒）与内存（MB），ADR 0033 资源清单 12.。超时受两条约束，调它之前先核对：
    # ① 小于停止认领的提前量加 300 秒（360 秒）：run 结束之后才启动的 task，按计划到来的最后一次清扫是期限加 300 秒那一次，
    #    过了期限减 60 秒不再认领，启动请求在认领它的那次调用之内发出、不晚于本超时，那次清扫的计划时刻因此在启动请求发出之后；
    # ② 3 倍超时（流调用的首次加两次重试，见 _reconcile_lambdas 的事件源配置）不超过运行期限里留给冷启动的 900 秒一次性余量。
    # 内存按部署之后的实测定，不够时先调内存（CPU 随内存分配）、不先调超时。两条约束由 tests/test_stack.py 按合成模板与
    # core / runtime 里的提前量、余量常量核对。
    ADVANCER_TIMEOUT_S = 120
    ADVANCER_MEMORY_MB = 256
    DEFAULT_STOP_TIMEOUT_S = 120  # 默认贴 Fargate 上限：尽量给 worker 会话释放+安全点提前上传的预算（grace 真容器校准见 ADR 0032），可 -c stop_timeout= 覆盖
    # 产物桶的生命周期规则 id（规则本身见 _storage）
    LIFECYCLE_EXPIRE_JOB_IN = "expire-job-in"
    LIFECYCLE_EXPIRE_APPS = "expire-apps"

    def __init__(self, scope: Construct, construct_id: str, *, prefix: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.prefix = prefix
        self._validate_prefix()
        self.stop_timeout_s = self._resolve_stop_timeout()
        self.version = self._resolve_version()
        self.device_farm_project_arn = self._resolve_device_farm_project()  # None 即不启用设备支持

        vpc = self._network()    # 同时定 self._vpc_spec（生效 VPC 取值，写进 SSM 供下次 deploy 三态比对）
        self._storage()          # DDB ×2 + S3 ×1
        self._cluster(vpc)       # {prefix}cluster（RunTask 时推进器按名指定，task-def 不绑 cluster）
        self._task_definitions()  # 2 引擎：ECR + task-def + task role + 模板 revision ARN 写 SSM
        self._worker_security_group(vpc)  # worker task 用的安全组（推进器的 SECURITY_GROUPS env 取它）
        # 诊断输出（cdk deploy 后打印，便于人工核对提交侧用的 --prefix 与部署一致）
        CfnOutput(self, "Prefix", value=self.prefix)
        self._ssm_vpc_spec()  # 写生效 VPC 取值（ADR 0037 决策 6，随事务同生死）
        self._ssm_device_farm()  # 有项目 ARN 时写进 SSM（ADR 0051 决策 10，随事务同生死）
        self._reconcile_lambdas(vpc)  # 无状态批量运行（ADR 0034）：退出观察者 + reconciler + kicker 三 Lambda + EventBridge + Stream
        # 必须是最后一步：两个参数声明依赖此前建好的全部子 construct，之后再建的资源不在它们的依赖里
        self._ssm_version_params()  # 版本戳与数据版本参数（ADR 0037 决策 6，整次更新的末尾才变）

    # ---- prefix 长度校验（ADR 0033「命名」节护栏）----
    def _validate_prefix(self) -> None:
        """**synth 期 fail-fast**：prefix 超过 `names.prefix_max_len()` 时拒绝合成（ADR 0033「命名」节护栏）。

        上限由带 prefix 的资源名里最紧的一条推出：定时触发的执行角色 `{prefix}timeout-scheduler` 不能超过 IAM 角色名的上限。
        这条校验的作用是给出一句完整的说明：上限、当前长度与起约束的那个名字，上限由命名真源按公式推出，不依赖构造库自带的
        校验。构造库对部分资源也在合成期校验名字（实测 aws-cdk-lib 2.268：48 个字符的 prefix 被 IAM 角色的名字校验拒绝，更长时
        先撞上 Lambda 函数名或桶名的校验），但各类资源校验与否、报错先报哪一个随资源类型与库版本而变，报错只说那一个名字不合法、
        不说 prefix 的上限是多少；L1 的 schedule group 名超长时只给一条模板校验警告，合成照常通过。
        代价：diff / destroy 同样要合成本 stack，也会被这条校验拦下（同 _resolve_stop_timeout）；deploy 在调 cdk 之前
        已找回或建立 Device Farm 项目，被这条校验拦下时账户里会留下 `{prefix}devices` 项目。
        """
        if len(self.prefix) > names.prefix_max_len():
            role_name = names.timeout_scheduler_role_name(self.prefix)
            raise ValueError(
                f"--prefix 至多 {names.prefix_max_len()} 个字符，当前为 {len(self.prefix)} 个（{self.prefix!r}）："
                f"部署要建的 IAM 角色 {role_name!r} 由前缀加固定后缀组成，长度为 {len(role_name)} 个字符，"
                f"AWS 规定 IAM 角色名不能超过 {names.IAM_ROLE_NAME_MAX_LEN} 个字符。请改用更短的前缀。"
            )

    # ---- stopTimeout 解析（grace 真容器校准落点，ADR 0032）----
    def _resolve_stop_timeout(self) -> int:
        """container stopTimeout（秒）：`-c stop_timeout=N` 覆盖，默认 120s。

        grace 真容器校准的**唯一落点**（云端停止 worker 只经推进器发的 `StopTask`，没有运行期 grace 参数，真实宽限由
        task-def 期这个常量决定，ADR 0024「终止契约」节机制层、ADR 0032「真容器校准结论」第 4 条）。做成 context 可配是为
        迭代试不同 grace 值免改 code。
        **synth 期 fail-fast**：Fargate 硬上限 120s，>120 部署期必被 ECS 拒——早报错、点明是 Fargate 限制而非笔误。
        （Nova grace 下限 150s>120s 的冲突正卡在这条硬上限上，解法见 ADR 0032「真容器校准结论」节第 4 条。）
        """
        raw = self.node.try_get_context("stop_timeout")
        if raw is None:
            return self.DEFAULT_STOP_TIMEOUT_S
        # 显式收紧类型再转：CLI `-c stop_timeout=` 恒给 str，但 cdk.json / 编程式 context 可给原生 bool/float——
        # 直接 int(raw) 会静默把 True→1、90.5→90（bool 是 int 子类、float 截断），绕过「须为整数秒」意图。故先经
        # str() 归一：str(True)='True' / str(90.5)='90.5' 都会让 int() 抛 ValueError，与 CLI str 路径行为一致。
        try:
            seconds = int(str(raw))
        except ValueError:
            raise ValueError(f"stop_timeout context 须为整数秒，得到 {raw!r}")
        if not 1 <= seconds <= self.FARGATE_STOP_TIMEOUT_MAX_S:
            raise ValueError(
                f"stop_timeout={seconds}s 越界：Fargate 要求 1..{self.FARGATE_STOP_TIMEOUT_MAX_S}s（硬上限，部署期会被 ECS 拒）"
            )
        return seconds

    # ---- 版本戳解析（ADR 0037 决策 6「版本戳」）----
    def _resolve_version(self) -> str:
        """版本戳的值：**`-c version=` 必给、无隐式默认**，取值是 PEP 440 版本或字面量 `names.UNKNOWN_RELEASE_VERSION`。

        版本戳只作事实、不参与任何判断（读它的各处见 ADR 0037 决策 6「版本戳」）。值来自发起这次部署的命令：`gherkai deploy`
        传 CLI 自己的发行版本，取不到时（例如直接从源码执行）传 `unknown`，读到它的地方显示为「未知」。
        **不在此回落成「本包自报的 dist 版本」**：本 stack 由 cdk CLI 起的子进程合成，与命令进程可能分叉（换 interpreter / 混装），
        editable 树里各包版本也各自漂，回落值会静默写下另一个包的版本，记下的事实就是错的。命令总会传入一个值，缺它只会是绕过
        命令直接执行 app，故缺即 fail-fast、点明该走 `gherkai deploy`。
        **synth 期校验形态**：命令只传这两种值，别的串说明接线有误；用户文档还以记下的发行版本作定制镜像模板 FROM 行里基础
        镜像 tag 的缺省，合成时就拒掉，不让一个既不是发行版本、又不是 `unknown` 的串写进后端。
        """
        raw = self.node.try_get_context("version")
        if not raw:
            raise ValueError(
                "缺 version context：版本戳没有隐式默认。正式路径是 `gherkai deploy`（它传自己的发行版本，取不到时传 "
                f"{names.UNKNOWN_RELEASE_VERSION}）；手工合成请显式给 -c version=<PEP 440 版本或 {names.UNKNOWN_RELEASE_VERSION}>"
            )
        version = str(raw)
        if version == names.UNKNOWN_RELEASE_VERSION:
            return version
        from packaging.version import InvalidVersion, Version  # 本包直接 import、直接声明（ADR 0037 决策 2c）
        try:
            Version(version)
        except InvalidVersion as exc:
            raise ValueError(
                f"version context 既不是合法的 PEP 440 版本，也不是 {names.UNKNOWN_RELEASE_VERSION}：{version!r}。"
                f"`gherkai deploy` 只传这两种值；手工合成请改用其中一种。原因：{exc}"
            ) from exc
        return version

    # ---- 云端 Device Farm 项目 ARN（ADR 0051 决策 10、ADR 0037 决策 6）----
    def _resolve_device_farm_project(self) -> str | None:
        """`-c device_farm_project=` 给的项目 ARN；缺省或等于「待建立」占位时返回 None。

        值由命令派生、不给 flag：`gherkai deploy` 在 cdk 之前找回或建立项目后传 ARN，`diff` / `--synth-only` / `destroy`
        传 SSM 现值或占位（哪种情形用占位见 ADR 0051 决策 10）。**缺省或占位不报错**（与 `_resolve_version` 相反）：部署方
        没有 Device Farm 权限、SSM 里也没有值时照常部署，只是不启用设备支持——None 使本 stack 不写项目 ARN 参数、不给
        Midscene task role 授设备权限。
        **其余任何值（含空串）都过形态校验**，不合格在合成期抛 ValueError：形态不对的 ARN 拼出的会话前缀只会在运行期表现为
        AccessDenied；把它静默当作缺省则更糟，一次接线错误就会让已部署的设备授权在这次部署里被撤掉。
        """
        raw = self.node.try_get_context("device_farm_project")
        if raw is None or raw == names.DEVICE_FARM_PROJECT_PENDING:
            return None
        return names.validate_device_farm_project_arn(str(raw))

    # ---- DynamoDB ×2 + S3 ×1（ADR 0033 资源清单；schema 权威源在此，core/tests/conftest.py 的 moto fixture 只按各测试需要局部复刻键 schema）----
    def _storage(self) -> None:
        # runs 表（控制面/RunStore）：PK=run_id(S) / SK=item_type(S，值 META/STATE）。
        # **开 Stream（NEW_IMAGE）**：submit 的 create_run 写下 STATE（INSERT）→ 触发 kicker Lambda 冷启动（起首批 task）；使 run
        # 成为终态的那次写同样触发它、清扫仍在执行的 task。filter 在 event source mapping（见 `_reconcile_lambdas`），推进器之后写
        # runs 表的投影、认领与 job 状态的写不触发 kicker——无自触发放大。
        self._runs_table = dynamodb.Table(
            self, "RunsTable",
            table_name=names.default_name(self.prefix, names.BASE_RUNS_TABLE),
            partition_key=dynamodb.Attribute(name="run_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="item_type", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            stream=dynamodb.StreamViewType.NEW_IMAGE,  # ADR 0034：STATE 的新建与使 run 成为终态的写触发 kicker Lambda
            removal_policy=RemovalPolicy.RETAIN,  # 保留数据、防误删（stack 销毁不带走表）
        )
        # **按状态分组分区、`run_id` 排序的稀疏 GSI，runs 表唯一的索引**（ADR 0030 决定六「runs 表只有一个 GSI」条）：worker revision
        # 清理的引用检查读 `live` 分组、取各 run 的 `worker_task_def_arns`，`list-runs` 读 `live` 分组与各终态分组，两者共用这一个索引。
        # - **稀疏是构造出来的**：分组属性由 `DynamoDBRunStore` 在每一处写 run 级 `status` 的同一次写里派生写出（写入规则见
        #   core 的 `status_group`），只有 STATE item 带它（META item 没有），故索引里只有 STATE。
        # - **分区键取分组而非 `status`**：`pending` 换到 `running` 时分组仍是 `live`、是同值写，索引键不变、不产生索引写，
        #   索引项在 run 收尾之前一直在 `live` 分组，清理的快照不会因换键的传播间隙漏掉在用的 run。
        # - **projection 取 INCLUDE `worker_task_def_arns`**：清理的快照取的是索引投影出的属性，不投影则查询结果里没有
        #   revision 列表、引用检查静默失效（会删掉运行中 run 仍在用的 revision）。不用 ALL：STATE 的 `jobs` Map 随 job 数
        #   增长，全投影等于给每个 run 存第二份；不投影 `status` 与 `jobs`，只改它们的写不产生索引写。
        # - **必须有索引、不能 Scan**：runs 表 `RETAIN`、无 TTL、随历史单调增长，Scan 成本无上界
        #   （ADR 0038 被拒方案「清理靠全表 Scan runs 表」）。
        self._runs_table.add_global_secondary_index(
            index_name=names.RUNS_STATUS_GROUP_GSI,
            partition_key=dynamodb.Attribute(name=names.STATE_STATUS_GROUP_ATTR, type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="run_id", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=[names.STATE_WORKER_TASK_DEF_ARNS_ATTR],
        )
        # events 表（events-out）：PK=pk(S，run_id#scope_id) / SK=seq(N)；body 非键属性不声明。
        # 开 TTL：expires_at（worker 写 now+7d epoch 秒，ADR 0033/0024）自动过期旧事件。
        # **开 Stream（NEW_IMAGE，ADR 0034）**：worker PutItem 执行事件 / 退出观察者写 task_exited → Stream 触发
        # reconciler Lambda 推进（无状态批量运行的事件驱动主链，ADR 0024「DynamoDB 作 events-out 传输」节「读端由 DynamoDB
        # Streams 唤醒」条）。
        self._events_table = dynamodb.Table(
            self, "EventsTable",
            table_name=names.default_name(self.prefix, names.BASE_EVENTS_TABLE),
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="seq", type=dynamodb.AttributeType.NUMBER),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",  # DDB TTL（ADR 0033）
            stream=dynamodb.StreamViewType.NEW_IMAGE,  # ADR 0034：触发 reconciler Lambda
            removal_policy=RemovalPolicy.RETAIN,
        )
        app_tag_key, app_tag_value = names.APP_OBJECT_TAG.split("=", 1)  # 上传侧用的是查询串写法 k=v
        # artifacts 桶：Result(jobs/) + Report(index/manifest) + job-in + artifact-upload，
        # 全按 key 前缀 <report_dir>/<run_id>/ 分片；桶根下另有不随报告前缀变化的 definitions/（提交记录的 jobs 对象）与 apps/。
        self._bucket = s3.Bucket(
            self, "ArtifactsBucket",
            bucket_name=names.default_name(self.prefix, names.BASE_BUCKET),
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,  # 安全：私有桶
            encryption=s3.BucketEncryption.S3_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
            # job-in 对象生命周期（ADR 0033）：FargateEngine 写的 job-in 是喂 worker 的一次性输入（读完即无用），
            # 无清理会随 run 堆积。**按对象 tag `gherkai=job-in` 过期、非 key 前缀**——job-in 落 `<prefix><run_id>/jobs-in/`
            # （run_id 在中间），lifecycle 纯前缀 filter 框不住、且会误伤同前缀下的判定真值(jobs/)/报告；tag 精确只框 job-in。
            # 7 天：对齐 events 表 TTL 心智（协调/输入类脚手架，留窗口供事后调查失败 run，之后自动清）。判定真值(jobs/)、
            # 报告(index.html / manifest.json)不打此 tag、不受影响（长期保留，误删代价高，同 RETAIN 精神）。
            lifecycle_rules=[
                s3.LifecycleRule(
                    id=self.LIFECYCLE_EXPIRE_JOB_IN,
                    enabled=True,
                    tag_filters={"gherkai": "job-in"},
                    expiration=Duration.days(7),
                ),
                # 设备目标的安装包（ADR 0051 决策 9 保留承诺）：CLI 上传与同键刷新时打 tag gherkai=app，按 tag 过期 E 天。
                # 标签与天数取 names 的常量，与上传侧同源：上传侧的复用窗口 E − R 是按这条规则推出来的，两侧各写一份就可能
                # 出现上传侧还在复用、对象却已过期的情形。按 tag 而非 `apps/` 前缀，与 expire-job-in 同一取向：`--report-dir`
                # 取 `apps` 时，run 的判定真值与报告也落在 `apps/` 下，前缀规则会把它们一并删掉。
                s3.LifecycleRule(
                    id=self.LIFECYCLE_EXPIRE_APPS,
                    enabled=True,
                    tag_filters={app_tag_key: app_tag_value},
                    expiration=Duration.days(names.APP_OBJECT_EXPIRE_DAYS),
                ),
            ],
        )

    # ---- VPC（Fargate awsvpc 用）：三种取值 context 可指定（ADR 0033/0037 决策 6，`--vpc` 必给、命令侧无隐式默认）----
    def _network(self) -> ec2.IVpc:
        """建/取 VPC，**并把生效的取值记进 `self._vpc_spec`**（写 SSM 供下次 deploy 三态比对，ADR 0037 决策 6）。

        取值形态（与 `gherkai deploy --vpc` 三种取值一一对应，比对逻辑在 `cli.vpc_spec_matches`）：
        `<vpc-id>` 表示复用现有、`default` 表示账户默认 VPC、`new:<所建 vpc-id>` 表示本 stack 新建（存出所建 id
        使 `new` 取值也可回溯核对）。**取值必须在此一处推导**——它是「这次部署到底落在哪个 VPC」的唯一记账点，
        与真正建/取 VPC 的分支同生死；分两处写就会出现「SSM 说 default、资源建在新 VPC」的错账。
        """
        # 优先级：-c vpc_id=xxx（用现有 VPC）> -c use_default_vpc=true（用账户默认 VPC）> 建新。
        # 三种取值都走**公有子网 + assignPublicIp=ENABLED** 出网连 AgentCore/Bedrock/S3/DDB（worker 只出不入），**零 NAT 成本**。
        vpc_id = self.node.try_get_context("vpc_id")
        if vpc_id:
            self._vpc_spec = str(vpc_id)
            return ec2.Vpc.from_lookup(self, "BackendVpc", vpc_id=vpc_id)
        if str(self.node.try_get_context("use_default_vpc")).lower() == "true":
            self._vpc_spec = "default"
            return ec2.Vpc.from_lookup(self, "BackendVpc", is_default=True)
        # 建新：2-AZ、**零 NAT**（nat_gateways=0）。worker 落公有子网 + 公网 IP 出网，与 _worker_subnet_ids 的
        # 「公有子网优先」及推进器 Lambda 的 ASSIGN_PUBLIC_IP 缺省 ENABLED 一致——不建常驻计费的 NAT。
        # **真私有子网隔离（NAT/VPC endpoint 出网）留 backlog**：现三种取值均公有子网出网，若未来要私有隔离需同步
        # _worker_subnet_ids 选私有子网，并在本 stack 给两个推进器注入 ASSIGN_PUBLIC_IP=DISABLED（assignPublicIp 只有这一处取值）。
        vpc = ec2.Vpc(self, "BackendVpc", max_azs=2, nat_gateways=0)
        # vpc_id 是 CDK token（部署期才有值）——拼进字符串由 CloudFormation 的 Fn::Join 解析，参数落地即真 id。
        self._vpc_spec = f"new:{vpc.vpc_id}"
        return vpc

    def _worker_subnet_ids(self, vpc: ec2.IVpc) -> list[str]:
        """worker task 落哪些 subnet——「优先公有子网、无则回落私有」这条契约的**唯一落点**（ADR 0033「VPC 来源」节）。

        起 worker task 的只有 reconciler / kicker 两个推进器，两者经 `_advancer_function` 共用同一份 env，其中的
        `SUBNETS` 由本方法生成：kicker 起的首批与 reconciler 续起的 task 因此落在同一批子网。选取出错只在 RunTask 时才
        暴露，故收敛在此一处。公有子网配 `assignPublicIp=ENABLED` 出网（零 NAT）；回落私有时需 NAT/VPC endpoint 出网。
        """
        return [s.subnet_id for s in (vpc.public_subnets or vpc.private_subnets)]

    # ---- ECS cluster ----
    def _cluster(self, vpc: ec2.IVpc) -> ecs.Cluster:
        return ecs.Cluster(
            self, "BackendCluster",
            cluster_name=names.default_name(self.prefix, names.BASE_CLUSTER),
            vpc=vpc,
        )

    # ---- 2 引擎 task-def（ECR + task role 最小权限 + execution role）----
    def _task_definitions(self) -> None:
        # execution role（拉 ECR 镜像 + 写 CloudWatch 日志的平台角色，两引擎共享）——与 task role 职责分开（ADR 0033）。
        execution_role = iam.Role(
            self, "TaskExecutionRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AmazonECSTaskExecutionRolePolicy"),
            ],
        )
        self._execution_role = execution_role
        self._task_roles: list[iam.Role] = []  # 供 reconciler Lambda PassRole（RunTask 传 task/execution role）
        for engine in names.ENGINES:
            self._one_task_def(engine, execution_role)

    def _one_task_def(self, engine: str, execution_role: iam.Role) -> None:
        # ECR repo（镜像由部署方 `gherkai deploy push-worker` 推；synth 不触发 docker build——from_ecr_repository
        # 只引用 repo）。**不设任何 lifecycle 规则**（ADR 0038 护栏「ECR 加 untagged 过期 lifecycle」被拒）：
        # 重推同名 variant 会把旧 tag 顶成 untagged，而运行中 run 的旧 task-def revision 正按 digest 指着那一层
        # ——untagged 过期规则会静默删掉它、让运行中 run 的后续 job 拉不到镜像。代价（每次重推永久留一层 untagged
        # 存储）是记在案的已知运行期成本，回收与 `delete-worker` 同批设计（ADR 0038 重议闸门）。
        repo = ecr.Repository(
            self, f"Ecr{engine.capitalize()}",
            repository_name=names.ecr_repo_name(self.prefix, engine),  # repo 名与 task-def family 名相同（命名真源，ADR 0038）
            removal_policy=RemovalPolicy.RETAIN,
        )
        # task role（容器内 worker 凭证）——**最小权限、按引擎分立**（ADR 0033：一个引擎被攻破不波及另一个引擎模型权限）。
        task_role = iam.Role(
            self, f"TaskRole{engine.capitalize()}",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
        )
        self._grant_task_role(task_role, engine)
        self._task_roles.append(task_role)  # 供 reconciler Lambda PassRole（RunTask 传它给 worker task）

        # cpu/memory 是 **worker 进程自身**（Python/Node 运行时 + SDK）的余量——**容器内不运行浏览器**：两个引擎
        # 都经 CDP 连 AgentCore 云浏览器、镜像不装 chromium 二进制（ADR 0033「2 镜像」条）。取 1vCPU/2GB 起步
        # （实际运行标定，属运维配置）。stopTimeout（SIGTERM→SIGKILL 宽限）取 self.stop_timeout_s（默认 120s、
        # -c stop_timeout= 覆盖，Fargate ≤120s 硬上限——grace 真容器校准见 _resolve_stop_timeout / ADR 0032）。
        # runtimePlatform 显式写成 Linux / X86_64：模板 revision 是 worker 架构的真值源（ADR 0038「架构」），
        # push-worker 复制模板时原样带走，推送前也按 linux/amd64 校验镜像。不写时合成出的模板里没有这个字段，
        # X86_64 只是 Fargate 的缺省行为，「模板 revision 承载架构」这一条就没有落在任何资源上。
        task_def = ecs.FargateTaskDefinition(
            self, f"TaskDef{engine.capitalize()}",
            family=names.task_def_name(self.prefix, engine),
            cpu=1024, memory_limit_mib=2048,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.X86_64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
            execution_role=execution_role,
            task_role=task_role,
        )
        task_def.add_container(
            names.container_name(engine),  # **container 名是 {engine}-worker（不带 prefix）**——推进器 RunTask 的 overrides 逐字匹配（ADR 0033 硬契约）
            image=ecs.ContainerImage.from_ecr_repository(repo, tag="latest"),
            logging=ecs.LogDriver.aws_logs(
                stream_prefix=engine,
                log_group=logs.LogGroup(
                    self, f"LogGroup{engine.capitalize()}",
                    log_group_name=f"/{self.prefix}worker/{engine}",
                    retention=logs.RetentionDays.TWO_WEEKS,
                    removal_policy=RemovalPolicy.DESTROY,  # 日志组可随 stack 销毁（非数据）
                ),
            ),
            # 不设 AWS_REGION/AWS_PROFILE（ADR 0033「task-def 不焊 region/凭证」节、ADR 0016 决策 C）：region 由推进器
            # 取部署所在区域（本 stack 注给它的 REGION env），经 RunTask overrides 注入；凭证靠 task role。
            stop_timeout=Duration.seconds(self.stop_timeout_s),  # grace 真容器校准（ADR 0032），默认 120s、-c stop_timeout= 覆盖（见 _resolve_stop_timeout）
        )

        # **模板 revision ARN 落 SSM**（ADR 0038 四步第 1 步 / SSM 参数真源表）：`task_definition_arn` 是
        # `AWS::ECS::TaskDefinition` 的 `Ref`——返回**带 revision** 的 ARN；改 task-def 任一属性即替换出新 revision、
        # 本参数值随之更新。**写者是 stack 资源、不是命令事后 put_parameter**：与 cdk 事务同生死，回滚不留错值。
        # `push-worker` 永远从这里复制模板（不抄「最近一次」revision——那可能是某个 variant 的、或模板改过后已过期）。
        ssm.StringParameter(
            self, f"SsmWorkerTemplate{engine.capitalize()}",
            parameter_name=names.ssm_worker_template_path(self.prefix, engine),
            string_value=task_def.task_definition_arn,
        )

    def _grant_task_role(self, role: iam.Role, engine: str) -> None:
        """task role 最小权限（ADR 0033 IAM 表，按动作×资源收窄）。两个引擎共享的 + 各引擎特有的。"""
        acct, region = self.account, self.region
        pfx = self.prefix
        events_table = names.default_name(pfx, names.BASE_EVENTS_TABLE)
        bucket = names.default_name(pfx, names.BASE_BUCKET)

        # 两个引擎共享：events 表 PutItem（**只 events 表、不给 runs 表**——worker 绝不碰 RunState，ADR 0024；RunState 的写入方见 ADR 0034「数据模型三件套」）
        role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:PutItem"],
            resources=[f"arn:aws:dynamodb:{region}:{acct}:table/{events_table}"],
        ))
        # 两个引擎共享：artifacts 桶 GetObject（job-in）+ PutObject（产物上传）+ AbortMultipartUpload。
        # **不给 DeleteObject**（worker 只 Put，ADR 0029）；但 **AbortMultipartUpload 必给**——Nova/Midscene worker 用
        # boto3/aws-sdk `upload_file`（TransferManager，multipart_threshold 默认 8MB），>8MB 产物（视频/大截图）走
        # 分段上传；某分段失败时 SDK 会调 AbortMultipartUpload 清理已传分段，缺此权限则 abort 报 AccessDenied、残留
        # 未完成分段在桶内持续计费（实际运行时用的是 example.com 小产物 <8MB、未触发 multipart，故此动作未被暴露——绿≠对）。
        role.add_to_policy(iam.PolicyStatement(
            actions=["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"],
            resources=[f"arn:aws:s3:::{bucket}/*"],
        ))
        # 两个引擎共享：对定义前缀下的全部对象**显式拒绝**读与写——上面整桶授权之内唯一的例外，整桶授权照旧、只多这一条。
        # 云端提交记录的 jobs 对象放在这个前缀下（ADR 0030 决定六「云端提交记录」条），worker 按设计不读也不改运行定义（runs 表
        # 本就不授），这条边界随之延到桶里的这个前缀上；守的是这条边界，不是保密（jobs 对象里没有令牌）。前缀取命名真源的常量，
        # 与提交一侧写 jobs 对象用的是同一个值（ADR 0033 task role 权限表「显式拒绝」行）。
        role.add_to_policy(iam.PolicyStatement(
            effect=iam.Effect.DENY,
            actions=["s3:GetObject", "s3:PutObject"],
            resources=[f"arn:aws:s3:::{bucket}/{names.DEFINITIONS_PREFIX}*"],
        ))
        # 两个引擎共享：AgentCore 浏览器会话（Start/Stop），只对系统 browser。两个引擎起会话都不带 profile 配置、退出时
        # 不存回浏览器状态（ADR 0028「Nova 会话由 worker 自己持有」），故不授任何 browser profile 动作、也不授 browser-profile 资源。
        # 资源 ARN 已按 SAR resource_types 收窄（ADR 0033；SAR + IAM 策略模拟器对本账户实证）——拆两条 statement：
        # 系统默认 browser（aws.browser.v1，非自建 custom，ADR 0011）的 ARN **account 段是字面量 `aws`**（非客户账户！
        # 官方人读文档误写成 <account_id>，实测 get-browser 返回 aws、模拟器验证填客户账户会 implicitDeny——copy-account 陷阱）。
        _sys_browser = f"arn:aws:bedrock-agentcore:{region}:aws:browser/aws.browser.v1"
        role.add_to_policy(iam.PolicyStatement(
            actions=[
                "bedrock-agentcore:StartBrowserSession",
                "bedrock-agentcore:StopBrowserSession",
            ],
            resources=[_sys_browser],
        ))
        # 以下 2 个动作 SAR resource_types 为空、不支持 resource-level（模拟器实证：scope 到任何具体 ARN 均 implicitDeny，
        # 只在 Resource:"*" 下才授权），诚实保留 *（非"待标定"，是**结构上只能** *）：
        # Connect{Automation,LiveView}Stream：数据面 CDP/live-view 流连接（无资源实体、无 data-event CloudTrail）。
        # 实际运行暴露（connect_over_cdp 到 browser-streams WebSocket 403 Forbidden 定位）。
        role.add_to_policy(iam.PolicyStatement(
            actions=[
                "bedrock-agentcore:ConnectBrowserAutomationStream",
                "bedrock-agentcore:ConnectBrowserLiveViewStream",
            ],
            resources=["*"],  # SAR resource_types 为空——结构上不支持 resource-level（非可收窄项）
        ))
        # 各引擎特有模型权限
        if engine == "novaact":
            # Nova：nova-act workflow definition + run 生命周期 + 会话/act。资源 ARN 已收窄（ADR 0033；AWS Service
            # Reference v1.4 权威列 resource_types）——nova-act 只有 workflow-definition / workflow-run 两个 IAM 资源类型，
            # session/act 非独立资源（IAM 鉴权只到 workflow-run 层）。
            # **definition 名段用 `*`（不 pin 具体名）**：definition 名（worker create-if-not-exists 的那个）是 worker
            # 运行期概念、住在 worker code（engines/novaact/gherkai_worker_novaact/lib/constants.py），**不该泄进 IAM 层让 IaC 跨工程耦合它**。
            # 用「锁死 service+account+region、放开 definition 名段」换掉耦合——仍远窄于全 *（只该账户/region 的 nova-act
            # workflow-definition 资源）。两条 ARN 覆盖全部动作：① definition 层（Get/Create/CreateWorkflowRun 只认父）；
            # ② run 通配（Update{WorkflowRun}/CreateSession/Create/UpdateAct/InvokeActStep，runId 亦运行期变量）。
            _wf = f"arn:aws:nova-act:{region}:{acct}:workflow-definition"
            role.add_to_policy(iam.PolicyStatement(
                actions=[
                    "nova-act:GetWorkflowDefinition", "nova-act:CreateWorkflowDefinition",
                    "nova-act:CreateWorkflowRun", "nova-act:UpdateWorkflowRun",
                    "nova-act:CreateSession",  # 起 AgentCore 会话（实际运行暴露；SDK NovaAct.start → CreateSession）
                    # AI act 生命周期（实际运行 AI step 逐个暴露；确定性用例不触发）。**删 GetAct**——AWS Service Reference
                    # v1.4 全动作集无 GetAct（此前误授一个不存在的 action，非资源维度问题）；实调是 Create→Update→InvokeActStep。
                    "nova-act:CreateAct", "nova-act:UpdateAct", "nova-act:InvokeActStep",
                ],
                resources=[f"{_wf}/*", f"{_wf}/*/workflow-run/*"],
            ))
        elif engine == "midscene":
            # Midscene：Bedrock InvokeModel。**模型是运行期选择、不是部署期常量**（ADR 0044 决策 2：使用方只改定制镜像的
            # ENV 就能换模型，部署侧不必跟着动），故不 pin 具体 model-id：放到 foundation-model/* 与本账户的 inference-
            # profile/*（GPT 系经跨区 inference profile 调用，IAM 要同时放行 profile ARN 与其路由到的各 region 模型 ARN）；
            # 可用集合由账户的 Bedrock 模型访问开关决定。仍锁死 service 与两种资源类型、不是裸 *（ADR 0033 IAM 表）。
            # foundation-model ARN 的 **account 段为空**（AWS 惯例），inference-profile 是账户资源；region 段用 `*`——
            # region 是 code 可配运行期变量（AWS_REGION 注入，ADR 0016 决策 C）；IAM 模拟器实证 `*` 也匹配 global 跨区
            # 路由用的**无 region 段** FM ARN（`arn:aws:bedrock:::foundation-model/…`）。`project/default`：OpenAI 系模型在
            # bedrock-runtime 端点上按 AWS 模型卡还要求对账户默认 project 的 InvokeModel（模拟器实证前两条覆盖不到它）。
            # 曾 pin 单一 Qwen3-VL ARN、并靠跨语言对拍测试盯 IaC 常量与 worker 常量一致——换模型即重部署 + IaC 耦合
            # worker 常量，被 ADR 0044 否掉。
            role.add_to_policy(iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[
                    "arn:aws:bedrock:*::foundation-model/*",
                    f"arn:aws:bedrock:*:{self.account}:inference-profile/*",
                    f"arn:aws:bedrock:*:{self.account}:project/default",
                ],
            ))
            # 设备目标只由 Midscene 执行（Nova 的 role 不授任何设备权限）；没有项目 ARN 就建不了会话，授了也用不上。
            if self.device_farm_project_arn is not None:
                self._grant_midscene_devices(role, self.device_farm_project_arn, bucket)

    def _grant_midscene_devices(self, role: iam.Role, project_arn: str, bucket: str) -> None:
        """Midscene task role 的设备目标权限，逐条对应 ADR 0033 task role 权限表的 devicefarm 与应用前缀各行（ADR 0051 决策 9、10）。

        **Device Farm ARN 的区域段一律 `names.DEVICE_FARM_REGION`，不用 `self.region`**：Device Farm 只在这一个区域，是
        ADR 0033「region 全可配」的唯一例外；后端部署在别的区域时，跟着 `self.region` 拼出的 ARN 永远匹配不上真实资源。
        改动这几条以真实角色实测为准、不以策略模拟器为准：模拟器对会话查询与停止给出过假阳性（ADR 0033、ADR 0051 决策 10）。
        """
        df_region = names.DEVICE_FARM_REGION
        any_device = f"arn:aws:devicefarm:{df_region}::device:*"  # 设备是 AWS 公有资源，ARN 的账户段为空
        # ListDevices：SAR 无资源类型，结构上只能 `*`（与 AgentCore 的 Connect×2 同性质）。单独写一条、不与可收窄的动作混写；
        # 合成时 CDK 的策略合并会把它并进同为 `*` 的 Connect 那一条，合并后那条里仍只有只能用 `*` 的动作。
        # 不授 GetDevice：worker 不调用它（直接给设备 ARN 时不列举、直接建会话，按系统版本选设备只调 ListDevices，ADR 0051 决策 3）。
        role.add_to_policy(iam.PolicyStatement(actions=["devicefarm:ListDevices"], resources=["*"]))
        # 建会话：SAR 要求 project 与 device 两种资源同时授权；筛选设备时无法预知选中哪台，故设备用通配。
        role.add_to_policy(iam.PolicyStatement(
            actions=["devicefarm:CreateRemoteAccessSession"],
            resources=[project_arn, any_device],
        ))
        # 会话查询与停止：同一条里列本项目的会话前缀与项目 ARN，两种都要。真实角色实测只授其中一种即被拒（拒绝消息点名另一种）；
        # 策略模拟器只按给定的会话 ARN 求值，对只授会话前缀判允许，是假阳性，别据模拟器删掉任何一种。
        role.add_to_policy(iam.PolicyStatement(
            actions=["devicefarm:GetRemoteAccessSession", "devicefarm:StopRemoteAccessSession"],
            resources=[names.device_farm_session_arn_prefix(project_arn), project_arn],
        ))
        # 交互端点（Appium 入口）建会话与发命令时按 GetRemoteAccessSession 对固定字面量 `…:project:session` 做授权检查：这是服务端的
        # 资源形态、收窄不到项目，只授 Get、单独一条（2026-11-01 部署后实测：只授上面两种资源时 newSession 被该端点以 AccessDenied 拒绝，
        # 拒绝消息点名这个字面量；控制面 API 不受影响）。
        role.add_to_policy(iam.PolicyStatement(
            actions=["devicefarm:GetRemoteAccessSession"],
            resources=[names.device_farm_interactive_endpoint_resource(project_arn)],
        ))
        # 按会话名列举（worker 核对孤儿会话用）：资源为项目 ARN。
        role.add_to_policy(iam.PolicyStatement(
            actions=["devicefarm:ListRemoteAccessSessions"],
            resources=[project_arn],
        ))
        # 安装包存在性检查：限定应用前缀的 ListBucket 使缺失键的 HeadObject 返回 404 而不是 403，缺失与权限错误才分得开
        # （ADR 0051 决策 9）。条件按真实角色实测的形态写；GetObject 已由上面两引擎共享的整桶对象授权覆盖，不重复授。
        role.add_to_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{bucket}"],
            conditions={"StringLike": {"s3:prefix": [f"{names.APP_OBJECT_PREFIX}*"]}},
        ))

    # ---- worker 安全组：子网与安全组 ID 只经环境变量注给两个推进器 Lambda，命令行一侧不读（ADR 0033「组合根接线（非 IaC）」
    #      节「Fargate 配置参数」条与「VPC 来源」节）----
    def _worker_security_group(self, vpc: ec2.IVpc) -> None:
        # worker task 用的安全组：本 stack 新建的 WorkerSg，不是 VPC 的 default 安全组；出站全开、入站无——worker 只出不入
        # （连 AgentCore/Bedrock/S3/DDB），与公有子网、推进器缺省的 assignPublicIp=ENABLED 配套。
        sg = ec2.SecurityGroup(
            self, "WorkerSg", vpc=vpc,
            description=f"{self.prefix}fargate worker sg (egress only)",
            allow_all_outbound=True,
        )
        self._sg = sg  # 存引用：两个推进器 Lambda 起 worker task 时用同一 sg（_worker_sg_id）

    # ---- SSM 部署戳：生效 VPC 取值（ADR 0037 决策 6）----
    def _ssm_vpc_spec(self) -> None:
        """把「这次部署落在哪个 VPC」写成 **stack 资源**（不是命令事后 `put_parameter`）。

        **为何是 stack 资源**：与部署事务同生死——CloudFormation 回滚时参数一起回滚，不会留下与实际部署不符的取值；
        `gherkai destroy` 随 stack 删除（**不 RETAIN**，与表/桶的数据资源相反：它是部署元数据、留着只会让下次 deploy 拿到
        已消失环境的取值）。读者是下次 `gherkai deploy` 的 `--vpc` 比对（三态，ADR 0037 决策 6——只强制显式给值挡不住第二次
        deploy 敲错取值）。落在 ADR 0033 已授的 `/{prefix}backend/*` 通配内，CLI 侧不新增 SSM 授权。
        """
        ssm.StringParameter(
            self, "SsmVpcSpec",
            parameter_name=names.ssm_vpc_path(self.prefix),
            string_value=self._vpc_spec,  # 生效取值，见 _network（new 取值含所建 vpc-id、可回溯核对）
        )

    # ---- SSM 部署戳：版本戳与数据版本参数（ADR 0037 决策 6「版本戳」「数据版本参数」两条）----
    def _ssm_version_params(self) -> None:
        """版本戳与数据版本参数，都是 **stack 资源**，在 `__init__` 的最后一步建、声明依赖此前建好的全部子 construct。

        **更新的先后**：CloudFormation 按声明的依赖先后更新资源、前一个完成之后后一个才开始（依据与实测见 ADR 0037 决策 6
        「数据版本参数」条与实测项 7）。版本戳依赖除数据版本参数之外的全部资源；数据版本参数另依赖版本戳，在整次更新的末尾才变。
        读方读到新的数据版本时，栈里别的资源的更新都已发起、并已被报为完成（不保证都已可用：表的索引在栈报完成时可能仍在建立），
        一起读出的发行版本与数据版本出自同一次部署，只差两次资源更新之间那一段。
        依赖加在 construct 上：CDK 把它展开到那个 construct 子树里的每一个 CloudFormation 资源，所以挂在 Lambda 函数下面的
        事件源映射、挂在 EventBridge 规则下面的调用授权、角色的策略都在其内，按 `self.node.children` 取不会漏。合成时才由 CDK
        补进来的元数据资源（`AWS::CDK::Metadata`）不在其内，它不是后端的一部分。
        **为何是 stack 资源**：理由同 `_ssm_vpc_spec`，随部署事务写入、部署失败时随回滚改回、`destroy` 时随之删除（不 RETAIN）。

        版本戳的值是命令传入的发行版本（见 `_resolve_version`），只作事实。数据版本参数的值在合成时取自已安装的三个常量
        （`_data_versions_value`），Lambda asset 复制的是同一组已安装的包，参数的值与后端代码认的值因此出自同一处；后端代码不读
        这个参数，也不经 context、不设旗标。两者都落在 ADR 0033 已授的 `/{prefix}backend/*` 通配内，CLI 侧不新增 SSM 授权。
        """
        earlier = list(self.node.children)
        version_param = ssm.StringParameter(
            self, "SsmVersion",
            parameter_name=names.ssm_version_path(self.prefix),
            string_value=self.version,  # -c version= 必给（见 _resolve_version）
        )
        version_param.node.add_dependency(*earlier)
        data_versions_param = ssm.StringParameter(
            self, "SsmDataVersions",
            parameter_name=names.ssm_data_versions_path(self.prefix),
            string_value=_data_versions_value(),
        )
        data_versions_param.node.add_dependency(*earlier, version_param)

    # ---- SSM：云端 Device Farm 项目 ARN（ADR 0033 资源清单第 11 条、ADR 0051 决策 10）----
    def _ssm_device_farm(self) -> None:
        """有项目 ARN 时把它写成 **stack 资源**；没有时不建这个参数。

        与部署戳同理：随部署事务提交或回滚、随 `gherkai destroy` 删除。项目本身由 `gherkai deploy` 用 SDK 找回或建立、
        不归 stack 管理，`destroy` 保留项目（连同会话记录与录像）。读者：提交侧填设备请求的项目 ARN，`doctor` 列未结束
        的会话，下一次 `deploy` 核对已有项目，`diff` / `--synth-only` / `destroy` 取它的现值作为 context 重新合成模板（`diff` 另用
        GetProject 只读核对）。参数不存在即部署未启用设备支持，提交侧据此拦下带设备目标的云端 run。
        落在 ADR 0033 已授的 `/{prefix}backend/*` 通配内，CLI 侧不新增 SSM 授权。
        """
        if self.device_farm_project_arn is None:
            return
        ssm.StringParameter(
            self, "SsmDeviceFarmProject",
            parameter_name=names.ssm_device_farm_project_path(self.prefix),
            string_value=self.device_farm_project_arn,
        )

    # ---- 无状态批量运行（ADR 0034）：退出观察者 + reconciler + kicker 三 Lambda + EventBridge + DDB Stream ----
    def _reconcile_lambdas(self, vpc: ec2.IVpc) -> None:
        """事件驱动推进链：

        - **退出观察者 Lambda**：EventBridge ECS Task STOPPED 事件（本 cluster）触发 → 写 task_exited（ADR 0034 机制二）。
        - **reconciler Lambda**：events 表 Stream 触发 → reconcile.tick 推进：写下这一轮已有结果的 job 的终态，认领并起下一个
          job 或做到期的结束写，使 run 成为终态的那一次生成报告（ADR 0034 机制三「④ tick 的完成语义」、机制四）。
        - **kicker Lambda**：runs 表 Stream 上 STATE 条目的新建触发（submit 建 run，冷启动起首批 task）；使 run 成为终态的那次写
          同样触发它，清扫这个 run 仍在执行的 task；另由 job timeout 的 Scheduler 到点 invoke（payload 带 timeout_scope，先做超时
          处置再 tick，见下『一次性定时触发的配套』）。职责『让 run 动起来』（对 reconciler 的『推着走』）。

        Lambda 代码打进一个 asset（内容清单见 `_build_lambda_asset`）。两个推进器用本 stack 的 runs/events 表、桶、
        cluster、task-def 与 task/execution role；起 worker task 的装配只在 compose.build_fargate_engines 一处（调用方是
        本包 lambdas/reconciler.py 的组合根）。两个推进器的各个入口都先过同一道闸（读运行态与提交记录的头，见 lambdas/reconciler.py
        的 `_gate`），触发过滤与三个 handler 都不看后台执行标记（ADR 0034 端到端 cloud 1b）。exit-observer 不读 runs 表，env 只有
        events 表名与 region（ADR 0033 资源清单 10.）。
        """
        cluster_name = names.default_name(self.prefix, names.BASE_CLUSTER)
        # 本 cluster 的 ARN：EventBridge 规则按它过滤 STOPPED 事件，两个推进器起 task 与列 task 的授权以它为条件
        cluster_arn = f"arn:aws:ecs:{self.region}:{self.account}:cluster/{cluster_name}"
        code = lambda_.Code.from_asset(self._build_lambda_asset())
        events_table_name = names.default_name(self.prefix, names.BASE_EVENTS_TABLE)
        # 两个推进器共用的基础 env（下面 advancer_env 在它之上加起 task 的几项）。exit-observer 的 env 另写在 ① 处，只有 events
        # 表名与 region。
        advancer_base_env = {
            "RUNS_TABLE": names.default_name(self.prefix, names.BASE_RUNS_TABLE),
            "EVENTS_TABLE": events_table_name,
            "ARTIFACTS_BUCKET": names.default_name(self.prefix, names.BASE_BUCKET),
            "CLUSTER": cluster_name,
            "PREFIX": self.prefix,
            "REGION": self.region,
        }
        # 起 worker task 的 subnet（reconciler/kicker 经 advancer_env 共用同一份，选取规则见 _worker_subnet_ids）
        subnets_env = ",".join(self._worker_subnet_ids(vpc))
        # **模板 revision ARN 不注给推进器**（ADR 0038 被拒方案「缺字段时回落模板 revision」）：模板的镜像栏是
        # `latest` 占位、在从未推过 `latest` 的全新 prefix 上根本拉不到，回落它只会把错误拖到 Fargate 启动期。
        # 推进器只照 definition 里的显式 revision 起 task；没有 `worker_task_defs` 的 definition 按定义违约标 error、不解析
        # 默认指针（ADR 0038「读侧不留兼容路径」）——故推进器既不需要模板 ARN，也不读 SSM（曾为兼容回落授过 `/{prefix}backend/*`
        # 的读权限，随兼容路径一并撤除；曾短暂注入过的 `WORKER_TEMPLATE_ARNS` env 同理）。模板 ARN 只经 SSM 给部署方的
        # `push-worker` 复制母本用（见 `_one_task_def`）。

        # ① 退出观察者 Lambda（薄；只 events 表 PutItem 写 task_exited）。env 只有 events 表名与 region：它不读 runs 表、
        #    不按后台执行标记分流，凡带 run 与 scope 标识的 task 停止都写退出记录（ADR 0033 资源清单 10.）。
        exit_observer = lambda_.Function(
            self, "ExitObserverFn",
            function_name=names.default_name(self.prefix, names.BASE_EXIT_OBSERVER_LAMBDA),  # 真同源（gherkai_runtime.names）——cli preflight 据 --prefix 拼同名探活（ADR 0033）
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="exit_observer.handler",
            code=code,
            timeout=Duration.seconds(30),
            environment={"EVENTS_TABLE": events_table_name, "REGION": self.region},
        )
        # events 表**只 PutItem**：events 是 append-only 的判定真值日志，观察者只追加
        # task_exited、不该能改/删（ADR 0033 资源清单「exit-observer 只需 events 表写（PutItem）」）。故不用
        # CDK 的 grant_write_data——它连带 BatchWriteItem/UpdateItem/DeleteItem/DescribeTable。
        # 资源用 `table_arn`（同 stack 内、表在 `_storage` 里先建）而非按名拼 ARN：拼串把「名→ARN」的推导又
        # 复刻一遍，表名一改即静默漂移。
        exit_observer.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:PutItem"], resources=[self._events_table.table_arn]))
        # EventBridge rule：本 cluster 的 ECS Task STOPPED → 退出观察者。event pattern 按 cluster 过滤（不误触别的负载）。
        events.Rule(
            self, "EcsStoppedRule",
            rule_name=f"{self.prefix}ecs-stopped",
            event_pattern=events.EventPattern(
                source=["aws.ecs"],
                detail_type=["ECS Task State Change"],
                detail={
                    "lastStatus": ["STOPPED"],
                    "clusterArn": [cluster_arn],
                },
            ),
            targets=[targets.LambdaFunction(exit_observer)],
        )

        # 一次性定时触发的配套（ADR 0033 资源清单 15.）：job 到点停止的一族与 run 级的一族共用下面三件，触发本身由推进器运行期建、
        # 到点之后自动删除，不归 stack。
        # - 专用 schedule group `{prefix}schedules`：两族触发都建在里面。随 stack 删除、不保留：删除 group 时 Scheduler 连同其中
        #   还没有到点的触发一并删除，stack 删除之后不会有触发再投递到已不存在的 kicker。用 L1 的 CfnScheduleGroup 并显式给
        #   DESTROY：L2 的 ScheduleGroup 在构造库里的缺省删除策略是 RETAIN，而本包声明的 aws-cdk-lib 下限（pyproject）里有没有
        #   L2 没有核实；显式给出 DESTROY，模板里的删除策略就不依赖任何缺省。
        schedule_group_name = names.schedule_group_name(self.prefix)
        schedule_group = scheduler.CfnScheduleGroup(self, "ScheduleGroup", name=schedule_group_name)
        schedule_group.apply_removal_policy(RemovalPolicy.DESTROY)
        # - Scheduler 执行 role：EventBridge Scheduler 服务 assume 它 invoke kicker。信任策略带 aws:SourceAccount 条件，只有本账户
        #   的 Scheduler 能代入；role 侧用**确定性 ARN 字符串**授权（kicker 显式命名、ARN 可拼）——避免 role↔function 互引成环
        #   （kicker env 引 role ARN、role policy 若引 kicker 资源则成环）。名字经命名真源推出：已建的触发按 role ARN 投递，
        #   role 名与 kicker 名都不能随意改。
        # - kicker ARN 串：注给两 Lambda env（KICKER_ARN），CreateSchedule 的 Target 用。
        kicker_name = names.default_name(self.prefix, names.BASE_KICKER_LAMBDA)
        kicker_arn = f"arn:aws:lambda:{self.region}:{self.account}:function:{kicker_name}"
        scheduler_role = iam.Role(
            self, "TimeoutSchedulerRole",
            role_name=names.timeout_scheduler_role_name(self.prefix),
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ),
        )
        scheduler_role.add_to_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"], resources=[kicker_arn, f"{kicker_arn}:*"]))
        timeout_env = {"KICKER_ARN": kicker_arn, "SCHEDULER_ROLE_ARN": scheduler_role.role_arn}
        # 推进器建与删一次性触发的 IAM 资源域：按 group 授权、一条语句覆盖两族，以后再加一族不改 IAM。group 名走命名真源
        # names.schedule_group_name，推进器建触发时给的 GroupName 同源推导（两侧硬契约：单侧改名 → CreateSchedule AccessDenied）。
        # CreateSchedule 需随附 DeleteSchedule（ActionAfterCompletion=DELETE 的 IAM 前置）。
        schedule_arns = [f"arn:aws:scheduler:{self.region}:{self.account}:schedule/{schedule_group_name}/*"]

        # 起 worker task 的资源域：family 全部 revision（ADR 0038 不变量：RunTask 用显式 revision，授权覆盖 :*）
        task_def_arns = [
            f"arn:aws:ecs:{self.region}:{self.account}:task-definition/{names.task_def_name(self.prefix, e)}:*"
            for e in names.ENGINES
        ]
        # 描述与停 task 的资源域：本 cluster 的 task。这个写法要求 task ARN 是带 cluster 名的长格式（取决于部署账户的设置，是部署之后核的
        # 前提，ADR 0033「IAM 最小权限」节「部署之后核的前提」②）；cluster 名之后的斜杠使名字以本 cluster 名开头的别的 cluster 的 task
        # 不匹配（同一节「两个推进 Lambda 的执行角色」表）
        cluster_tasks_arn = f"arn:aws:ecs:{self.region}:{self.account}:task/{cluster_name}/*"
        # ② reconciler Lambda（重；读全量重放、起 task、写终态与生成报告）与 ③ kicker（踢启器）Lambda 是**同一套装配**
        #    （env + 执行角色的逐项授权：表与桶、起 task/停 task、一次性定时触发），只差入口 handler 与触发源——分工：kicker「让 run
        #    动起来」（runs 表 Stream 上 STATE 的新建冷启动、终态写之后清扫，加一次性定时触发）/ reconciler「推着走」（events 表 Stream）。
        #    两侧 env 与权限面**必须同**（kicker 起首批、reconciler 续起，权限/并发不一致就会「首批能起、续起失败」），
        #    故装配抽成 _advancer_function 一份、别复写两遍。
        # env 是 advancer_base_env 加上起 task 所需的几项（SUBNETS/SG/MAX_CONCURRENCY）与一次性定时触发的两项。本包 lambdas/reconciler.py docstring 的 env
        # 清单里还有 **REPORT_DIR / ASSIGN_PUBLIC_IP——IaC 有意不注入**，由该文件内缺省供给（reports / ENABLED）；
        # 改产物落点前缀或走私有子网（NAT 出网、assignPublicIp=DISABLED）时才需在此显式给。
        # 注：真要改 REPORT_DIR，用户侧 `submit --report-dir` 须跟着改成同值——detached submit 的 preflight
        # 比对两侧、不一致即以退出码 2 结束（ADR 0033 preflight 条「产物前缀一致性」）。
        advancer_env = {
            **advancer_base_env,
            "SUBNETS": subnets_env,
            "SECURITY_GROUPS": self._worker_sg_id,
            "MAX_CONCURRENCY": str(self.DEPLOY_SIDE_MAX_CONCURRENCY),  # 部署侧 per-run cap（见类常量注释）
            **timeout_env,  # 一次性定时触发的目标与执行 role（KICKER_ARN/SCHEDULER_ROLE_ARN，ADR 0033 资源清单 15.）——两个推进器都起 task、都要建触发
        }
        reconciler = self._advancer_function(
            "ReconcilerFn",
            function_name=names.default_name(self.prefix, names.BASE_RECONCILER_LAMBDA),  # 真同源（gherkai_runtime.names）——cli preflight 据 --prefix 拼同名探活（ADR 0033）
            handler="reconciler.handler", code=code, environment=advancer_env,
            task_def_arns=task_def_arns, cluster_arn=cluster_arn, cluster_tasks_arn=cluster_tasks_arn,
            schedule_arns=schedule_arns, schedule_group=schedule_group, scheduler_role=scheduler_role,
        )
        # events 表 Stream → reconciler（NEW_IMAGE；worker PutItem / task_exited 触发推进）。
        # filter **排除 REMOVE**：events 表开 TTL（见 `_storage` 的 time_to_live_attribute），过期删除同样进
        # Stream、不带新信息，本道不让它们触发推进；推进方本次读到终态即返回。
        # 用 `anything-but REMOVE` 而非 INSERT 白名单：events 虽只 PutItem，同键重写（超时处置直写的退出记录
        # 被迟到的观察者以真退出码/归因重写）在 Stream 上是 MODIFY，白名单会把这类新归因静默滤掉。
        # Lambda 侧同样跳过 REMOVE（`lambdas/reconciler.py` 的 `_written_scopes_from_stream`）——本道要 redeploy 才生效。
        reconciler.add_event_source(lambda_sources.DynamoEventSource(
            self._events_table,
            starting_position=lambda_.StartingPosition.LATEST,
            batch_size=10,
            retry_attempts=2,
            filters=[lambda_.FilterCriteria.filter({
                "eventName": lambda_.FilterRule.not_equals("REMOVE"),
            })],
        ))
        kicker = self._advancer_function(
            "KickerFn",
            function_name=kicker_name,  # 真同源（gherkai_runtime.names）——cli preflight 据 --prefix 拼同名探活；Scheduler 执行角色与 KICKER_ARN 按它拼出确定性 ARN
            handler="reconciler.kicker_handler",  # 同一 reconciler.py、不同入口
            code=code, environment=advancer_env,
            task_def_arns=task_def_arns, cluster_arn=cluster_arn, cluster_tasks_arn=cluster_tasks_arn,
            schedule_arns=schedule_arns, schedule_group=schedule_group, scheduler_role=scheduler_role,
        )
        # runs 表 Stream → kicker，两条 filter、命中任一即触发（ADR 0033 资源清单 13.）：
        # ① STATE 条目的新建（eventName 为 INSERT、新映像的 item_type 为 STATE）：起首批 job。只收 STATE、不收 META 的新建：建 run 先写
        #    META 再写 STATE，只收 STATE 才保证 kicker 处理时提交记录的头已在（ADR 0034 端到端 cloud 1b 的写序不变量）。
        # ② 使 run 成为终态的那次写（新映像的 item_type 为 STATE、状态分组不是 live）：清扫仍在执行的 task。不约束 eventName：INSERT 写下
        #    的状态分组恒是 live，REMOVE 没有新映像，能命中的只有 MODIFY；终态之后运行态的写都不成立，命中的只有这一次。
        # 投影、认领与 job 状态的写都让状态分组留在 live，两条都不命中，kicker 不被推进器自己对 runs 表的写唤醒。kicker 按记录的
        # eventName 分辨两种（不按读到的状态）。过滤不看后台执行标记（ADR 0034 端到端 cloud 1b「触发过滤不看后台执行标记」）。
        # 属性名与取值经命名真源，与 core 写下的逐字一致（runtime 侧的对拍测试守）。
        state_item = {names.RUNS_ITEM_TYPE_ATTR: {"S": lambda_.FilterRule.is_equal(names.RUNS_STATE_ITEM)}}
        kicker.add_event_source(lambda_sources.DynamoEventSource(
            self._runs_table,
            starting_position=lambda_.StartingPosition.LATEST,
            batch_size=5,
            retry_attempts=2,
            filters=[
                lambda_.FilterCriteria.filter({
                    "eventName": lambda_.FilterRule.is_equal("INSERT"),
                    "dynamodb": {"NewImage": state_item},
                }),
                lambda_.FilterCriteria.filter({
                    "dynamodb": {"NewImage": {
                        **state_item,
                        names.STATE_STATUS_GROUP_ATTR: {"S": lambda_.FilterRule.not_equals(names.STATUS_GROUP_LIVE)},
                    }},
                }),
            ],
        ))

        CfnOutput(self, "ReconcilerFnName", value=reconciler.function_name)
        CfnOutput(self, "ExitObserverFnName", value=exit_observer.function_name)
        CfnOutput(self, "KickerFnName", value=kicker.function_name)

    def _advancer_function(self, construct_id: str, *, function_name: str, handler: str, code, environment: dict,
                           task_def_arns: list, cluster_arn: str, cluster_tasks_arn: str, schedule_arns: list,
                           schedule_group, scheduler_role):
        """推进器 Lambda（reconciler / kicker）的同一套装配：Function + 执行角色的授权（表与桶、起 task/停 task、一次性定时触发）。

        两个推进器分工不同、权限面与 env 相同（ADR 0034）——曾整段复写两遍，单侧改漏即权限分叉（首批能起、续起失败）。
        触发源（events/runs 表 Stream）不在此挂：那是两者唯一的差别，留在调用点。

        授权逐项对应 ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表：每条语句按动作 × 目标资源写出，不用构造库的读写授权集
        （那些集合带出没有 code 路径用到的动作，其中有删除，内容还随构造库版本变化）。事件源映射加的流读取与写日志的托管策略由构造库
        随资源加，不在这里。改这里的授权时同改 ADR 的表与 tests/advancer_grants.py 的清单：清单与合成模板、清单与 ADR 的表各由
        tests/test_stack.py 比全集；有用例经两个 handler 走到的路径上，经 boto3 发出的每一种调用都在清单里，由
        tests/test_lambda_handlers.py 核对（两道护栏各核什么、照不出什么，见 ADR 同一节「护栏」一条）。对象的读写与列举授在整个桶上、
        不按报告前缀收窄，定义前缀与应用前缀下的写显式拒绝，理由见同一节「资源维的取法」一条。
        """
        fn = lambda_.Function(
            self, construct_id,
            function_name=function_name,
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler=handler,
            code=code,
            # 起 task + 条件写，不等 worker 运行结束（fire-and-forget）。kicker 的三种定时触发（job 到点停止、run 的期限那一次与
            # 期限加 300 秒那一次）在触发早于要等的时刻时共用一个至多 60 秒的等待，等完各自还要留出之后要做的事的时间（停止与推进，
            # 或结束写、报告与清扫）：预留按三种触发分开定，见 lambdas/reconciler.py 的 `_TIMEOUT_HANDLING_RESERVE_S` 一组常量，
            # 等待加预留落在此值之内由 tests/test_lambda_handlers.py 的 `test_the_wait_reserves_fit_the_advancer_timeout` 核对
            # （ADR 0034「job timeout」节「到点不早于 deadline」条、ADR 0054 决策九第 1 条「到点的处理」）；另受类常量注释里的两条约束
            timeout=Duration.seconds(self.ADVANCER_TIMEOUT_S),
            memory_size=self.ADVANCER_MEMORY_MB,
            environment=environment,
        )
        # 函数与 schedule group 之间没有引用，CloudFormation 不保证两者的先后；显式依赖让 group 先于函数建成或更新，新代码生效时
        # 往 group 里建触发不会撞上 group 还不存在。
        fn.node.add_dependency(schedule_group)
        # runs 表：强一致读运行态与提交记录的头（GetItem）；推进器对运行态的各种写（认领、投影写、带结果的终态写、结束写与它的 error
        # 变体）都是带条件的 UpdateItem。不给 PutItem：建 run 只在提交一侧。推进器不列举 run，表上的状态分组索引不授。资源用 `table_arn`
        # （同 stack 内、表在 `_storage` 里先建）而非按名拼 ARN，理由同 `ExitObserverFn` 那处的注释。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[self._runs_table.table_arn]))
        # events 表：逐 scope 全量重放（Query，按主键、不用索引）与点查一个 scope 的退出记录（GetItem）；**PutItem** 供两条路径自己
        # 追加退出记录——launch 失败补偿（起 task 失败即就地写平台失败的退出事件，否则该 scope 永停 RUNNING、整批 wedge）与 job 到点
        # 停止的兜底（task 已停而退出事件丢投时按 task 对象写下，找不到 task 时补写一条只在还没有退出记录时成立的条件写，仍是 PutItem）；
        # 停掉事件流截断的 job 时走同一个停止分支、写同样的两种。都是 ADR 0034 的 Accepted 机制（机制二推论与「事件流截断」小节、
        # 「job timeout」节）。不给 UpdateItem、DeleteItem 与批量写：events 表只追加。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"], resources=[self._events_table.table_arn]))
        # 产物桶的对象：取 jobs 对象与被点名的判定明细（GetObject）；存判定明细、写报告与 job 输入（PutObject）。job 输入带过期用的
        # 对象 tag `gherkai=job-in` 写入，PutObject 带 tag 另需 PutObjectTagging（见 `_storage` 的生命周期规则）。不给删除。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject", "s3:PutObject", "s3:PutObjectTagging"],
            resources=[self._bucket.arn_for_objects("*")]))
        # 整桶对象的写之内的例外：定义前缀与应用前缀下的对象上**显式拒绝**写。推进器从不写这两处（jobs 对象由提交一侧写，安装包由
        # 提交者上传；报告前缀不得落在这两个前缀之下，ADR 0033「资源清单」3.），读定义前缀下的 jobs 对象照常。前缀取命名真源的常量，
        # 与写这两处的一方用的是同一个值。
        fn.add_to_role_policy(iam.PolicyStatement(
            effect=iam.Effect.DENY,
            actions=["s3:PutObject", "s3:PutObjectTagging"],
            resources=[self._bucket.arn_for_objects(f"{reserved}*")
                       for reserved in (names.DEFINITIONS_PREFIX, names.APP_OBJECT_PREFIX)]))
        # 桶上的列举权限不可省：有它，取一个不存在的键才得到「键不存在」而不是拒绝访问。jobs 对象已不在时推进器据此把 run 按运行定义
        # 不可用结束（ADR 0030 决定六「jobs 对象取不到时」），被点名的判定明细不在时报告记为明细缺失；没有它得到的是拒绝访问，按别的
        # 错误原样抛出，这个 run 收不了尾。推进器不列举对象。
        fn.add_to_role_policy(iam.PolicyStatement(actions=["s3:ListBucket"], resources=[self._bucket.bucket_arn]))
        # 起 worker task：RunTask（family 全部 revision），只许起在本 cluster 里（条件键 ecs:cluster，与下面列 task 的条件同一写法）：
        # 推进器起的 task 都要能被它列出、停止，也要被只看本 cluster 的退出观察链看到。起 task 的真实请求带不带这个条件键
        # 要部署之后核（ADR 0033「IAM 最小权限」节「部署之后核的前提」⑤），列 task 的已在真实的权限评估下核过。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:RunTask"], resources=task_def_arns,
            conditions={"ArnEquals": {"ecs:cluster": cluster_arn}},
        ))
        # 按批描述 task（退出码兜底，job 到点停止、期限那一次与停掉事件流截断的 job 时的定位）与停 task（job 到点停止、期限那一次、
        # 停掉事件流截断的 job、run 结束之后的清扫）：资源限定为本 cluster 的 task。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:DescribeTasks", "ecs:StopTask"], resources=[cluster_tasks_arn]))
        # 按启动标识（run id）列 task：ListTasks 的资源不是 task，限定到本 cluster 靠条件键 ecs:cluster。推进器以名字给 cluster；真实的
        # 权限评估下已核过，这时请求带上的这个键是 cluster 的 ARN（ADR 同一节「部署之后核的前提」①）。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:ListTasks"], resources=["*"],
            conditions={"ArnEquals": {"ecs:cluster": cluster_arn}},
        ))
        # 一次性定时触发：CreateSchedule（+ActionAfterCompletion=DELETE 前置的 DeleteSchedule），资源域是专用 group（一条语句覆盖
        # job 到点停止与 run 级两族）+ 把 Scheduler 执行 role 传给触发（PassRole，只许传给 Scheduler 服务，与下面 RunTask 用的那条分开写）
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["scheduler:CreateSchedule", "scheduler:DeleteSchedule"], resources=schedule_arns))
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["iam:PassRole"], resources=[scheduler_role.role_arn],
            conditions={"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
        ))
        # PassRole：RunTask 要把 execution role + 各 task role 传给起的 task——须显式授 iam:PassRole 到这些 role ARN。
        fn.add_to_role_policy(iam.PolicyStatement(
            actions=["iam:PassRole"],
            resources=[self._execution_role.role_arn] + [r.role_arn for r in self._task_roles],
        ))
        return fn

    # Lambda asset 里除 handler 外要带的 import 包（ADR 0037 决策 6「Lambda asset 来源」）：
    # gherkai_runtime（产品本体：compose 装配单一真源，reconciler 复用其 build_fargate_engines——**不打 gherkai_cli**，
    # Lambda 不背 argparse/render，ADR 0016「演进」节）+ gherkai_core（核心库）+ gherkin（core 的 feature 解析）
    # + packaging（gherkai_runtime 的硬依赖，ADR 0037 决策 2c）+ **typing_extensions**。
    # boto3 由 Lambda runtime 自带、不打（省包体）。
    # **typing_extensions 是实际运行中才发现要打进包的**：它是 `gherkin-official` 的传递依赖（该库自 31.0.0、即 core 的声明下限起
    # 就声明 `typing-extensions>=4`；`gherkin/parser_types.py` 无条件 `from typing_extensions import NotRequired`，
    # 即便 3.13 的 typing 已有该名），旧实现靠 `pip install --target`
    # 顺带装上、改成「按名复制已安装包」后就漏了。单测全绿、真 synth 出的 asset 一 import 就 ModuleNotFoundError
    # ——故 `tests/test_lambda_asset.py::test_asset_imports_with_only_stdlib_beside_it` 用**剥掉 site-packages 的
    # 子进程**真 import 一遍 asset，把这类漏传递依赖从「实际运行才暴露」拉回单测。加/换依赖时那条测试是判据。
    LAMBDA_ASSET_PACKAGES = ("gherkai_runtime", "gherkai_core", "gherkin", "packaging", "typing_extensions")

    def _build_lambda_asset(self) -> str:
        """把 Lambda 代码摊到一个目录，返回其路径（`Code.from_asset` 用）。

        内容是本包 `lambdas/` 的 handler 源（asset 原料，ADR 0037 决策 6）+ `LAMBDA_ASSET_PACKAGES` 逐项
        **从当前 venv 已安装位置**复制过来的 import 名（包 → 目录、单文件模块 → `.py`，见 `_installed_import_source`）。

        **来源是已安装包、不是仓库相对路径、不联网装**（ADR 0037 决策 6）：
        - 仓库相对路径（`../core/gherkai_core` 一类）只在 monorepo 里成立，wheel 用户的 site-packages 里没有
          这种布局——那是「IaC 工程假定自己躺在 monorepo 里」的残留；
        - 联网 `pip install gherkin-official` 会在离线环境断、且装到的是 PyPI 上的某个版本而非**运行中这一份**；
          dev 版（`1.4.0.post3.dev0+…`）根本不在 PyPI 上，contributor 部署自己的 dev 版会直接断。
        经 `importlib.util.find_spec` 定位 → 版本恒等于「发起这次部署的那份安装」，editable 安装也照样命中
        （spec 指向源码目录，实测）。缺任一项 → fail-fast 点名它（少打一项的后果是 Lambda 运行期 ImportError，
        要等到真起 run 才暴露；**清单完整性**由 `tests/test_lambda_asset.py` 的真 import 那条守，见清单注释）。

        目录：`names.LAMBDA_ASSET_DIR_ENV`（命令给的临时工作目录，由命令负责清理）或自建 `mkdtemp`——
        **不再写进仓库**（旧实现落 `iac_aws_backend/.lambda_build/`，那要求源码树可写、且 wheel 装的包目录不该被写）。
        """
        work_dir = os.environ.get(names.LAMBDA_ASSET_DIR_ENV)
        build = Path(work_dir) / "lambda-asset" if work_dir else Path(tempfile.mkdtemp(prefix="gherkai-lambda-"))
        if build.exists():
            shutil.rmtree(build)  # 每次 synth 重建：工作目录可能被同一命令的前一趟（如 --diff 后 deploy）用过
        build.mkdir(parents=True)

        # handler 源摊到 asset 根（Lambda 的 handler= 串按顶层模块名找它们，如 `reconciler.handler`；
        # `exit_observer` 亦 `from reconciler import …` —— 二者在 zip 根是平级顶层模块，这是它们不做成
        # 本包子包的原因：包内相对 import 到了 Lambda 里就不成立）。
        handlers = Path(__file__).resolve().parent / "lambdas"
        shutil.copytree(handlers, build, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", ".gitignore", "tests"))
        for pkg in self.LAMBDA_ASSET_PACKAGES:
            source = Path(self._installed_import_source(pkg))
            if source.is_dir():
                shutil.copytree(source, build / pkg, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            else:  # 单文件模块（如 typing_extensions.py）——按原名摊在 asset 根
                shutil.copy2(source, build / source.name)
        return str(build)

    @staticmethod
    def _installed_import_source(import_name: str) -> str:
        """当前 venv 里某个 import 名的源路径（`find_spec`）——Lambda asset 的复制源，见 `_build_lambda_asset`。

        **两种形态都要认**：包 → 目录（`submodule_search_locations`）；**单文件模块 → `.py` 文件**
        （`typing_extensions` 就是这形态——按「包即目录」一刀切会把它判成「找不到」，实测中遇到过）。
        """
        import importlib.util

        try:
            spec = importlib.util.find_spec(import_name)
        except (ImportError, ValueError):  # 坏 .pth / 半装：当作找不到，走下面的 fail-fast
            spec = None
        locations = list(spec.submodule_search_locations or ()) if spec else []
        if locations:
            return locations[0]
        if spec and spec.origin and spec.origin != "built-in" and Path(spec.origin).is_file():
            return spec.origin
        raise RuntimeError(
            f"Lambda asset 缺依赖 {import_name!r}：当前 venv 里定位不到它。"
            f"部署须在装了 `gherkai[deploy-aws]` 的同一个环境里执行——asset 从已安装包复制，"
            f"漏一项的后果是 Lambda 运行期 ImportError、要到真起 run 才暴露"
        )

    @property
    def _worker_sg_id(self) -> str:
        """worker 安全组 id——_worker_security_group 建的 sg。两个推进器 Lambda 的 SECURITY_GROUPS env 都取它，起 task 用同一 sg。"""
        return self._sg.security_group_id

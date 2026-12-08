# 云端后端由哪些载体组成：一次改动要传播到哪几处才生效

> 本文讲**机制如何协同工作**（机制），不讨论为什么这样设计：设计决策与理由在各 ADR，本文只给指针；与代码或 ADR 不一致时以它们为准。`--backend cloud` 的后端不是一个整体，而是五个各自独立更新的载体；任何单个 ADR 只覆盖其中一个侧面，「已升版本 / 已做改动，云端行为却未变」的原因要横切 0033 / 0037 / 0038 / 0034 / 0042 才能完整回答。

本文只回答「改动要落到哪几处」。**推进链本身**（谁推进 run、事件经哪条通道、超时如何处置、云端 Lambda 对后台标记的判断）见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md)，本文不重复。

## 1. 五个载体

| 载体 | 内容 | 更新者 | 生效时机 | 名称 / 真源 |
|---|---|---|---|---|
| **CloudFormation stack** | 全部资源与其形态：runs 表（另带唯一的稀疏 GSI `status_group-run_id-index`，按 `status_group` 分区，worker revision 清理与 `list-runs` 都读它；权威见 [ADR 0030](../adr/0030-realtime-persistence-seam.md) 决定六）与 events 表（另带 TTL），两表都开 Stream；artifacts 桶（含两条按对象 tag 过期的规则：派给 worker 的 job-in 与设备目标的安装包）；ECS cluster；每引擎一个 **task-def 模板 revision** 与一个 ECR repo；三个 Lambda + EventBridge rule + 两条 Stream 事件源；一次性定时触发的专用 schedule group（触发本身由推进 Lambda 运行期建、到点之后自动删除，不归 stack；group 随 stack 删除，连同其中还没有到点的触发）；IAM 角色（两个 task role 对定义前缀 `definitions/` 下的对象显式拒绝读写；启用设备支持时，Midscene 的 task role 另加 Device Farm 与安装包前缀权限；两个推进 Lambda 的执行角色按动作 × 资源逐项授权，起、列出、描述与停止 task 只限本 cluster，对定义前缀与应用前缀下的对象显式拒绝写）；VPC/子网/安全组；以及随事务写的几族 SSM 参数 | `gherkai deploy`（找回或建立云端 Device Farm 项目 → 组装 context（含项目 ARN）→ 由 cdk CLI 启动 `gherkai_deploy_aws.app` 合成 → `cdk deploy`；拿不到项目 ARN 时 stack 不写 `device-farm-project`、不给 Midscene task role 授设备权限） | 变更集应用完即生效（例外：给已有表新加的 GSI 要等后台回填完成才能查询，见 §3）；**回滚时随事务一起回滚**（版本戳与模板不留错值） | stack 名取 `names.stack_name(prefix)`（provider 专有，与 `LAMBDA_ASSET_DIR_ENV` 同在 `deploy_aws/gherkai_deploy_aws/names.py`）；云资源名都由 `--prefix` 推导：cli、IaC 与 Lambda 之间都要用的名字经 `gherkai_runtime.names`（含 schedule group `{prefix}schedules`、group 内不带 prefix 的触发名与 Scheduler 执行角色 `{prefix}timeout-scheduler`；prefix 的长度上限也由这个角色名在那里推出）；只有 stack 自己用的日志组 `/{prefix}worker/{engine}` 与 EventBridge rule `{prefix}ecs-stopped` 直接写在 `stack.py` 里 |
| **三个 Lambda 的部署 asset** | `lambdas/` 的 handler 源（`reconciler.py` 一份两个入口 + `exit_observer.py`）+ `BackendStack.LAMBDA_ASSET_PACKAGES` 逐项**从当前 venv 已安装位置复制**的 import 包（含 `gherkai_core` / `gherkai_runtime`）。boto3 由 Lambda runtime 自带 | 同一条 `gherkai deploy`（asset 由 `stack._build_lambda_asset()` 在本次部署时复制到临时目录） | asset 内容变 → CDK 算出的 asset hash 变 → 本次 deploy 的变更集包含三个函数的代码更新 | `stack.BackendStack.LAMBDA_ASSET_PACKAGES`；落点经 env `names.LAMBDA_ASSET_DIR_ENV` 从命令进程传给 cdk 启动的 app 进程 |
| **官方基础镜像** | 同版本 worker 包 + SDK 运行时 + 协议层，**零使用方内容**（`engines/*/Dockerfile`） | 发布方的 CI 按 tag 发到 GHCR（`workers.GHCR_BASE_IMAGE`） | 在 GHCR 就位**之后**，仍需 `gherkai deploy` 第 2 步 pull→push 进本账户的 ECR 才在云端可用；**运行时不直连 GHCR** | `ghcr.io/…/gherkai-worker-<engine>:<版本>` |
| **使用方的 variant 镜像** | 基础镜像 + 使用方 `COPY` 进去的确定性 step 目录（`GHERKAI_STEPS_DIR`）；**云端执行哪套 step 由镜像决定**，不由提交侧 `--steps-dir` 决定 | 使用方自行 build（gherkai 不拥有构建）+ `gherkai deploy push-worker`（推 ECR、从模板注册 revision、写 SSM 映射） | 写完 SSM 映射后，**下一次提交**解析到新 revision；已在运行的 run 不切换（见 §5） | ECR 里的 tag 即 variant 名（不带发行版本，名字经 `names.validate_variant` 校验）；repo 名取 `names.ecr_repo_name` |
| **SSM 参数** | `version`（后端版本戳）、`vpc`（生效 VPC 取值）、`worker-template/<engine>`（模板 revision ARN）这三族，以及拿到云端 Device Farm 项目 ARN 时才建的 `device-farm-project`（项目 ARN），是 **stack 资源**；`worker-variant/<engine>/<variant>`（对应关系记录 JSON）、`worker-default`（默认 variant 指针）这两族由命令 `put_parameter` 写 | 前四族随 cdk 事务（`device-farm-project` 的值由 `gherkai deploy` 在 cdk 之前找回或建立项目后经 context 传入）；后两族由 `push-worker` / `deploy` 的第 2-4 步写 | `put_parameter` 即生效（**覆盖语义、最后写者赢**） | 路径全经 `names.ssm_path(prefix, key)`，键名常量在 `gherkai_runtime.names` |

![官方基础镜像与使用方 build 的镜像如何进入本账户的 ECR、挂在哪个 task-def revision 上、由哪些指针指向，以及旧 revision 何时允许回收](../diagrams/cloud-delivery-identity.svg)

图注（云端交付与 worker 身份拓扑）：上表五行在图上各有落点；图只画从属与指向，每个载体的生效时机以上表第 4 列为完整口径。图上的 SSM 镜像映射每个（引擎，variant）一条、键不带发行版本（见 §6）。本图只画交付与身份，不画推进链与事件通道，后者见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md)。可交互版（缩放 / 聚焦单个节点 / 追踪一条路径）：https://zhiyanliu.github.io/gherkai/cloud-delivery-identity.html

三条容易出错的载体边界：

- **模板 revision 与 variant revision 是两回事**：模板由 stack 创建（承载 cpu/memory/两个 role/日志组/`runtimePlatform`/`stopTimeout`），镜像栏为 `latest` 占位、**永不被 RunTask**；每个（引擎，variant）另有一个从模板复制、镜像栏替换为 `repo@sha256:<digest>` 的 revision，实际起 task 用的是后者（每次推送或重派生都新注册一个，只有现映射的模板 ARN 与 digest 都与本次一致、且所指 revision 仍为 ACTIVE 时才沿用它）。
- **数据类资源不随 `gherkai destroy` 删**（两表、桶、两个 ECR repo 都是 `RETAIN`）；而 `worker-variant/*` 与 `worker-default` 不是 stack 资源（由命令 `put_parameter` 写），`destroy` 同样不清除它们。同一 prefix 重建后这两族参数的原值仍在，记录的仍是上一套 stack 时期的 revision / 模板 ARN。`push-worker` 与 `deploy` 派生注册的各 variant task-def revision 同样不归 stack 管理，`destroy` 之后留在账户里。云端 Device Farm 项目 `{prefix}devices` 由 `gherkai deploy` 在 cdk 之前找回或建立，也不归 stack 管理：`destroy` 保留它（连同会话记录与录像），只有记录其 ARN 的 `device-farm-project` 参数随 stack 删除；同一 prefix 重新部署时按名称找回并沿用它。
- **asset 的来源是发起这次部署的那个 venv**，不是仓库相对路径，也不联网安装：dev 版部署得到的就是本机当前的那份 code。清单漏一个传递依赖，后果是 Lambda 运行期 `ImportError`（清单完整性由 `deploy_aws/tests/test_lambda_asset.py` 的「剥掉 site-packages 真 import」那条用例保证）。

> 权威：[ADR 0033](../adr/0033-iac-aws-backend-and-composition-wiring.md)（资源清单/命名/IAM/preflight）、[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 6（部署形态、asset 来源、版本戳、VPC 取值）、[ADR 0038](../adr/0038-worker-image-delivery.md)（概念模型、SSM 参数真源表）、[ADR 0051](../adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 10（Device Farm 项目、`device-farm-project` 参数、无权限降级）；code：`deploy_aws/gherkai_deploy_aws/stack.py`、`.../cli.py`、`.../names.py`（provider 专有名：stack 名 / asset 落点 env）、`runtime/gherkai_runtime/names.py`（共享命名纯函数）。

## 2. 行为归属哪个载体（改动前的定位表）

| 改动内容 | 归属载体 | 未更新该载体的后果 |
|---|---|---|
| `core` 的判定/投影/序列化（`jobs/*.json` 的字段、状态聚合、RunReport 形态） | **前台 `run`**：提交者本机的 CLI；**`submit`**：Lambda asset 里那份 `gherkai_core`（云端 `jobs/*.json` 由 reconciler 投影产出） | 本机 `run` 立即生效，云端 `submit` 不生效：同一次改动在两条路径上表现不一致，这类不一致最易被误判为 bug |
| `runtime` 的组合根装配（`build_fargate_engines` 的 job-in 前缀、注入的 env、container 名） | **Lambda asset**（`build_fargate_engines` 只由推进器 Lambda 调用） | 云端起出的 task 仍是旧形态 |
| worker 侧的 step 执行、证据抽取、收尾排空、确定性 step 注册表 | **worker 镜像** | 云端执行的仍是旧行为（例如没有 `kind=evidence` 的证据），本机 `run --backend local` 已是新行为 |
| 使用方自写的确定性 step | **worker 镜像**（构建进镜像；云端不读提交侧 `--steps-dir`，传入该参数只警告、不拦截） | 云端执行的仍是镜像里那套旧 step |
| 资源形态：cpu/memory、`stopTimeout`、日志保留、GSI、Stream filter、IAM | **stack** | 资源未变更；且已有 variant 的 revision 仍由旧模板派生（见 §4「重派生」条） |
| 部署侧对单个 run 的并发上限、产物前缀 `REPORT_DIR`、子网/安全组 | **stack**（两个推进器 Lambda 的 env；cap 常量是 `BackendStack.DEPLOY_SIDE_MAX_CONCURRENCY`） | 提交侧 preflight 即时提示：超 cap 只警告，`REPORT_DIR` 不一致则以退出码 2 结束 |
| 后端版本戳、默认 variant 指针 | **SSM** | 提交侧 skew 判定失真 / 默认 variant 解析不到（见 §4） |

> 权威：[ADR 0042](../adr/0042-step-evidence-and-explain.md)「交付链」条（同一个改动的两条交付路径：Lambda asset vs worker 镜像）、[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4（steps 目录约定）、[ADR 0034](../adr/0034-detached-batch-reconciler.md) 机制四（cap 归部署方）；step 集如何被发现与命中见 [`deterministic-step-lifecycle.md`](./deterministic-step-lifecycle.md)，证据落点见 [`artifacts-and-evidence.md`](./artifacts-and-evidence.md)，`--json` 字段清单见 [`cli-json-contract.md`](./cli-json-contract.md)。

## 3. 一次版本升级的传播顺序，以及顺序为何不可调换

```
① uv tool upgrade gherkai            # 升 CLI（[deploy-aws] extra 沿用）
② gherkai deploy                      # stack + Lambda asset + 新版本基础镜像同步成 base + 重派生 + 清理
③ gherkai deploy push-worker …        # 有自定义 variant 时：基于新版本基础镜像重新 build 再推
```

**只能按此方向的原因**：后端由 CLI 的 `[deploy-aws]` extra 部署，版本戳的值就是**发起这次部署的那个 CLI 的版本**（CLI 的命令行入口层把 `args.version` 交给 provider，provider 组装成 `-c version=`，stack 的 `_resolve_version` 缺它即 fail-fast、不回落本包自报版本）。因此「先升后端再升 CLI」在物理上不可执行：deploy 命令本身就是那份 CLI。

**①→② 之间的提交会被拒绝，这是预期行为**：提交侧四个 cloud 入口（`submit` / `status` / `list-runs` / `explain`）都先经过 `compose.check_backend_skew`，CLI 新于后端 → `SKEW_BLOCK` → 退出码 2、**无放行口**；② 执行完即恢复。不希望改动本机安装的部署方可以用 `uvx --from 'gherkai[deploy-aws]==X.Y.Z' gherkai deploy` 先升级后端。

**② 结束时新加的 GSI 可能仍在回填**：给已有的 runs 表加索引（如 `status_group-run_id-index`）时，DynamoDB 在后台为已有且带 `status_group` 属性的 STATE item 回填，CloudFormation 发起建索引后不等回填完成就继续更新。建索引期间（`DescribeTable` 里该索引的 `IndexStatus` 为 `CREATING`，回填也在这一阶段）`list-runs` 以退出码 2 结束并说明须等索引就绪，清理跳过这一趟、不注销任何 revision；`run`、`submit` 与 `status` 不用这个索引，不因它尚未就绪而被拦截。索引 `ACTIVE` 之前这张表也不能再被更新，这段时间里再次执行要改 runs 表的 `gherkai deploy` 会失败；数据版本要变的 `gherkai deploy` 与 `--diff` 在数未结束的 run 时读到索引正在建立，同样以退出码 2 结束、说明请等它就绪之后再执行（[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 7「`deploy` 入口的检查」）。权威：[ADR 0041](../adr/0041-agent-facing-cli-affordances.md) 决策七「更早的索引形态」与「索引就绪判据」条，清理一侧见 [ADR 0038](../adr/0038-worker-image-delivery.md)「不变量」清理 pass 条。

**③ 不能提前到 ② 之前**：`push-worker` / `list-workers` 各自带同一道 skew 闸（`workers._skew_gate`）拦截此情形：CLI 新于后端时以退出码 2 结束，并输出一行以「不提供放行选项的原因：」开头的说明。`gherkai deploy` 的后三步不经 `push-worker` 的前置：开头另读一次数据版本参数、与本次部署的三个常量比，比不上或读取失败即后三步都不做（`workers.run_deploy_steps`，退出码与提示见下段；理由见 [ADR 0038](../adr/0038-worker-image-delivery.md)「命令族」节 `push-worker` 与 `list-workers` 的前置条）。

**② 内部的顺序同样固定**：第 1 步（把模板 revision ARN 登记进 SSM）是 **stack 资源**、随 cdk 事务；第 2/3/4 步在 cdk 之后执行。故 cdk 成功而后三步失败 → 以退出码 **1** 结束，且提示「stack 已生效；worker 镜像步骤未完成。排除上面的原因之后可以重新执行 `gherkai deploy --provider N --prefix P --region R …`。」（N 是选中部署 provider 的 entry point 名，如 `aws`；P、R 是这次部署的前缀与 region；这次部署解析出了 profile（命令行选项或环境变量 `AWS_PROFILE`）时另带 `--profile`）——归并为 2（语义是「什么都没发生」）会误导。例外是后三步开头重读数据版本比不上：退出码同样是 **1**，说明陈述 stack 已生效、后端现在记下的值与本次部署的值、后三步都没有做，**不给**重新执行的提示；这次读取本身失败时照上面那句提示。权威与理由：[ADR 0038](../adr/0038-worker-image-delivery.md)「四步的失败语义」。

操作步骤与命令样例不在本文重复，见 [`docs/user-guide/cloud-backend.md`](../user-guide/cloud-backend.md)（版本与升级、worker 镜像 variant 两节）。

> 权威：[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 7（版本真源、skew 三态与操作规则）、[ADR 0038](../adr/0038-worker-image-delivery.md)「与版本升级的交互」「命令族」；code：`runtime/gherkai_runtime/compose.py` 的 `check_version_skew` / `check_backend_skew`、`deploy_aws/gherkai_deploy_aws/workers.py` 的 `_skew_gate` / `run_deploy_steps`。

## 4. 症状 → 该推哪个载体

| 症状 | 缺的那一步 | 判据位置 |
|---|---|---|
| 任何 cloud 命令直接以退出码 2 结束，提示「本机 CLI 新于后端」 | ② 未执行（stack 未重新部署 → 版本戳仍是旧值） | `compose.SKEW_BLOCK` 分支 |
| 退出码 2，提示后端没有版本戳、部署早于设备目标功能 | ② 未执行（旧部署没有版本戳，带隧道或设备目标的 run 要求后端先升级） | `compose.check_version_skew` 的缺戳分支 |
| 带设备目标的云端 run 以退出码 2 结束，提示「部署未启用设备支持」 | ② 执行时没有建立 Device Farm 项目：部署方凭证没有 Device Farm 权限（deploy 只警告并按未启用设备支持部署）；用有 Device Farm 权限的凭证重新执行 `gherkai deploy` | `compose.read_device_farm_project` 读不到参数（提示语在 `submission.cloud_device_requests`）；降级分支在 `cli.Provider._resolve_device_farm_project_for_deploy` |
| 云端 `submit` 的判定明细缺新字段（如 step 级 `message`），同版本本机 `run` 却有 | ② 未执行（**Lambda asset** 未重新上传；云端 `jobs/*.json` 由 asset 里那份 `gherkai_core` 投影产出） | [ADR 0042](../adr/0042-step-evidence-and-explain.md)「交付链」条 |
| 云端 `submit` 的 run 已结束，`explain` 却读不到任何 job 的判定明细，`status --json` 的 `jobs[]` 没有 `result_id` | ② 未执行（**Lambda asset** 未重新上传：旧的推进器存明细时不点名，新的 CLI 只读运行态点名的那一份） | [ADR 0030](../adr/0030-realtime-persistence-seam.md) 决定三「点名」条 |
| 云端执行完没有证据 / step 行为仍是旧的 | ③ 未执行（**worker 镜像**未重新推送；发行版经 ② 的基础镜像同步，dev 树经 `push-worker`） | 同上 |
| 提交以退出码 2 结束，提示「没有读到变体 X 在 `<engine>` 上的有效登记（`/<prefix>backend/worker-variant/<engine>/X`）」 | 这个 variant 没有推送到该引擎，或它的对应关系记录缺失或读不懂（判据在 `compose.parse_worker_variant_record`）、所指 revision 或 ECR 镜像缺了一项（几种情形是同一句）。**默认指针不随升级重置**（它记录的是团队意图，`init_default_pointer` 在参数已存在时不改动）：不给 `--worker-variant` 时解析的仍是指针里的 `X` | `compose.resolve_worker_variant`；说明在 `compose._variant_miss_message` |
| 提交以退出码 2 结束，提示「变体 X 在 `<engine>` 上的镜像的 worker 协议版本是 a，后端记下的是 b」 | 推送这个变体之后，后端经 `gherkai deploy` 换了 worker 协议版本：推送时已比过命令行工具、镜像与后端三者的协议版本（不同即不推送、不写记录），重派生改写记录时保留原来的协议版本，所以记录与后端不同出在推送之后；记录被手工改过时也会这样。按后端记下的发行版本重建并推送这个变体 | `compose.check_variant_image`；说明在 `data_versions.submit_image_mismatch_message` |
| 提交以退出码 2 结束，提示对应关系记录里的能力不合约定，或这个变体不支持某个测试目标、会话上限或会话预热 | 记录里的能力对象来自镜像的能力标注：定制层改写了标注，或这个变体的镜像本来就不支持这次用到的能力；换用支持它的引擎或变体，或重建镜像 | `compose.check_variant_image`；能力满足与否的判断与本机执行前预检同一处（`submission.target_rejections`、`submission.session_warmup_rejection`） |
| 退出码 2，提示「读不到 worker task-def 模板（SSM `worker-template/<engine>`）」 | 本 prefix 从未执行过 `gherkai deploy`（或上次部署所用的 CLI 版本尚无镜像机制） | `workers._template_arn` |
| `deploy` 调整了 cpu / `stopTimeout`，但 variant 仍以旧配置运行 | ② 的第 4 步（重派生）未完成：revision 是不可变快照、不继承模板变更 | `workers.rederive_variants`（按模板 ARN 判定、幂等；改写记录时只换模板与 revision 两个 ARN，`pushed_at`、协议版本、能力与不认识的键保留原值，镜像内容不变） |
| 提交以退出码 2 结束，提示「产物前缀不一致」 | 推进器 Lambda 的 `REPORT_DIR` 与提交侧 `--report-dir` 不同（前者 IaC 有意不注入、由 handler 缺省供给） | `compose.preflight_cloud_resources` |
| `deploy` 以退出码 1 结束并提示「同步基础镜像要 pull/push，deploy 的机器需要容器引擎」与「stack 已生效；worker 镜像步骤未完成」 | ② 的第 2 步未执行：纯发行版要求部署机具备容器引擎，探活失败即**硬失败**，第 3/4 步与清理 pass 均未执行——装好之后可以重新执行 `gherkai deploy`。非纯发行版不探测容器引擎，第 2 步整步跳过并输出一条警告，第 3/4 步照常执行 | `workers.run_deploy_steps`（探活分支退出码 1）/ `workers.sync_base`（非纯发行版跳过；判据 `compose.is_pure_release`）；协议版本不变或第一次部署时 cdk 前那句警告在 `cli.Provider.deploy` |
| `deploy` 在调用 cdk 之前以退出码 2 结束，先给出核对不成的那一项（容器引擎不可用的原话、拉不到基础镜像、拉下之后读不到这个镜像或读的时候容器引擎出错、基础镜像的标注不合约定），末句是「这次部署要改变后端的 worker 协议版本，调用 cdk 之前要确认……本次没有改动账户。」（后端没有记下或读不懂数据版本时「改变」写作「写下」） | ② 未开始：这次部署会改变已有后端的 worker 协议版本（含后端没有记下或读不懂数据版本），纯发行版本要在 cdk 之前确认第 2 步的两项前提，有一项不成就不部署，后端的协议版本不变，各 variant 仍按部署之前的情形可用；`--allow-data-version-change` 不放行这一项。排除说明里的原因之后再部署 | `workers.base_image_precondition`（只用容器引擎拉取与读取标注，标注的校验与推送同一处 `_image_labels`）；调用与退出码在 `cli.Provider.deploy`。权威：[ADR 0038](../adr/0038-worker-image-delivery.md)「`gherkai deploy` 的 worker 镜像四步」第 2 步 |
| `list-workers` 里 revision 比 variant 多 | 正常现象：已退休 / 孤儿 revision 正等待清理 pass（见 §5），`_pending_cleanup` 逐条列出原因（只列不在任何映射里的 revision；带退休标签的为 `retired`，还没有的为 `orphan`） | `workers.list_workers` |

`gherkai doctor --backend cloud --prefix …` 是这张表的只读版：一次性输出身份、数据版本比对、资源与三个 Lambda、报告前缀一致性、默认 variant 指针与**逐引擎的镜像检查**（存在性、镜像的协议版本与记录里能力对象的契约校验，与提交同一个判断，是上表「没有读到变体的有效登记」「镜像的 worker 协议版本」两行与能力一行里「记录里的能力不合约定」那一种情形的只读探针；至少一个引擎的镜像可用即算通过。doctor 没有这次的 job 与选项，变体支不支持某个测试目标、会话上限或会话预热要到提交时才判断），云端 task-def 的停止宽限与本机 worker 自报的最短收尾宽限之间的比对（可选项；本机取不到该引擎的最短收尾宽限时——没有定位到 worker、不可用或协议版本不同——不比这个引擎，说明里写原因），Device Farm 项目记录（部署是否启用设备支持）与项目里未结束的远程访问会话（两项都是可选项），以及部署工具链（Node / cdk / 容器引擎）。

> 权威：[ADR 0038](../adr/0038-worker-image-delivery.md)（四步、preflight、`--set-default` 只警告不拦）、[ADR 0041](../adr/0041-agent-facing-cli-affordances.md) 决策四（`doctor` 的 provider 段）、[ADR 0051](../adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 6、10（doctor 读项目记录并列未结束的会话）。

## 5. `submit` 在提交时刻固定下来的内容

cloud 提交是**定义期解析、运行期照抄**，这是「重推 variant 不影响正在运行的 run」的全部根据：

1. preflight 把 `--worker-variant`（缺省即默认指针）解析成**本 run 用到的每个引擎**的 task-def revision，三环校验：SSM 有这个（引擎，variant）的对应关系记录（`worker-variant/<engine>/<variant>`）且读得懂 → 该 revision 仍 `ACTIVE` → 该 digest 在 ECR 中仍存在（三个阶段的先后见下图）；任一环缺失即以退出码 2 结束，**绝不回落**默认指针 / family 最新 ACTIVE / 模板 revision。三环之后逐个引擎核所选镜像：记录里的 worker 协议版本与命令开头读到的后端值相同，记录里的能力对象合本机的约定，且满足这个 run 用到的测试目标、会话上限与会话预热；不满足同样以退出码 2 结束，都在补全运行定义、起隧道与上传安装包之前。
2. 解析结果写进 definition：`RunMeta.worker_variant`（人读）+ `RunMeta.worker_task_defs`（引擎到 revision ARN 的映射），同一批 ARN 另以扁平形式写入 runs 表 STATE item 的顶层属性 `worker_task_def_arns`。
3. 云端推进器（kicker / reconciler）一律**照 definition 起 task**，用显式 revision、永不用 family 取最新；revision 的镜像栏是 `repo@sha256:<digest>`。
4. 记录格式版本不是后端的提交记录（由别的格式写出）、definition 里没有 `worker_task_defs` 的提交记录，以及头还在而产物桶 `definitions/` 下的 jobs 对象已被删去的提交记录（取它得到「键不存在」；别的读取错误原样抛出、由之后的触发再读），都**不被执行**：推进器把该 run 标为 `error`、原因写进 run 级 `message`（`status` 可见），不按默认指针解析；同批别的 run 不受影响（events Stream 一批含多个 run，向外抛异常才会让该批次重投后丢弃）。

![提交时刻把 variant 解析为本 run 每个引擎的显式 revision 并写入 run 记录；之后重推同名 variant 只产生新 digest、新 revision 与新映射，起 task 仍照定义使用提交时固定的那一个](../diagrams/cloud-backend-carriers-revision-pinning.svg)

图注（提交时刻固定 revision）：图上的「云端起 task 侧」即正文第 3 条的云端推进器（kicker / reconciler 两个 Lambda）；那条回读边属于**云端侧**，即两个推进 Lambda 从 definition 读回那批 revision 再起 task。三环解析的完整判据（缺任一环即拒、绝不回落）见上面第 1 条；definition 里没有那两个字段的提交记录按上面第 4 条标 error、不执行，图上不画。两张图的分工：§1 那张画**静态从属**（镜像挂在哪个 revision、由谁指向），本图画**时间先后**（提交时刻 / run 运行期间被重推 / 之后起 task）；推进链与事件通道两张图都不画，见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md)。

第 3 条的正确性有两道配套护栏，都在回收侧：

- **ECR 仓库不设任何 lifecycle 规则**：正在运行的 run 的旧 revision 按 digest 指向被重推后转为 untagged 的那一层，因此这两个 repo 上**不得添加 untagged 过期规则**；随之而来的 untagged 层增长是已知的存储成本（该决策的理由与代价记录见本节末权威行的 ADR 0038）。
- **删 revision 要满足清理的三个前置条件**（机会式清理 pass，挂在 `push-worker` 末步与 `deploy` 第 4 步末，**无定时任务**）：退休满 `workers.RETIRE_QUIET_PERIOD`（值见该常量）、无未到终态的 run 引用它，**且**不再被任何对应关系记录（`worker-variant/*`）引用（仍在映射里却带着退休标签的 revision 不是候选，清理摘掉它的标签）。对账看 `worker-variant/` 根下的每一个参数：路径形态不合（少一段、多一段、variant 名不合法）或内容读不懂的，只要值是 JSON 对象且其中的 `revision_arn` 是非空字符串，它所指的 revision 就算被引用（这里不用记录的标准 JSON 读法：带 NaN 这类字面量、按记录读不懂的参数，取得到 `revision_arn` 照样算，整数的位数也不妨碍取它；嵌套层数超出解析器可读范围的参数取不到、不算引用，它不让清理整趟放弃，也不让 `list-workers` 失败）；`list-workers` 的待清理条目按同一个函数算出的引用集合判（`workers._referenced_arns`；两条命令各自枚举、各自计算）。退休时刻只看 `gherkai:retired-at` 一个标签：替换映射的一步给旧 revision 打，不在任何映射里又还没有标签的由清理补打、从那一刻起算。引用判定是一趟一次的快照：先查索引是否就绪（只放行 `ACTIVE`），再对 runs 表 `status_group-run_id-index` GSI 的 `live` 分组（全部未到终态的 run）做一次查询，读完各页的 `worker_task_def_arns` 取并集——GSI 必须 `INCLUDE` 这个属性，不投影则读不到引用、运行中 run 引用检查静默失效。注销之前还要重读一次映射、逐个候选核对标签与状态。任一条不满足则留到下次 pass（滞留无害：`ACTIVE` 但无人引用）。完整次序与各步失败的处置见 ADR 0038「不变量」清理 pass 条。

> 权威：[ADR 0038](../adr/0038-worker-image-delivery.md)「不变量」「运行时与 preflight」（含被拒方案：RunTask 传 family、缺字段回落模板、ECR untagged 过期规则）、[ADR 0034](../adr/0034-detached-batch-reconciler.md)（definition 随 run 走、宿主只读回）；code：`compose.resolve_worker_variant`、`workers.cleanup_pass`、`core/gherkai_core/adapters/run_store/ddb.py` 的 `create_run`。

## 6. 一个 prefix 即一套环境；多版本并存依靠多 prefix

**一个部署（一个 prefix）在任一时刻只有一个后端版本**：Lambda 代码、模板 revision、SSM 版本戳都是单份，同一 prefix 内不做双版本并行。多版本 / 多团队并存的做法是**按 prefix 部署成多套环境**（`prod-` / `stage-`）。prefix 是全部云资源与全部 SSM 路径的命名空间，stack 名也随它推导（`names.stack_name`）；闲置成本近零（事件驱动、无常驻组件），额外开销只有一份 ECR 存储。

两条配套事实：

- **两侧 prefix 必须一致**：部署侧与提交侧共用同一个解析函数 `compose.resolve_cloud_target`，前缀的取值顺序只写在它调用的 `compose.resolve_prefix` 里；前缀的取值规则（只许小写字母、数字与连字符，有长度上限）由 `names.validate_prefix` 判定，两侧在命令入口、发出任何 AWS 请求之前核它（ADR 0033「命名」节）。部署侧的取值顺序是 flag > `AWS_RESOURCE_PREFIX` > `names.DEFAULT_PREFIX`；提交侧在环境变量之后、默认名之前，还有项目配置文件 `gherkai.toml` 的 `prefix` 一层，部署命令不读这个文件。项目在配置文件里写了 prefix 时，部署方要用 `--prefix` 或 `AWS_RESOURCE_PREFIX` 给出同一个值，CDK 建出的名才与提交侧推导的一致；不一致时 preflight 报出 prefix 并以退出码 2 结束。
- **一个 variant 在每个引擎上只有一个当前镜像**：对应关系记录每个（引擎，variant）一条、键不带发行版本（`worker-variant/<engine>/<variant>`），不同发行版本推同一个 variant 写的是同一条记录；重派生与 `list-workers` 遍历的是全部记录（`workers.engine_mappings` 接收一次枚举好的参数序列，按引擎筛）。要让两套 step 并存用两个 variant 名，要让两个版本的后端并存用两个 prefix（上条）。

云端后端只有 `submit --backend cloud` 一种执行方式，建 run 时 STATE 上带 `detached` 标记，它只作描述：kicker 的流过滤按条目与写的种类匹配，两个推进 Lambda 的各入口先过同一道闸（读运行态与提交记录的头），exit-observer 不读 runs 表，都不看这个标记。闸与 run 结束之后的清扫见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md) §7。

> 权威：[ADR 0038](../adr/0038-worker-image-delivery.md)「多版本与多环境」、[ADR 0033](../adr/0033-iac-aws-backend-and-composition-wiring.md)「命名」、[ADR 0034](../adr/0034-detached-batch-reconciler.md)（端到端 cloud 1b「触发过滤不看后台执行标记」）。

## 7. 延伸阅读

| 想深入的主题 | 去哪读 |
|---|---|
| 部署命令的全部 flag、VPC 的三种取值、权限清单、`destroy` 后的残留 | [`docs/user-guide/cloud-backend.md`](../user-guide/cloud-backend.md) |
| worker 镜像交付全部决策/护栏/被拒方案 | [ADR 0038](../adr/0038-worker-image-delivery.md) |
| 分发形态、`gherkai deploy` 的 provider 接缝、版本真源与 skew | [ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 6-7 |
| 云资源 IaC / 命名 / IAM / preflight | [ADR 0033](../adr/0033-iac-aws-backend-and-composition-wiring.md) |
| 设备目标的云端项目、权限与会话 | [ADR 0051](../adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 10 |
| Fargate 执行面：`deploy --stop-timeout` 设置容器的 `stopTimeout`（默认值与 Fargate 硬上限见 `stack.BackendStack` 的两个常量与 `--help`）、grace 预算、中断韧性 | [ADR 0032](../adr/0032-fargate-execution-environment.md)（真容器校准结论 3-4） |
| 事件驱动推进链、超时定时器、投影与提交点 | [`execution-and-reconciliation.md`](./execution-and-reconciliation.md)、[ADR 0034](../adr/0034-detached-batch-reconciler.md) |
| 判定的计算路径（票 → step → scenario → job → run 四层归约与严重度） | [`verdict-model.md`](./verdict-model.md) |
| 产物与证据的落点、S3 key 布局 | [`artifacts-and-evidence.md`](./artifacts-and-evidence.md) |
| 一条确定性 step 的生命周期（云端为何依据镜像而非 `--steps-dir`） | [`deterministic-step-lifecycle.md`](./deterministic-step-lifecycle.md) |
| `--json` 字段清单（含 `run_meta.worker_variant` / `worker_task_defs`、`list-workers --json`） | [`cli-json-contract.md`](./cli-json-contract.md) |

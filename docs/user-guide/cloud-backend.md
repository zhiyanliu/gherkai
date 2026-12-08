# 部署与维护云端后端

**部署方**按以下内容在自己的 AWS 账户里建齐 `--backend cloud` 所需的资源、维护 worker 镜像、升级与拆除。怎么提交 run、看判定与退出码见 [`running-and-results.md`](./running-and-results.md)；环境变量总表见 [`configuration.md`](./configuration.md)；后端由哪几个部分拼成、一次改动传播到哪里见 [`../internals/cloud-backend-carriers.md`](../internals/cloud-backend-carriers.md)。

云端后端只需部署方装与维护。团队里只提交 run 的成员不装部署包，用[下面的最小权限](#团队成员需要的最小云端权限)即可。

## 前置要求

CLI 与两个引擎 worker 的安装形态、AWS 凭证与 region 的配置见 [`getting-started.md`](./getting-started.md)，本节只讲部署方额外要准备的东西。

```bash
uv tool install 'gherkai[deploy-aws]'      # 部署包随 CLI 的 extra 一起装，不单独装
```

`deploy` 与 `destroy` 两条命令一直列在 `gherkai --help` 里，装上这个 extra 后它们才能实际运行；没装时执行会提示先装 `gherkai[deploy-aws]` 并以退出码 2 结束。另需：

| 前置 | 说明 |
|---|---|
| Node ≥ 22 在 PATH 上 | 底层用 AWS CDK。优先用 PATH 上的 `cdk`，没有则回落 `npx -y aws-cdk@2`。缺 Node 时命令报一句说明并以退出码 2 结束 |
| 容器引擎（docker） | 部署时要拉官方 worker 基础镜像并推送到你的 ECR 仓库；`push-worker` 也用它 |
| AWS 凭证与 region | 凭证走 `--profile` / `AWS_PROFILE`；region 取 `--region` > `AWS_REGION` > `AWS_DEFAULT_REGION` > profile 配置 |
| 每个 account + region 初始化一次 | `gherkai deploy --bootstrap`（账户级动作，不需要 `--vpc`）。未初始化就部署会报错并指回这个选项 |

部署机的凭证要能做云端写操作，范围比只提交 run 的成员大得多：CloudFormation 建改删并读取本 stack；建改删 DynamoDB 表、S3 桶、ECS 集群与任务定义、ECR 仓库、Lambda 与其事件源、EventBridge 规则、EventBridge Scheduler 的 schedule group、VPC / 子网 / 安全组、CloudWatch 日志组；IAM 建角色与策略并 `PassRole`；SSM 读写 `/<prefix>backend/*`；ECR 登录与推送、列出、查看、注册、注销与删除任务定义 revision 并打上与去掉标签、读取运行记录表的状态并查询它的 `status_group-run_id-index` 索引；Device Farm 在 us-west-2 的 `ListProjects`、`GetProject` 与 `CreateProject`（找到已有的设备项目或新建一个）；`sts:GetCallerIdentity`（`--bootstrap` 取账户号）。缺 Device Farm 这三项权限时部署照常完成并给出警告（`--diff` 同样只警告）：后端仍记录着项目 ARN 且未确认项目已被删除时沿用该记录；没有记录，或已确认项目被删除且无法找回或新建时，这套后端不启用设备支持，带设备目标的云端 run 在提交前以退出码 2 结束。用 `gherkai doctor --backend cloud --prefix <前缀>` 可先检查 Node、cdk 与容器引擎三项（`provider.*` 各行；部署之前这个前缀下还没有后端，`backend.data_versions` 一行失败、其后的几行未查，自检以退出码 2 结束，看 `provider.*` 这三行即可）。

## 后端包含什么

一套 CloudFormation stack，名字随 `--prefix` 走（前缀 `gherkai-` 对应 stack `BackendStack-gherkai`），因此同一账户可按前缀并存多套环境，例如 `prod-` 与 `stage-`：

- **DynamoDB**：`<prefix>runs`（run 状态，带有索引 `status_group-run_id-index`：`gherkai list-runs` 用它列出 run，清理用它确认旧的 worker 任务定义 revision 不再被未结束的 run 使用）与 `<prefix>events`（执行事件，带 TTL 自动过期），两张表按请求计费。
- **S3**：`<prefix>artifacts`（判定结果、报告、引擎产物，云端提交记录里的 job 列表，以及设备目标的安装包；派给 worker 的输入对象 7 天自动过期，`apps/` 下的安装包 14 天自动过期，复用与保留规则见 [`configuration.md`](./configuration.md)；`definitions/` 下每个 run 一个 job 列表对象，与运行记录表里的记录保留一样久、不自动过期）。
- **ECS 与 ECR**：`<prefix>cluster`、每个引擎一个 Fargate 任务定义（1 vCPU / 2 GB）与一个镜像仓库 `<prefix><engine>-worker`。
- **Lambda 三个 + EventBridge 规则 + 定时触发用的 schedule group**：让 `gherkai submit` 提交完即返回的 run 在云端自行推进与收敛，提交者的机器不必在线。后端在 run 执行期间建的一次性定时触发都放在 EventBridge Scheduler 的 schedule group `<prefix>schedules` 里，到点执行之后自动删除：每个 job 一次，到它的时间上限时停下它；每个 run 两次，到它允许运行的时间时停下仍在执行的 worker，过了允许运行的时间再过 5 分钟仍没有结束时把这个 run 记为已结束（记成什么见[运行测试与查看结果](./running-and-results.md)「允许运行的时间」）。
- **网络与 IAM**：按 `--vpc` 取值给 worker 的子网与安全组（优先用公有子网加公网 IP 出网，不建 NAT 网关），每个引擎一个最小权限角色，后端的三个 Lambda 各有自己的最小权限角色（推进 run 的两个只能在本集群里按本后端的 worker 任务定义启动任务，只能列出、查看与停止本集群里的任务，对运行记录表、事件表与产物桶只有用到的读写，没有删除，也不能改写 `definitions/` 下的 job 列表与 `apps/` 下的安装包），另有定时触发调用后端用的角色 `<prefix>timeout-scheduler`。
- **SSM 参数**（`/<prefix>backend/*`）：这次部署记下的数据版本与执行部署的 gherkai 发行版本（见下「版本与升级」）、生效的 VPC 取值、每个引擎的 worker 任务定义模板、worker 镜像映射与默认指针，以及 Device Farm 项目 ARN（启用设备支持时才有），供 `submit` 读取。

stack 之外，`gherkai deploy` 还会在部署 stack 之前找到已有的或新建一个 Device Farm 项目 `<prefix>devices`，供带设备目标的云端 run 在其中建立远程访问会话。项目固定在 us-west-2（Device Farm 只在这个区域提供），不属于 stack，destroy 时保留，见[拆除与清理](#拆除与清理)。

前缀原样接在每个资源名前面，分隔符要写进前缀里：`--prefix prod-` 得到 `prod-runs`，`--prefix prod` 得到 `prodruns`。前缀只许小写字母、数字与连字符，至多 47 个字符（长度上限的原因见下文「deploy 与 destroy 的选项」）。前缀不合这条规则时，部署命令与团队成员的云端命令都在开始时以退出码 2 结束，不发出任何 AWS 请求。团队成员的命令同样只按前缀找这些资源，没有单独给运行状态表或产物桶起名字的选项、配置键或环境变量。

团队成员查结果时同样按前缀找到这套后端：`status`、`list-runs`、`explain` 与 `settle-runs` 读的是 `--backend cloud`、`--prefix` 与 region 所指、所用凭证所在账号里的那套后端，要查到一个 run，带上提交它的 `submit` 所用的 `--prefix`、region 与 profile；`--report-dir` 不影响能否查到 run，另要与 `submit` 所用的一致，`status` 给出的报告位置与 `status --wait`、`settle-runs`、`explain` 读的判定明细才对。那里有后端而读不到这个 run 时，`status`、`explain` 与给了 run_id 的 `settle-runs` 以退出码 2 结束并说未找到 run；那里没有部署后端时（常见原因是前缀或 region 与部署或提交时不同、所用的 profile 取到的是另一个账号的凭证），这几条命令与 `list-runs` 在读 run 之前即以退出码 2 结束，说读不到这个后端记下的数据版本。`submit` 与这几条命令在提示里给出的整条命令已带上解析出来的 `--region` 与 `--profile`（profile 取自命令行、环境变量 `AWS_PROFILE` 还是 `gherkai.toml` 都带上，三处都没有给时不带），其中的 `status` 另带这条命令的 `--report-dir`。命令里没有 `--profile` 时，在环境变量与原来那条命令相同的终端里、同一个项目目录下照抄执行（原来那条命令给过 `--config` 的照样带上）。云端后端的 `list-runs` 不读报告，不看 `--report-dir`。查询命令的用法见 [`running-and-results.md`](./running-and-results.md)。

云端后端只有后台运行一种执行方式：用 `submit --backend cloud` 提交，worker 任务由后端拉起，提交者的机器不必在线（用 `--expose-local` 时除外）。`run` 只在本机后端执行，给出 `--backend cloud` 时以退出码 2 结束。下面的并发上限与[团队成员的最小权限](#团队成员需要的最小云端权限)两处都由「任务由后端拉起」这一点决定。

`submit --backend cloud` 提交的一个 run，并行 job 数为 `min(提交时 --max-concurrency 的值, 部署侧上限 20)`；给的值超过上限时提交命令打印一行提示，并按 20 并行。

## 首次部署

```bash
gherkai deploy --bootstrap --profile <profile> --region <region>       # 该 account+region 首次用 CDK
gherkai deploy --diff --vpc default --prefix gherkai-                  # 先看会改动哪些资源，尤其网络与 IAM
gherkai deploy --vpc default --prefix gherkai-                         # 真部署
```

增量部署就是重复第三条命令：同一组选项重新运行即幂等收敛。中断后再次运行会接着收敛，中断留下的多余任务定义 revision 由后续部署或 `push-worker` 顺带回收。每次部署前建议先执行一次 `--diff`。

`--diff`、`--synth-only DIR`、`--bootstrap` 三者互斥，各自把默认动作换成一个只读或准备动作；都不给就是真部署。`--synth-only DIR` 只把 CloudFormation 模板导出到 `DIR`、不改动账户里的任何资源，适合交给你自己的审批流水线；`--vpc default` 与 `--vpc vpc-<id>` 仍要向账户查一次网络信息，因此这两个取值也需要可用凭证。有可用凭证时，`--diff` 与 `--synth-only` 执行前还会在后端所在区域读取 SSM 里记录的 Device Farm 项目 ARN，使变更集或模板与已部署的 stack 一致；读不到（凭证或 region 不可用、缺 `ssm:GetParameter` 权限、网络、限流）就以退出码 2 结束。后端还没有项目记录时，`--diff` 提示用于计算变更集的模板不含设备支持相关的授权与项目 ARN 参数，用有 Device Farm 权限的凭证实际部署会多出这两部分。记录的项目已被手动删除时，`--diff` 给出警告，同样用不含这些授权与参数的模板计算变更集，已部署的模板含它们时变更集会显示移除；用有 Device Farm 权限的凭证执行 `gherkai deploy` 时会按名称找回或新建项目。完全没有凭证时 `--synth-only` 照常离线导出，但模板按未启用设备支持生成、不含远程访问会话的授权，可能与已部署的 stack 不一致，命令会给出警告；需要与已部署一致的模板时，配好凭证后重新导出。

`--vpc default` 与 `--vpc vpc-<id>` 要向账户查 VPC、子网与可用区。结果按前缀缓存在 `$XDG_CACHE_HOME`（缺省 `~/.cache`）下的 `gherkai/cdk-context/`。首次查询某个前缀时会出现一条含 `Template validation found issues` 的告警，这是 CDK 在查询结果就绪前先用占位网络合成一遍所致；之后改用缓存的查询结果，不再出现。默认 VPC 的子网确实变了、或除这条警告之外真出现「新建或替换子网」的变更时，先 `--refresh-context` 再 `--diff`。

## VPC 的三种取值

`--vpc` 必给，没有隐式默认（`deploy`、`--diff`、`--synth-only`、`destroy` 都要给；`--bootstrap` 不需要）：

| 取值 | 含义 |
|---|---|
| `default` | 用账户的默认 VPC |
| `new` | 本 stack 新建一套（2 个可用区，不建 NAT 网关） |
| `vpc-<id>` | 复用现有的某个 VPC。worker 运行在该 VPC 的公有子网；该 VPC 没有公有子网时 worker 运行在私有子网，没有出网路径，此时须自备 NAT 网关或 VPC 端点，否则 worker 连不上模型与浏览器服务 |

生效的取值记录在后端，每次部署前比对，结果分四种：取值一致则放行；**不一致**则以退出码 2 结束并打印两个取值，确认要换就带 `--allow-vpc-change` 放行一次；**后端没有这条记录而 stack 已存在**（早于取值记录机制的环境）则以退出码 2 结束，先用 `gherkai deploy --diff --vpc <取值>` 核对变更集，再带 `--allow-vpc-change` 放行一次登记；stack 不存在（真首次部署）则放行。

`--vpc` 没有默认值、且每次部署都与后端记录比对，原因是 VPC 的选择不记录在 stack 状态里：若 `--vpc` 有默认值，第二次部署漏给时会静默改用默认取值；显式给值也可能给错。取值一旦与上次生效的取值不同，变更集里就可能出现新建 VPC、删除本 stack 所建的 VPC、替换 worker 安全组这类高风险变更。`--diff` 自身不做比对，它是用来核对变更集的手段。变更集里出现 VPC 级资源时，先确认取值再继续。

## deploy 与 destroy 的选项

| 选项 | 作用 |
|---|---|
| `--prefix P` | 资源名前缀（默认 `gherkai-`，也可用 `AWS_RESOURCE_PREFIX`），只许小写字母、数字与连字符，至多 47 个字符：后端要建的 IAM 角色 `<prefix>timeout-scheduler` 由前缀加固定后缀组成，AWS 规定 IAM 角色名不能超过 64 个字符。不合这条规则时，`deploy`（含 `--diff` 与 `--synth-only`）、`destroy`、`deploy push-worker`、`deploy list-workers` 与 `deploy delete-worker` 在开始时以退出码 2 结束，不发出任何 AWS 请求，说明点名这个前缀取自 `--prefix`、环境变量 `AWS_RESOURCE_PREFIX` 还是缺省值；`--bootstrap` 不用前缀。**须与 `submit` 等云端命令的 `--prefix` 一致**，包括 `gherkai.toml` 里 `[cloud]` 节的 `prefix`：建出来的资源名就是提交侧推导的默认名，不一致时提交前检查会报错并点名前缀。部署命令不读 `gherkai.toml`，项目在配置文件里指定了前缀时，部署时要用 `--prefix` 或 `AWS_RESOURCE_PREFIX` 给出同一值 |
| `--vpc` 取值 | 见上「VPC 的三种取值」，必给 |
| `--allow-vpc-change` | 放行一次 VPC 取值变更或首次登记（仅 `deploy`） |
| `--require-approval {never,any-change,broadening}` | 透传 CDK 的 IAM 变更审批级别（仅 `deploy`；不给则用 CDK 自己的默认值） |
| `--refresh-context` | 丢弃本机缓存的环境查询结果重新查询；默认复用缓存 |
| `--stop-timeout N` | worker 容器从收到停止信号到被强制终止的宽限秒数（默认 120）。Fargate 的上限是 120 秒，更大的值在生成部署模板时即报错，stack 不会被改动，但 Device Farm 项目可能已经建立（部署命令在生成模板之前找回或新建 `<prefix>devices` 项目），destroy 时保留，见[拆除与清理](#拆除与清理)。云端运行时的停止宽限由这个值决定；`--grace` 只有 `run` 有，只对本机运行有效，写在 `gherkai.toml` 里的 `grace` 在 `submit --backend cloud` 下只提示一句、不生效 |
| `--container-engine 名` | 用哪个容器引擎（默认 `docker`，也可用 `GHERKAI_CONTAINER_ENGINE`）；当前只支持 `docker`，别的名字以退出码 2 结束、不静默回落 |
| `--provider NAME` | 用哪个部署 provider；装了一个时不必给 |
| `--region R` / `--profile P` | 与 `run` / `submit` 同名同义 |
| `--yes` | 不再询问确认（仅 `destroy`）；非交互终端与脚本里必须给 |

`destroy` 收下 `--prefix`、`--vpc`、`--refresh-context`、`--stop-timeout`、`--region`、`--profile`、`--provider` 与 `--yes`。`--allow-vpc-change`、`--require-approval`、`--container-engine` 只属 `deploy`，给了 `destroy` 会被拒并以退出码 2 结束。

## worker 镜像 variant

| 概念 | 是什么 | 谁写 |
|---|---|---|
| **基础镜像** | `ghcr.io/zhiyanliu/gherkai-worker-<engine>:<版本>`，linux/amd64，不含任何使用方内容 | 官方发布 |
| **variant** | 一套具名的确定性 step 集构建成的定制镜像，推送到 ECR 时以 variant 名作 tag（不带版本），对应一个任务定义 revision（镜像按 digest 引用） | 你的 `push-worker` |
| **默认指针** | 提交时不给 `--worker-variant` 时用哪个 variant（一个部署一个） | `gherkai deploy` 初始化为 `base`；`push-worker --set-default` 改指 |

云端运行哪套确定性 step 由镜像决定，不由提交侧的 `--steps-dir` 决定。怎么写这些 step 见 [`writing-deterministic-steps.md`](./writing-deterministic-steps.md)。

镜像构建不由 gherkai 负责，三行即可。FROM 行写后端记下的发行版本（`gherkai doctor --backend cloud --prefix <前缀>` 的 `backend.data_versions` 一行与 `gherkai deploy list-workers` 的表头都显示它）：推送要求镜像的 worker 协议版本与后端的相同，这个版本的基础镜像的 worker 协议版本通常与后端的相同，`push-worker` 在推送之前核对。worker 协议版本与能力两个镜像标注经 FROM 从基础镜像继承，不要在自定义层改写它们。

```dockerfile
FROM ghcr.io/zhiyanliu/gherkai-worker-novaact:<后端记下的发行版本>
COPY steps/ /app/steps
ENV GHERKAI_STEPS_DIR=/app/steps
```

**构建时必须带 `--platform linux/amd64`**：`docker build --platform linux/amd64 -t acme-novaact:login .`。云端 worker 任务固定 X86_64，在 arm 机器上漏掉这个参数会构建出 arm64 镜像，容器要到启动期才报 `exec format error`。`push-worker` 在推送前校验架构，不匹配即以退出码 2 结束。

```bash
# 推一个本地镜像，注册为某引擎的一个 variant（一次一个引擎，两个引擎分两次执行）
gherkai deploy push-worker acme-novaact:login --engine novaact --variant login --prefix gherkai-
gherkai deploy push-worker acme-midscene:login --engine midscene --variant login
# 顺带把默认指针指过去（该 variant 在另一个引擎还没有时只警告、不阻止）
gherkai deploy push-worker acme-novaact:common --engine novaact --variant common --set-default
gherkai deploy list-workers                    # 各引擎有哪些 variant 及其 worker 协议版本、默认是谁、哪些 revision 待清理；加 --json 输出机读格式
gherkai submit features/login.feature --backend cloud --worker-variant login   # 提交时选 variant，缺省用默认指针
```

- **重推同名 variant 直接放行**，只打印一行原 digest 到新 digest 的变化，这一行以 `<引擎>/<variant>：` 开头。正在运行的 run 手里的 revision 按 digest 指着旧镜像层，不受影响。
- **variant 不随发行版本隔离**：variant 名与 tag 都不带版本，升级之后已有的 variant 照常参与解析；能不能用于提交只看它的镜像的 worker 协议版本是否与后端相同（`list-workers` 的「worker 协议版本」一列，与后端不同时注明「（与后端不同）」），见下「版本与升级」。升级不重置默认指针。
- **退休的旧 revision 顺带回收**：`push-worker` 与 `deploy` 末尾各回收一次，退休满 1 小时且没有未结束的 run 引用才真删，否则留到下一次。滞留不影响使用，`list-workers` 看得到。`delete-worker` 尚未提供（执行会以退出码 2 结束并说明），不再需要的 variant 的 ECR 镜像与重推留下的旧镜像层目前请按需自行清理。

## 部署输出怎么读

CDK 成功完成资源部署之后，命令继续执行 worker 镜像的三步，最后清理一次旧 revision。输出依次如下：

1. `== 基础镜像同步 novaact：ghcr.io/zhiyanliu/gherkai-worker-novaact:<版本> ==` —— 把执行这次部署的 gherkai 发行版本的官方基础镜像拉下来，推成你 ECR 里 tag 为 `base` 的镜像（variant `base`）。两个引擎各一段。
2. ``已保留默认 worker 镜像 variant `common`（部署不改动已有的默认设置）`` —— 默认指针已存在，部署不动它，它记录的是团队的选择。首次部署这里是 ``默认 worker 镜像 variant 初始化为 `base`（官方基础镜像，未定制）``。
3. `<engine>/<variant> 的 worker 运行配置已按本次部署更新为 <family>:<n>（旧配置 <family>:<m> 已标记待清理）` —— 本次部署改了任务定义模板（如 `--stop-timeout`），已有 variant 按记录的镜像重新派生一份 revision；未能确认旧配置仍可用（例如它已注销或已删除）时不带括号里这一句。模板没变、且各 variant 的 revision 仍可用时，这里是 `各 variant 的 worker 运行配置已是最新，无需更新`；模板没变而未能确认某个 variant 的 revision 仍可用时，这一行说明它已按记录的镜像重新注册。
4. `清理：回收 N 个 revision（…）` —— 顺带回收了已退休且无人引用的旧 revision，没有可回收的就不打印。

部署命令的标准输出只放做成的结果，过程与诊断写到标准错误：各步的标题（如上面第 1 项）、容器引擎拉取与推送镜像的进度、警告、失败的说明与给你的下一步提示都在标准错误，上面第 2 到 4 项与推送、登记的结果在标准输出。`push-worker` 同样：推送与登记的结果、默认指针的改写、清理回收与末尾以 `✓` 开头的那一块在标准输出，`提交时用 --worker-variant <variant>` 那一句、警告与失败的说明在标准错误。`list-workers` 失败时的说明不论带不带 `--json` 都在标准错误。CDK 自己的输出不在这条规则之内，照 CDK 自己的规则原样输出。

## 版本与升级

每次部署时，后端在 SSM 参数 `/<prefix>backend/data-versions` 里记下三项**数据版本**：run 记录格式版本、worker 协议版本与云端后端接口版本；另在 `/<prefix>backend/version` 记下执行这次部署的 gherkai 发行版本。能不能一起使用只看数据版本：两边的值相等才一起工作，不比大小，也不看哪一边的发行版本更新；发行版本只出现在说明里，不参与判断。

| 命令 | 比什么 | 不一致时 |
|---|---|---|
| 云端各命令：`submit`、`status`（含 `--wait`）、`explain`、`list-runs`、`settle-runs`、`deploy push-worker`、`deploy list-workers` | 开头比本机与后端的云端后端接口版本 | 在读写任何 run 之前以退出码 2 结束；读不到或读不懂后端记下的数据版本时同样如此 |
| `submit --backend cloud` | 另比本机与后端的 run 记录格式版本与 worker 协议版本，再比所选 variant 在用到的每个引擎上的镜像的 worker 协议版本与后端的 | 在写下任何记录之前以退出码 2 结束 |
| `deploy push-worker` | 另比本机与后端的 worker 协议版本，推送之前再比镜像的 worker 协议版本与本机的 | 不推送、不登记，以退出码 2 结束 |
| `status`、`explain`、`settle-runs`、`list-runs` 对其中的一个 run | 这个 run 记下的 run 记录格式版本与本机的，不看后端现在的值 | `status` 与 `explain` 以退出码 2 结束，`settle-runs` 跳过它，`list-runs` 照常列出并标出它的记录格式（见 [`running-and-results.md`](./running-and-results.md)「命令」一节末尾） |
| `gherkai doctor --backend cloud --prefix <前缀>` | `backend.data_versions` 一行比三项 | 这一行必修失败，其后的云端各行标为未查 |
| `deploy`、`deploy --diff` | 本次部署的三项与后端记下的 | 见下「部署时的数据版本检查」 |

命令因数据版本不一致而结束时，说明写出是哪一项、两边各是什么值与两边的发行版本，末尾是「数据版本相同的两方才能一起使用。」；`doctor` 的 `backend.data_versions` 一行与 `deploy` 的数据版本表同样写出两边的值，不带这一句。例如云端后端接口版本不同时：

```
本机 gherkai 1.6.0 与这个云端后端（前缀 gherkai-，区域 us-east-1）的云端后端接口版本不同：本机 2，后端记下的是 1（后端记下的发行版本：1.5.0）。没有读写这个后端的任何 run 记录。数据版本相同的两方才能一起使用。
```

要与这个后端一起使用，装上说明括号里后端记下的那个发行版本，即得到与后端相同的数据版本；只想执行一条命令、不改动本机安装时，用 `uvx --from 'gherkai==<后端记下的发行版本>' gherkai <命令> …`（部署命令用 `'gherkai[deploy-aws]==<版本>'`）。括号里写的是「后端没有记下发行版本」或「未知」时，向部署方确认这套后端是用哪个版本部署的；写的是「未能读取后端记下的发行版本：…」时，先按冒号之后的原错误核对凭证、权限与网络，再执行一次，仍读不到就向部署方确认。要让后端换上本机的数据版本，由部署方按下面的次序部署。各条说明对应的处置见[排错](./troubleshooting.md)「云端后端」一节。

云端后台读到不能执行的提交记录时不执行它，把这个 run 与其中还没结束的 job 都记为 `error`，原因显示在 `status` 的 `message` 行里，这样的 run 没有报告。原因有四种：这个 run 的 run 记录格式版本与后端的不同、它记下的 worker 协议版本与后端的不同、提交记录不完整或形态不对、提交记录没有记下 worker 镜像；前两种用与后端数据版本相同的 gherkai 重新提交，后两种直接重新提交。

### 部署时的数据版本检查

`gherkai deploy` 在调用 cdk 之前读后端记下的数据版本，与本次要部署的三项比（这个前缀下还没有部署过后端时不检查）。三项都相同时照常部署、不输出；有不同时输出两边的值，并在后端读得出值、云端后端接口版本不变时数后端里未结束的 run：

```
后端记下的数据版本与本次的不同（后端记下的发行版本：1.5.0，本次是 gherkai 1.6.0）：
╭──────────────────┬──────┬──────╮
│ 数据版本         │ 后端 │ 本次 │
├──────────────────┼──────┼──────┤
│ run 记录格式版本 │ 2    │ 3    │
│ worker 协议版本  │ 2    │ 2    │
│ 云端后端接口版本 │ 1    │ 1    │
╰──────────────────┴──────┴──────╯
后端里读到 3 个未结束的 run。
本次没有改动账户。要继续部署，带 --allow-data-version-change 再执行。
```

- 读到 0 个未结束的 run 时照常部署。读到的多于 0 个，或无法确认有几个时，以退出码 2 结束、不改动账户，末尾是上面最后一句；确认要继续，带 `--allow-data-version-change` 再执行一次。无法确认的情形是：后端没有记下数据版本（表头写「后端与本次的数据版本」，表中写「未记下」）、记下的内容读不懂（写「读不懂」，随后一句引出原值的开头）、云端后端接口版本也要变，以及运行状态表或它的 run 清单索引不在、索引正在删除。
- 计数读的是 run 清单索引，它的更新略有延迟：读到 0 个时，检查之前刚提交的 run 可能还没有被数到。
- 读后端记下的数据版本失败（凭证、权限、网络）、数未结束的 run 失败（含 run 清单索引正在建立）时，以退出码 2 结束、不改动账户，带 `--allow-data-version-change` 也一样。
- worker 协议版本要变（含后端没有记下或读不懂数据版本）、而本次会同步基础镜像时，调用 cdk 之前另确认容器引擎可用、两个引擎的基础镜像拉得到并且镜像标注合约定；确认不了时以退出码 2 结束、不改动账户，带 `--allow-data-version-change` 也一样。
- `deploy --diff` 做同样的读取与计数，把同样的表与读到的个数作为信息输出，不拦，不需要 `--allow-data-version-change`。
- cdk 完成之后、同步基础镜像之前，`deploy` 再读一次数据版本；与本次的不同时（多为另一位部署方在这期间部署了别的版本），stack 已经生效，后面几步都不做，以退出码 1 结束，说明以「本次部署的 stack 已生效」开头。这时先与另一位部署方确认后端该用哪个版本，再决定是否重新部署。

部署之后，后端遇到 run 记录格式版本或 worker 协议版本与它不同、还没有结束的 run 时不再执行它，把它记为 `error`（其中已经做完的 job 也可能记为 `error` 或没有结果，要结果的重新提交）；数据版本与后端不同的 gherkai 不能再向它提交，云端后端接口版本不同的执行云端命令时即结束；镜像的 worker 协议版本与后端不同的 variant 不能用于提交。run 记录格式版本与云端后端接口版本在同一次升级里都变时，升级之前建的 run 任何版本的 gherkai 都看不了细节、也处置不了。

### 升级次序

- **数据版本没有变的升级**：团队成员何时、按什么次序升级都可以，不要求与后端是同一个发行版本。部署方升级本机之后照常执行 `gherkai deploy --vpc <与上次相同的取值> --prefix <同前缀>`：同步新版本的基础镜像，按新模板为已有的 variant 重新派生。
- **有数据版本要变的升级**（该版本的 [CHANGELOG](../../CHANGELOG.md) 在升级须知里写明）：
  1. 部署之前通知团队暂停提交，等在途的 run 结束（`gherkai list-runs --backend cloud --prefix <前缀> --status pending --status running` 查看）。
  2. 部署方升级本机 gherkai（`uv tool upgrade gherkai`，安装时带的 extra 沿用），再执行 `gherkai deploy --vpc <与上次相同的取值> --prefix <同前缀>`；仍读到未结束的 run 时，按上面的检查决定是否带 `--allow-data-version-change`。不想改动本机安装的部署方可以用 `uvx --from 'gherkai[deploy-aws]==X.Y.Z' gherkai deploy …` 部署。
  3. 团队成员升级本机 gherkai，之后再提交。worker 协议版本变了的升级里，有自定义 variant 的，由测试开发用新版本的基础镜像重新构建，交部署方用新版本的 `gherkai deploy push-worker` 推送：推送要求本机、镜像与后端三方的 worker 协议版本相同，所以要等第 2 步完成才推得进。

  部署方升级本机之后、第 2 步完成之前，部署方本机向这套后端提交会以退出码 2 结束；第 2 步完成之后，还没有升级的成员同样如此，升级之后恢复。云端后端接口版本也变了的升级里，这两段时间里各云端命令都以退出码 2 结束。
- 一套后端一次只由一位部署方部署。降级部署按同一条规则检查。
- 1.4 的命令行工具、worker、后端或记录与 1.5 混用不受支持、不作保证；从 1.4 升级时，命令行工具、worker 与后端一起换成 1.5，做法见 1.5 的 [CHANGELOG](../../CHANGELOG.md) 升级须知。

## 团队成员需要的最小云端权限

云端后端只有后台运行一种执行方式，团队成员用它提交与查看 run 需要的权限只有一级，下面先列这一级，再列 `status --wait` 与 `settle-runs`、`explain`、`list-runs` 与 `doctor` 各自另需的几项。执行方式与执行后端三种组合的对照见 [`running-and-results.md`](./running-and-results.md)。

- **`submit` + `status`**：运行记录表读写、提交前对两张表、集群、任务定义与后端 Lambda 的只读检查、读 `/<prefix>backend/*` 参数、产物桶 `definitions/` 前缀上的 `s3:PutObject`（资源 `arn:aws:s3:::<prefix>artifacts/definitions/*`，每次提交都写这个 run 的 job 列表，缺它时提交以退出码 2 结束、说明点名产物桶），以及 variant 解析要的只读 `ecr:DescribeImages`、`ecs:DescribeTaskDefinition` 与 `ecs:ListTaskDefinitions`；后两项只能授在全部资源（`"Resource": "*"`）上，可用 `aws:RequestedRegion` 条件限定到后端所在的区域。`ecs:ListTaskDefinitions` 只在读取任务定义返回 `ClientException`、需要核对它是否仍可用时用到。提交前的检查不包括产物桶：桶名与表名由同一个前缀推出，而检查桶是否存在要用桶的列举权限 `s3:ListBucket`，团队成员因此不需要这一项。**不需要任何 ECS 写权限**，worker 任务由后端的 Lambda 拉起。

云端命令开头先读这个前缀下的后端参数（`/<prefix>backend/*`），读不到时先核对 `--prefix` 与 region 是否与部署这套后端时一致、所用的 profile 是否指向部署这套后端的账号，再核对这项读权限。云端的 `--report-dir` 是产物桶内的键前缀，不能等于 `definitions` 或 `apps`、也不能落在它们之下（这两个前缀存放提交记录与安装包，各有专门的权限），否则 `submit`、`status`、`explain`、`settle-runs` 与 `doctor` 在读任何云端资源之前即以退出码 2 结束。

用 `gherkai status --wait` 等待云端的 run、或用 `gherkai settle-runs --backend cloud` 时，这两条命令会把已过允许运行的时间之后再过 5 分钟仍没有结束的 run 记为已结束，另需：产物桶 `definitions/` 前缀上的 `s3:GetObject`（资源 `arn:aws:s3:::<prefix>artifacts/definitions/*`：读这个 run 的 job 列表，每次判断都要，缺它时对还没结束的 run 以退出码 2 结束、不改动它，已结束的 run 照常显示或跳过）；两个推进 Lambda（`<prefix>kicker`、`<prefix>reconciler`）上的 `lambda:GetFunction`（读它们的报告前缀、与 `--report-dir` 比对）；运行记录表上的条件写已含在上面的读写里。生成报告另需报告前缀（默认 `reports/`）下对象的 `s3:GetObject` 与 `s3:PutObject`，缺这两项时 run 照样被记为已结束，只是没有报告，说明写出原因。不给 run_id 的 `settle-runs` 另需下面 `list-runs` 的两项。这两条命令都不需要 `lambda:InvokeFunction`（它们不推进 run），也不需要桶的列举权限 `s3:ListBucket`：没有列举权限时，取一个不存在的对象得到的是拒绝访问，说明里照实写出。

提交带设备目标或 `@app` 的 scope 时，另需读 `/<prefix>backend/device-farm-project` 参数（已含在上面的参数读权限里），以及产物桶 `apps/` 前缀的读、写、分段上传中止与打标签，和该前缀的列举。

用 `explain` 读证据时另需：产物桶 `definitions/` 前缀上的 `s3:GetObject`（资源 `arn:aws:s3:::<prefix>artifacts/definitions/*`：读这个 run 的 job 列表，`explain` 以它列出每个 job 的用例与步，每次都要；缺它时以退出码 2 结束、不显示半份结果）；报告前缀（默认 `reports/`）下对象的 `s3:GetObject`（读判定明细与证据）；对被中止的 job 补取已执行 step 的记录、对执行中被结束的 job 取会话与设备占用时长时需要 events 表（`<prefix>events`）的 `dynamodb:Query`（上面这一级不含，要另加），缺它时 `explain` 照常输出，这次查看里要补取的每个 job 下都说明没能补取的原因，其中要取会话的设备 job 的设备占用时长显示为未知（null）。events 表的记录只保留 7 天、按写入时刻逐条过期：job 开始执行超过 7 天之后，`explain` 不再为它查询 events 表、不从中补取，同样在那个 job 下说明原因；判定明细与证据不受这个期限影响。这几项都按对象的键读取，不需要桶的列举权限 `s3:ListBucket`。它开头读后端参数（`/<prefix>backend/*`）与读运行记录表所用的权限已含在上面这一级里。

用 `gherkai list-runs --backend cloud` 列出 run 时，另需运行记录表索引上的 `dynamodb:Query`，资源要写成索引 ARN `arn:aws:dynamodb:<区域>:<账号>:table/<prefix>runs/index/status_group-run_id-index`（表 ARN 上的 `Query` 授权覆盖不到索引），以及表 ARN 上的 `dynamodb:BatchGetItem`（按 run_id 读回运行状态）；它读表结构用的 `dynamodb:DescribeTable` 与读后端记下的数据版本用的参数读权限已含在上面这一级里。`list-runs` 只读、不需要任何写权限，不用这个命令的成员可以不给这两项。

用 `gherkai doctor --backend cloud --prefix <前缀>` 自检设备支持时，另需 us-west-2 上的 `devicefarm:ListRemoteAccessSessions`，资源为部署建立的 Device Farm 项目 ARN（即 `/<prefix>backend/device-farm-project` 参数的值），用来列出项目里还没结束的远程访问会话；缺这一项时 doctor 的 `backend.devices.sessions` 行只说明缺什么、不影响退出码，不测设备的团队可以不给。停止会话需要的 `devicefarm:StopRemoteAccessSession` 不在上面这一级里，请有这项权限的人执行。

## 拆除与清理

```bash
gherkai destroy --vpc default --prefix gherkai-          # 交互终端下会再问一次确认
gherkai destroy --vpc default --prefix gherkai- --yes    # 脚本或非交互终端
```

集群、日志组、stack 建的那份任务定义模板、定时触发所在的 schedule group（连同其中还没有到点的触发）、以及 SSM 里记下的数据版本、发行版本与 VPC 取值随 stack 销毁，不用管。`push-worker` 与 `deploy` 派生的各 variant 任务定义 revision 不由 stack 管理，destroy 之后留在账户里，不产生费用，可以不清理。**数据类资源不随 destroy 删除**，这是为了防误删。下面这些需要手动清理（把 `gherkai-` 换成你的前缀）：

```bash
aws dynamodb delete-table --table-name gherkai-runs
aws dynamodb delete-table --table-name gherkai-events
aws s3 rb s3://gherkai-artifacts --force                                    # 桶非空需要 --force
aws ecr delete-repository --repository-name gherkai-novaact-worker --force
aws ecr delete-repository --repository-name gherkai-midscene-worker --force
```

不清理的话，用同一前缀重新部署会因资源已存在而冲突。

拆除之前先让执行中的 run 结束：定时触发随 schedule group 一并删除，后端的 Lambda 也不在了，拆除之后仍未结束的 run 不会再被结束，重新部署也不会接着处理它们（保留下来的运行记录表里它们一直是未结束，随上面删表一并删去）。

worker 镜像映射与默认 variant 指针这两族 SSM 参数也不随 destroy 删除：同前缀重建后它们还记着上一套环境里的 variant。ECR 仓库还在的话，重新 `gherkai deploy` 会把这些 variant 按原镜像重新登记、照样可用；ECR 仓库也删了的话，这些 variant 变成有记录、没镜像，提交时以退出码 2 结束并提示找不到镜像，重推同名 variant 即恢复。想彻底清空，用 `aws ssm get-parameters-by-path --path /gherkai-backend/worker-variant --recursive --query 'Parameters[].Name' --output text` 列出后逐条 `aws ssm delete-parameter --name …`，再删 `/gherkai-backend/worker-default`。

部署时建立的 Device Farm 项目 `gherkai-devices` 也不随 destroy 删除：它由 `gherkai deploy` 在部署 stack 之前建立、不属于 stack，项目连同其中的远程访问会话记录与录像一起保留（会话录像与日志由 AWS 保留 400 天，到期自动删除，见 [Device Farm 的数据保留](https://docs.aws.amazon.com/devicefarm/latest/developerguide/data-protection.html)），SSM 里记着项目 ARN 的 `/gherkai-backend/device-farm-project` 参数则随 stack 删除。项目留着时，同一前缀重新部署会按名称找回并沿用它，不会冲突。不再需要时手动删除：

```bash
aws devicefarm list-projects --region us-west-2 --query "projects[?name=='gherkai-devices'].arn" --output text   # 查出项目 ARN
aws devicefarm delete-project --region us-west-2 --arn <项目 ARN>
```

Device Farm 只在 us-west-2 提供，这两条命令的区域与后端所在区域无关。删除项目会一并删掉其中的会话记录与录像，之前 run 报告里指向这些会话的控制台链接随之失效。

## 费用

后端闲置时的成本接近零：不建 NAT 网关，两张表按请求计费，S3 与日志按量。ECR 镜像存储按量计费：仓库不设自动过期，重推同名 variant 会留下旧镜像层，需要时按上面 worker 镜像一节的说明自行清理。费用主要产生在执行 run 时：Fargate 任务按运行时长计费（run 结束时仍在执行的 worker 任务由后端停掉，刚启动、还列不出来的可能要等之后的推进才被停下；worker 发出一条不合要求的事件时，后端尽力停掉这个 job 仍在执行的 worker 任务，见[排错](./troubleshooting.md)「引擎与判定」），另有 AI step 调用模型的费用、云端浏览器会话的费用，以及设备目标的 Device Farm 远程访问会话费用（按设备分钟计费）；每个 run 的两次定时触发与它们调用后端 Lambda 按次计费，量很小。量级见 [`running-and-results.md`](./running-and-results.md)，实际数字以你账户的 AWS 账单为准。

## 退出码与常见错误

- `0`：成功。
- `2`：前置或校验失败，都可由你修正。缺 Node、找不到 cdk、容器引擎名无法识别、前缀不合取值规则（见上「deploy 与 destroy 的选项」的 `--prefix` 一行）、数据版本检查没有放行（见上「部署时的数据版本检查」）、读不到后端里的 Device Farm 项目记录（凭证或 region 不可用、缺 `ssm:GetParameter`、网络、限流）、记录不是合法的项目 ARN（被手工改过），都在改动账户之前拦下；`--diff` 核对后端记录的项目时遇到限流、网络或服务端故障，同样以 `2` 结束、不输出变更集，稍后重试即可。例外：`push-worker` 推送途中的 AWS 调用失败也以 `2` 结束，但这时镜像与 revision 可能已写入账户。
- `1`：账户可能已被改动，来源有三种：
  - CDK 自身失败：CDK 的退出码原样透传（多为 `1`），原因看上方 cdk 输出；
  - CDK 已成功、随后的 worker 镜像步骤失败：带同一组选项重新运行 `gherkai deploy` 幂等收敛；cdk 之后读到的数据版本与本次的不同时例外，见上「部署时的数据版本检查」末条；
  - 部署 stack 之前找回或建立 Device Farm 项目时遇到权限以外的错误（限流、网络、服务端故障）：这时 stack 没有改动，项目可能已经建立，重新运行 `gherkai deploy` 会按名称找回它、不会重复建立。

  `gherkai destroy` 没有 worker 镜像步骤，它的 `1` 只会来自 CDK。
- 其余退出码：cdk 命令自己的返回值，原样透传。

| 现象 | 处置 |
|---|---|
| 找不到 node | 装 Node ≥ 22 后重新运行 |
| 找不到 cdk 也找不到 npx | 装 Node ≥ 22（自带 npx），或 `npm i -g aws-cdk`，之后重新运行 |
| 缺 `--vpc` | 补上三个取值之一。环境已存在时提示里会给出上次部署用的那个取值 |
| `--vpc` 取值不合法 | 只能是 `default`、`new`、`vpc-<id>` 三种形态 |
| VPC 取值与后端记录不符，或后端没有取值记录 | 先 `gherkai deploy --diff`（带同一组选项）核对变更集，确认无误再带 `--allow-vpc-change` 放行一次 |
| cdk deploy 失败且报错提到 bootstrap | 先 `gherkai deploy --bootstrap`（同 `--profile` / `--region`） |
| 找不到容器引擎或连不上其守护进程 | 装好 docker 并让守护进程运行。stack 仍会照常部署，随后的基础镜像同步以退出码 1 结束，带同一组选项重新运行 `gherkai deploy` 幂等收敛 |
| `push-worker` 说架构不对 | 带 `--platform linux/amd64` 重新构建 |
| `deploy` 以退出码 2 结束，提示 Device Farm 里有多个名为 `<prefix>devices` 的项目 | 部署不替你选用其中哪一个，消息里列出了命中的全部项目 ARN，本次没有改动后端。用消息里给出的删除命令 `aws devicefarm delete-project --region us-west-2 --arn <项目 ARN>` 删掉多余的、只留一个（部署命令解析出了 profile 时，即给了 `--profile` 或设了环境变量 `AWS_PROFILE`，命令里带同一个 `--profile`；删除会一并删掉其中的会话记录与录像），再重新运行 `gherkai deploy` |
| `deploy` 或 `deploy --diff` 警告当前凭证没有 Device Farm 权限 | 命令照常完成：之前的部署记录过项目就沿用它，设备支持保持不变（`--diff` 按记录的项目计算变更集，项目若恰好已被手动删除，变更集会与下一次部署不同）；记录的项目已被手动删除而又无法找回或新建时，本次按未启用设备支持部署、撤掉设备授权；没有记录就跳过设备支持。后两种情形下带设备目标的云端 run 在提交时以退出码 2 结束并提示「部署未启用设备支持」。要启用，给部署用的凭证加上 us-west-2 的 `devicefarm:ListProjects`、`GetProject` 与 `CreateProject`（见[前置要求](#前置要求)），再重新运行 `gherkai deploy`；不测设备的团队可以忽略这条警告 |

提交侧遇到的症状（本机与后端的数据版本不同、读不到后端记下的数据版本、variant 解析不到、后端没有默认 variant 指针、云端 job 判 `error`）以及更多按症状分类的处置见 [`troubleshooting.md`](./troubleshooting.md)。`gherkai deploy --help` 与 `gherkai deploy push-worker --help` 列出全部选项。

# 云端后端：分工、交付清单、variant 镜像与升级

本文给 agent 在云端后端要知道的事。资源清单、费用、VPC 三种取值的细节与权限清单以用户指南的云端后端页为准：
https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md 。

## 1 分工

| 谁 | 做什么 | agent 的角色 |
|---|---|---|
| 部署方 | `gherkai deploy` 建 / 改后端，`gherkai deploy push-worker` 推送并注册 worker 镜像，`gherkai destroy` 拆，管 IAM 与网络 | `deploy` / `destroy` **不自己运行**：用 `doctor --backend cloud --prefix P` 判缺什么，把命令与前置清单交给人；`push-worker` 不改 IAM，可以运行 |
| 测试开发 | 写确定性 step，构建定制 worker 镜像，交部署方推送；一人兼任两个角色时自己用 `push-worker` 推送 | 可以运行 |
| QA / CI | 依次执行 `submit --backend cloud`、`status --wait`、`explain` | 直接运行 |

## 2 交给部署方的清单

前置：`uv tool install 'gherkai[deploy-aws]'`；Node ≥ 22 在 PATH；容器引擎 docker 可用（要拉官方 worker 基础镜像并推进 ECR）；凭证有云端写权限（CloudFormation、DynamoDB、S3、ECS、ECR、Lambda、EventBridge、VPC、日志组、IAM 建角色与 PassRole、SSM 读写 `/<prefix>backend/*`、Device Farm 在 us-west-2 的 `ListProjects` / `GetProject` / `CreateProject`（找到已有的设备项目或新建一个）、`sts:GetCallerIdentity`）；region 已定。缺 Device Farm 这三项时部署照常完成并给出警告：后端已记录项目时沿用记录；没有记录，或记录的项目已被删除且无法找回或新建时，这套后端不启用设备支持，带设备目标的云端 run 提交时以退出码 2 结束。

```bash
gherkai deploy --bootstrap                                  # 每个 account+region 首次一次
gherkai deploy --diff --vpc default --prefix gherkai-       # 先看变更集（尤其网络 / IAM），每次 deploy 前
gherkai deploy --vpc default --prefix gherkai-              # 真部署 / 更新，幂等
gherkai deploy --synth-only ./out --vpc default             # 只导模板给自己的审批流水线，不碰账户
gherkai destroy --vpc default --prefix gherkai- --yes       # 拆栈；表 / 桶 / 镜像仓库与 Device Farm 项目保留
```

- `--vpc` **必给、无隐式默认**（只有 `--bootstrap` 不需要）：`default`（账户默认 VPC）/ `new`（新建，2 可用区、零 NAT）/ `vpc-<id>`。生效的取值记在后端，下次给错会以退出码 2 结束；确认要换网络时加 `--allow-vpc-change` 放行一次。
- `--prefix`（默认 `gherkai-`）是全部云资源的命名空间，只许小写字母、数字与连字符，至多 47 个字符，**必须与 `submit` / `status` / `list-runs` / `explain` 的 `--prefix` 一致**。换 prefix 就是换一套独立环境（`prod-` / `stage-`），闲置成本近零。
- 其它：`--require-approval never|any-change|broadening`（IAM 变更要不要人过目）、`--stop-timeout N`（worker 容器停止宽限秒；默认值与上限见 `--help`，上限是平台限制、更大的值在命令期就被拒；云端对应本机 `run --grace`）、`--container-engine 名`（默认 docker）、`--refresh-context`、`--region` / `--profile`。
- 退出码：0 成功；2 前置 / 校验失败（Node 缺失、前缀不合上面的取值规则（不发任何 AWS 请求；`--bootstrap` 不用前缀、不受影响）、VPC 取值不符、容器引擎名不认、`push-worker` 的镜像架构不符、缺镜像标注或 worker 协议版本不同；`deploy` 要改变后端记下的数据版本而后端里读到未结束的 run 或数不出、又没有带 `--allow-data-version-change`；读后端记下的数据版本或数未结束的 run 失败（含 run 清单索引正在建立），或 worker 协议版本要变、本次会同步基础镜像，而容器引擎不可用、基础镜像拉不到或标注不合约定（这几种带 `--allow-data-version-change` 也不放行）；读不到后端记录的 Device Farm 项目、记录不是合法的项目 ARN、Device Farm 里有不止一个名为 `<prefix>devices` 的项目，这几种都在动账户之前拦下；`--diff` 核对记录的项目时遇到限流、网络或服务端故障也以 2 结束、不输出变更集）；1 账户可能已被改动，三种来源——cdk 自身失败（它自己的退出码多为 1、原样透传，处置看 cdk 输出），cdk 已成功而 worker 镜像步骤失败（重新运行 `gherkai deploy` 幂等收敛；但说明以「本次部署的 stack 已生效」开头时不要重新运行：多半是另一位部署方在这期间部署了别的版本，重新运行会覆盖它，交人先与那位部署方确认后端该用哪个版本），或部署 stack 之前找回或建立 Device Farm 项目时遇到权限以外的错误（限流、网络、服务端故障；stack 没有改动、项目可能已建立，重新运行 `gherkai deploy` 会按名称找回、不会重复建立）；`destroy` 没有镜像步骤，它的 1 只来自 cdk；其余原样透传 cdk。

建出来的东西：DynamoDB 两张表（run 状态、事件）、S3 桶（判定结果、报告、引擎产物）、ECS 集群与每引擎一个 Fargate task 定义、每引擎一个 ECR 仓库、三个 Lambda 与调度规则（让 `submit` 的 run 在云上自我推进）、按 `--vpc` 取值的子网与安全组、每引擎最小权限角色、SSM 参数（三项数据版本、部署它的发行版本、VPC 取值、worker 镜像映射与默认指针、启用设备支持时的 Device Farm 项目 ARN）。stack 之外，deploy 还会在部署 stack 之前在 us-west-2 找回或新建 Device Farm 项目 `<prefix>devices`，供带设备目标的云端 run 建立远程访问会话；它不属于 stack，destroy 时保留（见第 6 节）。`submit --backend cloud` 提交的一个 run，并行 job 数为 min(提交时 `--max-concurrency`, 部署侧上限 20)：超过上限时 `submit` 打印一行提示、本 run 按上限并行。云端后端只有 `submit` 这一种执行方式，`run` 给 `--backend cloud` 以退出码 2 结束。

## 3 使用方一条线

```bash
gherkai doctor --backend cloud --prefix gherkai-                    # 只查云端，不列本机的引擎与 steps：凭证、数据版本、资源、variant 能否解析、设备支持
gherkai plan features/x.feature                                     # 本机用例预检；确定性标注只代表本机 steps
RUN_ID=$(gherkai submit features/x.feature --backend cloud --prefix gherkai-)   # 标准错误给出查进度的整条 status 命令
gherkai status "$RUN_ID" --backend cloud --prefix gherkai- --wait   # 退出码即判定；--region、--report-dir 等照 submit 给出的那条命令带上
gherkai explain "$RUN_ID" --backend cloud --prefix gherkai-         # 失败证据；截图是 S3 地址；--report-dir 同上
```

`status` / `explain` 读的是 `--backend cloud`、`--prefix` 连同 `--region` 与所用的 profile 选定的后端，带上 `submit` 所用的值；那里有后端而没有这个 run 时以退出码 2 结束、说未找到 run；那里没有部署后端时（`--prefix`、`--region` 与部署或提交时不同、profile 取到的是另一个账号的凭证，或还没有部署），这两条与 `submit`、`list-runs`、`settle-runs` 都在读 run 之前以退出码 2 结束、说读不到这个后端记下的数据版本，不说未找到 run（处置见 `references/setup-and-diagnosis.md` 第 7 节）。`--report-dir` 在 cloud 后端下是云端的报告前缀（默认 `reports`），不影响能否查到 run：`status` 据它给出报告的位置，`status --wait` 与 `explain` 据它读判定明细。`--region` / `--profile` 与本机命令同名同义。`submit` 等在说明里给出的整条 cloud 命令带着这次解析出的 `--prefix`、`--region` 与 `--report-dir`，解析出了 profile 就带 `--profile`（不论取自 `--profile`、环境变量 `AWS_PROFILE` 还是 `gherkai.toml`；只设了 `AWS_DEFAULT_PROFILE` 算没有给），照抄即可，`submit` 给出的 `status` 命令要判定时再加 `--wait`；值以连字符开头时写成 `--选项=值`（如 `--profile=-qa`）。三处都没有给 profile 时命令里不带它；这时 `submit` 说不确定 run 有没有建成、或提交在建 run 时被中断，命令之后另有一句提醒，照提醒做：在环境变量与这次提交时相同的终端里、同一个项目目录下执行，提交时给过 `--config` 的照样带上。查询时漏了 `--report-dir`、而后端的报告前缀与这次取到的（`gherkai.toml` 里的值，没有时为 `reports`）不同时：未结束的 run 上 `status --wait` 以退出码 2 结束，说 `--report-dir` 与云端后端所用的报告前缀不一致、给出后端的值；`status` 与已结束的 run 上的 `status --wait` 照常给出状态，报告位置却指在这次取到的前缀之下；有判定明细的 job，`explain` 以退出码 2 结束、说它的判定明细读不到、可能已被删除。这几种都先补上 `submit` 所用的 `--report-dir` 再查，别据此重新运行。云端的表名与桶名都由 `--prefix` 推出，没有单独给表或桶起名的选项。云端的 `--report-dir` 不能取 `definitions`、`apps` 或它们下面的前缀（产物桶里存放提交记录与安装包的位置）：`submit` / `status` / `explain` / `settle-runs` / `doctor` 遇到这样的值在读任何云端资源之前以退出码 2 结束，换回 `reports` 或与后端一致的别的前缀即可。`explain` 读这个 run 的整份提交记录，以其中的 job 定义列出每个 job（没有判定明细的 job 也列出，状态与说明取自运行记录），所以要产物桶 `definitions/` 前缀上的 `s3:GetObject`；缺它时以退出码 2 结束、说读不到这个 run 的 job 列表，缺了交人补。

没记下 run_id 时，`gherkai list-runs --backend cloud --prefix gherkai-` 列出这个后端里的 run（不读报告，不看 `--report-dir`）：只读，机器只需读权限，另要运行记录表索引上的 `dynamodb:Query` 与表上的 `dynamodb:BatchGetItem`，缺了交人补。它列出的是 `--prefix`、`--region` 与所用的 profile 选定的那个后端里的 run：那里有后端而清单为空时，提示行点名它查的前缀、region 与表名，多半是这几项与提交时不同，带上提交所用的值再列（提交时 profile 取自环境变量或 `gherkai.toml` 的，在同样的终端与项目目录下执行，或显式给出 `--profile`）；那里没有部署后端时不出清单，以退出码 2 结束、说读不到这个后端记下的数据版本（同上）。

## 4 variant 与 `push-worker`：本机 steps 怎么进云端

| 概念 | 是什么 | 谁写 |
|---|---|---|
| 基础镜像 | 官方镜像 `ghcr.io/zhiyanliu/gherkai-worker-<engine>:X.Y.Z`，零使用方内容 | 官方发布；`gherkai deploy` 把执行它的那个发行版本的基础镜像同步成 variant `base` |
| variant | 一套具名的确定性 step 集就是一个定制镜像，ECR 里的 tag 就是 variant 名（不带版本），对应一个 task 定义 revision（按 digest 引用） | 你的 `push-worker` |
| 默认指针 | 提交时不给 `--worker-variant` 用哪个（部署级一个） | `deploy` 初始化为 base；`push-worker --set-default` 改指 |

云端 worker 读不到本机 `steps/`，`--steps-dir` 在 `--backend cloud` 下只警告不生效。步骤要构建进镜像（构建不归 gherkai，三行 Dockerfile）：

```dockerfile
FROM ghcr.io/zhiyanliu/gherkai-worker-novaact:<后端记下的发行版本>   # doctor --backend cloud 与 deploy list-workers 显示它
COPY steps/ /app/steps
ENV GHERKAI_STEPS_DIR=/app/steps
```

```bash
docker build --platform linux/amd64 -t acme-novaact:login .        # 必须带 --platform，Fargate 是 X86_64
gherkai deploy push-worker acme-novaact:login --engine novaact --variant login --prefix gherkai-
gherkai deploy push-worker acme-midscene:login --engine midscene --variant login --prefix gherkai-   # 两引擎各推一次
gherkai deploy push-worker acme-novaact:common --engine novaact --variant common --set-default        # 同时改默认指针
gherkai deploy list-workers --prefix gherkai-                      # 看有哪些 variant、默认指针；--json 机读
gherkai submit features/x.feature --backend cloud --prefix gherkai- --worker-variant login
```

- arm Mac 上不带 `--platform linux/amd64` 会 build 出 arm64，容器启动期才报 exec format error；`push-worker` 在推之前查架构与两个镜像标注（worker 协议版本与能力，经 FROM 从基础镜像继承，自定义层不要改写它们），架构不符、缺标注，或 CLI、镜像与后端三方的 worker 协议版本不全相同，都以退出码 2 结束、不推送。架构不符就带上 `--platform linux/amd64` 重新构建；说镜像没有 worker 协议版本标注或能力标注、标注不合约定时，以 gherkai 的基础镜像为 FROM 重新构建，不在 Dockerfile 里手写或改写这两个标注；说能力标注写的引擎与这次推送给的不同时，改正 `--engine` 或换成那个引擎的镜像；协议版本不同的处置见 `references/setup-and-diagnosis.md` 第 6 节。
- 提交时 `--worker-variant` 被解析成本 run 各引擎的精确 revision 写进提交记录：一个 run 内镜像固定，别人重推同名 variant 不影响正在运行的 run。某引擎缺该 variant 即以退出码 2 结束、不回落默认；所选 variant 在某个用到的引擎上的镜像与后端的 worker 协议版本不同，同样以退出码 2 结束（每个引擎一句）。
- **测试开发到 QA / CI 的交接**：本机新写或改了确定性 step，`plan` 的标注会变，但云端不会，直到重新 build + `push-worker`。cloud 后端「改了 steps 不推镜像等于没改」，且没有任何显式失败提醒。
- `gherkai deploy delete-worker` 尚未提供（命令存在、会说明）。

## 5 版本与升级

部署时后端记下三项数据版本（云端后端接口版本、run 记录格式版本、worker 协议版本）与部署它的发行版本。云端命令开头拿 CLI 的云端后端接口版本与后端记下的比，云端 `submit` 另比 run 记录格式版本与 worker 协议版本；只比是否相等、不看哪一边更新，比不上即以退出码 2 结束、说明写两边的值（处置见 `references/setup-and-diagnosis.md` 第 6 节）；发行版本只写在说明里，不参与判断。升级按这一版的数据版本变不变分两种：

- **数据版本没变**：各成员何时升级 CLI、按什么次序都可以，不要求与后端同一发行版本。部署方照常执行 `gherkai deploy --vpc <同一取值> --prefix <同前缀>`：新模板、把这一版的基础镜像同步成 `base`、已有 variant 按新模板重派生；自定义 variant 不必重建。
- **数据版本要变**（该版的升级须知写明影响与做法）：数据版本与新后端不同的 CLI 不能再向它提交，接口版本变了时连查看与列出也不能；记录格式版本变了时，新的 CLI 看不了升级之前的 run 的细节。部署之前通知团队暂停提交。部署方的 `gherkai deploy` 读到后端里有未结束的 run、或无法确认有几个时，默认以退出码 2 结束、不改动账户，带 `--allow-data-version-change` 再执行才部署（`--diff` 列出两边的值与读到的个数）；要不要带它由部署方决定，你不替他加、也不自己运行。worker 协议版本变了时，自定义 variant 在部署之后用新的基础镜像重建、用新的 CLI `push-worker`（三方协议版本相同才推得进），在那之前选它的提交以退出码 2 结束，可以临时用 `--worker-variant base`。
- 与 1.4 的命令行工具、worker、后端或记录混用不受支持、不作保证：升级时命令行工具、worker 与后端一起换成 1.5。

部署方要用某个发行版本部署、又不想改动本机安装时，可用 `uvx --from 'gherkai[deploy-aws]==X.Y.Z' gherkai deploy …`。

## 6 多环境与清理

- 多环境靠 `--prefix`：`prod-` / `stage-` 各一套后端，互不影响；所有 cloud 命令带同一个 prefix。
- `gherkai destroy` 之后两张 DynamoDB 表、S3 桶、两个 ECR 仓库**保留、需手动删**（防误删数据）。不手动删则同 prefix 重新 deploy 会因资源已存在而冲突。worker 镜像映射与默认指针也不随 destroy 删，ECR 留着则重建后照样能用。部署时在 us-west-2 建立的 Device Farm 项目 `<prefix>devices` 不属于 stack，也随 destroy 保留（连同其中的远程访问会话记录与录像；记着项目 ARN 的 SSM 参数随 stack 删除）；它留着时同 prefix 重新 deploy 会按名称找回并沿用、不冲突；不再需要时手动删除（删除会一并删掉会话记录与录像，旧 run 报告里指向这些会话的控制台链接随之失效）。命令样例见用户指南云端后端页（https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md ）的「拆除与清理」节。

## 7 `--expose-local` 在 cloud 后端的例外

`submit --backend cloud --expose-local <原始 origin>` 时隧道由**本机**的守护进程持有，本机须保持开机联网到 run 终态，这是「提交后关机也会运行到结束」的唯一例外。守护进程读到 run 结束时关闭隧道、退出，读不到时最晚在这个 run 允许运行的时间过后 5 分钟退出；它退出（含本机关机）时隧道随之关闭，之后要访问被测应用的 job 以导航失败告终。

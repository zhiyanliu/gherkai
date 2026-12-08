# 配置：项目配置文件、环境变量与通用选项

gherkai 的项目配置文件、环境变量与跨命令选项清单如下：每一项做什么、默认值是多少、在哪里设置才生效。命令怎么用、结果与退出码怎么读见 [`running-and-results.md`](./running-and-results.md)；安装与 AWS 前置见 [`getting-started.md`](./getting-started.md)；报错的处置见 [`troubleshooting.md`](./troubleshooting.md)。

## 配置生效的五个位置

同一件事可以同时由命令行选项、环境变量与项目配置文件给出：选项优先，其次环境变量，再次配置文件，都没给才用内建默认。

| 位置 | 谁读它 | 怎么设 |
|---|---|---|
| 本机 CLI 进程 | `gherkai run` / `plan` / `submit` / `status` / `list-runs` / `settle-runs` / `explain` / `doctor` / `list-engines` / `list-deterministic` 本身 | 在运行命令的 shell 里 export |
| 本机 worker 进程 | 本机后端（`--backend local`）下由 CLI 起的引擎 worker。`plan`、`list-deterministic` 也各起一次本机 worker 读它的确定性 step 信息，`list-engines` 同样起一次、据它的回答判断这个引擎能否使用，都与 `--backend` 无关；`doctor` 查本机时起一次，读它的确定性 step 信息与自报的模型、测试目标，查云端时只为比对停止宽限向本机 worker 问它需要的收尾时间 | 同上 |
| 云端 worker 容器 | 云端后端（`--backend cloud`）下在 Fargate 上运行的 worker | 把变量写进 worker 镜像 variant 的 `ENV`，再用 `gherkai deploy push-worker` 推送并注册（见 [`cloud-backend.md`](./cloud-backend.md)） |
| 部署机 | `gherkai deploy` / `destroy` / `push-worker` / `list-workers` / `delete-worker` | 在运行部署命令的 shell 里 export |
| 项目配置文件 `gherkai.toml` | `gherkai run` / `plan` / `submit` / `status` / `list-runs` / `settle-runs` / `explain` / `doctor` / `list-engines` / `list-deterministic` 本身；worker、云端后端与部署命令都不读 | 放在运行命令的当前目录，或用 `--config` / `GHERKAI_CONFIG` 指定；见下文「项目配置文件」 |

值怎么从你设的地方到真正读它的进程：

![环境变量从你设的地方流到本机 CLI 进程、它起的子进程与云端 worker 容器，四类边分别是继承、由 gherkai 注入、被选项覆盖、不传](../diagrams/configuration-env-inheritance.svg)

图注：你在 shell 里 export 的值由本机 CLI 进程继承，再传给它起的子进程；图里的「CLI 起的子进程」既指本机 worker 进程，也指部署时起的 cdk 子进程——两者都从 CLI 原样继承环境，也都会被 gherkai 注入的变量和解析后的选项值改写。云端 worker 容器不继承你的 shell，它的环境是 worker 镜像 `ENV` 里的值加上起这个任务的那一方注入的值。**继承**指原样拿到上一级的值；**被覆盖**指起子进程时用解析后的选项值改写同名变量；**不传**指值到不了对面，要生效就设在对面；**由 gherkai 注入**指由启动这个进程的一方写入，优先于继承来的值（含镜像 `ENV` 里的同名项），清单见下文「由 gherkai 注入的环境变量」。部署命令（`deploy` / `destroy` / `push-worker` / `list-workers` / `delete-worker`）本身也是本机 CLI 进程，只是通常在另一台机器上运行，上表把那台机器单列为「部署机」。云端任务由后端起：云端后端只有 `submit --backend cloud` 一种执行方式，提交之后由后端拉起 worker 任务并注入它的环境。哪个变量设在哪里生效，见下面各表的「在哪里设」栏。项目配置文件不是环境变量：它只被本机 CLI 进程读取、解析成具体值后随提交记录走，不出现在这张图上。

## 项目配置文件

每个项目基本固定的值写进 `gherkai.toml`，与 `.feature` 一起入库共享，不必每次在命令行重复。

**定位**：`--config <路径>`、环境变量 `GHERKAI_CONFIG`、运行命令的当前目录下的 `gherkai.toml`，依次优先；只找当前目录，不向上级目录查找。缺省位置没有文件不算错，等于不用配置文件；显式给出的路径不存在、或文件不是合法的 TOML，以退出码 2 结束并点名文件与出错位置。只有 `run`、`plan`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor`、`list-engines`、`list-deterministic` 读它：读出的值在提交时解析成具体值写进提交记录，后台推进、云端 worker 与部署命令都不再读文件，提交之后改文件不影响已提交的 run。`gherkai doctor` 的 `config.file` 行显示本次加载的是哪个文件。

**取值顺序**：命令行选项、环境变量、配置文件、内建默认依次优先。配置文件排在环境变量之后，是因为环境变量通常是本次调用的临时覆盖（CI 矩阵、单次排障），文件是项目的稳定基线。

```toml
[common]                       # 跨命令选项（个别只对本机后端起作用，如 grace），键名是选项长名去掉 "--"
default-engine = "midscene"
steps-dir = "steps"
assertion-votes = 3

[cloud]                        # 只在 --backend cloud 下生效的选项
prefix = "stage-"
worker-variant = "with-steps"

[devices]
billing-method = "METERED"     # METERED / UNMETERED，平台子表可覆盖
acquire-timeout-s = 900        # 获取预算（秒）：到被测对象就绪为止，不给时为 600，最大 3600
project-arn = "arn:aws:devicefarm:us-west-2:123456789012:project:…"   # 只供本机后端
app-bucket = "my-team-gherkai-apps"                                   # 只供本机后端

[devices.android]
arn = "arn:aws:devicefarm:us-west-2::device:…"

[devices.ios]
os-version = "18.6"            # 按系统版本挑选；要写成字符串

[apps.wiki]
android = { file = "build/app-release.apk", package = "org.wikipedia" }
ios     = { file = "build/Wikipedia.ipa", bundle-id = "org.wikimedia.wikipedia" }
```

**`[common]` 与 `[cloud]` 的键名与命令行选项名相同**：键名是选项长名去掉前面的 `--`；取值按对应命令行选项的同一套类型与取值范围校验，写错的值以退出码 2 结束，并点名配置文件、节与键。对当前命令不存在的键忽略（配置文件是项目级的，各命令只取自己有的）。

| 节 | 键 | 对应选项出现在 |
|---|---|---|
| `[common]` | `default-engine`、`assertion-votes`、`default-job-timeout` | `run`、`plan`、`submit` |
| `[common]` | `max-concurrency` | `run`、`submit` |
| `[common]` | `report-dir`、`backend` | `run`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor` |
| `[common]` | `steps-dir` | `run`、`plan`、`submit`、`doctor`、`list-engines`、`list-deterministic` |
| `[common]` | `region`、`profile` | `run`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor` |
| `[common]` | `expose-local` | `run`、`plan`、`submit` |
| `[common]` | `tunnel`、`grace` | `tunnel`：`run`、`submit`；`grace`：`run` |
| `[cloud]` | `prefix` | `submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor` |
| `[cloud]` | `worker-variant` | `submit` |

**只影响本次调用的选项不进配置文件**：`--scope`、`--tags`、`--scenario`、`--step`、`--json`、`--quiet`、`--wait`、`--all`、`--full`、`--fail-fast`、`--no-report`、`--dry-run`、`list-deterministic` 的 `--engine`、`list-runs` 的 `--status` 与 `--limit`、`--config` 本身与位置参数。写进文件会让某次调用的范围、输出或中止方式在不显眼处改变。不认识的节或键以退出码 2 结束并点名文件、节与键，不静默忽略。

**`[devices]`**：`billing-method`（`METERED` / `UNMETERED`，不给为 `METERED`；不计量方式要求账号已为对应平台购买不计量设备槽位，否则服务商在准备阶段就结束会话、这个 scope 以 `precheck_failed` 结束并带服务商的说明，不产生设备分钟）、`acquire-timeout-s`（获取预算：从开始准备设备到被测对象就绪的时间上限（含应用目标的安装包检查、应用安装与预热），单位秒；不给时为 600，不得超过 3600）、`project-arn` 与 `app-bucket`（只供本机后端：远程访问会话所属的 Device Farm 项目，与放安装包的 S3 桶；桶可以不在当前区域配置所指的区域，上传安装包时会提示一句、不拦截；云端后端用部署时建立的项目与产物桶，这两项在云端不生效、只提示一句）。每个平台一张子表 `[devices.android]` / `[devices.ios]`，二选一给 `arn`（指定一台设备）或 `os-version`（按系统版本挑选：`"18"` 命中 `18.x.y`，`"18.6"` 命中 `18.6` 与 `18.6.2`、不命中 `18.60`；要写成字符串，写成数字会被当成浮点数读、以退出码 2 结束），两者都给以退出码 2 结束；子表里的 `billing-method` 覆盖 `[devices]` 顶层的值。有某平台设备 scope 的 run，该平台没有任何来源指定设备时，`run` / `submit` 在提交前以退出码 2 结束，`plan` 标注并警告。CLI 只核对设备 ARN 与项目 ARN 的服务段与资源类型段：把项目 ARN 贴进设备 ARN 这类错在提交前以退出码 2 结束并点名贴错的类型；设备不存在、已下架等到 worker 建会话时才会报出。本机后端下 `project-arn` 所属账号与当前凭证所属账号不一致时提交前警告并点名两个账号，不拦截。

**`[apps]`**：每个别名一张子表，按平台各给一个条目：`file`（本地安装包，相对配置文件所在目录）加 `package`（Android 包名）或 `bundle-id`（iOS），两项都要显式给出。用例里只写 `@app:<别名>`。`plan` 只核对安装包存在；`run` / `submit` 把安装包按内容哈希放进 S3（键 `apps/<sha256>/<文件名>`，同一文件一个 run 只传一次）并把位置写进提交记录。云端后端放进部署的产物桶：对象带标签 `gherkai=app`、14 天后过期，已提交 run 引用的对象自提交起至少保留 7 天（复用时按对象年龄刷新）；本机后端放进 `app-bucket` 指定的桶，只复用、不打标签、不清理。安装包超过 500 MB 时给出警告，但不阻止提交。

**路径类值相对配置文件所在目录**：`steps-dir`、本机后端下的 `report-dir`、`[apps]` 里的 `file`。选项与环境变量里的路径仍相对运行命令的当前目录。云端后端下的 `report-dir` 不是路径，是产物桶内的键前缀，原样使用。

## 模型选择

两个引擎各自把默认模型固定在一个具体版本，换默认模型只随 gherkai 发版。判定结果会随模型变化：同一条断言在不同模型上可能翻转，所以升级模型前请先用同一批用例对照一遍。换成别的模型前，先在所用 region 为该模型开通访问权限；没开通时 worker 日志或 `explain` 里会出现权限被拒、模型不可用一类报错，处置见 [`troubleshooting.md`](./troubleshooting.md)。

| 引擎 | 默认模型 | 换模型 |
|---|---|---|
| Nova Act | `nova-act-v1.0` | 设 `NOVA_MODEL_ID`。可以设成 `nova-act-preview` 试新模型，但 preview 没有支持承诺、内容随 AWS 变化，也无法固定到某个具体日期的版本 |
| Midscene | `us.openai.gpt-5.6-terra` | 设 `MIDSCENE_MODEL_ID`，取值是 Bedrock 上 Midscene 支持的模型，例如 `qwen.qwen3-vl-235b-a22b`、`us.openai.gpt-6-astra` |

GPT 系的模型要给带地区前缀的推理配置文件 id（inference profile，如 `us.openai.gpt-5.6-terra`、`us.openai.gpt-6-astra`），直接给不带前缀的基础模型 id 会被 Bedrock 端点拒绝。

Midscene 还要知道模型属于哪个家族（家族决定它用哪套提示词与请求参数）。worker 按模型 id 自动推断，只要 id 里出现下面的片段就命中对应家族：

| 模型 id 里出现 | 家族 |
|---|---|
| `qwen.qwen3-vl` | `qwen3-vl` |
| `openai.gpt-6` | `gpt-6` |
| `openai.gpt-5` | `gpt-5` |
| `kimi-k2` | `kimi` |
| `kimi-k3` | `kimi3` |
| `deepseek.` | `deepseek` |
| 以 `zai.glm-` 开头且后面还有 `v` | `glm-v` |

除最后一行外，匹配看的是片段出现在 id 里的任意位置，所以带 `us.` 或 `global.` 前缀的推理配置文件 id 同样命中；最后一行要求 id 以 `zai.glm-` 开头，带前缀的 id 不命中。一条都不命中时 worker 启动即报错、不做猜测：家族推错不会报错，只会让模型在页面上找元素和判定的准确度下降，比直接失败更难发现。这时设 `MIDSCENE_MODEL_FAMILY` 指明家族，可取值见 Midscene 文档 <https://midscenejs.com/model-api-setup>。

查当前实际用的模型：

```bash
gherkai doctor --backend local
```

查本机的 `doctor` 会起一次本机 worker 并打印它自报的模型，每个可用引擎一行；项目配置文件把后端设为 `cloud` 时不加 `--backend local` 就只查云端，不列这一行。这一行显示这台机器上实际生效的模型，可用来确认环境变量里的覆盖有没有生效。云端 worker 的模型由镜像里的 `ENV` 决定，这一行不反映它。

换模型也会改变每次 run 的费用；量级与计费口径见 [`running-and-results.md`](./running-and-results.md)，最终以你账户的 AWS 账单为准。

## 使用者可设的环境变量

### AWS 访问与云端资源名

| 变量 | 作用 | 默认值 | 在哪里设 |
|---|---|---|---|
| `AWS_REGION` | 用哪个 AWS region，`--region` 没给时用它 | 无 | 本机 CLI 进程、部署机 |
| `AWS_DEFAULT_REGION` | 备用的 region 变量，`AWS_REGION` 没设时用它 | 无 | 同上 |
| `AWS_PROFILE` | 用哪个 AWS profile，`--profile` 没给时用它 | 无（走 AWS 默认凭证链） | 同上 |
| `AWS_RESOURCE_PREFIX` | 云端资源名前缀，`--prefix` 没给时用它；只许小写字母、数字与连字符，至多 47 个字符，见下「云端资源名由前缀推出」 | `gherkai-` | 同上 |

region 依次取 `--region`、`AWS_REGION`、`AWS_DEFAULT_REGION`、配置文件 `[common]` 的 `region`、profile 配置里的 region，排在前面的优先。五处都没有时 gherkai 不补一个默认 region，缺 region 的后果与处置见 [`getting-started.md`](./getting-started.md)。云端 worker 的 region 由起任务的那一方以 `AWS_REGION` 注入，不用写进 variant 镜像。

凭证本身不经 gherkai 的变量传递，走 AWS 默认凭证链：profile、`AWS_ACCESS_KEY_ID` 等标准变量、实例角色都可以，配法见 [`getting-started.md`](./getting-started.md)。

### 引擎行为

| 变量 | 作用 | 默认值 | 在哪里设 |
|---|---|---|---|
| `NOVA_MODEL_ID` | Nova Act 用哪个模型 | `nova-act-v1.0` | 本机 shell、variant 镜像 `ENV` |
| `NOVA_ACT_TIMEOUT_S` | 单个 AI 操作的时间上界（秒） | `120` | 本机 shell（见下方说明） |
| `NOVA_GRACE_MARGIN_S` | Nova worker 收尾预算的余量（秒） | `30` | 本机 shell（见下方说明） |
| `MIDSCENE_MODEL_ID` | Midscene 用哪个模型 | `us.openai.gpt-5.6-terra` | 本机 shell、variant 镜像 `ENV` |
| `MIDSCENE_MODEL_FAMILY` | 显式指定模型家族，优先于自动推断 | 无（按模型 id 推断） | 本机 shell、variant 镜像 `ENV` |
| `MIDSCENE_REPLANNING_CYCLE_LIMIT` | Midscene 在一条 AI step 里重新规划的次数上限 | 设备目标为 12；桌面目标用 Midscene 自己的缺省值 | 本机 shell、variant 镜像 `ENV` |
| `GHERKAI_STEPS_DIR` | 你自己的确定性 step 目录，`--steps-dir` 没给时用它 | `./steps` 存在即用 | 本机 shell、variant 镜像 `ENV` |
| `NO_COLOR` | 设为非空值即关闭人读输出里的颜色，包括本机 worker 日志行的来源前缀（`TERM=dumb` 同效）；标准输出不是终端时本来就不带颜色，`FORCE_COLOR` 为非空值时强制带颜色（如 `\| less -R`） | 未设 | 本机 shell |

- `NOVA_ACT_TIMEOUT_S` 由起 worker 的那一侧读取后注给 worker：`run` 与 `submit --backend local` 用发起命令的 shell 里的值；`submit --backend cloud` 的任务由云端起，固定用 120 秒。取值须是正整数秒，不是正整数（含空值）时，用到 Nova 的 `run` 与 `submit --backend local` 在开始执行之前以退出码 2 结束并点名这个变量；只用 Midscene 的运行不受影响。
- `NOVA_ACT_TIMEOUT_S` 与 `NOVA_GRACE_MARGIN_S` 相加就是 Nova 引擎自报的最小停止宽限（默认 150 秒；Midscene 自报的是由它的收尾超时算出的 63.5 秒，不随环境变量变化），调大前者会同时抬高本机运行所允许的最小 `--grace`。
- `NOVA_GRACE_MARGIN_S` 只影响本机运行所允许的最小 `--grace`。云端 worker 的停止宽限由部署时的 `gherkai deploy --stop-timeout` 决定。
- `MIDSCENE_REPLANNING_CYCLE_LIMIT` 的取值须为正整数，不是正整数（含空值）时 Midscene worker 在建立任何会话之前报错退出并点名这个变量，桌面与设备目标都核对。设备上原生应用的翻页类动作每翻一页消耗一次规划，缺省值因此取 12；一条 AI step 在设备上因规划次数用尽而失败时，可以调大它或把这一步拆细。
- 云端 worker 读自己镜像里 `ENV GHERKAI_STEPS_DIR` 指的目录，确定性 step 随镜像一起构建进去（见 [`cloud-backend.md`](./cloud-backend.md)）；本机 shell 里的 `GHERKAI_STEPS_DIR` 与默认 `./steps` 在云端后端下静默不生效；用 `--steps-dir` 或配置文件的 `steps-dir` 指定目录时会提示一句、不拦截。step 的写法与目录约定见 [`writing-deterministic-steps.md`](./writing-deterministic-steps.md)。

### 项目配置文件与设备目标

| 变量 | 作用 | 默认值 | 在哪里设 |
|---|---|---|---|
| `GHERKAI_CONFIG` | 项目配置文件的路径，`--config` 没给时用它 | 运行命令的当前目录下的 `gherkai.toml`，没有即不用配置文件 | 本机 CLI 进程 |
| `GHERKAI_ANDROID_DEVICE_ARN` / `GHERKAI_IOS_DEVICE_ARN` | 该平台的设备 scope 用哪台设备，`--android-device-arn` / `--ios-device-arn` 没给时用它；优先于配置文件的 `[devices.<平台>]` | 无 | 本机 CLI 进程 |
| `GHERKAI_DEVICE_FARM_PROJECT_ARN` | 本机后端下远程访问会话所属的 Device Farm 项目，`--device-farm-project-arn` 没给时用它；优先于 `[devices] project-arn` | 无 | 本机 CLI 进程 |
| `GHERKAI_APP_BUCKET` | 本机后端下放安装包的 S3 桶，`--app-bucket` 没给时用它；优先于 `[devices] app-bucket` | 无 | 本机 CLI 进程 |

后两项只对本机后端起作用：云端后端用部署时建立的项目与产物桶，给了只提示一句、不生效。

### 隧道与 worker 拉起

| 变量 | 作用 | 默认值 | 在哪里设 |
|---|---|---|---|
| `NGROK_AUTHTOKEN` | `--expose-local` 起 ngrok 隧道用的 authtoken。gherkai 只从这个环境变量取令牌，不读 ngrok 命令行工具的配置文件；给了 `--expose-local` 而没有设置时，`run` 与 `submit` 在开始执行之前以退出码 2 结束 | 无 | 本机 shell（`submit` 在本机起的后台进程继承它） |
| `GHERKAI_WORKER_NOVAACT_CMD`、`GHERKAI_WORKER_MIDSCENE_CMD` | 显式指定该引擎 worker 的拉起命令（gherkai 的 worker 装在 PATH 以外的位置，或从源码目录运行它；它的 worker 协议版本要与命令行工具的相同）；值按 shell 词法拆分，引号不配对即报错，不会静默改用别的 worker | 无（按已安装的 worker 自动查找） | 本机 shell |
| `GHERKAI_WORKER_NOVAACT_CWD`、`GHERKAI_WORKER_MIDSCENE_CWD` | 上一项命令的工作目录 | 无（继承当前目录） | 本机 shell |

隧道的另一项前置是安装 gherkai 时带上 tunnel 组件（`gherkai[tunnel]`）；前置、隧道何时关闭与限制见 [`local-app-testing.md`](./local-app-testing.md)。

### 部署机

| 变量 | 作用 | 默认值 |
|---|---|---|
| `GHERKAI_CONTAINER_ENGINE` | 用哪个容器引擎，`--container-engine` 没给时用它 | `docker` |
| `XDG_CACHE_HOME` | CDK 环境查询缓存的根目录，缓存落 `<该目录>/gherkai/cdk-context/` | `~/.cache` |

## 由 gherkai 注入的环境变量

下面这些变量由 gherkai 自己写入，**使用者不要设**。设了不报错：一部分在起 worker 时被清掉或覆盖，另一部分会被 worker 原样读到，把 job 的来源、事件表、产物落点指到别处，本机运行与云端运行就此不一致。要调整对应行为，用括号里的选项。

- worker 侧：`RUN_ID`、`SCOPE_ID`、`JOB_S3_URI`、`EVENTS_DDB_TABLE`、`EVENTS_FD`、`GHERKAI_PARENT_PID`、`ARTIFACT_S3_BUCKET`、`ARTIFACT_S3_PREFIX`、`NOVA_LOGS_DIR` 与 `MIDSCENE_RUN_DIR`（产物落点用 `--report-dir` 定）、`GHERKAI_NO_ARTIFACTS`（用 `--no-report`）、`GHERKAI_EXTRA_HTTP_HEADERS` 与 `GHERKAI_SESSION_WARMUP_URL`（都由 `--expose-local` 决定）。
- 云端后端侧：`REGION`、`CLUSTER`、`SUBNETS`、`SECURITY_GROUPS`、`RUNS_TABLE`、`EVENTS_TABLE`、`ARTIFACTS_BUCKET`、`PREFIX`、`MAX_CONCURRENCY`、`KICKER_ARN`、`SCHEDULER_ROLE_ARN`。`REPORT_DIR` 与 `ASSIGN_PUBLIC_IP` 云端不注入，走内置缺省（`reports` / 公网 IP 启用）；部署命令没有调整这两项的选项；要改报告前缀或让 worker 走私有子网且不分配公网 IP，由部署方修改后端 stack 的定义后重新部署（worker 落公有还是私有子网由部署时 `--vpc` 的取值决定，见 [`cloud-backend.md`](./cloud-backend.md)）。
- 部署工具链侧：`GHERKAI_LAMBDA_ASSET_DIR`（部署命令给合成过程用的临时目录）。部署命令还会把解析出的 region 以 `AWS_REGION` / `AWS_DEFAULT_REGION` 写进它启动的 cdk 子进程，覆盖你 shell 里的同名值；`CDK_DEFAULT_ACCOUNT` / `CDK_DEFAULT_REGION` 由 CDK 自己注入，不用你设。

## 跨命令通用选项

下面这些选项在多个命令上同名同义（部署命令特有的选项见 [`cloud-backend.md`](./cloud-backend.md)：`--provider`、`--vpc`、`--stop-timeout`、`--refresh-context` 在 `deploy` 与 `destroy` 上都有，`--container-engine` 只在 `deploy` 与 `deploy push-worker` 上；`--prefix` / `--region` / `--profile` 运行侧与部署侧都有，见下表）。这一节只回答「哪些命令上有它、跨命令有什么差异」，语义、默认值与取舍见 [`running-and-results.md`](./running-and-results.md)；每个命令的完整选项表看 `gherkai <命令> --help`。

| 选项 | 出现在 | 跨命令差异 |
|---|---|---|
| `--backend {local,cloud}` | `run`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor` | 默认 `local`。`run` 只在本机后端执行：给出 `cloud`（命令行上或配置文件里）时以退出码 2 结束，云端后端用 `submit --backend cloud`。查一个 run 的 `status` / `explain`、列 run 的 `list-runs`、处理 run 的 `settle-runs` 要给与产生 run 的 `run` 或 `submit` 相同的值。`doctor` 按它定查哪一边：`local` 只查本机，`cloud` 只查云端；不给时给了 `--prefix` 也查云端，否则按配置文件定、没有时查本机；命令行上 `--backend local` 与 `--prefix` 不能同时给 |
| `--prefix P` | `submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor`、`deploy`、`destroy`、`deploy push-worker`、`deploy list-workers`、`deploy delete-worker` | 在 `submit` / `status` / `list-runs` / `settle-runs` / `explain` / `doctor` 上只对云端后端起作用，部署命令用它给资源命名；两侧的值须一致。前缀只许小写字母、数字与连字符，至多 47 个字符，不合规则时两侧的命令都在开始时以退出码 2 结束，见下「云端资源名由前缀推出」。多环境切换（`prod-` / `stage-`）用它 |
| `--report-dir DIR` | `run`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor` | 本机后端下 `status` / `explain` / `settle-runs` 与 `list-runs` 据它定位 run，要给与产生 run 的 `run` 或 `submit` 相同的值才找得到这个 run。云端后端下它是报告前缀，不影响能否查到 run：`status` 据它给出报告的位置，等待中的 `status --wait`、`settle-runs` 与 `explain` 据它读判定明细，同样要给与 `submit` 相同的值；云端后端的 `list-runs` 不用它，给了也忽略。本机后端下解析之后的路径不超过 470 字节、每一层名字在所在文件系统允许的长度之内，否则这些命令以退出码 2 结束（见 [`running-and-results.md`](./running-and-results.md)「本机后端的报告目录」）；输出里的报告目录与提示里给出的整条命令带的 `--report-dir` 都是解析之后的绝对路径，换了工作目录照抄仍指向同一处；云端后端下提示里给出的 `status` 命令同样带着这条命令的 `--report-dir`。`submit --backend cloud` 下这个值还须与后端所用的报告前缀一致，不一致在提交前即被拒；云端的 `status --wait` 与 `settle-runs` 在把未结束的 run 记为已结束或开始等待之前同样比对，不一致即以退出码 2 结束。云端后端下它是产物桶内的键前缀，不能等于 `definitions` 或 `apps`、也不能落在它们之下（这两个前缀存放提交记录与安装包）：`submit`、`status`、`explain`、`settle-runs`、`doctor` 在开始时、读任何云端资源之前即以退出码 2 结束，云端的 `list-runs` 不用它 |
| `--steps-dir DIR` | `run`、`plan`、`submit`、`doctor`、`list-engines`、`list-deterministic` | 六个命令上同义；云端后端不生效（云端 worker 的 step 构建在镜像里），查云端的 `doctor` 不解析它，给了不存在的目录也不报错 |
| `--default-engine {midscene,novaact}` | `run`、`plan`、`submit` | 三个命令上同义 |
| `--scope ID`、`--tags TAG[,TAG...]`、`--scenario SEL` | `run`、`plan`、`submit`；`--scenario` 也在 `explain` 上 | 前三个命令上同义，都是选这个 run 里哪些 scenario 要运行；`explain --scenario` 选的是看哪些 scenario 的证据，选择器写法与它们同一套 |
| `--assertion-votes N` | `run`、`plan`、`submit` | 三个命令上同义，取 1 到 5（配置文件里的 `assertion-votes` 同样），超出时以退出码 2 结束。`plan` 不执行断言，给它是为了让用例预检列出的每个 job 的票数与实际运行一致 |
| `--default-job-timeout S` | `run`、`plan`、`submit` | 三个命令上同义。`plan` 不实际运行 job，给它是为了让用例预检算出的 job 预算与实际运行一致 |
| `--max-concurrency N` | `run`、`submit` | 两个命令上同义：这个 run 的并发上限，随提交记录走。取值与云端上限见 [`running-and-results.md`](./running-and-results.md) |
| `--expose-local ORIGIN` | `run`、`plan`、`submit` | `run` / `submit` 上会启动隧道，`plan` 上只做标注、不启动隧道。取值须是 `http://主机[:端口]` 或 `https://主机[:端口]`，末尾的一个 `/` 会被去掉；其余形态（带路径、查询串、片段或用户信息）在三个命令上都以退出码 2 结束。前置与限制见 [`local-app-testing.md`](./local-app-testing.md) |
| `--tunnel {ngrok}` | `run`、`submit` | 两个命令上同义，选 `--expose-local` 用哪个隧道服务，当前只有 `ngrok` 一个取值，见 [`local-app-testing.md`](./local-app-testing.md) |
| `--worker-variant NAME` | `submit` | 只在 `--backend cloud` 下起作用，本机后端忽略。variant 与默认指针见 [`cloud-backend.md`](./cloud-backend.md) |
| `--grace S` | `run` | `run` 只在本机后端执行，用它给本机 worker 留收尾时间。云端的停止宽限在部署时由 `gherkai deploy --stop-timeout` 定，写在 gherkai.toml 里的 `grace` 在 `submit --backend cloud` 下只提示一句、不生效 |
| `--json` | `run`、`plan`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor`、`list-engines`、`list-deterministic`、`deploy list-workers` | 每个命令输出各自的 JSON 文档；`submit` 没有这个选项，它的输出本来就只有一个 `run_id` |
| `--quiet` | `run` | 只影响进度输出与本机 worker 日志的落点 |
| `--region R`、`--profile P` | `run`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor`、`deploy`、`destroy`、`deploy push-worker`、`deploy list-workers`、`deploy delete-worker` | 优先于同义的环境变量（解析链见上）。说明里给出的云端命令带上这条命令解析出的 region 与 profile：profile 取自 `--profile`、`AWS_PROFILE` 还是配置文件都带上，三处都没有给时不带。云端 worker 只收 region，凭证用它自己的任务角色 |
| `--config FILE` | `run`、`plan`、`submit`、`status`、`list-runs`、`settle-runs`、`explain`、`doctor`、`list-engines`、`list-deterministic` | 十个命令上同义：项目配置文件的路径，见上文「项目配置文件」 |
| `--android-device-arn ARN`、`--ios-device-arn ARN` | `run`、`plan`、`submit` | 三个命令上同义：该平台的设备 scope 用哪台设备。`plan` 上只用于标注，不连任何 AWS 服务 |
| `--device-farm-project-arn ARN`、`--app-bucket NAME` | `run`、`submit` | 只对本机后端起作用：远程访问会话所属的 Device Farm 项目，与放安装包的 S3 桶；云端后端用部署时建立的项目与产物桶，给了只提示一句 |

`--json` 输出里有哪些字段、字段怎么用，入口在 [`running-and-results.md`](./running-and-results.md)。

## 云端资源名由前缀推出

云端后端的每一个资源名都由 `--prefix`（不给时 `gherkai-`）加上固定的后缀拼出：运行状态表 `<prefix>runs`、events 表 `<prefix>events`、产物桶 `<prefix>artifacts`、集群 `<prefix>cluster` 等。没有给单个资源另起名字的选项、环境变量或配置键：后端由 `gherkai deploy` 按一个前缀建出全套资源，一个前缀、一个 region 与凭证所属的账户就确定了一个后端，命令读写与检查的资源都属于它。要切换到另一套后端（如 `prod-` 与 `stage-`），换 `--prefix`。

前缀只许小写字母、数字与连字符，至多 47 个字符（上限的由来见 [`cloud-backend.md`](./cloud-backend.md)「deploy 与 destroy 的选项」）。云端后端下的 `submit`、`status`、`explain`、`settle-runs`、`list-runs` 与查云端的 `doctor` 在开始时核这条规则：前缀不论取自 `--prefix`、环境变量 `AWS_RESOURCE_PREFIX` 还是配置文件 `[cloud]` 的 `prefix`，不合规则即以退出码 2 结束，不发出任何 AWS 请求，说明点名这个前缀取自哪一处、请你改用部署这套后端时所用的前缀。部署命令只接受合规则的前缀，也在开始时核同一条规则，不合规则的前缀下不会有后端。本机后端的命令不核它。

云端后端的 run 由后端拉起 worker，集群、events 表与网络用的是部署时写进后端的值。选云端 worker 镜像 variant 的 `--worker-variant` 见 [`cloud-backend.md`](./cloud-backend.md)。

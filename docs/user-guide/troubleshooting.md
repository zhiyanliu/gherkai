# 排错

报错后的排查顺序：先按下面的读法看 `gherkai doctor` 的每一行；再按症状分类查原因与处置，分类有安装与版本、凭证与 region、模型、引擎与判定、确定性 step 加载、云端后端、run 一直停在 pending 或 running、隧道、项目配置文件与设备目标；定位参数不一致、本机后端的报告目录不受支持或路径太长、筛选筛成空集、给定的 `.feature` 里没有任何 scenario、`.feature` 语法错误这类其它以退出码 2 结束的情况另列。每条命令的完整用法与退出码见[运行测试与查看结果](./running-and-results.md)，环境变量与选项的总表见[配置](./configuration.md)，云端后端的部署与维护见[云端后端](./cloud-backend.md)。

## 先运行 gherkai doctor

```bash
gherkai doctor --backend local                                           # 只查本机：引擎 worker、steps 目录与 region
gherkai doctor --backend cloud --prefix gherkai- --report-dir reports/   # 只查云端：region、凭证、云端后端与部署工具链
gherkai doctor --backend local --json                                    # 机读 {ok, checks[]}；查云端同样加 --json
```

查哪一边由参数定：给了 `--backend cloud`（命令行，或配置文件 `[common]` 的 `backend`）或 `--prefix` 即查云端，否则查本机。查本机只列 `cli`、`config`、`engines`、`steps` 各项与 `aws.region`；查云端只列 `cli`、`config`、`aws`、`backend` 与 `provider` 各项，不列本机的引擎与 steps。命令行上同时给了 `--backend local` 与 `--prefix` 时以退出码 2 结束、不出检查项。

自检只做读操作：不建浏览器会话、不调模型，不产生模型费用。输出是一张表，每个检查项一行，「结果」列有四种标记：

| 标记 | 含义 |
|---|---|
| `✓` | 查过且通过 |
| `✗` | **必修项**没通过 |
| `-` | 查过、可选项没通过，不影响退出码（例如另一个引擎没装或不可用、部署工具链不全、项目里还有未结束的远程访问会话） |
| `·` | 未查：这一行这次没有检查，说明列写着原因（例如查云端时前面的凭证检查已失败、后端的数据版本检查没有通过、没装部署 extra）。不影响退出码，也不表示那一部分没有问题 |

有未查的行时，表格下方的结论行会点明 `·` 的含义。退出码规则与 `--json` 每项的字段见[开始使用](./getting-started.md)的「用 doctor 自检」。下表说明每一行在查什么、判 `✗` 时怎么办。

### 各行查什么

| 行 | 何时出现 | 内容与判据 |
|---|---|---|
| `cli.version` | 两边都列 | CLI 版本与 Python 版本。展示项 |
| `config.file` | 两边都列 | 本次加载的项目配置文件路径；没有加载时注明按 `--config`、环境变量 `GHERKAI_CONFIG`、当前目录的 `gherkai.toml` 依次查找。展示项 |
| `engines.novaact`、`engines.midscene` | 查本机 | 该引擎在本机能否使用：找到 worker 之后，带着解析到的 steps 目录启动它一次、读取它报告的能力，worker 正常回答且与这个版本的 gherkai 兼容才算可用，与 `run`、`submit --backend local` 在执行之前做的检查相同。说明列先写 worker 的拉起命令与来源；不可用时接着写原因，例如 worker 以非零退出码结束时的退出码与它的报错（`steps/` 里有文件加载失败也是这种情形）、两边的 worker 协议版本；找不到 worker 时这一行是该引擎的安装指引。都是可选项，不可用只标 `-`：用到这个引擎的 `run` 与 `submit --backend local` 在执行之前以同一个原因、退出码 2 结束（`submit --backend cloud` 不用本机 worker，不受影响）。`steps.dir` 判 `✗` 时不启动 worker，找到了 worker 的引擎这一行标 `·` |
| `engines.any` | 查本机 | 至少一个引擎可用（本机运行的前提），由两个引擎行推出：有一个可用即通过，两个都不可用时失败；`steps.dir` 判 `✗` 而有引擎行标 `·` 时这一行也标 `·`。必修。失败时说明末尾给出查云端的命令 `gherkai doctor --backend cloud --prefix <前缀>`，带着这次解析出的 `--region` 与 `--profile`：只用云端后端、本机没有装 worker 时，把 `<前缀>` 换成部署时的前缀，照它查云端。这一行通过时仍可能有一个引擎不可用：自检以退出码 0 结束时，表格下方另有一句点名找到了 worker 却不可用的引擎，以及 `GHERKAI_WORKER_<引擎>_CMD` 给出的拉起命令无法解析的引擎（没装的引擎不点名） |
| `engines.model.<引擎>` | 查本机，该引擎可用时 | 这台机器起 job 时**实际会用**的模型 id，由 worker 自报。展示项 |
| `engines.targets.<引擎>` | 查本机，该引擎可用时 | 该引擎 worker 支持的测试目标（桌面网页、Android 网页这类名称），带会话上限的目标附分钟数；由 worker 自报，不支持设备不算失败。展示项；两引擎的能力矩阵见 [`engines.md`](./engines.md) |
| `steps.dir` | 查本机 | 解析到的确定性 step 目录。没有 `steps/` 目录是多数项目的常态；`--steps-dir`、`GHERKAI_STEPS_DIR` 或配置文件的 `steps-dir` 指的路径不是目录时是必修失败 |
| `steps.load.<引擎>` | 查本机，该引擎可用时 | 该引擎加载到多少条确定性 step（含内建的；没有 steps 目录时只有内建的）。展示项。`steps/` 里有文件加载失败时这个引擎不可用，这一行不出现，原因写在它的 `engines.<引擎>` 行 |
| `aws.region` | 两边都列（查本机时排在最后，查云端时排在 `aws.identity` 之前） | region 与 profile 在本机的解析：先在本机的 AWS 配置文件与凭证文件里核对所用的 profile 存在，再按 `--region`、`AWS_REGION`、`AWS_DEFAULT_REGION`、配置文件 `[common]` 的 `region`、profile 配置里的 region 依次解析 region；只读这两份文件，不取凭证、不发 AWS 请求。通过时说明写解析出的 region 与它取自哪一处。必修：profile 名不存在（取自 `--profile`、`AWS_PROFILE` 或配置文件 `[common]` 的 `profile`；三处都没有给而设了 `AWS_DEFAULT_PROFILE`、或把 `AWS_PROFILE` 设成空值时，核对的是 AWS SDK 由此取到的 profile）、AWS 配置文件无法解析、五处都没有 region，都是这一行失败，说明写出原因或怎样给。机器上没有装 AWS 的依赖时只按前四处判 region，说明注明没有核对 profile |
| `aws.identity` | 查云端，且 `aws.region` 通过之后 | 调用者身份，向 AWS 查询一次。取不到凭证或查询失败时必修失败，说明写出原错误与凭证取自哪里 |
| `backend.reachability` | 查云端，且 `aws.region` 或 `aws.identity` 没有通过时 | 这一行只交代云端后端为什么没查，总是标 `·`：说明为「未查：region 检查未通过」或「未查：AWS 身份检查未通过」。真正的失败在它上面那一行（标 `✗`），`backend.*` 其余各行都不出现 |
| `backend.data_versions` | 查云端，且 `aws.identity` 通过之后 | 本机与这个后端的数据版本比对：run 记录格式版本、worker 协议版本、云端后端接口版本三项都相同才通过。说明列出三项在后端与本机的值，括号里是两边的发行版本（只作参考，不参与判断）；`--json` 里另有 `data_versions` 字段给出两边的三个值。必修：有一项不同、这个前缀、region 与凭证所在账号下读不到后端记下的数据版本（处置见下「云端后端」一节）、记下的内容读不懂、读取本身失败（凭证、权限、网络），都是这一行失败，说明点出是哪一种。没有通过时其后的 `backend.resources`、`backend.worker.default`、`backend.devices.project` 三行标 `·`（未查），它们之下的各行不出现 |
| `backend.resources` | 查云端，且 `aws.identity` 通过之后（`backend.data_versions` 没有通过时标 `·`） | 两张表、cluster、两个引擎的 task 定义、三个 Lambda 是否都在，报告前缀与 `--report-dir` 是否一致；不检查产物桶（桶名与表名由同一个前缀推出）。必修 |
| `backend.worker.default` | 查云端，且 `aws.identity` 通过之后（`backend.data_versions` 没有通过时标 `·`） | 部署级默认 worker 镜像 variant 指针。缺失、读不到或读到的值不能用作 variant 名时必修失败，下面三类 `backend.worker.*` 行都不出现；设备支持的两行照常检查 |
| `backend.worker.<引擎>` | 查云端，且 `backend.worker.default` 通过后 | 该引擎在默认 variant 下解析到的 task 定义 revision，连同镜像的 worker 协议版本。解析不到、镜像的 worker 协议版本与后端不同、或镜像记下的能力不合这个版本的 gherkai 时，这个引擎不可用，只标 `-` |
| `backend.worker.any` | 查云端，且 `backend.worker.default` 通过后 | 至少一个引擎的默认 variant 镜像可用。两个都不可用时必修失败 |
| `backend.worker.grace` | 查云端，且 `backend.worker.default` 通过后 | 本机 worker 自报的最短收尾宽限与云端为它设的停止宽限比对，只比解析到镜像的引擎。本机取不到某个引擎的最短收尾宽限时（本机没有找到它的 worker、它的拉起命令无法解析、worker 不可用或 worker 协议版本不同），这个引擎不比，行内写出原因；只提交、不在本机执行时不需要本机 worker。一个引擎都没解析到镜像，或解析到的引擎本机都取不到最短收尾宽限时，整行标 `·`（未查）；只比了一部分时按比了的引擎给结果。差距只标 `-`、不影响退出码；行内给出两种情形的处置：云端宽限还没到平台上限时，可以请部署方用 `gherkai deploy --stop-timeout` 调高；已到上限时，这条差距来自平台限制，不必处理（按默认值部署的后端上停止宽限已是平台上限，Nova Act 这一项通常就是这种情形） |
| `backend.devices.project` | 查云端，且 `aws.identity` 通过之后（`backend.data_versions` 没有通过时标 `·`） | 这套后端是否启用了设备支持，即部署时建立的 Device Farm 项目 ARN 是否记在 SSM 里。没有时标 `-` 并提示「部署未启用设备支持」：不测设备的团队可以忽略；要测设备时，请部署方用有 Device Farm 权限的凭证重新运行 `gherkai deploy`。读这个参数本身失败、或读到的值不是合法的项目 ARN 时同样只标 `-`，行内给出原因。不影响退出码 |
| `backend.devices.sessions` | 查云端，且 `backend.devices.project` 读到项目后 | 项目里还没结束的远程访问会话（含排队中的），每条带控制台链接与停止命令 `aws devicefarm stop-remote-access-session --region us-west-2 --arn <会话 ARN>`；doctor 解析出了 profile 时（取自 `--profile`、环境变量 `AWS_PROFILE` 或配置文件 `[common]` 的 `profile`），命令末尾带同一个 `--profile <名称>`（名称以连字符开头时写成 `--profile=<名称>`），三处都没有给时不带。没有时标 `✓`；有时标 `-`：正在执行的 run 也有会话，停止前先确认没有 run 在使用它，没有 run 使用的会话会继续计费并占用设备，最长到 Device Farm 的 150 分钟上限。列举需要 us-west-2 上对这个项目的 `devicefarm:ListRemoteAccessSessions` 权限，缺这项权限时这一行说明缺什么，遇到限流、网络等其他错误时同样只标 `-`、行内给出原因与下一步；停止需要 `devicefarm:StopRemoteAccessSession`，只提交 run 的成员的最小权限里没有这一项，请有该权限的人停止。表格在窄终端里会把长链接与命令折成多行，`doctor --json` 的 `detail` 里是完整的一行。不影响退出码 |
| `provider.deploy-aws` | 查云端，且未装部署 extra、装了多个部署 provider、或装了却加载失败时 | 前两种标 `·`（部署工具链没有检查；部署 extra 只有部署方需要）；装了却加载失败标 `-`，行内给出原因，不影响退出码：提交与查询不用部署工具链，要部署时先修好它 |
| `provider.node`、`provider.cdk`、`provider.container-engine` | 查云端，部署 provider 可自检时 | Node ≥ 22、`cdk` 或 `npx`、容器引擎能否连上。三项都不是必修项：通过标 `✓`，缺失或连不上只标 `-`，不影响退出码；它们只影响 `gherkai deploy` 与 `gherkai deploy push-worker`，不影响提交与本机运行 |
| `provider.aws` | 查云端，部署 provider 的自检本身出错时，或装上的部署 provider 不提供自检时（这时都不出现上一行的三项） | 自检出错时行内给出错误原因、只标 `-`；不提供自检时标 `·`。都不影响退出码 |

云端各行中途早退不影响 `provider.*` 段，它照常查。查云端时 `--prefix`、`--region` 与 `--report-dir` 给部署这套后端、提交 run 时用的值，`--profile` 给能取到这个账号凭证的 profile。查云端时不解析 steps 目录：`--steps-dir`、`GHERKAI_STEPS_DIR` 或配置文件的 `steps-dir` 指向不存在的目录、或写的路径本身不可用时也不报错。查本机时给的 `--region` 与 `--profile` 用于 `aws.region` 一行。自检不查隧道前置。

## 安装与版本

| 症状 | 原因 | 处置 |
|---|---|---|
| 以退出码 2 结束，`引擎 novaact 的 worker 运行时未找到`（或 midscene），后面跟一句装法 | 该引擎的 worker 没装，或不在 PATH 上 | 按报错中给出的安装命令安装：Nova Act 用 `uv tool install 'gherkai[local]'`，Midscene 用 `npm i -g @gherkai/worker-midscene`。worker 装在 PATH 以外的位置时，用 `GHERKAI_WORKER_NOVAACT_CMD` / `GHERKAI_WORKER_MIDSCENE_CMD` 指定它的拉起命令 |
| 以退出码 2 结束，`引擎 X 的 worker 自述失败，拒绝运行：引擎 X 的能力自述失败（退出码 …）：…`，下一行是「（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的文件加载失败，或这个 worker 不认能力自述这个入口）」（`plan` 里写作 `plan 拒绝出结果`，`list-deterministic` 以 `list-deterministic 失败：` 开头） | worker 启动之后以非零退出码结束：多为 `steps/` 里有文件加载失败，也可能是这个 worker 不认能力自述这个入口 | 先读冒号之后 worker 自己的报错：点名了具体文件就修该文件（见下「确定性 step 加载」）；只有一句解析错误时，先用 `gherkai list-deterministic --engine <引擎> --steps-dir <一个空目录>` 排除 `steps/` 里的文件（能列出清单就是其中有文件加载失败），再按下一行换用 worker 协议版本与本机 gherkai 相同的 worker |
| 以退出码 2 结束，`引擎 X 的 worker（<拉起命令>）报出的 worker 协议版本是 …，本机 gherkai … 是 …，没有用它执行。数据版本相同的两方才能一起使用。`（本机后端的 `run`、`submit`，以及 `plan` 与 `list-deterministic`；`doctor --backend local` 的引擎行与 `list-engines` 写这一句「没有用它执行」之前的部分） | 这个 worker 的 worker 协议版本与本机 gherkai 的不同 | 换用 worker 协议版本与本机 gherkai 相同的 worker：按 `gherkai --version` 显示的发行版本安装 worker，即得到相同的协议版本（Nova Act 的 worker 随 `uv tool upgrade gherkai` 一起更新；Midscene 执行 `npm i -g @gherkai/worker-midscene@<该版本>`）。用 `GHERKAI_WORKER_NOVAACT_CMD` / `GHERKAI_WORKER_MIDSCENE_CMD` 指定了 worker 的，改指这样的 worker |
| 以退出码 2 结束，`引擎 X 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本。没有用它执行。`，或 `引擎 X 的 worker 的能力自述里的 schema_version 缺席，读不出它的 worker 协议版本。没有用它执行。`（或「不是整数」） | worker 回答了能力自述，但从回答里读不出它的 worker 协议版本：拉起的不是 gherkai 的 worker，或这个 worker 不认能力自述这个入口 | 用 `GHERKAI_WORKER_*_CMD` 指定了 worker 的，先核对它指向 gherkai 的 worker；否则按上一行换用 worker 协议版本与本机相同的 worker |
| 以退出码 2 结束，`引擎 X 的 worker 的能力自述不合 worker 协议版本 … 的约定：…。没有用它执行。`，冒号之后写明不合的是哪一项，如 `缺 targets（支持的测试目标）`、`min_grace_s（最短停止宽限）不是非负的有限数` | worker 协议版本与本机相同，能力自述的其余部分不合这个协议版本的约定 | 用 `GHERKAI_WORKER_*_CMD` 指定了自建 worker 的，按说明改正它的能力自述；否则重新安装 worker，仍出现时按文末「仍未定位到原因时」反馈问题 |
| `plan` 以退出码 2 结束，`向引擎 worker 查询确定性 step 失败，plan 拒绝出结果（否则标注静默缺失，即定制 step 被悄悄换成 AI）：引擎 X 的确定性 step 查询失败（退出码 2）：worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 … 的形态，没有回答。` | worker 的能力自述报出的协议版本与本机相同，却不接受查询确定性 step 的输入 | 用 `GHERKAI_WORKER_*_CMD` 指定了 worker 的，核对它指向的 worker；否则重新安装 worker，仍出现时按文末「仍未定位到原因时」反馈问题 |
| `要问的是引擎 X 的 worker，回答的却自称 Y` | `GHERKAI_WORKER_*_CMD` 指到了另一个引擎的 worker | 改正该环境变量，或取消设置改用已安装的 worker |
| Midscene worker 无法启动，且 `node --version` 低于 22 | `@gherkai/worker-midscene` 要求 Node ≥ 22 | 把 Node 升到 22 或更高，再重装该包 |
| `plan` 输出以「（标注降级）」开头的提示 | 某个引擎的 worker 取不到结果（没装、起不来、没有及时回应，或输出读不成：不是 UTF-8 编码的文本、不是合法的 JSON、有超出可读范围的数字），只影响命中标注；worker 以非零退出码结束、worker 协议版本不同、能力自述读不出协议版本或不合约定不在此列，`plan` 以退出码 2 结束（见上） | 不阻塞 `plan`；需要标注时把那个 worker 装上 |

只提交云端 run 的人不必装任何 worker：`submit --backend cloud` 不查本机 worker。

## 凭证与 region

| 症状 | 原因 | 处置 |
|---|---|---|
| `没解析出 region`（自检的 `aws.region` 行），或 worker 启动即报 `AWS_REGION 未设` | `--region`、`AWS_REGION`、`AWS_DEFAULT_REGION`、配置文件 `[common]` 的 `region`、`--profile` / `AWS_PROFILE`（或配置文件的 `profile`）指的 profile 配置，五处都没有 region | 任选一处设上。缺失时不会替你选一个 region |
| `本机的 AWS 配置文件与凭证文件里都没有 profile …（取自 …）：请改正这个名字，或在 AWS 配置里加上这个 profile`（自检的 `aws.region` 行，查本机与查云端都会出现）；三处都没有给 profile 时是 `本机的 AWS 配置文件与凭证文件里都没有 AWS SDK 缺省所用的 profile（取自环境变量 AWS_DEFAULT_PROFILE 或 AWS_PROFILE，设为空值的也算）…` | `--profile`、`AWS_PROFILE` 或配置文件 `[common]` 的 `profile` 给的 profile 名，在本机的 AWS 配置文件（默认 `~/.aws/config`）与凭证文件（默认 `~/.aws/credentials`）里都没有；后一种是环境变量 `AWS_DEFAULT_PROFILE` 或设为空值的 `AWS_PROFILE` 让 AWS SDK 取到的 profile 不存在 | 改正这个名字，或在 AWS 配置里加上这个 profile；后一种改正或取消设了的那个环境变量，或用 `--profile` 指定一个存在的 profile |
| `AWS 凭证不可用：…（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 [common] profile 指定的 profile，都没有给时取 AWS SDK 缺省的凭证来源）…`（自检的 `aws.identity` 行，只在查云端时出现） | 从说明点名的来源取不到可用的凭证，或凭证已过期 | 在这一来源配好 AWS 凭证（profile、环境变量、实例角色皆可），已过期的先刷新。两个引擎都用 IAM 鉴权，不需要 API key |
| 以退出码 2 结束，`AWS 身份不可用：--profile / AWS_PROFILE / 配置文件 [common] profile 指定的 profile 读不出来，或凭证链不可用：…` | `--profile`、`AWS_PROFILE` 或配置文件 `[common]` 的 `profile` 给的 profile 名不存在（拼错，或指向已删除的 profile），而 region 没有从 `--region`、`AWS_REGION`、`AWS_DEFAULT_REGION` 或配置文件 `[common]` 的 `region` 给出、只能从这个 profile 的配置里读；也可能是 AWS 的配置文件（默认 `~/.aws/config`）本身无法解析 | 改成本机已配置的 profile 名，或去掉它改用默认凭证链；AWS 配置文件无法解析时按报错里的路径修正。提示末尾附有 AWS SDK 的原始报错，写明是哪个 profile 读不出来，或哪个文件无法解析 |
| 本机运行也报凭证错 | 浏览器与模型都在云端，本机 `run` / `submit` 同样要凭证 | 配好凭证。不需要 AWS 凭证的命令只有几条，清单见[开始使用](./getting-started.md#aws-前置) |

## 模型

| 症状 | 原因 | 处置 |
|---|---|---|
| worker 日志或 `explain` 里出现 AWS 的权限被拒、模型不可用一类报错 | 该 region 未开通所用模型，或凭证缺 Bedrock、AgentCore Browser、Nova Act 的权限；本机后端的设备 run 还要 Device Farm 与应用桶的权限 | 在该 region 开通模型或补权限，本机后端所需的动作与资源见[运行测试与查看结果](./running-and-results.md#本机后端的凭证需要什么权限)。`gherkai doctor --backend local` 的 `engines.model.<引擎>` 行显示这台机器实际会用哪个模型 |
| Midscene worker 启动即退，`模型 … 不在已知家族里——无法确定该按哪种模型去驱动浏览器` | `MIDSCENE_MODEL_ID` 换成了识别不出家族的模型 | 设 `MIDSCENE_MODEL_FAMILY` 指明家族（取值见 https://midscenejs.com/model-api-setup ），或把 `MIDSCENE_MODEL_ID` 换回受支持的模型；默认值是 `us.openai.gpt-5.6-terra` |
| Nova Act 侧报模型不存在或不可用 | `NOVA_MODEL_ID` 覆盖成了该 region 没有的模型 | 取消该环境变量，回到默认的 `nova-act-v1.0` |

## 引擎与判定

| 症状 | 原因 | 处置 |
|---|---|---|
| job 判 `error`，归因是 `timeout`，说明是 `job 超时（预算 …s，已中止）` | 这个 job 的墙钟预算到点（未标 `@timeout` 的 scope 用 `--default-job-timeout`，桌面 scope 默认 300 秒，设备 scope 默认为获取预算（`[devices]` 的 `acquire-timeout-s`）加 900 秒）。前台 `run` 或 `submit --backend local` 运行期间机器休眠过，或执行它的进程被暂停过时，这段时长同样计入预算 | 因休眠或暂停到点的，原样重新运行即可，调大预算没有用。其余情形给慢的 scope 标一个大于当前预算的 `@timeout:<秒>`，或把 `--default-job-timeout` 调到大于当前预算：桌面 scope 如 `@timeout:600`；设备 scope 的缺省已是获取预算加 900 秒（获取预算为默认的 600 秒时是 1500 秒），给的值要比它大才算调高，且不得低于获取预算加 180 秒，否则在开始执行前就以退出码 2 被拒；预算最长 7200 秒（`--default-job-timeout 0` 即取这个值），超过同样被拒；也可以把长流程拆成多个 scope |
| `run` 或 `status` 的说明是「已超过允许运行的时间」，有 job 记 `skipped`、说明「这个 run 已超过允许运行的时间，job 没有启动」；或 job 记 `aborted`，说明是 `这个 run 已超过允许运行的时间，job 被中止` | 这个 run 到了允许运行到的时刻（`run_meta.deadline_at`），见[运行测试与查看结果](./running-and-results.md)「允许运行的时间」。这个时刻按全部 job 的预算串行累加，正常的 run 远在它之前结束；到达它多半是运行期间发起的机器休眠过、执行它的进程被暂停过、某次云端调用长时间没有返回，或云端后端的后台推进中断过、过了这个时刻才接着推进。说明末尾带「（已记为已结束）」的，是 `settle-runs` 或 `status --wait` 在允许运行的时间之后再过 5 分钟把它记为已结束的，执行中的 job 记 `aborted`、说明「这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）」（见下「run 一直停在 pending 或 running」）。总状态按各 job 的状态得出：有 job 出错为 `error`，否则有用例失败为 `failed`，否则为 `aborted` | 用 `--scope` 只重新运行 `skipped` 与 `aborted` 的 job，以及归因 `timeout` 的 job（休眠过的 run 里先到点的往往是 job 自己的预算，这样的 job 判 `error`、归因 `timeout`）。机读输出里找它们：`run --json` 的 `jobs` 与 `status --json` 的 `jobs[]` 都列出全部 job，按 `status` 挑出 `skipped` 与 `aborted`；归因 `timeout` 的看 `run --json` 里各 job 的 `error_type`，`status --json` 不带归因，用 `gherkai explain <run_id> --json` 里各 scope 的 `error_type` 看。运行期间让机器保持唤醒，云端后端的后台推进停住时尽早用 `status --wait` 触发它接着推进（见下「run 一直停在 pending 或 running」）。调大预算只在 job 本身确实需要更长时间时才有用 |
| 某一步记 `error` 并标 `(timeout)`，job 级归因为空 | Nova Act 的单次 AI 操作到点（默认 120 秒），不是 job 墙钟到点 | 把这一步的动作写得更细，或调高 `NOVA_ACT_TIMEOUT_S`，见[配置](./configuration.md)。调高 `--default-job-timeout` 对这种超时无效 |
| Nova Act 引擎下，非英文页面上「正文里出现某个中文词」这类文本包含断言系统性判否（同一页面上的英文词仍可靠） | Nova Act 在非英文页面上不适合做这类文本断言，提高投票次数无效 | 按[编写 .feature](./writing-features.md)的「按引擎选写法」选一种改法：改用 Midscene 引擎、把断言改写成页面级语义陈述，或改成确定性 step |
| 同一条 AI 断言两次运行的结论不同 | AI 判定本身会抖动 | 用 `--assertion-votes 3` 让每条 AI 断言判三次、取多数，或把这条判定改成确定性 step；取值与取舍见[编写 .feature](./writing-features.md)的「投票」 |
| job 判 `error`，说明以 `worker 异常：` 开头、后面写明不合的是哪一条（如 `事件行不是 JSON`、`事件行不是 UTF-8 文本`，某一项不合时写明哪一种事件的哪一项，如 `step_done 的 stepIndex 须为不超过 2 的 53 次方的非负整数，收到 -1`），再接 `事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对` | worker 发出了一条 gherkai 不接受的事件：不是 UTF-8 文本、不是 JSON，或某一项的类型或取值不合（空行、只有空白的行同样算；云端后端另核 events 表里这条记录本身的形态，说明写明是哪一个属性）。这是 worker 自身的缺陷（worker 协议版本与命令行工具不同的 worker 在执行之前就会被拦下，见上「安装与版本」）。gherkai 读到这一条即停下这个 job 的 worker，云端后端尽力停掉它仍在执行的 worker 任务；这一条之前报出的结果算数，这一条与之后的事件不采信，前台 `run`、`submit --backend local` 与云端后端相同。状态与说明跟随最先停下它的原因：这一条在先时记为 `error`；这个 job 已经超时、或这个 run 已被中止之后才读到的，状态与说明的开头按超时或中止给出，后面接 `事件流被截断：` 与这一句；这个 job 开过的会话没能确认停止时归因是 `release_failed`、后面另接会话名与到控制台核对的提示，否则归因是 `engine_error`；同一个 run 里别的 job 照常执行（给了 `--fail-fast` 时按有 job 出错处理）。`explain` 为执行中被结束、没有判定明细的 job 补取时读到这样的一条，说明之后同样追加 `事件流被截断：`、这一句与核对提示 | 这一条之后、worker 停下之前开过的远程会话可能不在记录里：需要时按目标到控制台核对并停止仍在运行的会话（桌面目标看 Amazon Bedrock AgentCore 的浏览器会话，设备目标看 Device Farm 的远程访问会话）。再看这个 job 的 worker 日志里停止之前的输出（本机的位置见本节末尾，云端见下「云端后端」）；用 `GHERKAI_WORKER_NOVAACT_CMD` / `GHERKAI_WORKER_MIDSCENE_CMD` 指定了自建 worker 的，按说明里写明的那一条核对它发出的事件；用的是 gherkai 发布的 worker 或镜像时，仍然出现就按文末「仍未定位到原因时」反馈问题 |
| 设备上要求收起键盘的那一步判 `error`，说明以 `键盘仍然显示：` 开头 | 说明的后半句写明原因：iOS 上「收起键盘」只点纯粹用来收起的控件（键盘上的 Done / 完成键、键盘上方工具栏里的 Done），这个输入框没有这样的控件；或点了控件键盘仍在；Android 上是系统的收起命令没有收起 | 输入框靠 Return 键或点空白处收起的，在用例里写明「按下 Return」或「点击输入框外的空白处」；下一步的目标没有被键盘遮住就删掉「收起键盘」；两者都不是则是被测应用自身的可用性问题，按失败处理；写法见[编写 .feature](./writing-features.md)的「设备上的软键盘」 |

判 `error` 的 job 与 step 带一个归因标记：`gherkai status` 与 `run` 的文本输出把它显示成 `(<归因>: <说明>)`，`--json` 输出里它是 `error_type` 字段（机读字段全表见 [`../internals/cli-json-contract.md`](../internals/cli-json-contract.md)）。常见的几种：

| 归因 | 含义与处置 |
|---|---|
| `timeout` | job 墙钟预算到点、这个 run 已超过允许运行的时间，或 Nova Act 的单次 AI 操作到点。见上表前三行 |
| `network_error` | 网络瞬时故障（建连失败，或中途断网）。原样重新运行通常就能过 |
| `engine_error` | worker 无法启动、运行中途崩溃，或干净退出却没交完结果。先看 worker 日志，再用 `gherkai explain <run_id>` 看已有的证据 |
| `guardrail` | Nova Act 的安全护栏拦下了这一步的操作。改写这一步的措辞，或把这条 scenario 标 `@engine:midscene` |
| `release_failed` | 有会话没能确认停止，可能仍在计费：worker 停止会话时失败或超时，或者某次建立会话的请求结果未知、收尾前也没能核实（说明里记为「结果未知的创建尝试」）。结果未知的情形是收到停止信号时建立请求还没有返回；设备目标上还包括建立请求超时、连接中断、服务返回服务端错误（HTTP 5xx），以及回应里没有会话 ARN，之后按会话名也没有找到这个会话。说明里追加一句按目标给出的提示（接在原有的失败原因之后），桌面目标为「AgentCore 浏览器会话未能确认停止，可能仍在计费，请在 Amazon Bedrock AgentCore 控制台核对并手动停止」，设备目标为「远程访问会话未能确认停止，可能仍在计费，请在设备控制台核对并手动停止」，提示之后列出未确认停止的会话名与结果未知的创建尝试。桌面目标到 Amazon Bedrock AgentCore 控制台按会话名核对这些浏览器会话、手动停止仍在运行的；设备目标到 Device Farm 控制台核对远程访问会话，云端后端也可以用 `gherkai doctor --backend cloud --prefix <前缀>` 的 `backend.devices.sessions` 行列出未结束的会话与停止命令。已报出的 scenario 结果照常保留 |
| `precheck_failed` | 测试还没有开始，重新运行结果也不会变，scope 里一条 step 都没有执行。设备目标上常见的形态：没有符合条件的设备（消息带最接近的可用系统版本）、指定的设备 ARN 被拒、安装包已不在存储桶里或没有读取权限、应用启动后立即自行退出（多半带运行环境检测，要提供关闭检测的测试包）、设备拒绝安装驱动辅助程序、服务商没有安排设备就结束了会话（消息带服务商的说明，常见于不计量方式而账号没有不计量设备槽位：改回按量或先购买槽位）。按消息改设备选择、换测试包或换设备；会话预热被拒、交给 worker 的 job 的 worker 协议版本与 worker 的不同也归这一类，见下文对应各节 |
| `acquire_timeout` | 在获取设备的等待时间内没有拿到可用设备（排队、设备繁忙或准备时间过长）。稍后重试，或在 `gherkai.toml` 的 `[devices]` 调大 `acquire-timeout-s`。应用目标在准备安装包（检查存储桶里的安装包、生成安装包的下载地址）时到期也归这一类，消息以「准备安装包时超过了获取设备的等待时间」开头：这几步正常很快就完成，到期多半是网络或 AWS 凭证来源没有响应，先确认网络连接与 AWS 凭证正常再重新运行 |
| `session_lost` | 设备的远程访问会话在执行中途结束（被人手动停止，或到达会话上限），当前 step 记 `error`、本 scope 余下的 scenario 未执行，判定不完整。缩短 scope，或核对是否有人在控制台停止了会话。会话也可能在准备设备时就已结束（获取设备、启动应用或会话预热期间），这时本 scope 的 step 都没有执行；核对是否有人在控制台停止了会话，然后重新运行 |
| `capability_unavailable` | step 级：这台设备不提供这一步需要的能力，重新运行不会变，例如需要网页上下文的确定性 step 落在不提供它的设备上、设备不支持经系统打开地址、Android 上地址含 `;`、`'`、`(`、`)` 或中文等地址中不允许的字符而没有百分号编码。按消息改写为 AI 步、改地址或换一台设备 |

本机运行时的 worker 日志：前台 `run` 直接打在终端里，每行带 `[worker <scope_id>:out]` 或 `[worker <scope_id>:err]` 前缀，前缀的颜色只用来区分来源 scope（按 job 启动顺序分配，不用红绿），不表示严重程度；加 `--quiet` 时落 `<report-dir>/<run_id>/worker.log`；`submit --backend local` 的后台进程把它写进同一目录的 `reconcile.log`。云端运行时的日志位置见下面「云端后端」。

## 确定性 step 加载

任一 step 文件加载失败即拒绝运行。各种加载失败的表现与逐条处置见[编写确定性 step](./writing-deterministic-steps.md)的「加载失败的表现」；下面两种情形不容易归因，单独列出。

| 症状 | 原因 | 处置 |
|---|---|---|
| `引擎 X 的 worker 自述失败，拒绝运行：…`，下一行是「（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的文件加载失败，或这个 worker 不认能力自述这个入口）」 | 这一句同时覆盖两种成因，真因在 worker 自己的报错里 | 先读 worker 那句报错：报错点名了具体文件就修该文件；只有一句解析错误、没有具体原因时，先用 `gherkai list-deterministic --engine <引擎> --steps-dir <一个空目录>` 排除 `steps/` 里的文件（能列出清单就是其中有文件加载失败），再按上面「安装与版本」换用 worker 协议版本与本机 gherkai 相同的 worker |
| 写了 `steps/` 却全部走 AI | 目录没被读到；Midscene 侧文件用了 `.mts` / `.mjs` 以外的扩展名（被跳过，不报错）；或正则匹配不上 step 文本 | 确认 `--steps-dir` 指对、扩展名改成 `.mts` 或 `.mjs`，再用 `gherkai list-deterministic --engine <引擎> --steps-dir <目录>` 核对清单，再对照每条的 `example` 改 step 文本 |

## 云端后端

| 症状 | 原因 | 处置 |
|---|---|---|
| `run` 以退出码 2 结束，`gherkai run 只在本机执行，不支持云端后端（… 给出的是 cloud）：要在云端后端执行，请用 gherkai submit --backend cloud 提交 …` | `run` 只在本机后端执行：命令行给了 `--backend cloud`，或项目配置文件 `[common]` 的 `backend` 设为 `cloud` | 云端后端用 `gherkai submit --backend cloud` 提交（按要提交到的后端给出 `--prefix`、`--region` 与 `--profile`），再用提交成功时给出的 `gherkai status` 命令查看进度，等结果时在它后面加 `--wait`；要在本机前台运行，去掉 `--backend cloud`，配置文件里设了 `cloud` 时在命令行上给 `--backend local` |
| `run` 以退出码 2 结束，`unrecognized arguments: --prefix …`（或 `--worker-variant`） | 这几个选项只用于云端后端，`run` 只在本机后端执行、不收它们 | 要在云端后端执行，改用 `gherkai submit --backend cloud`，这几个选项照原样写在 `submit` 上；要在本机前台运行，去掉它们 |
| 云端命令以退出码 2 结束，`unrecognized arguments: --ddb-table …`（或 `--s3-bucket`），或配置文件的 `[cloud]` 里写了 `ddb-table`、`s3-bucket` 而以退出码 2 结束 | 云端后端的表名与桶名只由 `--prefix` 推出，没有单独给表或桶起名字的选项、配置键或环境变量（环境变量 `AWS_DDB_TABLE`、`AWS_S3_BUCKET` 设了也不起作用） | 去掉这两个选项或配置键；要用另一套后端，改 `--prefix`，与部署这套后端时给 `gherkai deploy` 的值一致 |
| 云端命令以退出码 2 结束，`--report-dir 给出的报告前缀 … 与产物桶的保留前缀 definitions/ 重叠（等于它或在它之下）。…`（或 `apps/`；`submit`、`status`、`explain`、`settle-runs`、`doctor`，在读任何云端资源之前） | 云端的 `--report-dir` 是产物桶内的键前缀，`definitions/` 与 `apps/` 分别存放提交记录与安装包，报告前缀不能等于它们、也不能落在它们之下 | 换一个报告前缀（默认 `reports`），与后端所用的一致；值来自配置文件时说明里点名文件、节与键 |
| 云端命令以退出码 2 结束，`… 给出的部署前缀不能用：前缀 '…' …。前缀只许小写字母、数字与连字符，至多 47 个字符。请改用部署这套云端后端时所用的前缀后重新执行。`（`submit`、`status`、`explain`、`settle-runs`、`list-runs`、查云端的 `doctor`，在读任何云端资源之前）；或部署命令以退出码 2 结束，`… 给出的前缀 '…' …。前缀只许小写字母、数字与连字符，至多 47 个字符。`（`deploy`、`destroy`、`deploy push-worker`、`deploy list-workers`、`deploy delete-worker`，在发出任何 AWS 请求之前） | 这次用到的前缀不合取值规则：为空、含不允许的字符（如大写字母、下划线），或超过 47 个字符。说明开头点名前缀取自哪一处（`--prefix`、环境变量 `AWS_RESOURCE_PREFIX`，云端命令另有配置文件的 `[cloud] prefix`），中间写出不合之处 | 云端命令：在说明点名的那一处改用部署这套后端时所用的前缀；部署只接受合规则的前缀，不合规则的前缀下没有后端。部署命令：改用合规则的前缀，对已部署的后端执行时用部署它时所用的前缀 |
| 云端命令以退出码 2 结束，`本机 gherkai … 与这个云端后端（前缀 …，区域 …）的云端后端接口版本不同：本机 …，后端记下的是 …（后端记下的发行版本：…）。没有读写这个后端的任何 run 记录。数据版本相同的两方才能一起使用。` | 本机 gherkai 与这个后端的云端后端接口版本不同，命令在读写任何 run 之前结束。比的是是否相等，不看哪一边的发行版本更新 | 改用与后端数据版本相同的 gherkai：装上说明括号里后端记下的发行版本，或用 `uvx --from 'gherkai==<后端记下的发行版本>' gherkai …` 执行这一条命令、不改动本机安装；要让后端换上本机的数据版本，请部署方按[云端后端](./cloud-backend.md)「版本与升级」的次序部署 |
| `submit --backend cloud` 以退出码 2 结束，`本机 gherkai … 写出的 run 记录格式版本是 …，这个后端记下的是 …（后端记下的发行版本：…）。没有写下任何记录。数据版本相同的两方才能一起使用。`，或 `本机 gherkai … 的 worker 协议版本是 …，这个后端记下的是 …（…）。没有写下任何记录。…` | 云端后端接口版本相同，而本机的 run 记录格式版本或 worker 协议版本与后端的不同；没有写下任何记录 | 同上一行 |
| `submit --backend cloud` 以退出码 2 结束，`变体 … 在 … 上的镜像的 worker 协议版本是 …，后端记下的是 …（后端记下的发行版本：…；这个镜像推送于 …）。没有写下任何记录。数据版本相同的两方才能一起使用。`（每个协议版本不同的引擎一行） | 所选 variant 在这个引擎上的镜像，worker 协议版本与后端的不同 | 用 `gherkai deploy list-workers` 找一个镜像的 worker 协议版本与后端相同的 variant，用 `--worker-variant <名>` 提交；或请测试开发以后端记下的发行版本的基础镜像重新构建这个 variant（`gherkai doctor --backend cloud --prefix <前缀>` 与 `gherkai deploy list-workers` 显示这个版本），交部署方用与后端数据版本相同的 gherkai 推送 |
| 自检的 `backend.data_versions` 标 `✗`，说明以「… 与后端不同。」开头（如 `run 记录格式版本与后端不同。`），随后列出三项在后端与本机的值，如 `run 记录格式版本 后端 2、本机 3；worker 协议版本 后端 2、本机 2；云端后端接口版本 后端 1、本机 1（后端记下的发行版本：…；本机 gherkai …）` | 本机与这个后端的数据版本有一项或几项不同；其后的云端各行标 `·`（未查） | 与上面云端后端接口版本不同那一行相同：改用与后端数据版本相同的 gherkai，或请部署方按[云端后端](./cloud-backend.md)「版本与升级」的次序部署 |
| 云端命令以退出码 2 结束，说明是 `/<前缀>backend/data-versions 的内容读不懂：…（后端记下的发行版本：…；本机 gherkai …）。数据版本相同的两方才能一起使用。`；或自检的 `backend.data_versions` 标 `✗`，说明以 `/<前缀>backend/data-versions 的内容读不懂：…。` 开头，随后列出三项，后端一侧都写「后端读不懂」 | 这个参数的内容不是本机 gherkai 认得的形态（恰为三项数据版本，各是正整数），例如被手工改动过；冒号之后是原值的开头 | 请部署方核对这个参数。部署方用 `gherkai deploy` 重新部署会写下本次的数据版本；这时部署命令无法确认后端里有几个未结束的 run，要带 `--allow-data-version-change`，见[云端后端](./cloud-backend.md)「版本与升级」 |
| 提交以退出码 2 结束，`没有读到变体 … 在 … 上的有效登记（/<前缀>backend/worker-variant/<引擎>/<variant>）。请部署方用 gherkai deploy … push-worker … 推送这个变体，或改用另一个已推送的变体提交。` | 这个后端没有这个 variant 在这个引擎上可用的登记：没有推送过，或登记里的镜像、任务定义已不可用 | 改用已推送的 variant 提交（`gherkai deploy list-workers` 列出全部 variant）；或请部署方照说明里的命令推送这个 variant，步骤见[云端后端](./cloud-backend.md)的「worker 镜像 variant」 |
| 提交以退出码 2 结束，提示后端没有默认 worker 镜像 variant 指针 | 这个 prefix 下的后端还没有完成 worker 镜像的初始化，或默认指针被清掉 | 请部署方运行一次 `gherkai deploy` 完成初始化；急用时提交者用 `--worker-variant base` 显式指定 |
| `submit --backend cloud` 以退出码 2 结束，`--backend cloud 的后端缺少一项资源：用 --prefix=… 拼出的<资源> … 不存在。`，或 `--backend cloud 读不到<资源> …（用 --prefix=… 拼出）：…`；或自检的 `backend.resources` 标 `✗` | 不存在：这个前缀下部署过后端（开头的版本比对已通过），但缺了说明里点名的那一项（运行状态表、events 表、集群、某个引擎的任务定义或某个 Lambda 函数）。读不到：检查这项资源时被拒绝、被限流或网络不通 | 不存在时先核对 `--prefix` 与 region 是否与部署方给的一致；一致时请部署方核对这项资源，必要时重新运行 `gherkai deploy`。读不到时按说明里的原错误检查凭证、权限与 region；`--report-dir` 同样要与提交时一致 |
| `submit --backend cloud 写入 run … 的运行状态记录时出错（…），不确定这个 run 有没有建成。请先用 gherkai status … 查看；过几秒仍查不到这个 run 再重新提交。`（命令里没有 profile 时，「查看」之后另有一句括号里的提醒，见处置一列） | 建立 run 的最后一步出错，多为网络中断或限流：云端可能已经建成这个 run、开始执行，也可能没有 | 照抄说明里的 `gherkai status` 命令查看，它带着这次提交的前缀、region 与报告前缀，这次提交解析出了 profile 时（取自 `--profile`、环境变量 `AWS_PROFILE` 或 `gherkai.toml`）也带着它；三处都没有给 profile 时，命令之后另有一句「（这条命令没有带 profile，请在环境变量与这次提交时相同的终端里、同一个项目目录下执行，提交时给过 --config 的照样带上）」，照这句在同样的终端与目录里执行。查得到就照常等它的结果（加 `--wait`），不要重新提交，否则会多出一个 run；查不到（`未找到 run`）时过几秒再查一次，仍查不到再重新提交：刚出错时最后一次写入可能还在途中、稍后才生效，立刻查一次查不到还不足以重新提交。带 `--expose-local` 提交时隧道已随之关闭，句末会说明这一点，这个 run 如果已经建成，其中要访问被测应用的 job 会失败，需要时重新提交 |
| `submit --backend cloud 写提交记录失败（产物桶 …，用 --prefix=… 拼出）：…。没有建立 run，处理好原因之后请重新提交。`（括号里也可能是运行状态表，或两者都点名） | 写提交记录的前几步出错，这时 run 确定没有建立。点名产物桶的，是写这个 run 的 job 列表失败：提交前的检查不检查产物桶，桶不在、或凭证没有桶内 `definitions/` 前缀上的写权限时在这一步报出；点名运行状态表的，是写运行状态表失败；网络不通时分不出是哪一项，两项都点名 | 按冒号之后的原错误处理（核对桶与表在不在、凭证的写权限、region 与网络），再重新提交 |
| 云端命令（`submit`、`status`、`list-runs`、`explain`、`settle-runs`、`deploy push-worker`、`deploy list-workers`）在读写 run 之前以退出码 2 结束，说明是 `在区域 … 的 /<前缀>backend/data-versions 读不到这个后端记下的数据版本（…）。本机 gherkai … 的云端后端接口版本是 …。数据版本相同的两方才能一起使用。`；或自检的 `backend.data_versions` 标 `✗`，说明以 `在区域 … 的 /<前缀>backend/data-versions 读不到这个后端记下的数据版本。` 开头，随后列出三项，后端一侧都写「后端未记下」；读取本身失败时两者都是 `在区域 … 读取 /<前缀>backend/data-versions（这个后端记下的数据版本）失败：…` | 读不到：这个前缀、region 与所用凭证所在的账号下没有记下数据版本，常见原因是前缀或 region 与部署时不同、所用的 profile 取到的是另一个账号的凭证，或后端还没有部署；这时查询命令不说未找到 run，`list-runs` 也不列出清单。括号里写的是「后端记下的发行版本：1.4.…」时，这个前缀下记下的发行版本是 1.4，见处置一列的末句。读取失败：凭证、权限或网络不通；凭证只有部署的那个前缀下的读权限时，前缀写错也是这一句 | 先照 `submit` 给出的 `status` 命令或部署方给的值，核对 `--prefix`、region 与 `--profile`（profile 取自环境变量 `AWS_PROFILE` 或 `gherkai.toml` 时，核对这次取到的是哪一个）；都对时再确认当前凭证有读这个 SSM 参数的权限，后端还没有部署时交部署方部署。括号里后端记下的发行版本是 1.4.… 时：1.4 与 1.5 混用不受支持、不作保证，升级时命令行工具、worker 与后端一起换成 1.5 |
| 云端 job 判 `error`，报告里看不出原因 | 失败发生在容器里 | 用 `gherkai explain <run_id> --backend cloud` 看 job 的 `message` 与证据；worker 容器日志在 CloudWatch 日志组 `/<prefix>worker/<引擎>`，默认前缀下即 `/gherkai-worker/novaact` 与 `/gherkai-worker/midscene` |
| 提交以退出码 2 结束，`部署未启用设备支持` | 部署时没有建立 Device Farm 项目：部署方没有 Device Farm 权限，或后端记录的项目已被删除而又无法找回或新建 | 请部署方用有 Device Farm 权限的凭证重新运行 `gherkai deploy`；之后 `gherkai doctor --backend cloud --prefix <前缀>` 的 `backend.devices.project` 行应显示项目 ARN |
| `list-runs --backend cloud` 以退出码 2 结束，`云端后端的 run 清单索引还在建立，暂时不能列出 run。…` | AWS 还在为运行记录表建立清单所用的索引 | 稍后重试；`submit` 与 `status` 不因清单索引尚未就绪而被拦截。长时间仍是这样时，请部署方检查索引的建立进度。 |
| `list-runs --backend cloud` 以退出码 2 结束，`云端后端还没有 run 清单索引，不能列出 run。…`，或说索引 `正在被删除` | 这个后端的运行状态表上缺 run 清单索引，或索引正在被删除 | 请部署方照说明里给出的命令重新执行 `gherkai deploy` |
| `list-runs --backend cloud` 以退出码 2 结束，`读取运行状态表 … 时重试 … 次后仍有 … 个 run 没有读回（通常是读取被限流）` | 读回运行状态时被限流，为免给出缺行的清单，这次没有列出 | 稍后重试 |
| `list-runs --backend cloud 读不到运行状态表 …（表、索引、凭证、region 或权限）：…` | 运行状态表与它的索引已核对过，列出 run 时的读取出错：多为凭证缺列出 run 所需的权限，也可能是网络不通。运行状态表不存在或核对它时就读不到，是另一句（见下「其它以退出码 2 结束的错误」里运行状态表的那一行） | 权限缺的是索引上的 `dynamodb:Query` 与表上的 `dynamodb:BatchGetItem`，见[云端后端](./cloud-backend.md)「团队成员需要的最小云端权限」；其余按说明里的原错误检查网络与 region |
| `submit --backend cloud` 打出 `注：配置文件 … 的 [common] grace 本次未生效：grace 只对本机运行起作用，云端 worker 的停止宽限由部署时的 gherkai deploy --stop-timeout 决定`，照常提交 | 云端的停止宽限由部署方在部署时用 `gherkai deploy --stop-timeout` 设定，配置文件里的 `grace` 只对本机运行起作用；`--grace` 只有 `run` 有 | 不用处理，这一句只是提示。要比对部署侧设的宽限够不够，看 `gherkai doctor --backend cloud --prefix <前缀>` 的 `backend.worker.grace` 行 |

## run 一直停在 pending 或 running

`status` 或 `list-runs` 里一个 run 长时间停在 `pending` 或 `running`、进度不变也没有报错，说明执行它的那一方已经停下。

**本机后端**（前台 `run` 与 `submit --backend local` 都是）：执行这个 run 的 gherkai 进程已经退出（被结束、终端关闭、机器重启或出错退出）或被暂停，没有别的进程会接着执行它。后台推进进程出错退出时，原因在这个 run 目录里的 `reconcile.log`。用与产生这个 run 的命令相同的 `--backend` 与 `--report-dir` 执行下面任一条（`gherkai.toml` 把后端设为 `cloud` 的项目里要带 `--backend local`）：

- `gherkai settle-runs <run_id>`：执行它的进程已经退出，或已过了允许运行的时间之后再过 5 分钟时，把这个 run 记为已结束（执行中的 job 记 `aborted`、没有启动的记 `skipped`），然后照常可以 `status`、`explain`。不给 run_id 时处理这个报告目录里全部未结束的 run；先加 `--dry-run` 可以只看判断、不改动。
- `gherkai status <run_id> --wait`：等待这个 run 结束，条件成立时同样把它记为已结束，再按判定给退出码。等不出结果时它不等待、以退出码 2 结束并说明原因：运行状态记录读不出，或在 run 的目录上加锁出错而提交记录也读不出（说明的写法与处理见下「其它以退出码 2 结束的错误」）。

之后用 `--scope` 重新运行没有结果的 job。`settle-runs` 的结果是「跳过」、原因说执行它的进程还在时，这个 run 仍在执行或执行它的进程被暂停了：等它结束，或等到允许运行的时间之后再过 5 分钟。原因说运行状态记录读不出的，`settle-runs` 与 `status --wait` 都不改动它，确认不再需要之后可以手工移走这个 run 的目录；原因写出两边记录格式版本的（这个 run 的记录格式版本与本机不同），用记录格式版本与它相同的 gherkai 处理。各原因的含义见[运行测试与查看结果](./running-and-results.md)「结束停住的 run」。

**云端后端**：负责推进的云端后台任务没有继续触发。云端的 run 只由后端推进：`gherkai status <run_id> --wait`（定位参数与 `submit` 相同：`--backend cloud`、`--prefix`、`--report-dir`）不会让云端接着推进它。后端在过了允许运行的时间之后才接着推进的 run 不再启动任何 job：此前已经启动、没有留下结束记录的 job 按到点处理（被允许运行的时间截断的记 `aborted`，自己的预算先到点的判超时）；还有 job 没有启动时，它们记 `skipped`，run 带说明「已超过允许运行的时间」结束，这些 job 要重新提交。总状态都按各 job 的状态给出（见[运行测试与查看结果](./running-and-results.md)「允许运行的时间」）。后端一直没有接着推进的 run，到了允许运行的时间后端会停下它仍在执行的 job；过了允许运行的时间再过 5 分钟仍没有结束时，后端把它记为已结束：执行中的 job 记 `aborted`、没有启动的记 `skipped`，run 带说明「已超过允许运行的时间（已记为已结束）」，随后生成报告、停掉仍在执行的 worker 任务；没有结果的 job 要重新提交。后端的这一次没有做成（例如它的定时触发没有建成或没有到达）时，`gherkai status <run_id> --wait` 与 `gherkai settle-runs <run_id>`（同样的定位参数）在这个时刻之后同样把它记为已结束，所以等待中的 `status --wait` 至多等到那时；它们只改记录，仍在执行的 worker 任务由后端在 run 结束之后停掉。到了那个时刻两条命令都不改动的，多半是它的运行状态记录读不出（后端也不改动这样的记录，只停掉它仍在执行的 worker 任务），部署方可以在推进 Lambda（`<前缀>kicker`）的日志里按 run_id 查看原因。

**报告目录里有名字以 `.gherkai-creating-` 开头的目录**：这是建立 run 时用的暂存目录，建立 run 的进程在完成之前被强制结束时会留下它。它不是 run，不影响别的命令；不给 run_id 的 `gherkai settle-runs --backend local --report-dir <目录>` 会删去没有进程在使用的暂存目录，正在使用的跳过。

## 隧道（`--expose-local`）

| 症状 | 原因 | 处置 |
|---|---|---|
| `--expose-local 的取值 '…' 不是 origin：…`，随后提示只写到端口为止 | 取值要是 origin，即 `scheme://主机[:端口]`；这里含路径、查询串、片段、用户信息或空白字符，scheme 不是 `http` 或 `https`，缺少主机名，冒号之后缺少端口号或端口为 0，或主机、端口无法解析。提示里写明了是哪一种 | 只写到端口为止，例如 `http://localhost:3000`（末尾带一个斜杠也可以）；路径写在 feature 的 step 里 |
| `--expose-local 要用的隧道组件没有安装。…` | 安装 gherkai 时没有带上 tunnel 组件 | 重新安装并带上它，已经装的其它组件要一并列出：如 `uv tool install 'gherkai[local,tunnel]'`，只往云端提交时 `uv tool install 'gherkai[tunnel]'`。不需要安装 ngrok 可执行文件。前置见[测本机应用](./local-app-testing.md) |
| `--expose-local 要用的隧道组件已经安装，但无法加载：…` | tunnel 组件的安装不完整或已损坏，冒号之后是加载时的错误 | 重新安装带 tunnel 组件的 gherkai，如 `uv tool install --reinstall 'gherkai[local,tunnel]'`（组件照上一行一并列出） |
| `--expose-local 需要 ngrok 的令牌，但环境变量 NGROK_AUTHTOKEN 没有设置。…` | 执行这条命令的 shell 里没有设置 `NGROK_AUTHTOKEN`；gherkai 只从这个环境变量取令牌，`ngrok config add-authtoken` 写进 ngrok 配置文件的令牌不会被用到 | 在 ngrok dashboard 的 **Your Authtoken** 页取得令牌，`export NGROK_AUTHTOKEN=<token>` 后重新执行 |
| `隧道没有建成：这个 ngrok 账号上另一条在线的隧道占用了同一个地址（ERR_NGROK_334）。…` | 新注册的 ngrok 账号同一时间只有一条隧道能在线，这个账号上已有一条在线：另一个带 `--expose-local` 的运行，或在别处起的 ngrok | 等那条隧道下线之后再试；它属于另一个带 `--expose-local` 的 gherkai 运行时，持有它的进程退出之后它就会下线（还没结束的 run 用 `gherkai list-runs` 查看） |
| `隧道没有建成：…（ERR_NGROK_<数字>）。` | 隧道服务拒绝了这次连接，括号里是错误码、冒号之后是隧道服务给出的原因；常见的有令牌无效（`ERR_NGROK_105`，多半是填成了 **API Keys** 页上的值）、这个账号同时在线的会话数超出上限（`ERR_NGROK_108`） | 按原因处置：令牌无效时换成 **Your Authtoken** 页上的值；会话数超限时结束同一账号上别处的 ngrok 会话，或稍后再试 |
| `隧道没有建成：…。`，不带错误码 | 连不上隧道服务等原因，冒号之后是隧道服务给出的说明 | 确认本机能访问外网（代理与防火墙放行 ngrok）后重新执行 |
| `隧道没有建成：20 秒内没有连上隧道服务。请确认本机能访问外网后重新执行。` | 本机在时限内没有连上隧道服务：没有外网，或被代理、防火墙拦下 | 确认本机能访问外网后重新执行 |
| 本机后端 `--expose-local` 以退出码 2 结束，`引擎 X 的 worker 不支持本机应用测试需要的会话预热（--expose-local），没有执行。请换用支持它的引擎。`；云端后端是 `引擎 X 的变体 … 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。…` | 本机 worker 的能力自述、或所选 variant 在这个引擎上记下的能力，没有声明支持会话预热；随 gherkai 发布的两个 worker 都声明支持，本机多见于用 `GHERKAI_WORKER_*_CMD` 指定的自建 worker | 按说明换用支持它的引擎，云端另可用 `--worker-variant` 换用支持它的 variant（`gherkai deploy list-workers` 列出各 variant 是否支持会话预热） |
| run 里每个 scope 都没执行任何 step，job 的消息以「隧道会话预热」开头，或是「后端没有传来会话预热地址，没有执行这个 job。」 | 隧道的会话预热失败：令牌不被接受、会话 cookie 未通过校验、隧道已关闭或浏览器到隧道入口的网络不通；或 worker 收到的 job 带着隧道的请求头、却没有会话预热地址 | 按消息处置，见[测本机应用](./local-app-testing.md)的「常见故障」 |

以上起隧道的失败都以退出码 2 结束、不建立 run；gherkai 不另写隧道的日志文件，原因都在那一句说明里。`gherkai doctor` 不查隧道前置。取值不是 origin 的错误 `plan` 就能报出；没有安装 tunnel 组件与没有设置 `NGROK_AUTHTOKEN` 由 `run` / `submit` 在开始执行之前查出；其余隧道问题在起隧道时暴露。隧道特有的其它症状（含云端提交时隧道守护进程的几种报错）见[测本机应用](./local-app-testing.md)的「常见故障」。

## 项目配置文件与设备目标

| 症状 | 原因 | 处置 |
|---|---|---|
| `配置文件 … 里有不认识的键 …`，随后列出可用的键 | 键名拼错，或把只影响本次调用的选项写进了文件 | `[common]` 与 `[cloud]` 的键名是选项长名去掉 `--`，`[devices]` 与 `[apps]` 的键见[配置](./configuration.md)「项目配置文件」，报错里也列出了该节可用的键；只影响本次调用的选项在命令行上给 |
| `配置文件 … 不是合法的 TOML：…` | 文件语法错 | 按报出的行列改 |
| `… os-version = 18.6 要写成字符串、加引号` | 版本号写成了数字，会被当成浮点数读、末尾的 0 丢失 | 写成 `os-version = "18.6"` |
| `这个 run 里有在 Android 设备上执行的 scope，但没有指定用哪台设备` | 该平台没有任何来源给出设备 | 在 `gherkai.toml` 的 `[devices.android]` 给 `arn` 或 `os-version`，或用 `--android-device-arn`（iOS 同理）；`plan` 对此只警告 |
| `… 给的设备 ARN 形态不对：这看起来是项目 ARN、不是设备 ARN` | 把别的 ARN 贴进了设备 ARN 的位置 | 设备 ARN 形如 `arn:aws:devicefarm:<区域>::device:<设备 id>`，账号段为空；项目 ARN 形如 `arn:aws:devicefarm:<区域>:<账号>:project:<项目 id>` |
| `本机运行设备 scope 需要一个 Device Farm 项目，但没有指定` / `需要一个放安装包的 S3 桶，但没有指定` | 本机后端驱动真机要自己给项目与应用桶 | 在 `[devices]` 给 `project-arn` / `app-bucket`，或用 `--device-farm-project-arn` / `--app-bucket`、环境变量 `GHERKAI_DEVICE_FARM_PROJECT_ARN` / `GHERKAI_APP_BUCKET` |
| `注意：Device Farm 项目 … 属于账号 X，当前凭证属于账号 Y` | 项目 ARN 与当前凭证不在同一账号，多半是复制了别的环境的 ARN | 换对的项目或凭证；这条只警告不拦 |
| `注意：应用桶 … 在 <区域>，当前区域配置为 <区域>` | 应用桶不在当前区域配置（`--region`、`AWS_REGION` 或配置文件里的 `region`）所指的区域 | 不需要处理：安装包按桶所在区域处理；不想看到提示就让桶与区域配置一致 |
| 应用目标的 scope 记 `precheck_failed`，消息含 `does not exist or is not accessible` | 设备侧从存储桶下载安装包失败；这条消息本身不能确定具体原因 | 重新运行；仍失败时核对应用桶与加密密钥的访问权限，确认签发下载地址的 worker 所用 AWS 身份能读取该对象并有所需的解密权限 |
| `安装包不存在：…（配置文件 [apps.<别名>.<平台>] 的 file）` | `file` 指向的文件不在 | 路径相对配置文件所在目录，核对路径与构建产物 |
| 云端 run 的 `status` 为 `error`、状态行下有一行 `message=…`，以「后端不再执行它。」结尾：`这个 run 的记录格式版本是 …（由 gherkai … 写出），后端执行的是 …，后端不再执行它。`、`这个 run 记下的 worker 协议版本是 …，后端是 …，后端不再执行它。`、`提交记录不完整或形态不对，后端不再执行它。` 或 `提交记录没有记下 worker 镜像，后端不再执行它。`；各 job 同样是 `error`、说明是同一句，没有报告 | 后端读到了它不能执行的提交记录：这个 run 的记录格式版本或它记下的 worker 协议版本与后端的不同（多为提交与部署前后交错），或提交记录不完整、没有记下 worker 镜像。已经做完的 job 也可能记为 `error` 或没有结果 | 前两种用与后端数据版本相同的 gherkai 重新提交（见[云端后端](./cloud-backend.md)「版本与升级」）；后两种直接重新提交 |
| `status` / `explain` 以退出码 2 结束，`run … 的记录格式版本是 …（由 gherkai … 写出），本机 gherkai … 读写的是 …，没有读取它的其余记录。数据版本相同的两方才能一起使用。`（等待中的 `status --wait` 在开始等待之前给出同一句） | 这个 run 的记录格式版本与本机的不同，两个后端相同 | 用记录格式版本与它相同的 gherkai 查看，例如说明里写出它的那个发行版本（`uvx --from 'gherkai==<版本>' gherkai status …`）。记录格式版本是 0、由 gherkai 未知写出的，是 1.5 之前写出的 run：1.4 与 1.5 混用不受支持、不作保证 |
| job 判 `error`、归因为 `precheck_failed`，消息是 `交给这个 worker 的 job 是 worker 协议版本 …，这个 worker 是 …，没有执行这个 job。`（job 没有记下协议版本或记下的不是整数时另有一句），或 `交给这个 worker 的 job 不合 worker 协议版本 … 的约定：…。没有执行这个 job。` | 前一种：交给 worker 的 job 与这个 worker 的 worker 协议版本不同。后一种：协议版本相同，job 的内容不合约定 | 前一种：本机后端按「安装与版本」换用 worker 协议版本与本机 gherkai 相同的 worker；云端后端请部署方用 `gherkai deploy list-workers` 核对所用 variant 的镜像的 worker 协议版本。后一种按文末「仍未定位到原因时」反馈问题 |

## 其它以退出码 2 结束的错误

| 症状 | 原因 | 处置 |
|---|---|---|
| `未找到 run：<run_id>（--report-dir 是否与产生这个 run 的 run 或 submit 一致？）`，云端后端为 `（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）` | 查询命令读的是定位参数选定的那一处：本机后端是 `--report-dir` 指的报告目录，云端后端是 `--prefix` 与 region 所指、所用凭证所在账号里的那套后端。那一处读不到这个 run | 带上产生这个 run 的那条命令所用的值：`--backend`，本机另有 `--report-dir`，云端另有 `--prefix`、region 与 profile（云端的 `--report-dir` 不影响能否查到 run；那条命令的 profile 取自环境变量或项目配置文件时，在命令行上给出同一个 `--profile`，或在环境变量相同的终端里、同一个项目目录下执行）；提示里给出的整条命令已带着这些值。不知道 run_id 或想确认它在不在这个后端里，用同一组定位参数执行 `gherkai list-runs` |
| 命令行上同时给了 `--backend local` 与 `--prefix` 的 `doctor` 以退出码 2 结束，`--backend local 与 --prefix 不能同时给：--backend local 指定查本机，--prefix 指定查云端。要查云端，去掉 --backend local；要查本机，去掉 --prefix。` | `--backend local` 指定查本机，`--prefix` 指定查云端，两者相抵；这时不出检查项 | 要查云端，去掉 `--backend local`；要查本机，去掉 `--prefix`。项目配置文件里的 `backend = "local"` 与命令行的 `--prefix` 不相抵，按命令行查云端 |
| `无法读取本机后端的报告目录 …（请检查目录权限，或 --report-dir 是否正确）：…` | 本机后端的 `list-runs` 无法读取报告目录或其中的运行状态文件 | 核对 `--report-dir` 与目录权限 |
| `没有 scenario 匹配 …`，随后列出这个 run 的全部候选 | `--scope` / `--tags` / `--scenario` 把范围筛成了空集 | 从列出的候选里挑正确的值 |
| `没有可执行的 scenario：<文件> 里一个 scenario 都没有（常见原因：只有 Feature 头，或 Scenario Outline 的 Examples 没有数据行）` | 没有加筛选，给定的 `.feature` 里也没有任何可执行的 scenario：文件为空、只有 Feature 头、只有 Background 或不含 scenario 的 Rule，或 Scenario Outline 的 Examples 没有数据行 | 补写 scenario，或给 Examples 补上数据行；同时核对传入的路径是否是要测的那批文件 |
| `feature 语法错误（gherkin 解析失败，含行:列）` | `.feature` 文件语法有误 | 按报出的行列改；写法见[编写 .feature](./writing-features.md) |
| `报告目录 … 所在的文件系统是 …，本机后端不支持：在这样的目录上无法确认执行 run 的 gherkai 进程是否还在，没有建立 run。…`（报告目录还不存在时前半句是 `报告目录 … 还不存在，按最近一层已存在的上级 … 判断，它所在的文件系统是 …，本机后端不支持`），或 `无法判断报告目录 … 所在的文件系统（…）：…`；前台 `run` 与 `submit --backend local` 同一句，`settle-runs`（对报告目录）与 `status --wait`（对 run 的目录）给出同类说明 | 本机后端的报告目录不在受支持的本机文件系统上：网络文件系统（NFS、SMB）、FUSE 挂载、经虚拟机共享进来的目录（如 macOS 上的 Docker Desktop 从宿主挂载进容器的目录）等。判断不了时括号里写明原因，例如这台机器不是 macOS 或 Linux、读不到挂载信息 | 按说明把报告目录（`--report-dir` 选项，或配置文件里的 `report-dir`）换到清单里的本机文件系统上，在容器里执行时用容器自己的文件系统里的目录；之后的 `status`、`explain`、`list-runs` 与 `settle-runs` 给同一个值。多台机器要共用运行记录时用云端后端；判断不了、换了目录仍然判断不了时（原因在这台机器本身，如它不是 macOS 或 Linux、读不到挂载信息），同样改用云端后端。报告目录的全部要求见[运行测试与查看结果](./running-and-results.md)「本机后端的报告目录」 |
| `在报告目录 … 里给这个 run 的目录加锁失败（…），没有建立 run：不能加锁的目录上无法确认执行 run 的 gherkai 进程是否还在。…` | 报告目录所在的文件系统或访问权限不允许给 run 的目录加锁，括号里是系统给出的原因 | 按说明检查这个目录所在的文件系统与访问权限后重新执行 |
| `在报告目录 … 里准备这个 run 的目录时，连续 3 次遇到另一个进程同时在处理同一个暂存目录，没有建立 run。请稍后重新执行。` | 建立 run 时，gherkai 在报告目录里准备的目录连续几次都正被另一个进程处理，极少出现 | 稍后重新执行同一条命令 |
| `在报告目录 … 里写这个 run 的记录失败：…。还没有开始执行；…`（前台 `run` 与 `submit --backend local` 同一句） | 报告目录没有写权限，或所在磁盘已满；在开始执行之前打不开报告目录（路径上有一层是文件而不是目录、没有权限）时也是这一句 | 检查这个目录的读写权限与剩余空间后重新执行 |
| `run … 的记录已经写下，但在报告目录 … 里准备执行用的文件失败：…` | 记录写下之后，建事件记录或打开日志文件时失败（多为权限或磁盘空间）；这个 run 在记录里停在 `pending`，没有开始执行 | 检查这个目录的读写权限与剩余空间，用说明里给出的 `gherkai settle-runs <run_id> --backend local --report-dir …` 把停在 `pending` 的那个 run 记为已结束，再重新执行（经 `submit` 报出的重新提交） |
| job 状态为 `error`，说明以 `这个 job 的事件记录写不进报告目录（…），已停止这个 job；请检查报告目录所在磁盘的空间与读写权限之后重新执行` 开头，后面接 `事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对`（前台 `run` 与 `submit --backend local` 同一句；这个 job 开过的会话没能确认停止时，后面另接会话名与到控制台核对的提示） | 执行期间把 worker 的一条事件写进报告目录里的事件记录时出错（多为磁盘已满或没有写权限，括号里是原错误）。gherkai 随即停下这个 job 的 worker，状态与说明跟随最先停下它的原因：写不进在先时记为 `error`、说明以这一句开头，停下它的这段时间里按了 Ctrl-C 或别的 job 出错（给了 `--fail-fast`）也不改变它的状态与说明；这个 job 已经超时、或这个 run 已被中止之后才写不进的，状态与说明的开头按超时或中止给出，后面接 `事件流被截断：` 与这一句，再接上面那句核对提示。前台与后台相同；同一个 run 里别的 job 照常执行（给了 `--fail-fast` 时按有 job 出错处理） | 检查这个目录的读写权限与剩余空间之后重新执行这个 job。`submit --backend local` 的 `reconcile.log` 里另有 `job … 的结束状态写不进报告目录（…）` 一句时，这个 job 在记录里停在执行中、这个 run 不会自行结束：那一句末尾给出可以照抄的 `gherkai settle-runs` 整条命令（带这个 run 的标识、`--backend local` 与报告目录），处理好磁盘之后执行它把这个 run 记为已结束：后台推进进程已经退出时（磁盘已满时它随后多半也因读不出事件记录而退出，`reconcile.log` 里另有一句）立即可以，它还在时要到这个 run 的允许运行的时间之后再过 5 分钟。这样记为已结束的 job 是 `aborted`，说明与别的被记为已结束的 job 相同（见上「run 一直停在 pending 或 running」） |
| `run … 已经存在，没有重新建立。请重新执行这条命令。` | 新建的 run 与报告目录或云端里已有的 run 撞了标识，极少出现 | 重新执行同一条命令 |
| `submit --backend local` 打出 `后台推进进程在给出提交结果之前退出了，提交没有完成；它退出之前如果有输出，原因在上面。…` | `submit` 在本机起的后台推进进程在建好 run、给出结果之前退出了；它出错退出时原因打在这句之前，被系统或别的进程结束时（如 `kill -9`、内存不足）没有输出 | 有输出时按它处理好原因，没有输出时查看是什么结束了这个进程，然后重新提交；它退出之前可能已经建立了这个 run，这样的 run 没有后台进程在执行，不必等它的结果：执行说明里给出的 `gherkai settle-runs --backend local --report-dir …`，把这个报告目录里执行它的进程已不在的 run 记为已结束，同时清理建立 run 时中断留下的暂存目录 |
| `无法启动后台推进进程：…。没有提交。` | 本机起不了新进程（进程数或内存耗尽等，原因在冒号之后） | 处理报出的原因后重新提交 |
| `报告目录 … 的路径太长…` | 本机后端的报告目录解析之后（换成绝对路径、展开其中的符号链接）超过 470 字节，按文件系统编码计（一个汉字通常占 3 字节）；每个 run 的记录、事件库与产物都放在它下面，路径再长就建不出或打不开。`run`、`submit --backend local`、`status`、`explain`、`list-runs`、`settle-runs` 在访问报告目录之前先查这一项，什么都不建 | 换一个路径较短的报告目录（`--report-dir` 选项，或配置文件里的 `report-dir`），之后的查询命令给同一个值 |
| `报告目录 … 的路径里有一层名字太长…` | 报告目录路径里某一层的名字超过了所在文件系统允许的长度（还不存在、要由 gherkai 建出的那几层同样检查）；查法与上一行相同，什么都不建 | 换一个每层名字较短的报告目录 |
| `报告目录 … 的路径里有不能按 UTF-8 编码的字符…` | 本机后端的报告目录路径里有不是 UTF-8 编码的字节（说明里写成 `\xff` 的形式）；引擎 worker 报告的产物位置由这个路径拼成，要按 UTF-8 写进记录。只有 `run` 与 `submit --backend local` 在开始执行之前查这一项，什么都不建 | 换一个各层名字都按 UTF-8 编码的报告目录（`--report-dir` 选项，或配置文件里的 `report-dir`），之后的查询命令给同一个值 |
| `run … 的运行状态记录读不出（…），本命令不能显示它：…`（`status`，带不带 `--wait` 同一句，带 `--wait` 时不等待；后台推进进程因此停下时，`reconcile.log` 里是 `run … 的运行状态记录读不出，后台推进已停止：…`；前台 `run` 在执行期间或收尾时读到这样的记录，说明是 `run … 的运行状态记录读不出，执行已停止：…`，以退出码 1 结束） | 这个 run 的运行状态记录已损坏或被改动过（记录格式版本与本机不同的 run 另有一句，见上「项目配置文件与设备目标」一节） | 确认不再需要之后可以手工移走这个 run 的目录。`settle-runs` 与 `status --wait` 都不改动这样的 run |
| `run … 的运行状态记录读不出（…），本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，请部署方核对运行状态表 … 里这个 run 的记录。`（云端后端的 `status`、`explain`，带不带 `--wait` 同一句，带 `--wait` 时不等待） | 运行状态表里这个 run 的记录已被改动或损坏（由别的记录格式写出的 run 另有一句，说明两边的版本） | 请部署方核对这条记录；不要删去它。两条处置命令与后端都不改动这样的 run |
| `run … 的提交记录不存在，读不到它允许运行到什么时候。…`（或「不完整或形态不对」；云端后端的 `status --wait`，以退出码 2 结束、不等待） | 云端只能按允许运行的时间把 run 记为已结束，这个 run 的提交记录（运行状态表里的头，或产物桶 `definitions/` 下的 job 列表）不在或读不懂 | 用说明里给出的不带 `--wait` 的 `status` 命令查看它现在的状态；请部署方核对这个 run 的提交记录 |
| `--report-dir 与云端后端所用的报告前缀不一致：…`（云端后端的 `submit`、`status --wait` 与 `settle-runs`，以退出码 2 结束） | `--report-dir` 与后端两个推进 Lambda 的 `REPORT_DIR` 不一致：云端的判定明细与报告都放在后端的那个前缀之下 | 照说明改用后端的值（`--report-dir=…`）后重新执行；处置命令在这之前没有改动任何 run |
| `--backend cloud 的后端缺少一项资源：用 --prefix=… 拼出的 Lambda 函数 … 不存在。`，或 `--backend cloud 读不到 Lambda 函数 …`（云端后端的 `submit`、`status --wait` 与 `settle-runs`，以退出码 2 结束） | 提交前的检查与云端两个处置命令读后端的 Lambda 函数时，用这个 `--prefix` 与 region 找不到这个函数，或读它被拒绝、被限流、网络不通（处置命令要两个推进 Lambda 上的只读查看权限）。处置命令在这之前没有改动任何 run | 不存在时，说明点名缺的是哪个函数、名字怎样由 `--prefix` 拼出：先核对 `--prefix` 与 region 是否与部署方给的一致；一致时请部署方核对这个函数，必要时重新部署后端。读不到时按说明里的原错误检查凭证、权限与 region |
| `--backend cloud 的后端缺少一项资源：用 --prefix=… 拼出的运行状态表 … 不存在。`，或 `--backend cloud 读不到运行状态表 …（用 --prefix=… 拼出）：…`（云端后端的 `list-runs` 与不给 run_id 的 `settle-runs`，以退出码 2 结束） | 列出 run 之前核对运行状态表上的索引时，用这个 `--prefix` 与 region 找不到这张表，或读它被拒绝、被限流、网络不通。`settle-runs` 在这之前没有处理任何 run | 不存在时，说明点名缺的表与名字怎样由 `--prefix` 拼出：先核对 `--prefix` 与 region 是否与部署方给的一致；一致时请部署方核对这张表。读不到时按说明里的原错误检查凭证、权限与 region；列出 run 所需的权限见[云端后端](./cloud-backend.md)「团队成员需要的最小云端权限」 |
| `无法确认执行 run … 的 gherkai 进程是否还在（在 run 目录上加锁失败：…），它的提交记录也…，不知道它允许运行到什么时候。…`（`status --wait`，以退出码 2 结束、不等待） | 在这个 run 的目录上加锁出错（括号里是系统给出的原因，多为所在的文件系统或访问权限不允许加锁），它的提交记录（`run_meta.json`）又不存在或不完整：既无法确认执行它的进程是否还在，也不知道该等到什么时候，等下去没有结果 | 按说明检查这个 run 的目录所在的文件系统与访问权限后重新执行；只想看它现在的状态，用说明里给出的不带 `--wait` 的 `status` 命令 |
| `读写 run … 的记录失败：…` 或 `读写记录失败：…`（`settle-runs` 与 `status --wait`） | 读写 run 的记录时出错。`settle-runs` 就此停止，已处理的列在前面，出错的那个与其余的没有改动；`status --wait` 没有把这个 run 记为已结束。出错在把 run 记为已结束的那一次写入时，不论原因是哪一种，说明写的是不确定它有没有被记为已结束，重新执行同一条命令即可看到 | 照说明末尾的那一句处理：本机后端检查报告目录的读写权限或所在磁盘；云端后端按原因分别是检查凭证、权限与 region（取不到这个 run 的 job 列表时另说明权限无误时提交记录可能已不完整）、稍后重新执行（同时有别的写入、被限流、清单没有读完）、运行状态表不存在（说明点名缺的表与它的名字怎样由 `--prefix` 拼出；请部署方核对后端）、检查网络与 region |
| `读取 run … 的记录失败：取不到这个 run 的提交记录里的 job 列表（…）。本命令不能显示它；…`，或 `run … 的提交记录不存在，读不到它的 job 定义，本命令不能显示它；…`（`explain`，以退出码 2 结束、不输出任何结果） | `explain` 以提交时的 job 定义列出每个 job（没有判定明细的 job 只能从这里得到它的用例与步），读不到 job 定义就不显示半份结果。云端后端下 job 列表放在产物桶 `definitions/` 前缀下，凭证缺这个前缀上的 `s3:GetObject` 时取不到；没有桶的列举权限时，对象不在得到的也是拒绝访问，所以两种情形同一句 | 先给凭证补上 `definitions/` 前缀上的 `s3:GetObject`（见[云端后端](./cloud-backend.md)「团队成员需要的最小云端权限」），核对 `--prefix` 与 region；权限无误时这个 run 的提交记录可能已不完整，请部署方核对。提交记录不存在的，用说明里给出的 `status` 命令查看它现在的状态 |

## 仍未定位到原因时

反馈问题时请附上三项信息：`gherkai doctor --json`（带上出问题那个后端的参数）、`gherkai --version`、失败 run 的 `gherkai explain <run_id> --json`。问题反馈见 https://github.com/zhiyanliu/gherkai/issues 。

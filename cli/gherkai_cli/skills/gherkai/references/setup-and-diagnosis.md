# 环境就位与排障

本文管「装、查、卡住了怎么办」。每条命令的全部选项以 `gherkai <命令> --help` 为准；报错都带「怎么办」，先照它说的做。

## 1 装什么

| 角色 | 装法 | 得到 |
|---|---|---|
| 只提交云端 run（不在本机运行） | `uv tool install gherkai` | 只要 CLI 本体，两个 worker 都不用装（worker 运行在云端）；代价是 `plan` 会打「标注降级」 |
| 本机运行 Nova Act（推荐起点） | `uv tool install 'gherkai[local]'` | CLI 与 Nova worker 在同一环境 |
| 本机运行 Midscene | `uv tool install gherkai` + `npm i -g @gherkai/worker-midscene`（Node ≥ 22） | CLI + Midscene worker |
| 本机运行两个引擎 | `uv tool install 'gherkai[local]'` + `npm i -g @gherkai/worker-midscene`（Node ≥ 22） | CLI + 两个 worker |
| 部署方 | `uv tool install 'gherkai[deploy-aws]'`（另需 Node ≥ 22、docker） | 多出 `gherkai deploy` / `gherkai destroy` |

升级：`uv tool upgrade gherkai`（安装时带的 extras 沿用）；Midscene worker 另 `npm i -g @gherkai/worker-midscene@<CLI 版本>`。`gherkai[local]` 带的 Nova worker 与 CLI 是同一发行版本，Midscene worker 照上面的写法装同一发行版本的那一份：同一发行版本的 CLI 与 worker，worker 协议版本相同（第 6 节）。

## 2 CLI 怎么找 worker

- **Nova Act**：① 环境变量 `GHERKAI_WORKER_NOVAACT_CMD`（+ 可选 `GHERKAI_WORKER_NOVAACT_CWD`）显式指定；② 与 CLI 同一个 Python 环境；③ PATH 上的 `gherkai-worker-novaact`；④ 三级都没有、CLI 是正式发行版、机器上有 uvx 时临时拉起同版本 worker。四级都没命中：local 后端的 `run` / `submit` 与 `list-deterministic` 以退出码 2 结束并打印装法（`submit` 也在提交前就拒）；`submit --backend cloud` 不看本机 worker（它运行在云端容器里）；`plan` 不拦，只少了那个引擎的派发标注。
- **Midscene**：PATH 上的 `gherkai-worker-midscene`（`npm i -g` 的结果），或环境变量 `GHERKAI_WORKER_MIDSCENE_CMD`（+ 可选 `GHERKAI_WORKER_MIDSCENE_CWD`）显式覆写。**必须实际安装**，没有临时拉起的兜底。

`gherkai list-engines` 列出每个引擎能否使用：找到的 worker 各被启动一次，带着与 `run` 相同的 steps 目录（`--steps-dir`、环境变量 `GHERKAI_STEPS_DIR` 或 `gherkai.toml` 的 `steps-dir`），判断与 `run` / `submit --backend local` 执行之前的检查相同。`--json` 每项 `engine` / `available` / `cmd` / `cwd` / `source` / `hint` / `reason`：选引擎看 `available`；`cmd` 为 null、`hint` 有值是没找到 worker（`hint` 给出安装命令，或修正 `GHERKAI_WORKER_*_CMD` 的办法）；找到了而 `available` 为 false 时 `reason` 写原因（两边的 worker 协议版本、worker 的退出码与报错、steps 加载失败等），用到这个引擎的 `run` / `submit --backend local` 会以同一个原因、退出码 2 结束（`submit --backend cloud` 不用本机 worker）。退出码恒为 0；只有 steps 目录或配置文件有误时为 2，这时标准输出为空。

## 3 `gherkai doctor` 怎么读

只读自检，不建会话、不调模型、不花钱。输出是一张表，每项一行（终端过窄时说明列在格内折行；要机读用 `--json`），第一列是结果：`✓` 查过且通过、`✗` 必修项没过、`-` 查过而可选能力缺失（如另一个引擎没装或不可用）、`·` 未查（原因在说明列，如前面的 region 或凭证检查已失败、后端的数据版本没有通过、没装部署 extra；不影响退出码，也不表示那一部分没有问题）。

**一次只查一边**：给了 `--backend cloud` 或 `--prefix`、或 `gherkai.toml` 把后端设为 cloud 时查云端，否则查本机；另一边的各段不出现（不是标 `·`，是没有这些行）。`gherkai.toml` 写 `backend = "local"` 而命令行给了 `--prefix` 时查云端。`--backend local` 与 `--prefix` 同时给时以退出码 2 结束、不出检查项，说明给出两种改法。项目配置把后端设为 cloud 时，要看本机各行（引擎、模型、测试目标、step 条数）须加 `--backend local`。只用云端后端时，改过 steps、或 `plan` 报本机 worker 不可用，可以再执行一次查本机的 doctor，不是必做的一步。检查项按段分组：

| 段 | 查什么 | 哪一边出现 |
|---|---|---|
| `cli.*` | CLI 版本与 Python | 两边 |
| `config.*` | 本次加载的项目配置文件；没有使用时列出查找顺序 | 两边 |
| `engines.*` | 每个引擎能否使用（与 `list-engines` 的 `available` 同一个判断，不可用时说明列在拉起命令之后写原因）、至少一个可用（必修；都不可用时说明末尾给出查云端的 doctor 命令，只用云端后端时照它改查云端）、可用引擎的 worker 自报的模型与支持的测试目标 | 查本机 |
| `steps.*` | steps 目录是否存在（显式给的目录不存在即必修失败，这时不启动 worker，找到了 worker 的引擎行与 `engines.any` 标 `·`）、每个可用引擎加载了几条 step。某个引擎的 steps 加载失败时它不可用，原因在它的 `engines.<引擎>` 行，不单独让 doctor 失败 | 查本机（`--steps-dir` 可改目录；查云端不看 steps 目录） |
| `aws.*` | `aws.region`：region 解析得出、所用的 profile 在本机的 AWS 配置里存在（必修；说明写 region 取自哪一层，profile 不存在、AWS 配置读不懂、region 解析不出时失败）。`aws.identity`：凭证身份（必修） | `aws.region` 两边；`aws.identity` 只在查云端、且 `aws.region` 通过之后 |
| `backend.*` | 后端的数据版本与 CLI 比对（`backend.data_versions`）、资源齐全、报告前缀一致、默认 variant 与逐引擎镜像能否解析（`backend.worker.<引擎>`，至少一个可用的 `backend.worker.any` 必修）、本机 worker 自报的收尾宽限与云端为它设的停止宽限的对比（本机取不到的引擎不比，说明写原因）、设备支持是否已部署（`devices.project`）与项目里未结束的远程访问会话（`devices.sessions`，有残留时逐条给控制台链接与停止命令，停止前须确认没有 run 在使用它）。宽限比对与设备两行（`worker.grace`、`devices.project`、`devices.sessions`）没过时只标 `-`、不影响退出码；`aws.*` 有一行没过时这一段只有未查的 `backend.reachability`；数据版本没有通过时，其后的 `backend.resources`、`backend.worker.default`、`backend.devices.project` 标 `·` | 查云端 |
| `provider.*` | Node、cdk、容器引擎（部署方工具链）；装了部署 extra 而加载失败时只标 `-`，不影响退出码 | 查云端（没装部署 extra 时只有一行 `·`） |

退出码：全部通过为 0；有**必修项**失败为 2（非必修项失败只标出不影响退出码）。`--json` 每项给 `section` / `name` / `ok` / `required` / `skipped` / `detail`，脚本按 `required && !ok` 找阻塞项；`skipped` 为 true 的行没有检查（这时 `ok` 恒为 true），确认某一行查过且通过要看 `ok && !skipped`。`--json` 不另给这次查的是哪一边：脚本要确定查的是哪一边，就显式给出 `--backend` 或 `--prefix`。判断这次要用的引擎能不能用：查云端看默认镜像那一行 `backend.worker.<引擎>`；本机 `plan` 与 `run` 用的是本机 worker，看查本机时它的 `engines.<引擎>` 行（`--json` 下看它的 `ok`）。查本机时退出码 0 不代表两个引擎都能用：只要有一个可用，doctor 就以 0 结束，人读输出的末尾另有一句点名不可用的引擎；要区分没装与装了却不可用，读 `list-engines --json`。

## 4 凭证与 region

- 走本机 AWS 默认凭证链：profile / 环境变量 / 实例角色皆可，`--profile` 或 `AWS_PROFILE` 选 profile。**不需要任何 API key**。
- **必须能解析出 region**，按序解析：`--region` > `AWS_REGION` > `AWS_DEFAULT_REGION` > `gherkai.toml` 里 `[common]` 的 `region` > `--profile`（或 `AWS_PROFILE`、或配置文件 `[common]` 里设的 profile）指的那个 profile 配置里的 region。五处都没有才报错；缺失时不会改用任何默认 region。
- 该 region 下账号要能用这些服务：Nova Act 引擎需要 Nova Act 服务与模型 nova-act-v1.0（默认锁定；环境变量 NOVA_MODEL_ID 可换，`doctor --backend local` 会显示实际模型）；Midscene 引擎需要 Bedrock 模型 us.openai.gpt-5.6-terra（默认；环境变量 MIDSCENE_MODEL_ID 可换，`doctor --backend local` 会显示实际模型）；两者都要 AgentCore Browser。`AccessDenied` / 模型不可用多半是 region 未开通模型或凭证缺这些权限。
- 本机 `run` / `submit` 也要 AWS 凭证（浏览器与模型在云端）；只有 `plan` / `list-engines` / `list-deterministic` 与查本机的 `doctor` 纯本地：查本机的 `doctor` 只读本机的 AWS 配置核 region 与 profile，不取凭证、不发 AWS 请求，所以凭证过期或不可用时它照样通过，问题到执行时才报出。
- 本机后端上测设备目标时凭证还要有 Device Farm 的动作（含对固定资源 `arn:aws:devicefarm:us-west-2:<账号>:project:session` 的 `devicefarm:GetRemoteAccessSession`，缺它时远程访问会话能建立、Appium 会话却被拒）与应用桶的读写；按场合分的完整清单见 https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/running-and-results.md 「本机后端的凭证需要什么权限」一节。

## 5 隧道（`--expose-local`）：前置、写法、排障

**前置两样**，缺哪样都是 `run` / `submit --expose-local` 在开始执行之前以退出码 2 结束（不上传安装包、不起后台进程），且 `doctor` 两样都不查（它不碰隧道）：

- **带 tunnel 组件的 gherkai**：安装时加上 tunnel 组件，如 `uv tool install 'gherkai[local,tunnel]'`（已经装了别的组件的要一并列出），机器上不需要另装 ngrok。没装的报错说隧道组件没有安装；装了但无法加载的报错带上原因，重新安装即可。
- **ngrok 账号的 authtoken**（免费账号即够），设进环境变量 `NGROK_AUTHTOKEN`：gherkai 只认这一处，ngrok 自己的配置文件里配过的不算。取值在 ngrok 控制台的 **Your Authtoken** 页；**API Keys** 页的值起不了隧道，两者都是长随机串、肉眼分不出，填错的表现是「隧道没有建成」，报错里 ngrok 的说明会点明鉴权原因。

**取值只写到端口为止**：`--expose-local http://localhost:3000`，末尾多一个 `/` 可以接受（按不带斜杠处理）。带路径、查询串、片段或用户信息（`http://localhost:3000/app`、`http://user@localhost:3000`），或不以 `http://` / `https://` 开头的取值，`plan`、`run`、`submit` 都以退出码 2 结束，报错说这个取值「不是 origin」并给出写法；`run` / `submit` 在起隧道之前就拒绝，不产生费用。路径写进 step 文本，不写进选项值。

**写法三条**，都是导航失败的常见来源：

- **选项值与 feature 里书写的地址逐字一致**。`http://localhost:3000` 与 `http://127.0.0.1:3000` 互不匹配，大小写、端口都要一样；只替换「作为一个地址出现」的选项值（后面是路径、查询串、句末标点或正好结束），`http://localhost:30000`、`http://localhost:3000.evil/` 不会被改坏；没匹配上就不替换，云端浏览器照着原地址导航、第一步就失败，而被测应用的日志里一条请求都不会有。
- **核对方法，改完给人一并写出来**：

  ```bash
  gherkai plan features/<x>.feature --expose-local http://127.0.0.1:3000   # 「注：」行回显你给的值；把它与打印出的 step 文本逐字对照
  ```

  `plan` 只标注、不起隧道，也不检查 feature 里有没有这个地址：地址不匹配它照样以退出码 0 结束，所以对照只能靠眼睛：大小写、端口、localhost 与 127.0.0.1 都要一致。
- **一个 run 只能暴露一个地址**：重复给 `--expose-local` 不报错，只有最后一个生效，前面的地址不被替换。多个本机地址先收敛到同一个入口。
- **被测应用收到的 Host 头是隧道分配的 ngrok 域名**，不是 localhost。校验 Host 的开发服务器会在框架层拒绝：Vite 的 `server.allowedHosts`、Django 的 `ALLOWED_HOSTS`、Rails 的 host authorization 都要放行隧道域名；域名以「隧道已建立」那行给出的公网地址为准：ngrok 给每个账号分配一个固定的开发域名，后缀视账号是 `.ngrok-free.dev` 或 `.ngrok-free.app`；放行这个域名，或用与它后缀一致的通配写法（如 `.ngrok-free.dev`）。症状是请求到了应用却返回 400 或「Blocked request / host not allowed」，本机直连正常。

**隧道由谁持有、何时关闭**：隧道建在持有它的 gherkai 进程里，随该进程退出而关闭，进程怎样退出（含 `kill -9`）都一样，不用另去结束什么。`run` 由执行命令的进程持有；`submit` 由它启动的本机后台进程持有，推进到 run 结束之后退出；`submit --backend cloud` 由本机的守护进程持有，读到 run 结束时退出，读不到时最晚在这个 run 允许运行的时间过后 5 分钟退出。三种都要求**本机保持开机联网到 run 终态**。隧道断了不自动重连，受影响的 scenario 以导航失败告终，修好后重新运行。

**排障入口**：CLI 打的「隧道已建立」那行给出原始地址与替换后的公网地址（Host 放行要用它的域名）；`submit --backend cloud` 的隧道守护进程日志在系统临时目录的 `gherkai-tunnel-watch-<run_id>.log`（提交时「隧道由本机的后台进程持有」那一行给出完整路径）；`submit` 若说持有隧道的本机后台进程已经退出、隧道已不再可用，这个 run 里要访问被测应用的 job 会失败，别再等它的结果，修好报错后重新提交。

**向用户说明隧道的安全边界**：隧道存活期间被测应用可从公网访问，gherkai 为每次运行生成专用的访问令牌与会话 cookie、由 ngrok 在边缘校验，不带会话 cookie 的请求到不了本机；step 文本里只有干净的隧道地址；令牌出现在提交记录 `run_meta.json` 的预热地址里（明文，运行要读回），引擎的浏览器访问过预热地址、引擎原生产物里也可能记下它；gherkai 自己写的失败消息、`explain` 输出与 AI 证据里令牌与签名类参数显示为 `***`；引擎原生产物、云端 CloudWatch 日志里由引擎 SDK 自己写出的内容、设备目标上 Device Farm 的会话录像与 Appium 日志不脱敏，报告与日志按内部资料对待；会话 cookie 会出现在被测应用的访问日志里；只把测试实例接上隧道。

**预热失败的四种消息**（都在 `explain` 的 job 判定消息里，scope 没执行任何 step）：「隧道会话预热被拒绝：访问令牌或会话 cookie 不被边缘节点接受…」是令牌被拒（隧道已重建，或后端与命令行工具的隧道配置不一致），核对隧道配置后重新提交这次运行；「隧道会话预热被拒绝：边缘节点没有收到有效的隧道会话 cookie…」是会话 cookie 未通过校验（浏览器没有保存或没有带上会话 cookie，或隧道在预热期间重建），确认隧道仍在、浏览器允许安全 cookie，必要时换浏览器或设备后重新提交；「隧道会话预热未能确认就绪（已尝试 3 次）…」是隧道已关闭或浏览器到隧道入口的网络不通（预热的两个地址都由边缘直接响应，与本机应用是否在运行无关），确认隧道仍在后重新提交；「后端没有传来会话预热地址，没有执行这个 job。」是会话预热地址没有交到 worker，不是隧道或被测应用的问题，把这句说明与 run_id 交给人。

## 6 数据版本不一致（以退出码 2 结束）

能不能一起使用由三个数据版本判断，两边的值相等才一起使用：只比是否相等，不看哪一边更新；发行版本只写在说明里，不参与判断。

| 数据版本 | 两边是谁 | 在哪里比 |
|---|---|---|
| 云端后端接口版本 | CLI 与已部署的云端后端 | 部署时后端记下三项数据版本；`submit`、`status`（含 `--wait`）、`explain`、`list-runs`、`settle-runs`、`deploy push-worker`、`deploy list-workers` 在云端一侧的开头先读它、比这一项；`doctor --backend cloud` 的必修行 `backend.data_versions` 列出三对值 |
| run 记录格式版本 | 一个 run 的记录与读写它的 CLI | 云端 `submit` 比本机与后端的；`status`、`explain`、`status --wait` 比这个 run 记下的与本机的；`settle-runs` 跳过不同的 run；`list-runs` 照常列出、在版本列标出（第 7 节） |
| worker 协议版本 | worker 与它的执行方（本机是 CLI，云端是后端） | `run`、本机后端的 `submit`、`plan`、`list-deterministic` 执行之前比本机 worker 的，`list-engines` 与 `doctor --backend local` 把不同的引擎记为不可用；云端 `submit` 比 CLI 与所选 variant 在每个用到的引擎上的镜像各与后端的；`push-worker` 比 CLI、镜像与后端三方；`explain` 从事件流补取被中止的 job 之前比这个 run 记下的与本机的，不同时不补取、在 `aborted_hint` 里写两边的值 |

命令因数据版本不一致而结束时，说明写清是哪一个号、两边各是什么值与两边的发行版本，以「数据版本相同的两方才能一起使用。」结尾。`doctor` 照常给出其余各行，但查云端时排在 `backend.data_versions` 之后的后端各行（`backend.resources`、`backend.worker.default`、`backend.devices.project`）标 `·`、没有检查，别把它们当作通过；`list-engines` 照常列出每个引擎；两者都只在对应的行里写两边的值，不带这一句。这类问题重新运行不会变，先把说明原样告诉人，再按下面处理：

- **CLI 与云端后端不同**（接口版本不同，或云端 `submit` 说本机写出的 run 记录格式版本、本机的 worker 协议版本与这个后端记下的不同）：要与这个后端一起使用，就用说明括号里后端记下的那个发行版本：临时用 `uvx --from 'gherkai==<后端记下的发行版本>' gherkai …`（`deploy push-worker` 等部署子命令用 `'gherkai[deploy-aws]==<后端记下的发行版本>'`），不改动本机安装；长期是把本机的 gherkai 换成那个发行版本，还是由部署方把后端部署成与本机相同的数据版本，交人定（你不自己运行 `gherkai deploy`）。括号里是「未知」「后端没有记下发行版本」或「未能读取后端记下的发行版本」时没有可用的版本号，交部署方。
- **run 的记录格式版本与本机不同**（`status` / `explain` / `status --wait` 说「run <id> 的记录格式版本是 A（由 gherkai V 写出），本机 gherkai W 读写的是 B，没有读取它的其余记录。」）：用写出它的那个发行版本查看，或用当前版本重新提交。
- **本机 worker 与 CLI 不同**：装与 CLI 同一发行版本的 worker（第 1 节）；`GHERKAI_WORKER_<ENGINE>_CMD` 指着别的 worker 时修正它，或 unset 它改用已安装的 worker。
- **variant 镜像与后端不同**（云端 `submit` 说「变体 <名> 在 <引擎> 上的镜像的 worker 协议版本是 A，后端记下的是 B（…）」，每个引擎一句）：以后端记下的那个发行版本的基础镜像重新构建这个 variant 再 `push-worker`（`references/cloud-backend.md` 第 4 节），或换一个镜像的协议版本与后端相同的 variant（`gherkai deploy list-workers` 列出每个 variant 的 worker 协议版本）。
- **`push-worker` 没有推送**：说本机的 worker 协议版本与这个后端记下的不同时，按第一条；说「镜像 <引用> 的 worker 协议版本是 A，本机 gherkai V 是 B，这个后端记下的也是 B。」时，以后端记下的那个发行版本的基础镜像重新构建这个镜像。
- 与 1.4 的命令行工具、worker、后端或记录混用不受支持，也不作任何保证；升级时命令行工具、worker 与后端一起换成 1.5（后端交部署方）。

## 7 症状与处置

| 你看到 | 多半是 | 怎么办 |
|---|---|---|
| 以退出码 2 结束，说某引擎 worker 未找到 | 没装或不在 PATH | 照打印的装法装；或设 `GHERKAI_WORKER_<ENGINE>_CMD` |
| `run` / 本机后端的 `submit` / `plan` / `list-deterministic` 以退出码 2 结束、说「引擎 X 的 worker（<拉起命令>）报出的 worker 协议版本是 A，本机 gherkai V 是 B，没有用它执行。」 | 本机 worker 与 CLI 的 worker 协议版本不同 | 第 6 节「本机 worker 与 CLI 不同」 |
| 同样以退出码 2 结束，说「引擎 X 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本。」「引擎 X 的 worker 的能力自述里的 schema_version 缺席，读不出它的 worker 协议版本。」（不是整数时「缺席」换成「不是整数」）或「引擎 X 的 worker 的能力自述不合 worker 协议版本 N 的约定：…」，句末「没有用它执行。」 | 拉起的程序不是与这个 CLI 配套的 worker，或它的能力自述不完整 | 用 `list-engines --json` 的 `cmd` 与 `source` 核对拉起的是哪个程序；改用与 CLI 同一发行版本的 worker（第 1 节） |
| job 记 `precheck_failed`、说「交给这个 worker 的 job 是 worker 协议版本 A，这个 worker 是 B，没有执行这个 job。」，或说这个 job 没有记下 worker 协议版本、不合 worker 协议版本 N 的约定 | 交给 worker 的 job 与这个 worker 的协议版本不同或形态不对 | 先执行 `doctor`（云端加 `--backend cloud --prefix P`）核对 worker 与 variant 镜像，按第 6 节处理之后重新提交；核对都通过仍这样时把说明交给人 |
| `release_failed`，说明里说会话未能确认停止并列出会话名 | worker 停止会话时失败或超时，或建立会话的请求结果未知、收尾前也没能核实（收到停止信号时请求还没有返回；设备目标上还包括请求没有得到完整的回应、服务返回服务端错误（HTTP 5xx）或回应里没有会话 ARN，之后按会话名也没有找到）；会话可能仍在计费 | 把会话名与说明里的核对位置原样转告用户：桌面目标的浏览器会话在 Amazon Bedrock AgentCore 控制台，设备目标的远程访问会话在 Device Farm 控制台（云端后端也可看 `doctor --backend cloud --prefix P` 的 `devices.sessions` 行）；停止前须确认没有 run 在使用它。已报出的 scenario 结果照常可读，别靠重新运行掩盖残留会话 |
| `precheck_failed`，设备 scope 一条 step 都没执行 | 没有符合条件的设备、指定的设备 ARN 被拒、安装包不在或不可读、应用启动后立即自行退出、设备拒绝安装驱动辅助程序；重新运行不会变 | 按消息改设备选择、换测试包或换设备；应用启动即自退多半是应用带运行环境检测，要人提供关闭检测的测试包 |
| `acquire_timeout` | 在获取设备的等待时间内没拿到可用设备；消息以「准备安装包时」开头的，是应用目标在准备安装包（检查存储桶里的安装包、生成安装包的下载地址）时到期，多半是网络或 AWS 凭证来源没有响应 | 稍后重新运行，或请人在 `gherkai.toml` 的 `[devices]` 调大 `acquire-timeout-s`；准备安装包时到期的，先请人确认网络连接与 AWS 凭证正常再重新运行；等待期间可能已产生设备分钟，别连续重试 |
| `session_lost` | 远程访问会话在执行中途结束（被人手动停止，或到达会话上限），本 scope 余下的 scenario 未执行 | 判定不完整，别当用例失败汇报；缩短 scope 后重新运行，或请人核对是否有人停止了会话；会话也可能在准备设备时就已结束（获取设备、启动应用或会话预热期间），这时本 scope 的 step 都没有执行，不必缩短 scope，请人核对是否有人停止了会话后重新运行 |
| `run` 或 `status` 的说明是「已超过允许运行的时间」（`run --json` 与 `status --json` 的顶层 `message` 都是这一句），有 job 记 `skipped`、说明「这个 run 已超过允许运行的时间，job 没有启动」；或 job 记 `aborted`、说明「这个 run 已超过允许运行的时间，job 被中止」 | 这个 run 到了允许运行到的时刻（`run_meta.deadline_at`，由全部 job 的预算串行累加得出，正常的 run 远在它之前结束；前台 `run` 与 `submit` 的后台 run 都遵守它）；多半是运行期间机器休眠过、执行它的进程被暂停过、某次云端调用长时间没有返回，或 cloud 后端的后台推进中断过、过了这个时刻才用 `status --wait` 接着推进；说明末尾带「（已记为已结束）」的，是本机的 `settle-runs` 或 `status --wait` 在允许运行的时间之后再过 5 分钟把它记为已结束的 | 判定不完整，别当用例失败汇报：把 `skipped` 与 `aborted` 的 scope，以及 `error_type` 为 `timeout` 的 scope 列给人（休眠过的 run 里先到点的往往是 job 自己的预算，这样的 job 判 `error`、归因 `timeout`；`run --json` 的 `jobs` 与 `status --json` 的 `jobs[]` 都列出全部 job，按 `status` 挑；`status --json` 不带归因，用 `explain <run_id> --json` 里各 scope 的 `error_type`），用 `--scope` 收窄后重新运行；别为此给 scope 加 `@timeout`，到点是因为休眠或暂停，不是 job 本身慢 |
| step 记 `capability_unavailable` | 这台设备不提供这一步需要的能力（需要网页上下文的确定性 step、设备不支持经系统打开地址、Android 地址含没编码的 `;` `'` `(` `)` 或非 ASCII 字符） | 改写为 AI 步、改地址或换设备；重新运行不会变 |
| 设备上 step 记 `engine_error`，消息说「这一步可能已执行也可能未执行」 | 设备命令在等待时间内没有回应，本 scenario 余下的 step 未执行 | 先用 `explain` 看这一步的证据核对设备状态（AI step 看截图，确定性与导航 step 看控件摘要与原始控件树），再收窄重新运行这一条 |
| 启动时报告未设置 region 的错误 | `--region` / `AWS_REGION` / `AWS_DEFAULT_REGION` / 配置文件的 `region` / profile 配置五处都没有 region | 任选一处设上（第 4 节）；缺失时不会改用任何默认 region |
| `AccessDenied` / 模型不可用 | region 未开通模型，或凭证缺 Bedrock / AgentCore 权限 | 换 region 或补权限（第 4 节） |
| Midscene 侧某个 step 文件里的 step 全走了 AI、`list-deterministic` 清单里也没有它，且没有任何报错 | 扩展名用了 `.ts` / `.js`（收集阶段按扩展名过滤，静默跳过、不 import） | 改成 `.mts` / `.mjs` |
| `plan` / `run` / 本机后端的 `submit` 以退出码 2 结束、说「引擎 X 的 worker 自述失败，拒绝运行」（`plan` 说「plan 拒绝出结果」）并点名某个 steps 文件 | 该文件加载失败 | 修那个文件，不是 feature |
| 明明写了 `steps/` 却全走 AI | 目录没被读到或正则不匹配 | `list-deterministic --steps-dir …` 核对；对照 `example` 改 step 文本 |
| `status` / `explain` 以退出码 2 结束、说「未找到 run」；或 `list-runs` 的清单为空 | 查询读的是 `--backend` 与 `--report-dir`（本机）或 `--prefix`（云端，连同 `--region` 与所用的 profile）选定的落点，那里（云端是那里的后端）没有这个 run：这几项与**产生这个 run 的那条命令**（`run` 或 `submit`）所用的值不同，或那里确实没有、`--status` 筛选没有匹配（云端 `list-runs` 不看 `--report-dir`）。云端那里连后端都没有时是下一行 | 带上那条命令所用的值：本机是同一个报告目录（`run --report-dir out/` 之后也得 `explain <run_id> --report-dir out/`），云端照 `submit` 给出的 `status` 命令带 `--prefix` / `--region` / `--profile`（命令里没有 `--profile` 时，在环境变量与提交时相同的终端里、同一个项目目录下执行；换成另一个取到同一账号凭证的 profile 不影响）；`list-runs` 的提示点名了它查的落点（本机的目录，或云端的前缀、region 与表名），拿它与那条命令对照 |
| 云端的 `submit` / `status` / `list-runs` / `explain` / `settle-runs` 或查云端的 `doctor` 以退出码 2 结束、说「… 给出的部署前缀不能用：前缀 '…' …」；或部署命令（`deploy`，含 `--diff` 与 `--synth-only`；`destroy`、`deploy push-worker`、`deploy list-workers`、`deploy delete-worker`）以退出码 2 结束、说「… 给出的前缀 '…' …」 | 这次用到的前缀不合取值规则（只许小写字母、数字与连字符，长度有上限），说明开头点名它取自哪一处：`--prefix`、环境变量 `AWS_RESOURCE_PREFIX`，云端命令另有 `gherkai.toml` 的 `[cloud] prefix`（部署命令不读这个文件）。部署只接受合规则的前缀，这样的前缀下不会有后端；两类命令都在发出任何 AWS 请求之前就结束了 | 云端命令：在说明点名的那一处改用部署时所用的前缀（照 `submit` 给出的 `status` 命令或部署方给的值），别自己改大小写或删字符去猜；不知道该用哪个前缀时问部署方。部署命令：对已部署的后端执行 `push-worker` / `list-workers` / `destroy` 时用部署它时所用的前缀；新部署要换一个合规则的前缀，交部署方定（你不自己运行 `gherkai deploy`） |
| 云端的 `submit` / `status` / `list-runs` / `explain` / `settle-runs` / `deploy push-worker` / `deploy list-workers` 以退出码 2 结束、说「在区域 … 的 /<前缀>backend/data-versions 读不到这个后端记下的数据版本」 | 这个前缀、region 与所用凭证所在的账号下没有记下数据版本：多半是 `--prefix`、`--region` 与部署或提交时不同，或 profile 取到的是另一个账号的凭证，也可能后端还没有部署；括号里是「后端记下的发行版本：1.4.…」时，这个前缀下记下的是 1.4 的发行版本；这时不会说「未找到 run」，`list-runs` 也不出清单 | 括号里是 1.4.… 时，先确认这个前缀与 region 正是要用的后端，再按第 6 节末条处理（1.4 与 1.5 混用不受支持，交部署方用新的前缀部署 1.5 的后端）。其余情形先照 `submit` 给出的 `status` 命令（或部署方给的值）核对 `--prefix` / `--region` / `--profile`，profile 取自 `AWS_PROFILE` 或 `gherkai.toml` 时核对这次取到的是哪一个；都对仍这样，交部署方确认这个前缀与 region 下已部署后端（你不自己运行 `gherkai deploy`）。别当成数据版本不同去升级或换 CLI |
| 云端命令以退出码 2 结束、说「在区域 … 读取 /<前缀>backend/data-versions（这个后端记下的数据版本）失败：…」，或 `doctor --backend cloud` 的 `backend.data_versions` 一行是这一句 | 读这个参数本身出错：凭证、权限或网络的问题；凭证只有部署的那个前缀下的读权限时，前缀写成了另一个合取值规则的值也是这一句 | 按冒号之后的原错误核对 `--prefix`、凭证、权限与 `--region`；缺权限交人补。别当成没有部署后端或数据版本不同 |
| 云端命令以退出码 2 结束、说「本机 gherkai V 与这个云端后端（前缀 P，区域 R）的云端后端接口版本不同：…」 | 本机 CLI 与后端的云端后端接口版本不同 | 第 6 节「CLI 与云端后端不同」 |
| 云端命令以退出码 2 结束、说「/<前缀>backend/data-versions 的内容读不懂：…」 | 后端记下数据版本的那个参数内容不是三项数据版本 | 交部署方（你不自己运行 `gherkai deploy`） |
| 云端 `submit` 以退出码 2 结束、说「本机 gherkai V 写出的 run 记录格式版本是 A，这个后端记下的是 B…」或「本机 gherkai V 的 worker 协议版本是 A，这个后端记下的是 B…」，句末「没有写下任何记录。」 | 本机 CLI 与后端的这一项数据版本不同 | 第 6 节「CLI 与云端后端不同」 |
| 云端 `submit` 以退出码 2 结束、说「变体 <名> 在 <引擎> 上的镜像的 worker 协议版本是 A，后端记下的是 B…」 | 这个 variant 的镜像与后端的 worker 协议版本不同 | 第 6 节「variant 镜像与后端不同」 |
| 云端 run 记为 `error`，run 的说明是「这个 run 的记录格式版本是 A（由 gherkai V 写出），后端执行的是 B，后端不再执行它。」或「这个 run 记下的 worker 协议版本是 A，后端是 B，后端不再执行它。」 | 提交前后有人把后端部署成了别的数据版本，后端结束了这个 run | 判定不完整，别当用例失败汇报；用与后端数据版本相同的 CLI 重新提交（第 6 节） |
| 云端 `status --wait` 以退出码 2 结束、说「--report-dir 与云端后端所用的报告前缀不一致」 | 后端用的报告前缀不是命令里的 `--report-dir`（没有给时取 `reports` 或 `gherkai.toml` 里的值） | 照说明给出的值改 `--report-dir` 重新执行，之后的 `status` / `explain` 带同一个值；`submit` 给出的 `status` 命令里带着它 |
| 云端 `explain` 以退出码 2 结束、说某个 job 的判定明细读不到、「可能已被删除」 | 多半是 `--report-dir` 不是后端所用的报告前缀，明细在后端的前缀之下；带对了仍这样，才是明细确实不在 | 先带上 `submit` 所用的 `--report-dir` 再执行 `explain`，别据这句说明重新运行；带对之后仍读不到，再按说明处理 |
| 本机后端的 `run` / `submit` 以退出码 2 结束、说报告目录所在的文件系统「本机后端不支持」，或「无法判断报告目录 … 所在的文件系统」；没有建立 run | 报告目录不在受支持的本机文件系统上。你在容器里执行、项目目录是从宿主经虚拟机共享进来的（如 macOS 上的 Docker Desktop 挂载进容器的目录）时最常见；报告目录在网络文件系统或 FUSE 挂载上也是这样 | 把 `--report-dir` 换到说明里列出的本机文件系统上的目录：在容器里就用容器自己的文件系统里的目录，不放在共享进来的目录之下（报告随之只在容器里，给人汇报时写明位置）；之后的 `status` / `explain` / `list-runs` 带同一个 `--report-dir`。报告目录也不要放在文件同步服务的文件夹里（如 iCloud Drive、Dropbox）。要在多台机器之间共用运行记录时，或说明是「无法判断」、换了目录仍然判断不了时（原因在这台机器本身，如读不到挂载信息），交人决定改用云端后端 |
| `status` / `explain` / `status --wait` 以退出码 2 结束、说「run <id> 的记录格式版本是 A（由 gherkai V 写出），本机 gherkai W 读写的是 B，没有读取它的其余记录。」 | 这个 run 由 run 记录格式版本不同的 gherkai 写出 | 第 6 节「run 的记录格式版本与本机不同」 |
| `list-runs` 某行状态列是「无法读取（记录可能已损坏）」 | 这个 run 的记录格式与本机相同，而它的运行状态记录读不出 | 对这个 run_id 用 `status` 看说明；说明说 `settle-runs` 与 `status --wait` 不改动它、可以手工移走 run 目录时，把这句说明与目录位置交给人决定，你不自己移走（判定明细与报告会随之删去） |
| `list-runs` 某行版本列在写出它的版本之后标「（记录格式 N）」或「（记录格式未知）」，表格上方有对应的说明句（状态列可能是「无法读取（记录格式 N）」或「无法读取（记录格式未知）」） | 「记录格式 N」：这个 run 由 run 记录格式版本不同的 gherkai 写出，清单只列出它的状态、时刻与 job 计数，本机的 gherkai 不能查看细节或处置它；「记录格式未知」：它的提交记录不存在或读不出。版本列的「未知」是读不到写出它的版本，只作说明 | 「记录格式 N」的按第 6 节「run 的记录格式版本与本机不同」处理；「记录格式未知」的对这个 run_id 用 `status` 与 `settle-runs --dry-run`，能否查看与处置以它们给出的为准 |
| `list-runs --backend cloud` 以退出码 2 结束、说 run 清单索引「还在建立」 | AWS 还在为运行状态表建立清单所用的索引 | 稍后重试；长时间仍是这样时，请部署方检查索引的建立进度 |
| `list-runs --backend cloud` 以退出码 2 结束、说「还没有 run 清单索引」或索引「正在被删除」 | 后端缺这个索引，或它正被删除 | 交部署方照说明重新执行 `gherkai deploy`（你不自己运行） |
| `list-runs --backend cloud` 以退出码 2 结束、说重试后仍有 run 没有读回 | 读取被限流 | 稍后重试 |
| `list-runs --backend cloud` 以退出码 2 结束、说读不到运行状态表 | 这个前缀下有后端（前缀不合取值规则时先出的是上面部署前缀不能用那一句；前缀合规则而写错、或 region 写错时，先出的是上面读不到数据版本那一句），而读运行状态表出错，多为凭证缺索引上的 `dynamodb:Query`、表上的 `dynamodb:BatchGetItem` | 先核对 `--prefix` / `--region`；缺权限就交人补（清单见 https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/cloud-backend.md 「团队成员需要的最小云端权限」一节） |
| `--expose-local` 以退出码 2 结束，说隧道组件没有安装、没有令牌或隧道没有建成 | 没装带 tunnel 组件的 gherkai、或没设 `NGROK_AUTHTOKEN`、或填的是 API key、或本机没外网 | 第 5 节 |
| 以退出码 2 结束、说 `--expose-local` 的取值「不是 origin」 | 取值带了路径、查询串、片段或用户信息，或不以 `http://` / `https://` 开头 | 只写到端口为止（如 `http://localhost:3000`），路径留在 step 文本里（第 5 节） |
| 隧道已建立，每条 scenario 第一步导航就失败，应用日志里没有请求 | 选项值与 feature 书写的地址不一致（localhost 对 `127.0.0.1`、端口、大小写），地址没被替换 | 第 5 节：`plan --expose-local` 回显与 step 文本逐字对照，改成一致 |
| 请求到了应用，页面返回 400 或「host not allowed」，本机直连正常 | 开发服务器校验 Host，拒绝了隧道域名 | 第 5 节：放行隧道域名（通配写法） |
| run 中途开始每条 scenario 都导航失败 | 隧道已不在：本机关机或断网，或持有隧道的 gherkai 进程退出了 | 保持开机联网到 run 终态，修好后重新运行 |
| 收窄参数以退出码 2 结束并列出候选 | `--scope` / `--scenario` / `--tags` 筛成空集 | 从列出的候选里挑正确的值 |
| cloud 提交以退出码 2 结束、说 variant 没推过 | 某引擎缺该 `--worker-variant` | `gherkai deploy list-workers` 看有哪些；推它或换名（`references/cloud-backend.md`） |
| Nova Act 引擎下非英文页面断言判否 | 引擎语言面 | `references/engines.md` 第 1 节 |
| `plan` 打「标注降级」 | 某引擎 worker 取不到结果（没装、起不来、没有及时回应，或输出读不成：不是 UTF-8 编码的文本、不是合法的 JSON、有超出可读范围的数字），只影响标注；worker 协议版本不同或能力自述不合约定不会降级，`plan` 以退出码 2 结束（见上） | 不阻塞 plan；要标注就把那个 worker 装上 |

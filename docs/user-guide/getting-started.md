# 开始使用

开始使用 gherkai 要解决三个问题：安装什么、需要哪些 AWS 前置、第一次怎么完整运行。gherkai 把 `.feature` 里的每个 step 交给 AI 引擎，由引擎操作云端浏览器（标了 `@device` 的 scope 改为操作 AWS Device Farm 上的 Android / iOS 真机，仅 Midscene 引擎）并做出判定；需要精确判定的 step 由确定性 step 代码接管（引擎只自带导航一条，判定类的由项目自己写，见[编写确定性 step](./writing-deterministic-steps.md)）。各部件的归属见下面的 [AWS 前置](#aws-前置)。`.feature` 的写法见[编写 .feature](./writing-features.md)；执行方式与执行后端三种组合的差别与退出码见[运行测试与查看结果](./running-and-results.md)；云端后端的部署见[云端后端](./cloud-backend.md)；选项与环境变量总表见[配置](./configuration.md)；报错处置见[排错](./troubleshooting.md)。

## 按角色选安装形态

| 你要做的事                                                  | 角色             | 装什么                                                   | 需要什么凭证                                                                                                                                                       |
|-------------------------------------------------------------|------------------|----------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 写 `.feature`、提交、看结果                                   | feature 作者（QA） | `gherkai`；要在本机运行再加下面两个 worker；测本机或内网里的应用再加 tunnel 组件 | 写用例不需要凭证；运行用例需要的凭证随执行方式与执行后端而不同，见[运行测试与查看结果](./running-and-results.md)                                                     |
| 写 `steps/` 里的确定性 step、在本机验证、构建定制 worker 镜像 | 测试开发         | `gherkai[local]` + `@gherkai/worker-midscene` + 容器引擎 | 本机 AWS 凭证；不需要云端写权限，镜像交部署方推                                                                                                                      |
| 建立和维护共享的云端后端、推 worker 镜像                     | 部署方           | `gherkai[deploy-aws]` + Node ≥ 22 + 容器引擎             | AWS 账号的部署权限（CloudFormation、IAM 建角色与策略并 `PassRole`、ECR、ECS、Lambda、EventBridge、VPC、SSM 等；完整清单见[云端后端](./cloud-backend.md)）；运行用例的凭证同上 |
| 参与 gherkai 本身的开发                                     | contributor      | 克隆仓库                                                 | 见 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)                                                                                                                      |

一个人可以同时承担多个角色：本机开发时常常自己写被测应用、自己写确定性 step、自己构建镜像。团队分工时按上表拆开。

## 安装

```bash
uv tool install gherkai                       # 命令行本体
uv tool install 'gherkai[local]'              # 本体 + 在本机运行 Nova Act 引擎的 worker
uv tool install 'gherkai[local,tunnel]'       # 再加 tunnel 组件：用 --expose-local 测本机或内网里的应用
npm i -g @gherkai/worker-midscene             # 在本机运行 Midscene 引擎的 worker（需 Node ≥ 22）
uv tool install 'gherkai[deploy-aws]'         # 部署方：gherkai deploy / destroy（另需 Node ≥ 22 与容器引擎）
uvx gherkai --version                         # 免安装临时运行一次（uvx --from 'gherkai[local]' gherkai run …）
pipx install --python 3.13 --fetch-python missing gherkai   # 不用 uv 时改用 pipx；本项目要 Python ≥ 3.13
```

pipx 那一行的 `--python 3.13` 是必要的：pipx 只在请求了某个版本、而本机又没有它时才下载解释器，不指定版本就会用默认解释器，默认解释器低于 3.13 时安装失败。

Nova Act 的 worker 随 `[local]` extra 装进同一个 Python 环境，Midscene 的 worker 是 Node 包、走 npm。`npm i -g` 写入 npm 的全局目录：该目录属于系统时（如发行版自带的 Node 把全局包放在 `/usr/lib/node_modules`），安装与升级都要加 `sudo`，否则报 `EACCES`；不想用 `sudo` 就先把全局目录改到用户目录（`npm config set prefix ~/.npm-global`，并把其下的 `bin` 加进 PATH）。只用 `--backend cloud` 提交的人两个都不用装，worker 运行在云端。`gherkai list-engines` 打印本机哪个引擎能用：装好的 worker 会被启动一次、确认它能正常回答，不能用的那个在同一行写出原因，没装的那个在同一行给出安装命令；项目有自己的确定性 step 时，它与 `run` 一样读 `--steps-dir`、环境变量 `GHERKAI_STEPS_DIR` 或项目配置文件（`--config`）里的 `steps-dir`。用 pipx 或 uvx 装 extra 时，包名写成 `'gherkai[local]'`。

tunnel 组件只在用 `--expose-local` 时需要，安装时要与已经装的其它组件一并列出（只往云端提交的人写 `'gherkai[tunnel]'`）；它是 ngrok 官方的 Python SDK，机器上不需要 ngrok 可执行文件，另需在环境变量 `NGROK_AUTHTOKEN` 里给出 ngrok 账号的令牌，见[测本机应用](./local-app-testing.md)。

升级：`uv tool upgrade gherkai`（安装时带的 extra 会沿用）；Midscene worker 另外执行 `npm i -g @gherkai/worker-midscene@<CLI 版本>`。CLI 与 worker 要求同版本，CLI 与已部署的云端后端也要求同版本，不一致时的处置见[排错](./troubleshooting.md)。

刚发布的版本若在升级时提示找不到，多半是 uv 复用了缓存的软件包索引：给命令加 `--refresh`（如 `uv tool install --force --refresh 'gherkai[local]'`）即可。

上面安装涉及的发行包页面：[`gherkai`](https://pypi.org/project/gherkai/)、[`gherkai-worker-novaact`](https://pypi.org/project/gherkai-worker-novaact/)、[`@gherkai/worker-midscene`](https://www.npmjs.com/package/@gherkai/worker-midscene)、[`gherkai-deploy-aws`](https://pypi.org/project/gherkai-deploy-aws/)。

## 运行环境要求

| 组件                                | 要求                                           | 什么时候需要                                                                    |
|-------------------------------------|------------------------------------------------|---------------------------------------------------------------------------------|
| Python                              | ≥ 3.13，配 [uv](https://docs.astral.sh/uv/)     | 命令行本体与 Nova Act worker                                                    |
| Node.js                             | ≥ 22                                           | 在本机运行 Midscene worker；`gherkai deploy`                                     |
| 容器引擎                            | docker                                         | `gherkai deploy`（同步官方 worker 基础镜像）；构建与推送定制 worker 镜像           |
| [ngrok](https://ngrok.com/) 账号     | tunnel 组件（`gherkai[tunnel]`）+ 环境变量 `NGROK_AUTHTOKEN`（免费账号即可）；不需要 ngrok 可执行文件 | 仅用 `--expose-local` 测本机可达的应用时，见[测本机应用](./local-app-testing.md) |

## AWS 前置

![你的机器与 AWS 账户各持有哪些部件：命令行与本机 worker 在你的机器上，云端 worker、浏览器会话、Device Farm 真机与模型服务在 AWS 账户里，被测应用在两者之外](../diagrams/getting-started-component-ownership.svg)

图注：**本机后端**指 `--backend local`（默认），**云端后端**指 `--backend cloud`。图上两个后端的差别只有一处——worker 在哪运行：云端后端运行的是同样两个引擎，对浏览器会话、真机与模型服务做同样的事。图上的「本机 worker」按引擎分开装，Nova Act 与 Midscene 各一份，见上面的[安装](#安装)。账户归属按后端不同：本机后端用你自己的账户，云端后端用部署方建后端的那个账户（可能是团队共用）；三种组合（云端后端只有后台运行）、结果落点、权限，以及哪种组合记到谁的账户，见[运行测试与查看结果](./running-and-results.md)。要开通哪些服务、模型在哪个 region 处理见下表。确定性 step 代码不在图上：本机后端由 worker 从本机目录加载，云端后端来自 worker 镜像，见[编写确定性 step](./writing-deterministic-steps.md)。被测应用不在公网时的隧道拓扑见[测本机应用](./local-app-testing.md)。

- **凭证**走本机 AWS 默认凭证链：profile、环境变量、实例角色都可以，不需要额外的 API key。用 `--profile`、`AWS_PROFILE` 或项目配置文件 `gherkai.toml` 里 `[common]` 的 `profile` 指定 profile，按此顺序取第一个给出的。
- **必须能解析出 region**，按此顺序解析：`--region` > `AWS_REGION` > `AWS_DEFAULT_REGION` > 项目配置文件 `gherkai.toml` 里 `[common]` 的 `region` > profile 配置里的 region。五处都没有时不会自动补一个 region：命令照常开始执行，引擎会在启动时因缺 region 报错，该 scope 判为 error。
- 当前验证过的 region 是 `us-east-1`。换其它 region 之前，先确认下表中除 Device Farm 以外的服务与你要用的模型在该 region 都可用（Device Farm 只在 us-west-2 提供，设备目标总在那里建立会话，与所选 region 无关）：`gherkai doctor --backend cloud --prefix <前缀>` 报出凭证与 region 的解析结果，模型与服务的可用性在 AWS 控制台确认。
- 账号需要能用以下服务与模型（Device Farm 一行固定在 us-west-2，其余在上面解析出的 region）：

| 你要用的                              | 需要开通                                                     | 说明                                                                                                                                                                                                                                                                                               |
|---------------------------------------|--------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Midscene 引擎                         | Amazon Bedrock 上的模型 `us.openai.gpt-5.6-terra`            | 默认模型。它经跨区推理在美国境内三个 region（us-east-1 / us-east-2 / us-west-2）处理，浏览器会话与产物仍在你选的 region（设备目标的远程访问会话，以及 Device Farm 为它保留的录像与日志，在 us-west-2）。环境变量 `MIDSCENE_MODEL_ID` 可换成 Bedrock 上 Midscene 支持的其它模型                     |
| Nova Act 引擎                         | Amazon Nova Act 服务 + 模型 `nova-act-v1.0`                  | 默认固定该版本，环境变量 `NOVA_MODEL_ID` 可指定其它模型；所需的 workflow definition 首次运行时自动创建                                                                                                                                                                                             |
| 桌面网页目标（两个引擎）              | AgentCore Browser（`bedrock-agentcore`）                     | 每个桌面 scope 一个浏览器会话                                                                                                                                                                                                                                                                      |
| Android / iOS 真机目标（仅 Midscene） | AWS Device Farm（只在 us-west-2 提供，与你选的 region 无关） | 每个设备 scope 一个远程访问会话，按设备分钟计费。本机后端要自己指定 Device Farm 项目（可用 `aws devicefarm create-project --region us-west-2 --name <项目名>` 新建；应用目标另需一个放安装包的 S3 桶），见[配置](./configuration.md)；云端后端用部署时建立的项目，见[云端后端](./cloud-backend.md) |

- 在本机运行（`--backend local`）同样需要 AWS 凭证：浏览器会话、真机与模型都在云端，本机只运行 worker 进程。纯本地、不需要凭证的命令：`plan`、`list-engines`、`list-deterministic`、`skill install`，不带云端参数的 `doctor`，以及本机后端下只用本地报告目录的 `explain`、`list-runs`、`status`（含 `--wait`）与 `settle-runs`。
- 实际运行产生 AWS 费用（模型调用 + 云端浏览器会话；设备目标为 Device Farm 远程访问会话的设备分钟），以 AWS 账单为准。费用量级、以及哪种组合记到谁的账户，见[运行测试与查看结果](./running-and-results.md)。
- 用 `--backend cloud` 之前，需要有人先用 `gherkai deploy` 把云端后端建好，见[云端后端](./cloud-backend.md)。

## 用 doctor 自检

`gherkai doctor` 是只读自检：不建浏览器会话、不调模型，不产生模型费用。

```bash
gherkai doctor                                      # 只查本机
gherkai doctor --backend cloud --prefix gherkai-    # 连带查凭证、region 与云端后端（前缀与部署时一致）
```

输出是一张表，每个检查项一行，说明过长时在终端内折行。全部必修项通过时退出码为 0，任一必修项未通过时退出码为 2。加 `--json` 输出 `{ok, checks[]}`，每项含 `section` / `name` / `ok` / `required` / `skipped` / `detail`，脚本按 `required && !ok` 挑出阻塞项；`skipped` 为 true 表示这一行没有检查（这时 `ok` 恒为 true），要确认某一行查过且通过，看 `ok && !skipped`。

只查本机时的输出示例（示例机器未安装 Midscene worker，容器引擎的 daemon 未启动）：

```text
╭──────┬───────────────────────────┬─────────────────────────────────────────────────────────────────────────────────────────────────╮
│ 结果 │ 检查项                    │ 说明                                                                                            │
├──────┼───────────────────────────┼─────────────────────────────────────────────────────────────────────────────────────────────────┤
│ ✓    │ cli.version               │ gherkai <版本>，Python 3.13.14                                                                  │
│ ✓    │ config.file               │ 未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）            │
│ -    │ engines.midscene          │ 引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）…… │
│ ✓    │ engines.novaact           │ /path/to/python3 -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）               │
│ ✓    │ engines.any               │ 至少一个引擎可用                                                                                │
│ ✓    │ engines.model.novaact     │ 模型 nova-act-v1.0（本机 worker 自报）                                                          │
│ ✓    │ engines.targets.novaact   │ 支持的测试目标：桌面网页（本机 worker 自报）                                                    │
│ ✓    │ steps.dir                 │ 无 steps/ 目录：只有内建确定性 step                                                             │
│ ✓    │ steps.load.novaact        │ 1 条确定性 step（含内建）；无 steps/ 目录，仅内建                                               │
│ ·    │ aws.identity              │ 未查（给 --backend cloud 或 --prefix 才查云端）                                                 │
│ ·    │ backend.reachability      │ 未查（同上）                                                                                    │
│ ✓    │ provider.node             │ node /path/to/node                                                                              │
│ ✓    │ provider.cdk              │ /path/to/cdk                                                                                    │
│ -    │ provider.container-engine │ `docker` 在 PATH 上但连不上 daemon……                                                            │
╰──────┴───────────────────────────┴─────────────────────────────────────────────────────────────────────────────────────────────────╯

部署工具链有缺口（provider 段）：只影响 gherkai deploy / push-worker，不影响提交与本机运行

自检通过（· 为未查，原因见说明列）
```

`steps.load.*` 的条数含引擎自带的那一条，所以没有 `steps/` 目录时它也不为零。结果列的 `·` 表示这一行这次没有检查，原因写在说明列：示例只查本机，云端的两行就标 `·`，这不表示云端那部分没有问题。每一项查什么、`✗` 与 `-` 分别怎么处置，见[排错](./troubleshooting.md)。

## 上手路径一：交给 AI agent

装好命令行后，把随包发行的 agent skill 装进项目，让 Claude Code、Codex 这类 AI agent 替你写用例、执行用例、读失败证据、收窄后重新运行并汇报：

```bash
gherkai skill install                   # 装给 Claude Code：<项目>/.claude/skills/gherkai/
gherkai skill install --agent codex     # 装给 Codex：<项目>/.agents/skills/gherkai/；--agent all 两处都装
gherkai skill install --dir <项目根>     # 指定项目根（默认当前目录）
gherkai skill install --global          # 装到用户级目录，对你所有项目生效
gherkai skill install --print           # 只把正文打到标准输出，不安装
```

- 装进去的是与本机 CLI 同版本的那一份。重装是整目录替换，不留上一版残余；目标目录里如果是别的内容（不是本命令装的），命令会停下并以退出码 2 结束，不覆盖。
- 安装后会询问一次是否把提示行写进项目的 `CLAUDE.md` / `AGENTS.md`。用 `--pointer yes|no` 免交互；非交互环境默认不写，只打印那一行供你自己粘贴。
- 没装命令行也能取同一份 skill，版本自己指定：

```bash
npx skills add https://github.com/zhiyanliu/gherkai/tree/v<版本>/cli/gherkai_cli/skills/gherkai -a claude-code -a codex   # 每个 -a 一个 agent，只装一处就只写一个
```

URL 里的 `v<版本>` 填你要跟随的 CLI 版本（tag 或完整 commit 均可；不能用带斜杠的分支名，安装器会在第一个斜杠处截断 ref；`HEAD` 不是可用的 ref，安装器会报找不到分支）。不带 `/tree/…` 的仓库短写会克隆仓库默认分支，但在那里找不到这份 skill，只会找到与使用 gherkai 无关的其它 skill。它装出的目录不带版本标记：之后改用 `gherkai skill install`，命令会因为目标目录不是它装的而停下并以退出码 2 结束，先把该目录移走或删掉再装。

装完直接告诉 agent 要测什么，例如：

> 用 gherkai 给结算流程写一条用例：打开 https://shop.example.com ，把一件商品加入购物车，检查购物车里有一件商品。先 plan，再在本机运行一次，没过就把证据给我。

agent 会自己做用例预检、实际运行前把本次运行的规模报给你、失败时先读证据，再收窄重新运行。

## 上手路径二：自己敲命令

分四步完整运行第一条用例。刚安装时项目里还没有 `.feature`，先把下面这条最小用例保存为 `features/smoke.feature`：

```gherkin
Feature: 冒烟

  Scenario: 打开示例站点
    Given "https://example.com"
    Then "页面说明这个域名用于文档示例"
```

仓库里另有一组示例用例在 [`features/`](../../features/)，克隆仓库、或把其中的文件复制进你的项目就能用。`.feature` 的完整写法见[编写 .feature](./writing-features.md)。

```bash
# ① 用例预检：查看分组，以及每一步预计由确定性 step 还是 AI 执行；不连云端、不产生费用
gherkai plan features/smoke.feature

# ② 实际运行：产生模型调用与云端浏览器会话费用
AWS_REGION=us-east-1 gherkai run features/smoke.feature

# ③ 看结果：报告默认落在 reports/<run_id>/，用浏览器打开其中的 index.html
ls reports/<run_id>/

# ④ 有用例没过时读证据
gherkai explain <run_id>
```

`plan` 的输出形如：

```text
plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact
└── job scope='features/smoke.feature:3' (name='打开示例站点') engine=novaact target=desktop/web
    └── scenario 'features/smoke.feature:3'  (2 step)
        ├── [0] Given "https://example.com"  ← 确定性: 内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）
        └── [1] Then "页面说明这个域名用于文档示例"
```

这是用 Nova Act 时的输出。换成 Midscene 时，内建导航那一行的说明多一句应用目标上的做法：「内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址；应用目标上经 DeepLink 交给被测应用）」。

它给出本次运行会开几个 job（每个 job 对应一个会话：桌面网页目标是云端浏览器会话，设备目标是 Device Farm 的远程访问会话，表头的「远程访问会话」就是后者的个数）、各自用哪个引擎与测试目标（`target=` 一项，`desktop/web` 即桌面网页）、每一步走确定性 step 还是走 AI。**先 plan 后执行**：`plan` 零费用，能在实际运行产生费用之前暴露写法与配置问题。

用 `@engine:` tag 指定了引擎的用例，在本机运行要求该引擎的 worker 已安装，否则 `run` 停下并以退出码 2 结束。仓库示例里的 `engine_routing.feature` 两个 scenario 分别指定两个引擎，只装了一个引擎时改用未标 `@engine` 的用例，或用 `--scope` 只运行其中一个。

`run` 结束时打印判定汇总与报告位置，退出码即判定结果。`explain` 只读证据、从不改变判定：它按书写顺序列出每一步，把没过的那一步展开成「AI 看见了什么、为什么这么判、截图在哪」，`--json` 里另带每次提问的原文。退出码的含义、`submit` + `status` 的后台执行方式、本机与云端两个后端的差别、报告与证据的完整布局，都在[运行测试与查看结果](./running-and-results.md)。

## 下一步

| 任务                                       | 对应文档                                            |
|--------------------------------------------|-----------------------------------------------------|
| 写 `.feature`，选引擎、scope 与超时          | [编写 .feature](./writing-features.md)              |
| 写自己的确定性 step                        | [编写确定性 step](./writing-deterministic-steps.md) |
| 选执行方式与执行后端、读退出码、找报告与证据 | [运行测试与查看结果](./running-and-results.md)      |
| 测只在本机或内网可达的应用                 | [测本机应用](./local-app-testing.md)                |
| 部署团队共享的云端后端                     | [云端后端](./cloud-backend.md)                      |
| 查某个选项或环境变量                       | [配置](./configuration.md)                          |
| 报错了                                     | [排错](./troubleshooting.md)                        |

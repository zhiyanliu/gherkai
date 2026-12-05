# gherkai

用 Gherkin `.feature` 写 UI 端到端测试，交给 AI 浏览器引擎（Nova Act 或 Midscene）在云端浏览器里操作页面、判定断言；标了 `@device:android` 或 `@device:ios` 的 scope 改在 AWS Device Farm 的 Android / iOS 真机上执行（只有 Midscene 引擎支持，这类 scope 要同时标 `@engine:midscene` 或用 `--default-engine midscene`）。本包是 gherkai 的命令行入口：解析 `.feature`、按 tag 分组成可并发的 job、派给引擎执行、汇总每条用例的判定与报告。测试在你自己的 AWS 账户里运行，会产生真实 AWS 费用，金额以你的 AWS 账单为准。

## 安装

```bash
uv tool install gherkai                # 命令行本体，需 Python ≥ 3.13
uv tool install 'gherkai[local]'       # 附带在本机运行 Nova Act 引擎所需的 worker
uv tool install 'gherkai[local,tunnel]'  # 再附带隧道组件：用 --expose-local 测本机或内网里的应用
npm i -g @gherkai/worker-midscene      # 在本机运行 Midscene 引擎所需的 worker，需 Node ≥ 22
```

Midscene worker 的 worker 协议版本要与命令行的相同：用 `gherkai --version` 查版本号，再装同一版本号的 worker，`npm i -g @gherkai/worker-midscene@<版本号>`。

用 `--expose-local` 时，安装要带上 tunnel 组件（与已装的其它组件一并列出），并在环境变量 `NGROK_AUTHTOKEN` 里给出 ngrok 账号的令牌；机器上不需要 ngrok 可执行文件。

## 最小用法

```bash
export AWS_REGION=us-east-1               # 必须能解析出 region：--region、环境变量、项目配置文件 gherkai.toml 或 profile 配置
gherkai doctor --backend local            # 自检本机环境：引擎 worker、steps 目录与 region；查云端改用 --backend cloud --prefix P
gherkai plan features/checkout.feature    # 用例预检：分组与派发预期，不连云端、不产生费用
gherkai run features/checkout.feature     # 在本机起 worker 执行这个 run（浏览器与模型仍在云端）；退出码给出判定
gherkai explain <run_id>                  # 读这个 run 的每步证据，看断言为什么这么判
```

全部命令与选项以 `gherkai --help`、`gherkai <命令> --help` 为准。`plan`、`run`、`status`、`explain`、`doctor` 等命令都支持 `--json`，便于脚本与 CI 解析。

用 AI agent（如 Claude Code、Codex）操作 gherkai 的话，先执行 `gherkai skill install` 把使用说明装进你的项目，之后直接告诉 agent 要测什么。

## 文档

- 装什么、要哪些 AWS 前置、第一次怎么完整运行：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/getting-started.md
- 三种组合（执行方式 × 执行后端，云端后端只有后台运行）、结果在哪、退出码什么意思：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/running-and-results.md
- `.feature` 怎么写才能稳定运行：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/writing-features.md
- 项目配置文件 `gherkai.toml`、环境变量与选项总表：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/configuration.md
- 报错了先看哪：https://github.com/zhiyanliu/gherkai/blob/HEAD/docs/user-guide/troubleshooting.md
- 每版变更：https://github.com/zhiyanliu/gherkai/blob/HEAD/CHANGELOG.md

项目主页与问题反馈：https://github.com/zhiyanliu/gherkai#readme

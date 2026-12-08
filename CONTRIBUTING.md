# contributor 指南

> 面向 contributor：如何参与、目录结构、开发环境、测试、spike、发布，以及设计决策的存放位置。使用者文档在 [`README.md`](./README.md)（仓库首页）与 [`docs/user-guide/`](./docs/user-guide/README.md)；项目约定（沟通/文档纪律/代码纪律/工作方式）在 [`CLAUDE.md`](./CLAUDE.md)，术语在 [`CONTEXT.md`](./CONTEXT.md)，全部文档的地图在 [`docs/README.md`](./docs/README.md)。

## 如何参与

- **提 issue**：报告缺陷时附上可复现的最小 `.feature`、完整命令行与 `--json` 输出（`plan` / `run` / `status` / `explain` 均有机读形态）；提需求先写场景，再写期望的命令面。
- **提 PR**：本仓库没有常驻 `main`，开发在版本线分支上（当前分支用 `git branch -a` 查看，命名形如 `feat/v<主版本>.<次版本>-<主题>`，即下文版本线表里状态为施工中的那一条）；从该分支切出或 fork，PR 同样提回该分支；一个 PR 只做一件事。CI（`.github/workflows/ci.yml`）在 push 与 PR 上运行四项检查，清单与触发面见下文「发布与版本」节末。
- **提交前必过**：仓库根 `uv run pytest` 与 `engines/midscene` 下 `npm run typecheck:test`、`npm test` 全部通过。人读文本（注释、docstring、文档、用户可见字符串）的措辞标准在 [ADR 0045](./docs/adr/0045-documentation-layering-and-placement.md) 决策六，护栏 `cli/tests/test_code_comments.py`（注释与 docstring）、`test_technical_docs.py`（技术文档）、`test_user_docs.py` / `test_skill.py` / `test_package_readmes.py`（用户文档、skill、包页）、`test_user_facing_messages.py`（用户可见字符串）随 `uv run pytest` 一并执行。单测通过不等于结论正确：结论一旦依赖 mock 之外的真实行为（进程与信号、并发时序、真实 IO 与网络、真 AWS），按 [`CLAUDE.md`](./CLAUDE.md)「代码纪律」把验证升级为真实运行或对抗核查。
- **commit 信息用中文、按逻辑批次**：一个成块的功能或一轮修正收口、测试通过后再提交，不为每次小改动提交；多行信息用 `git commit -F <文件>`。push 的时机由操作者决定（仓库公开）。
- **改 code 前先对齐决策**：先确认相关 ADR（[`docs/adr/`](./docs/adr/)）里的契约与不变量；需要新决策时先落 ADR，再写实现。
- **设计类改动先过独立复核**：新增或反转 ADR、改契约与不变量，以及把待审批事项交人裁定之前，按 [`docs/ai-eng/peer-review.md`](./docs/ai-eng/peer-review.md) 做一次独立复核、分歧裁决与闭合确认；成批 code 落地之后也做一次，核对实现是否落实了 ADR 的设计。用 AI agent 起草方案的，首选请与起草所用模型不同厂商的只读 CLI 做同僚复核（本仓库用 Codex CLI）；没有可用的或决定不采用时，按该文的替代方式做。提交说明里写明复核方式与未采用首选方式的原因（经 PR 提交的也写进 PR 说明）。机制本身不依赖任一工具。
- **改完回头校准文档**：受影响的 ADR、`CONTEXT.md`、各包 `README.md` 与 `DEVELOPMENT.md`、`docs/` 下的页面一并修改。枚举型内容（目录树、选项表、模块清单、护栏清单）靠 `ls` / grep / `--help` 逐条比对差集，不靠通读。

## 现状与版本线

架构：**核心库 `core/`（Python）自解析 Gherkin → 分组 scope/job → 调度**，每个 scope spawn 一个**薄 worker 子进程**（Midscene 侧是 TS、Nova Act 侧是 Python），worker 遵循统一的 worker↔core 协议（ADR 0024）。`cli/` 是核心库的第一个前端（argparse + render），组合根共享层在 `runtime/`（ADR 0016「演进」节）。v0.x 的 cucumber-js/pytest-bdd 双 runner 直接执行的形态已**退役**（ADR 0016 / 0022 / 0023）。关键约束：**全栈托管在 AWS 内**（ADR 0009）；**UI 语言支持范围按引擎划分**，Midscene 不限、Nova Act 限英文（ADR 0001）。部件全景先读 [`docs/internals/architecture-overview.md`](./docs/internals/architecture-overview.md)：开头的全景图给出五层与层间指向，其后依次是各层职责、一次 run 的生命周期、本机与云端两种载体、包与发行物的对应，较下面的目录树更快建立全局认识。

| 版本线                       | 内容                                                                                                                                                                                                                                   | 状态            |
|------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------|
| v1.0 核心库                  | parse + scope 分组 + schedule + 4 ports（Engine/Run/Result/ReportStore）+ 实时写编排；双引擎薄 worker、AgentCore 会话、投票治理、RunReport、网络韧性                                                                                          | ✅ 真 AWS 端到端 |
| v1.1 云端                    | store adapter（DynamoDB/S3，StepArgument offload 以绕开 400KB 条目上限；v1.5 起改为云端提交记录的 jobs 部分整份放在产物桶里、头留在 runs 表，ADR 0030 决定六）+ Fargate/ECS 执行面（`FargateEngine` + `gherkai-deploy-aws` 的 CDK stack）；boto3 只在云端路径懒加载（库层 extra `[aws]`，CLI 硬依赖 `gherkai-runtime[aws]`，ADR 0032/0033/0037） | ✅ 真部署真运行  |
| v1.2 无状态批量运行          | `submit` 提交即返回 + `status [--wait]`；local 后端的后台推进进程 + SQLite events；cloud 后端三 Lambda 事件驱动链（kicker / reconciler / exit-observer，DDB Stream + EventBridge）；job 墙钟预算作为最终保障（ADR 0034）                        | ✅               |
| v1.3 本地应用测试 + 能力自述 | `--expose-local` ngrok 隧道（ADR 0035；v1.5 起隧道是宿主进程里经 ngrok 的 Python SDK 建立的会话、随宿主退出而关闭；鉴权原为 basic-auth 凭据每 run 轮换，v1.5 起改为令牌换 cookie，ADR 0051 决策 13）；`list-deterministic` / `plan` 派发标注（worker 注册表自述，ADR 0036）                                                                                         | ✅               |
| v1.4 分发与打包              | uv workspace 五包 + PyPI/npm 发行、git tag 版本真源、`gherkai deploy` 内嵌 IaC、worker 镜像 variant 交付（ADR 0037 / 0038）                                                                                                                 | ✅ 已发行        |
| v1.5 移动真机                | 测试目标模型（`@device` / `@app`）、Device Farm 远程访问会话、项目配置文件 `gherkai.toml`、确定性 step 多句柄、隧道改用 SDK 与令牌换 cookie（ADR 0035、0048–0053） | 施工中          |

v1 定位尚有一项验收未完成，前置条件是取得可用的真实业务系统：至少 3 个真实业务用例由 feature 作者零 step 代码写出并运行通过，同时记录每一处不得不写代码的破例。该项自 v0.x 顺延至今，目前只有探针用例（wikipedia / example.com）在验证方向。验收标准与顺延理由见 [ADR 0016](./docs/adr/0016-execution-architecture-core-lib-run-model.md)「版本切分」节，定位口径见 [ADR 0015](./docs/adr/0015-v1-positioning-smoke-not-regression.md)。

## 目录结构

```
./
├── README.md                  ← 仓库首页（门面 + 30 秒上手，使用者向）；CONTRIBUTING.md ← 本文（contributor 向）
├── CHANGELOG.md               ← 每版变更说明（使用者语言；GitHub Release 正文由它渲染，发布 gate 要求本版有节）
├── CONTEXT.md                 ← 领域术语表（glossary）
├── CLAUDE.md                  ← 项目约定（沟通/文档纪律/代码纪律/工作方式）——给 contributor 侧 AI agent 与人；根目录的 AGENTS.md 是它的符号链接，供读取 AGENTS.md 的 agent 使用
├── LICENSE                    ← 许可证（MIT）
├── pyproject.toml / uv.lock   ← uv workspace 根（成员 = core / runtime / cli / engines/novaact / deploy_aws 五个发行包）：单一 lock + 共用 dev 依赖与 pytest 配置（ADR 0037）
├── .github/                   ← CI 与发布链（workflows/{ci,release,pages}.yml + scripts/ + release_body_footer.md（GitHub Release 正文的固定块）；pages.yml = 把 docs/diagrams/ 发到 GitHub Pages；一次性人工前置与本地校验见 .github/workflows/README.md，ADR 0037 决策 8）
├── .claude/                   ← Claude Code 项目级资产（入库）：README.md（Claude Code 在本仓库的操作要点）、commands/（两条复盘入口）、settings.json + hooks/（sync-derived.sh 派生文件同步、wording-guard.sh 与 commit-gate.sh 措辞护栏、review-round-gate.sh 复核轮闸门，见下文「测试」节）、skills/doc-diagram/（作图入口）；个人配置放 .claude/settings.local.json、不入库
├── .vscode/settings.json      ← 放行中文排版符号的 unicodeHighlight（真同形字符仍高亮）
├── docs/                      ← 全部文档；按读者的分层与归位见 ADR 0045（三类读者、四个入口）
│   ├── README.md              ← 文档地图：使用者 / contributor / 想懂机理的人 / contributor 侧 AI agent 各自的入口
│   ├── adr/                   ← 架构决策记录（0001-0054，每篇带 Status 头）
│   ├── internals/             ← 机理横切解读（只讲 how、权威在 ADR + code）；篇目与主题归属见 docs/internals/README.md
│   ├── user-guide/            ← 使用者文档，一个主题一篇 owner（篇目与 owner 表见 docs/user-guide/README.md）
│   ├── ai-eng/                ← contributor 侧 AI agent 的工作文档：README.md（该层入口）+ REFERENCES.md（外部一手来源）+ {doc,code}-health-review.md（两条复盘方法）+ diagram-authoring.md（作图方法）+ peer-review.md（独立复核与同僚复核的工作约定）
│   ├── journey/               ← 任务推进的 staging 区，按需创建（过程产物，吸收进 ADR/code 后即删，见 CLAUDE.md「文档纪律」）
│   ├── presentations/         ← 演示材料：演示文稿、讲解视频、字幕与配套资料（入口 docs/presentations/README.md，制作工具在 tools/presentations/）
│   └── diagrams/              ← 文档里的图：图源 JSON + 导出 SVG + 已发布到 Pages 的可交互 HTML + index.html（各层文档共用；GitHub Pages 只发布这一个目录）
├── features/                  ← 共享 .feature（同一份两个引擎同读；通用 step 风格，QA 零代码）
│   ├── wikipedia_generic.feature / wikipedia_assertions.feature / wikipedia_robustness.feature
│   ├── wikipedia_zh.feature                ← 非英文 UI 探针：中文维基 + 中文 step，两引擎同题（ADR 0001 的测量夹具与重议复测入口）
│   ├── engine_routing.feature              ← @engine tag 路由验证
│   ├── deterministic_step.feature          ← @deterministic 确定性 step 验证（ADR 0022；配 features/steps/ 的示范 step，运行时加 --steps-dir features/steps）
│   └── concurrency_and_scope.feature       ← 手工真实运行的回归夹具：改调度/会话生命周期后重新执行以验证 ADR 0019
├── core/                      ← 窄腰核心库（发行名 gherkai-core，Python，零引擎依赖，ADR 0016）
├── runtime/                   ← 产品本体 = 组合根共享层（发行名 gherkai-runtime；ADR 0016「演进」节；cli/Lambda/WebUI 的共同地基）
├── cli/                       ← 命令行前端（发行名 gherkai，命令 gherkai；ADR 0016）；随 wheel 发行的 agent skill 位于 gherkai_cli/skills/gherkai/（ADR 0043）
├── engines/                   ← 两个可插拔引擎，与 core 平级
│   ├── midscene/              ← npm 包 @gherkai/worker-midscene（ESM）：薄 worker + 使用方 steps 文件唯一应 import 的公开 API
│   ├── novaact/               ← 发行包 gherkai-worker-novaact：薄 worker，`python -m` 入口
│   └── fixtures/              ← core、runtime 与两个引擎共读的跨语言一致性夹具（JSON）：凭据脱敏、导航地址、确定性句柄、job 行、会话预热常量、浏览器会话超时、失败原因的一行化、事件的截断、worker 的拒绝说明与 job 行的放行和拒绝的取值规则
├── deploy_aws/                ← 发行包 gherkai-deploy-aws：`gherkai deploy` 的 AWS provider（Python CDK stack + 随部署打成 asset 的三个 Lambda handler 源 + worker 镜像交付命令，ADR 0033/0034/0037/0038）
├── skills/                    ← 不是 skill 的源文件（源文件在 cli/、随 wheel 发行）：gherkai-evals/ = agent skill 的评测资产，contributor 与 AI 侧、不分发，资产清单与运行方法在 ADR 0043 决策七；结果工作区 gherkai-workspace/ 不入库
├── graphify-out/              ← 代码 + 文档知识图（供 AI agent 先查图再读源码；刷新见下文「知识图刷新」）
└── tools/                     ← 复用工具库（真实运行 / 诊断 / 校验 / 渲染，清单见下表；长期资产，见 CLAUDE.md「工作方式」）
```

每个包目录都有两份文档：`README.md` 是发行包页面（逐字发布到 PyPI/npm，只写使用者内容）、`DEVELOPMENT.md` 是该包的 contributor 文档（模块布局、从 checkout 运行、测试、ADR 指针）——[`cli/`](./cli/DEVELOPMENT.md) · [`core/`](./core/DEVELOPMENT.md) · [`runtime/`](./runtime/DEVELOPMENT.md) · [`deploy_aws/`](./deploy_aws/DEVELOPMENT.md) · [`engines/novaact/`](./engines/novaact/DEVELOPMENT.md) · [`engines/midscene/`](./engines/midscene/DEVELOPMENT.md)。**文件级的模块布局只在各包 `DEVELOPMENT.md` 维护**，上面的目录树停在包级、不复述：两处并存必然漂移。

`tools/` 里的工具（做真实运行、诊断、校验之前先检索本目录，避免重复实现；每个脚本的头注释写明用途、前置与判读；篇幅超过头注释的工具另有同目录手册 `tools/<name>.md`，属 contributor 文档、随脚本一起维护，下表为索引）：

| 工具                                            | 用途                                                                                                                                                                                                         |
|-------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `e2e_harness.py`（用法与判读见 `e2e_harness.md`） | worker 端到端真实运行：真 spawn worker、真事件流、真会话，可注入中断时机；opt-in、不进 pytest、产生真实 AWS 费用                                                                                                        |
| `device_reprobe.mts`（用法与判读见 `device_reprobe.md`） | Midscene 设备模块的真机重新探测：经设备侧接缝在一台真机上建远程访问会话，逐项记下能力探测结果、逐个执行驱动适配器快照里的原语，与命令契约快照和控件树样例做差集、写成能力矩阵；产生设备分钟费用，`--offline` 方式不连设备、只核对工具自身 |
| `image_token_probe.mts`（用法与判读见 `image_token_probe.md`） | 图片 token 探针：同一张截图缩到不同尺寸后向生产模型发请求、记 `prompt_tokens`，核服务端是否按发出的尺寸计费与缩放能省多少（截图缩放评估的离线第一步，结论在 ADR 0052 被拒方案节；换模型时重议用）；产生少量模型费用 |
| `ecs_task_timing.py`                            | 采集 ECS task 生命周期的时间字段，标定 SIGTERM 到退出的真实墙钟耗时（用于校准 grace / stopTimeout）                                                                                                             |
| `events_wallclock.py`                           | 从 events 表还原 worker emit 时刻，计算单 act 墙钟分布（用于校准 grace margin）                                                                                                                                 |
| `workers_real_aws/`（用法与判读见 `workers_real_aws/README.md`） | worker 镜像交付测试的真实账户装置：把 `deploy_aws/tests/test_workers.py` 的用例原样对真实账户的 ECS、SSM、ECR、DynamoDB 执行（另带三条只在真实账户上执行的补充用例），每条用例一套独立前缀的临时资源、用完即清，`--sweep` 按令牌清扫残留；收尾失败或被中断、同前缀残留、参与方线程残留与被测代码复制请求的字段缺失在终端摘要里单独列出，并让会话以非零退出码结束（线程残留时跳过该用例的清理并立即终止）；缺省是不连 AWS 的 moto 自检，真实账户模式须显式打开并给出一个已有的执行角色，任何模式下都不触碰 IAM；全量约四十分钟、产生少量 AWS 费用 |
| `ddb_capacity.py`                               | 在本进程内执行一条 gherkai 命令，逐条记下它发出的 DynamoDB 请求的读写消耗（操作、表、索引、Limit、返回条数、表与各 GSI 的读写单位，响应未完整细分时单列为未细分）并给合计（只记本进程发出、且返回了消耗字段的请求，命令触发的 Lambda 与 worker 里的读写不在其内，未返回消耗与失败的请求单独标出、不当作零）；报告只写进文件（`--report` 文本、`--json` 机读，至少给一个），本工具不往 stdout 与 stderr 写任何内容，以免改变命令的输出与结果（比较过的情形与已知的差别见脚本头注释）；报告路径有问题时在执行命令之前以用法错误结束，命令没有执行；对请求只加 `ReturnConsumedCapacity` 参数 |
| `build_diagrams.mjs`                            | 文档图两段式构建：`docs/diagrams/*.json` 经 `archify deliver` 生成可交互 HTML（确定性渲染）→ 无头 Chrome 从 HTML 导出 SVG（`--png` 另外导出 PNG 供目视检查）；依赖 `engines/midscene` 的 Playwright 与本机 Chrome（见下文「图」） |
| `render_skill_contract.py`                      | 把 `--json` 契约页确定性转换为 agent skill 里的副本（ADR 0043 决策四）                                                                                                                                        |
| `doc_rules_check.py`                            | 人读文本的措辞与悬空指针护栏命令行入口：`--changed` 只报本次改动的行、`--staged` 扫暂存区、`--uncommitted` 扫暂存区、工作区改动与未跟踪文件的并集（hook 与提交闸门调用它；规则在 `cli/tests/_doc_rules.py`，见下文「测试」节「护栏三层」段） |
| `git-hooks/pre-commit`                          | 可选的 git 提交闸门（`git config core.hooksPath tools/git-hooks` 启用），与 Claude Code 的提交闸门共用同一份规则 |
| `presentations/` | 演示材料的生图、配音、视频更新工具；用法见 [媒体工具说明](https://github.com/zhiyanliu/gherkai/blob/HEAD/tools/presentations/README.md)，定位、视觉、口播与交付约定见 [演示制作规范](https://github.com/zhiyanliu/gherkai/blob/HEAD/tools/presentations/production.md) |
| `graphify_refresh.sh`                           | 知识图的 LLM 侧刷新（见下文「知识图刷新」）                                                                                                                                                                      |
| `codex_usage.py`                                | 按轮次汇总 Codex 会话（连同它的子代理，默认同时查找活动目录与归档目录里的记录）的用量分项，给出复核者上下文占模型窗口的比例并注明读数可能不准的情况，供同僚复核判断下一轮续接还是改用全新上下文（判据见 `docs/ai-eng/peer-review.md` 第四、五节）；只读本机的会话记录，不联网 |
| `codex_review.py`                               | 送出一轮同僚复核：按 `--round` 声明的轮次检查简报里的固定标记（首轮与换了上下文的后续轮要有顶格的「基准」标题行，后续轮要有「趋势」加数字、「上轮流程处置」与暂停时的「解除依据」），缺即退出、不调用 codex；通过后以固定的只读沙箱参数调用 `codex exec`（或 `codex exec resume`），简报加固定附段作标准输入、输出写进日志文件；为什么经它送出见 ADR 0046 决策 6 |

## 开发环境（从 checkout 运行）

前置工具链：Python ≥ 3.13 + [uv](https://docs.astral.sh/uv/)；Node ≥ 22（Midscene worker 与 `gherkai deploy` 均需要）；改部署侧另需容器引擎（docker）。各项安装方法与版本要求见 [`docs/user-guide/getting-started.md`](./docs/user-guide/getting-started.md)。

```bash
uv sync                                            # 五个 workspace 成员（core/runtime/cli + novaact worker + deploy-aws provider）连同隧道组件一次装齐（共用根 .venv/）
(cd engines/midscene && npm ci && npm run build)   # Midscene worker（npm 包，Node ≥22）：装依赖 + 编译到 dist/
# dev 态让 CLI 用本仓库的 midscene worker（发行版用户使用 `npm i -g @gherkai/worker-midscene`，不需此步）：
export GHERKAI_WORKER_MIDSCENE_CMD="node $PWD/engines/midscene/dist/bin.mjs"
git config core.hooksPath tools/git-hooks          # 可选：本地提交闸门（与 Claude Code 的 commit-gate 同一份规则；git hook 不随仓库分发，故要自己启用）
```

`uv sync` 把五个成员（`gherkai-core` / `gherkai-runtime` / `gherkai` / `gherkai-worker-novaact` / `gherkai-deploy-aws`）以 editable 装进仓库根的同一个 `.venv/`（ADR 0037：单一 workspace、单一 `uv.lock`）。此后**在仓库根**执行 `uv run gherkai <子命令>`（文档里的 `gherkai …` 示例在仓库内都写成 `uv run gherkai …`）。

环境隔离：Python 成员与 Nova Act worker 都在仓库根 `.venv`（worker 与 CLI 同 venv 是设计选择：`python -m gherkai_worker_novaact` 无包装层、fd 直达，ADR 0037 决策 3），Midscene worker 的 TS 依赖在 `engines/midscene/node_modules`，均不污染全局。AWS 凭证、需开通的服务、ngrok 等前置见 [`docs/user-guide/getting-started.md`](./docs/user-guide/getting-started.md)；隧道组件（ngrok 的 Python SDK）随根依赖装上，真实执行带 `--expose-local` 的命令另要设环境变量 `NGROK_AUTHTOKEN`。

## 在有凭证的机器上验证未发布的工作树

本机没有 AWS 凭证时，实际运行（本机后端 `run` 同样需要连接 AgentCore 与模型）改在一台有凭证的开发机上进行；机器、前缀、region 这类环境事实不入 repo，由操作者自行留存备忘。流程如下，其后每条注意事项各对应一次真实发生过的失败：

```bash
# 1) 同步工作树（半成品不 push 到 public repo）；排除本地产物，保留 .git 使版本可从 tag 派生
rsync -az --delete --exclude .venv --exclude node_modules --exclude graphify-out --exclude reports \
      --exclude engines/midscene/dist --exclude skills/gherkai-workspace --exclude .pytest_cache --exclude __pycache__ \
      --exclude .claude/ --exclude .agents/ ./ <user>@<host>:~/<repo-copy>/
# 2) 在该 checkout 内用 uv run 执行；PyPI 安装的 gherkai 是发行版，不含新代码
ssh <host> 'cd ~/<repo-copy> && export PATH=$PATH:~/.local/bin && AWS_REGION=<region> uv run gherkai run features/x.feature'
```

- 已 push 的代码可以直接在远端 `git pull https://github.com/zhiyanliu/gherkai.git <branch>`（匿名 https；远端一般没有 git 的 SSH key，`origin` 为 SSH URL、无法拉取）。
- 远端 `.venv` 里的发行版本是**上次 `uv sync` 时的快照**（`uv run` 会重新安装 editable 成员，但版本串取决于当时的 git 状态），通常是 dev 版本。dev 版本的 `gherkai deploy` 不同步基础镜像（GHCR 上没有 dev 版本的基础镜像），这份 checkout 的云端 `submit` 解析到的是后端上已推送的 variant（ECR 里的 tag 即 variant 名、不带版本串），执行的是那份镜像里的 worker 代码；要在云端验证新的 worker 代码，先用 `gherkai deploy push-worker` 推送 dev 版 variant（见 ADR 0038）。
- Midscene 的 dev worker：`cd engines/midscene && npm run build` 构建出 `dist/bin.mjs`，再将其软链为 PATH 上的 `gherkai-worker-midscene`（或设 `GHERKAI_WORKER_MIDSCENE_CMD`），CLI 即可按 worker 定位链找到它。
- 需要一份带 error act 的证据（验证 `explain` 的错误分支）时：设 `NOVA_ACT_TIMEOUT_S=2`，使 Nova 的 act 必然超时。
- 演练中断时把信号发给 CLI 进程本身：`uv run` 不转发 SIGINT（用 `pgrep -P <uv 的进程号>` 取到子进程再 `kill -INT`）；非交互 shell 里后台启动的进程 SIGINT 被忽略、Python 不会装 KeyboardInterrupt 处理器，演练脚本要先把 SIGINT 恢复为缺省处置再 exec 命令（`python3 -c 'import os,signal,sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' <命令>`）。
- ssh 的长时间等待会被远端中断：连接加 `-o ServerAliveInterval=15`，`status --wait` 这类长等待改为 15 秒一轮的 `status --json` 轮询；长任务用 `setsid nohup … > log 2>&1 < /dev/null &` 启动（不接管标准输入，ssh 才能立刻返回），再轮询日志；`setsid` 只有 Linux 有，macOS 本机上没有它，命令会静默不执行，本机后台任务改用 `nohup … &` 或工具自带的后台执行；ssh 偶尔不随远端任务启动而返回，结束本地的 ssh 客户端即可，远端任务不受影响；远端命令行里不要写会匹配到自身的 `pkill -f` / `pgrep -f` 模式：模式文本也出现在该命令自身的命令行里，会连同发出命令的会话一起终止。连接在 kex 阶段被拒或刚建立就被关闭（TCP 可达、`Connection closed by … port 22`）时先定位原因，再决定处置：`ssh -vvv` 区分连接超时与建连后关闭，具备日志访问权限时查服务端日志；确认是连续密集连接触发的服务端临时限制，隔几分钟重试、无需重启实例；本机出口 IP 变过时核对安全组白名单（`curl -s https://checkip.amazonaws.com` 取出口 IP）。
- 查模型用量看 CloudWatch 而不是账单：`bedrock-runtime` 的调用（Nova Act、Claude）计在命名空间 `AWS/Bedrock`（维度 ModelId）并进 CloudTrail 管理事件；Midscene worker 走的 OpenAI 兼容端点（bedrock-mantle）计在 `AWS/BedrockMantle`（维度 Model、Project），不进 CloudTrail 管理事件，CloudTrail 里对应的事件名是 `ChatCompletions`。Cost Explorer 滞后约 36 小时，且各模型分散在不同服务名下（2026-09-16 实测）。
- 录制评测 fixture 的远端步骤见 ADR 0043 决策七；知识图刷新见下文「知识图刷新（graphify）」节。

## 测试

```bash
uv run pytest                                    # 全部 workspace 成员的单测（根 pyproject 的 testpaths；-m 'not integration'）
(cd engines/midscene && npm test)                # Midscene worker 单测
(cd engines/midscene && npm run typecheck:test)  # Midscene worker 测试文件与 testing/ 的类型检查
uv run pytest core/tests -m integration          # 集成测试：假定真表/桶已预建（见 core/tests/README.md）
```

**用例从哪里进入、出口由哪个辅助取**：点名情形的用例从使用者所用的入口进入，把出口整份与写出的期望相比（[`docs/ai-eng/peer-review.md`](./docs/ai-eng/peer-review.md) 第一节「代码关口」条）。命令行（含部署命令）与 Lambda 的入口在测试进程里执行，出口由 `cli/tests/_exits.py` 的 `cli_exit` 与 `lambda_exit` 取回；部署命令另经 `deploy_aws/tests/_deploy_exits.py` 的 `DeployRig` 摆好各边界的替身。自己往两条流写字的函数（使用者不是命令行，也不是 Lambda 的 handler）由同一个文件里的 `call_exit` 取回返回值与两条流；由 `sys.exit(main())` 进入的别的入口由 `main_exit` 取回整份出口，`main(argv)` 形态的（仓库 `tools/` 下的脚本）与不带参数、自己读 `sys.argv` 的（Nova Act worker 的 `run_scope.main`）都把入口函数本身交给它，它按入口的签名调用 `main(argv)` 或 `main()`，两种入口执行期间读到的 `sys.argv` 相同；函数的使用者是某条命令或 handler 时，用例从命令行或 handler 进入。被守的行为就是入口原样抛出异常、或 Ctrl-C 从入口照常传出时，用同一个文件里的 `raised_exit(main, argv)`（后一种给 `interrupt=True`）把结局 `Raised` 连同两条流一起取回，不从 capsys 读；还要核日志的级别与 logger 名的函数用 `logged_exit`，它另交回到达根 logger 的日志记录；命令要读一条一直开着的标准输入时，`stdin` 给用例自己打开的管道的读端。起真实子进程的用例经同一个文件里的 `process_exit` 取整份出口（Nova Act 的 worker 经 `novaact_worker_exit`，被测行为是流上的字节时用 `process_bytes`，交给子进程的描述符经 `pass_fds` 给出）；要与运行中的进程交互的（等一行输出或一个就绪文件、发信号、分次写标准输入）在 `running_process` 的块里经它交回的句柄推进，以句柄的 `wait()` 取整份出口，块结束时子进程须已结束；子进程都以缺省的信号处置与空的信号屏蔽字起，不随执行测试的 shell 带着的忽略（如后台执行时的「忽略 SIGINT」）与屏蔽而变。两条输出流在文件描述符一层取，命令起的子进程继承描述符写出的也在内；执行期间出现警告、线程里没有处理的异常或无处可抛的异常，用例失败。取回的值与期望怎样比也只有一份，同在 `_exits.py`：Python 的值用 `typed(实际) == typed(期望)` 按确切类型比（`False` 与 `0`、`2` 与 `2.0`、枚举成员与它的字符串值、元组与列表都分得开，字典不比键的先后）；`--json` 的标准输出、逐行写出的 JSON 与被测代码写下的 JSON 记录文件经 `json_doc`、`json_lines` 严格读出，读出的对象直接与写出的期望相比，按同一层相等；输出里用例固定不了的部分（真实子进程里的时刻、耗时、随机标识）在期望里写成 `matching(说明, 判定)` 或按正则整串匹配的 `matching_text(正则)`，`typed`、`json_doc` 与 `json_lines` 的比较遇到它时交给判定函数、其余部分照旧按确切类型比（它只写在期望一侧，不经这三种比较、直接用 `==` 比时抛出 TypeError）；抛出的异常记为 `Raised(类型, 整句)`，要核异常的字段、起因或 botocore 的 `response` 时先整份比 `Raised`，再从辅助取回的 `Raised` 带着的异常对象 `.error` 取；带回溯的出口先经 `frames_elided` 把每段回溯的各帧换成一行固定的标记，再与写出的期望整份相等；期望一侧经生产数据类自己的构造函数造出时比不出构造期的改写，这时用 `fields_of` 把取回的实例读成字段的字典、与字面量相比。各测试文件不另写比较函数，也不另写带 `__eq__` 的比较类。怎样取、取不到什么、怎样比写在 `_exits.py` 的模块头。与之配套，生产代码往终端写字只用名单上的四种办法：`print`、写的那一刻取的 `sys.stdout` 与 `sys.stderr`、`logging`、子进程继承的标准流（[ADR 0041](./docs/adr/0041-agent-facing-cli-affordances.md) 决策三）；护栏 `cli/tests/test_output_channels.py` 扫命令行工具、core、runtime 与部署 provider 的生产代码，出现名单之外的写法即失败。

**文件操作、起进程与目录快照各只有一份辅助**，都在 `_exits.py`：某个目录之下的文件操作（打开文件与目录、列举、SQLite 的连接、改名删除建目录这类名字空间的改动）用 `file_ops`，按描述符给出、目标落在这个目录之下的操作让用例失败；测试进程起的进程用 `spawns`，「这条用例不许起子进程」的守卫都用它的 `refuse`；某个目录的整份快照用 `tree`（全部层级、条目带类型、不跟随符号链接，核「没有被碰过」时加 `stat=True`）。`file_ops` 与 `spawns` 挂在进程级的审计钩子上，没有审计事件的操作（`os.stat` 一类）与子进程里的操作看不到。经 botocore 发出的请求的整份序列用同一个文件里的 `aws_requests` 取；有的测试文件另有自己记下请求的办法（替换 `_make_api_call`、在 botocore 的事件上登记）。被测代码写下的文件取字节、按 UTF-8 严格解码再与期望相比。submit 起的两种后台进程在多数用例里经 `cli/tests/_inline_children.py` 换成线程，线程里执行生产的入口函数；`cli/tests/test_submit_background_process.py` 不换，起一次真实的后台推进进程。

**用例的写法由工具查**：用例的形态里能按语法判定的部分由 `cli/tests/_case_forms.py` 查——直接调用命令行、Lambda 或 worker 的入口函数而不经共用辅助，自己读测试框架捕获的输出，自己起子进程取输出，调用这样取出口的本地函数或夹具（同一文件里的，或从别的测试文件导入的），对共用入口的出口、记下的调用与文件操作（`aws_requests`、`file_ops`、`spawns` 给出的记录）或读回的文件内容只比一部分（经本文件的函数的返回值与参数同样追踪），用 `pytest.raises` 核异常，用宽松的读法读 JSON 或以文本方式读被测代码写下的文件，期望里的生产数据类没有按关键字列全字段，期望里的生产常量没有字面量钉住，测试文件里另写带 `__eq__` 的比较对象。在仓库根目录执行 `uv run python cli/tests/_case_forms.py <文件或目录…>` 逐条列出命中（`--summary` 按文件与规则计数，`--json` 给出机读的清单）；有命中时退出码为 1，工具自身出错为 2；各规则的短名、判定的边界与工具判定不了、只能靠读的写法，写在它的模块头。护栏 `cli/tests/test_case_forms.py` 要求五个测试目录里每个 Python 文件的命中数与 `cli/tests/case_forms_pending.txt` 的登记逐项相等：登记的数只许降，不在表里的文件没有命中，新写的测试文件因此不带旧写法。清理掉一些之后执行 `uv run python cli/tests/_case_forms.py --update-table` 把表改小，它拒绝让任何一行升高（表里没有的行按 0 算），列出比表里高的各项；工具新增了规则或扩大了追踪面、确要让某一行升高时，由人手工改表里的那一行，随工具的改动一起提交。确有理由保留的写法按「文件、规则、理由」登记在 `_case_forms.py` 的 `REGISTERED` 里，登记的增删由读 diff 的人核对。Midscene 一侧的同类护栏在 `engines/midscene/src/worker/case-forms.test.mts`，随 `npm test` 执行，规则、登记与「尚有旧写法」的登记表见 [`engines/midscene/DEVELOPMENT.md`](./engines/midscene/DEVELOPMENT.md)「测试」一节。

**各包同一套测试环境**：每条用例都生效的环境布置（SIGINT 的处置设成解释器的缺省、去掉全部 `AWS_` 开头的环境变量、AWS 的配置文件与凭证文件指向空文件、关掉实例元数据、拦下没有摆 moto 而到达 botocore 真实 HTTP 会话的请求、去掉生产代码读的别的环境变量、去掉标准库与解释器读的输出设置与选定 locale 的环境变量、CDK 环境查询缓存的位置指向这条用例自己的临时目录、人读渲染关色且不按终端取宽、用例结束之后复原日志的状态、清空模块级的缓存与 Nova Act worker 的停止状态、置空 boto3 的缺省会话）在 `cli/tests/_test_environment.py`，cli、core、runtime、deploy_aws 与 engines/novaact 的 `conftest.py` 都导入它的夹具与钩子，同一个命令行入口在各包的测试目录下拿到的环境相同；用例自己要的凭证（moto 的假凭证）、region 与端点在它之后设下。测试进程以忽略 SIGINT 的处置启动时（非交互的 shell 里放到后台执行、某些并行与 CI 的包装），生产代码有意保留继承来的忽略；每条用例开始之前 SIGINT 设回解释器的缺省、结束之后复原，用例里发出的 SIGINT 照常抛出 KeyboardInterrupt，用例起的子进程也不继承忽略，用例的结论因此不随 SIGINT 在测试进程启动时是否被忽略而变；用例要以忽略 SIGINT 的处置执行的自己设，别的信号的处置不动。漏摆 moto 的请求有两道拦：取不到凭证的在发出之前以「没有凭证」失败；摆了假凭证的（core 的测试给每条用例都摆上）到达真实的 HTTP 会话时不发出，用例当场失败，说明点名服务与操作、要用例摆 `mock_aws()`；带 `integration` 标记、连真实 AWS 的用例两道都不装。命令行工具、core、runtime、部署 provider 与 Nova Act worker 读的环境变量（项目配置文件、隧道令牌、`GHERKAI_STEPS_DIR`、`GHERKAI_WORKER_<引擎>_CMD`、`GHERKAI_CONTAINER_ENGINE`、设备与 Device Farm 的设置、worker 的事件通道 `EVENTS_FD` 与 `EVENTS_DDB_TABLE`、产物落点与 `GHERKAI_NO_ARTIFACTS`……）都在每条用例开始之前去掉，用例自己要的自己设，执行测试的 shell 里设了这些变量也不改变用例的结论；部署的 CDK 环境查询缓存的位置（`XDG_CACHE_HOME`，清单 `CACHE_FIXED`）不去掉而是固定：每条用例各指向 pytest 临时目录之下一处开始时不存在的目录，用例不读也不写使用者家目录里的缓存，前后两条用例互不相见；清单 `PRODUCTION_SETTINGS` 由 `cli/tests/test_exits.py` 的护栏按语法树对照这五个包读环境变量的位置两向核对：它们读的每一个变量都由测试环境去掉或固定（确有理由不去掉的写明理由；去掉的各张清单里可以写名字的模式，如 `AWS_FIXED` 里的 `AWS_*` 即测试环境去掉的全部 `AWS_` 开头的变量），清单里的每一项都是它们读的，名字从写法上定不下来的读取位置都登记了、登记的位置都还在；它们新读一个环境变量而清单没有跟上时它失败。护栏照不出的有两处：把 `os.environ` 当参数交给别的函数、在那里按名字读的变量，名字写在护栏的登记里，那个函数新读一个变量时登记要跟着改；部署 provider 的 Lambda 的环境由部署给出，不在扫描面上。Nova Act worker 有几个模块在导入时就读环境变量（region、模型、单个 act 的上限等），早于每条用例的布置：`engines/novaact/tests/conftest.py` 在去掉宿主设置的环境里先导入它们，收集到的常量是缺省值。标准库在执行时读、改变输出的设置（终端尺寸 `COLUMNS`、`LINES`，解释器输出的颜色 `PYTHON_COLORS`，asyncio 的调试）在每条用例开始之前去掉；解释器只在启动时读的设置（`PYTHONWARNINGS`、`PYTHONDEVMODE`、`PYTHONIOENCODING` 等，清单 `INTERPRETER_SETTINGS`）与选定 locale 的环境变量（`LANG`、`LANGUAGE` 与 `LC_` 开头的，清单 `LOCALE_SETTINGS`）同样去掉，继承测试进程环境的子进程因此不带上它们、在缺省 locale 下执行（经 `cli/tests/_exits.py` 的 `worker_env` 起的子进程同样不继承 locale 的变量），测试进程自己启动时已按它们生效的警告过滤、开发模式、标准流的编码和缓冲与 locale 则改变不了：执行测试的 shell 里设了这几项时，在测试进程里执行的用例结论可能随之而变。每条用例结束之后，各 logger 的处理器、级别、`propagate` 与 `disabled` 恢复成用例开始之前的样子，用例里新建的 logger 恢复成缺省，命令在一条用例里留下的日志状态不带到下一条；名字与用例里新导入的模块相同的新建 logger 例外，保留用例结束时的样子：库在导入时给自己的 logger 布置的状态（botocore、boto3、urllib3 一类挂的 `NullHandler`）在真实进程里一直留着，第一次导入落在某条用例里时（只执行个别测试文件时会这样）照样留着。整份比对失败时，`==` 的一边是 `typed(…)`、`json_doc(…)`、`json_lines(…)` 给出的比较对象的，失败说明先指出按同一套比法走到的第一处不同（哪个键、第几项、哪个字段，两边在那里的值，匹配对象不合时它的说明），再给出两边的整份（钩子 `pytest_assertrepr_compare`）。在真实账户上执行 `deploy_aws/tests/test_workers.py` 的装置 `tools/workers_real_aws/` 另把这几个夹具复制进自己的模块，真实账户模式下不做凭证隔离与拦下真实端点请求这两项（见它的 README「前置」节的凭证一条）；钩子不在复制之列，在那里整份比对失败时说明是 pytest 自己的。

文档与文案护栏同样在单测里（修改文档、CLI 文案或 agent skill 之后一并运行）：

| 护栏                                           | 覆盖范围                                                                                                                                                                                                                                                                                                         |
|------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `cli/tests/test_cli_json_contract.py`          | `--json` 字段契约：真渲染器生成样例（含设备目标形态） → 递归收集全部键名 → 逐个断言出现在 `docs/internals/cli-json-contract.md` 对应命令的那一节，文档缺键即失败                                                                                                                                                                                      |
| `cli/tests/test_engines_matrix.py`             | 引擎能力矩阵 `docs/user-guide/engines.md` 的差集：表格结构与 Nova 行对照真起的 worker 自述（targets / model_id，句柄按目标推出）；Midscene 行由 `engines/midscene/src/worker/engines-matrix.test.mts` 在 npm 测试里同法核                                              |
| `deploy_aws/tests/test_workers.py`             | 同一份契约页的 `list-workers` 字段（样例需要 moto，故断言留在 provider 包侧）                                                                                                                                                                                                                                       |
| `cli/tests/test_user_facing_messages.py`       | 产品面文案不带内部指代，也不带 markdown 强调记号（成对的 `**…**`，终端不渲染）：AST 扫五个生产包的 Python 字面量 + Midscene 的 `.mts` 源，以及 `features/steps/` 的确定性 step 模板（`.py` 字面量与 `.mts` 源），注释与 docstring 放行；禁词表在 `.mts` 侧扫去注释后的行，强调记号逐个字面量判定（`.mts` 侧先经一遍词法扫描分出字面量，f-string 按整串判定）；拼出来的本机建 run 的几句（报告目录被拒、加锁失败、暂存目录连续被占用；文件系统清单与原因片段在执行时才拼入，字面量扫描看不到整句）按整句再判一次，判断不了的那一句对 `run_dir.py` 里的每一种原因片段各判一次；run 处置（`settle-runs` 与 `status --wait`）拼出的几句由结构化的结果经生产代码拼出，按整句判一次，另核不带取值名、类型名与函数名；事件协议违约与事件流截断给出的说明（违约句、终结函数接上的截断原因、`explain` 补取时追加的几句、推进 Lambda 的日志等）由 `cli/tests/_event_protocol_sentences.py` 从生产代码生成样本，原错误与报告目录先换成标记，再按整句判一次，另核不带五个生产包里定义的名字（从语法树取：类名、函数名、模块级的名字与类里声明的字段名，剔除协议的事件类型名与字段名）、源文件名、Python 的异常类名与回溯、JSON 解析器与 UTF-8 解码器的报错片段 |
| `cli/tests/test_package_readmes.py`            | 进包的 README（各包 pyproject `readme` 指向的那份 + npm `files` 里的）与 GitHub Release 正文的固定块：按用户文档的整套规则扫（`_doc_rules.scan("package-page", …)`）再加零相对链接，固定块另要求仓库链接锁定 tag；各包 Summary：零内部指代；根 `README.md`：只查内部指代、口头语与退役旧名（它的相对链接在 GitHub 上正常渲染，可达性由 `test_user_docs.py` 断言）；另断言每个包目录一份 `DEVELOPMENT.md`、根一份 `CONTRIBUTING.md`，以及 `release.yml` 仍经 `release_notes.py` 渲染 Release 正文 |
| `cli/tests/test_user_docs.py`                  | 仓库内的用户文档（`docs/user-guide/**`、根 `README.md`、`CHANGELOG.md`、演示材料 `docs/presentations/**`；定稿口播稿的 SHA-256 与同目录 `manifest.json` 所记一致时免扫口吻表与决策六形态①③）：零内部指代、口吻表、退役旧名与决策六形态①③、相对链接可达（`CHANGELOG.md` 例外：全文只许绝对 URL，因为 Release 正文直接截取本版那一节、不改写链接）、不把读者引向 contributor 侧文档（ADR / CONTEXT / CLAUDE.md / journey / ai-eng）、owner 表与目录两向差集、默认模型 id 与引擎常量一致（这一项的扫描面另带随包 agent skill）、用户文档（`running-and-results.md`）与 `CHANGELOG.md` 未发布段里照写的本机后端文件系统清单与 `run_dir.ALLOWED_FILESYSTEMS` 拼出的那一句一致；另守图：`docs/diagrams/` 的 JSON 图源与导出 SVG 成对、图源零内部指代、README / 本文 / `docs/**` 里不留 mermaid 块 |
| `cli/tests/test_release_notes.py`              | `.github/scripts/release_notes.py` 三件事：「已发行 tag 在 `CHANGELOG.md` 里有非空节」与「根 README 的 `npx skills add` 命令钉本版 tag」两道 gate，以及 Release 正文渲染；另对照真 CHANGELOG / README                                                                                                                  |
| `cli/tests/test_skill.py`                      | 随 wheel 发行的 agent skill：文案与指针形态、`gherkai <子命令> --flag` 组合对照 argparse 真值与「仅某命令」排他、反引号键名对照契约页、契约页转换副本相等且开头直接陈述、目录白名单与形态上限、评测 fixture 的 ignore 行为与可搬迁不变量                                                                                               |
| `deploy_aws/tests/test_skill_deploy_tokens.py` | skill 里 `deploy` / `destroy` 那批命令 token 对照 provider 的真 parser（provider 位于 `[deploy-aws]` extra，命令行前端的测试不应强依赖它）                                                                                                                                                                          |
| `cli/tests/test_technical_docs.py`             | 技术文档（本文、各包 `DEVELOPMENT.md`、`docs/README.md`、`.github/workflows/README.md`、`core/tests/README.md`、`skills/README.md`、`docs/internals/`、工具手册与 `tools/<name>/` 下的说明）：口头语、退役旧名、决策六三种缩写形态、指向 journey 的链接与裸 WP 编号 |
| `cli/tests/test_code_comments.py`              | repo 内 code 注释与 docstring（扫描面含 `features/steps/` 的 step 模板、各引擎包根目录的 `Dockerfile` 与 `tools/git-hooks/pre-commit`，且与 hook 的归类同源）：口吻表、退役旧名（不含「批」义三词）、决策六形态①③、悬空指针 |
| `cli/tests/test_adr_hygiene.py`                | ADR Status 头形态与「被取代」链双向、`docs/` 文件名 kebab-case 与编号不复用、journey 首行类型头、长期文档与 AI 侧文档（含已入库的项目 skill 与 skill 评测的 grader 提示）不指向 journey 文件与裸 WP 编号、AI 侧文档不用自造复合词、全仓 markdown 与 code 注释不写本机坐标、`CLAUDE.md` 引入 `.claude/README.md` 那一行的写法 |
| `cli/tests/test_context_glossary.py`           | `CONTEXT.md` 词条形态：术语行、至多两句、至多一个 ADR 指针、`_Avoid_` 只列词、六个固定节 |

禁词表、口吻表、退役词表、决策六形态的启发式、悬空指针形态、扫描面与抽取器全部位于 `cli/tests/_doc_rules.py`，护栏测试（`test_package_readmes.py` / `test_user_docs.py` / `test_skill.py` / `test_technical_docs.py` / `test_code_comments.py` / `test_adr_hygiene.py` / `test_context_glossary.py` / `test_skill_deploy_tokens.py`）、`tools/doc_rules_check.py`（hook 与提交闸门）、`tools/render_skill_contract.py` 的自查与 `skills/gherkai-evals/materialize.py`（复用其中的本机绝对路径判据 `MACHINE_ROOT`）共用，不应再复制第二份；三层护栏的分工见 [ADR 0046](./docs/adr/0046-guardrail-layers-tests-hooks-and-lean-claude-md.md)，操作见下文「护栏三层」段。

**图**：全部图统一用 archify，图源与静态图在 [`docs/diagrams/`](./docs/diagrams/)：改图即修改 `<name>.json`，运行 `node tools/build_diagrams.mjs [docs/diagrams/<name>.json]`（deliver 出 HTML、再从 HTML 导出 SVG；`--png` 另导 PNG 只供目视、不入库），JSON 与 SVG 同 commit；正文以 markdown 图片语法嵌入 `docs/diagrams/<name>.svg`。HTML 默认不入库（`.gitignore` 排除）；只有发布到 GitHub Pages 的可交互大图才入库 HTML，发布要求 `.gitignore` 加白名单行、`docs/diagrams/index.html` 加链接、HTML 入库，三者同 commit，[`.github/workflows/pages.yml`](./.github/workflows/pages.yml) 把该目录原样上传。图上只画结构与指向，易漂移的字面量留在正文；图源零内部指代（护栏 `cli/tests/test_user_docs.py` 扫 JSON、断言 JSON 与 SVG 成对且 SVG 末尾的图源 sha256 指纹与 JSON 一致——图源改动未重新导出即在 CI 中失败、正文无 mermaid 块、入库 HTML 有图源且在 index 有链接）。形态、立图门槛与被拒方案见 [ADR 0045](./docs/adr/0045-documentation-layering-and-placement.md) 决策七。作图方法（类型、内容规则、布局清单、archify 技法）见 [`docs/ai-eng/diagram-authoring.md`](./docs/ai-eng/diagram-authoring.md)；在 Claude Code 里执行 `/doc-diagram` 或在对话中提到改图，即自动加载该方法（项目级 skill [`.claude/skills/doc-diagram/`](./.claude/skills/doc-diagram/SKILL.md)）。

**派生文件的自动同步（Claude Code）**：项目级 hook [`.claude/hooks/sync-derived.sh`](./.claude/hooks/sync-derived.sh)（由入库的 [`.claude/settings.json`](./.claude/settings.json) 挂在 Edit / Write / MultiEdit / Bash 之后）在每次工具调用后做两件事：skill 契约副本与源不同步时用 `tools/render_skill_contract.py` 重渲染并告知 agent；`docs/diagrams/*.json` 的 sha256 与同名 SVG 末尾的图源指纹不符（或 SVG 缺失）时提醒运行 `tools/build_diagrams.mjs`（不自动重建——与 CI 护栏同一指纹判据）。首次进入仓库时 Claude Code 会要求确认一次项目 hook。它只是编辑时刻的便利层，Codex、人工编辑与 CI 仍由 `cli/tests/test_skill.py`、`cli/tests/test_user_docs.py` 保障。同一处还挂了两道**阻断式**护栏 [`wording-guard.sh`](./.claude/hooks/wording-guard.sh) 与 [`commit-gate.sh`](./.claude/hooks/commit-gate.sh)，扫描范围与阻断方式见下文「护栏三层」段，人工提交的可选闸门见上文「开发环境」节；Bash 之前另挂一道兜底的 [`review-round-gate.sh`](./.claude/hooks/review-round-gate.sh)，见下文「复核轮闸门」段。个人配置（graphify 的 hook-guard、plugin 开关）放 `.claude/settings.local.json`，不入库。

**护栏三层（ADR 0046）**：能逐行判定的纪律不依赖人工记忆，由三层共用同一份规则源执行——规则、扫描面与抽取器全在 `cli/tests/_doc_rules.py`（模块 docstring 列了全部表与扫描面）。①测试兜底：`cli/tests/test_user_docs.py` / `test_skill.py` / `test_package_readmes.py` / `test_technical_docs.py` / `test_code_comments.py` / `test_adr_hygiene.py` / `test_context_glossary.py` 随 `uv run pytest` 与 CI 运行，各自全量扫描所负责的那一面；用户可见字符串那一面由 `test_user_facing_messages.py` 守，它的两条规则（禁词表与 markdown 强调记号 `**…**`）只管 code 字面量、单独维护，与 `_doc_rules.py` 不同源；强调记号那条在 markdown 面没有对应规则，markdown 里 `**` 是正当的强调（ADR 0039 护栏节）。②写完即查：Claude Code 里每次 Edit / Write / MultiEdit / Bash 之后，[`wording-guard.sh`](./.claude/hooks/wording-guard.sh) 运行 `tools/doc_rules_check.py --changed`——已跟踪文件只检查本次改动的行、未跟踪文件全文扫描，命中即阻断并把该行返回给 agent；`git commit` 之前 [`commit-gate.sh`](./.claude/hooks/commit-gate.sh) 运行 `--staged`，按暂存区里将要提交的版本整份扫描、不读工作区，命中即阻断提交；同一条命令里先 `git add`（或同义的 `git stage`）再 `git commit`，或 commit 带 `-a` / `--all`、`-i` / `--include`、`-o` / `--only`、`--pathspec-from-file` 或路径参数时，要提交的内容在闸门运行时还没进暂存区，闸门改为运行 `--uncommitted`，整份扫描暂存区、工作区相对 HEAD 的改动与未跟踪文件三者的并集（`graphify-out/` 除外），因此工作区里不属于本次提交、但有命中的文件也会阻断提交；命令文本无法切词（如引号不配对）时同样按并集扫描。并集扫描是补强，不保证覆盖提交内容：同一条命令里先改写文件再 add 与 commit（或再用 `-a`、路径参数提交）、用 `git add -f` 加入被忽略的文件、改用别的 `GIT_INDEX_FILE`，以及闸门从命令文本识别不到的写法（如 `git -C <dir> commit`、`git -C <dir> add`），都不在它的覆盖范围内，由测试兜底，完整清单见 ADR 0046「边界与已知盲区」。要让提交内容本身在提交前经过检查，启用上文「开发环境」节的可选 git pre-commit：它在提交用的 index 就位之后运行。③CLAUDE.md 只留判据与指针。本地自查：

```bash
uv run python tools/doc_rules_check.py --changed              # 检查本次改动的行（hook 调用的就是这条命令）
uv run python tools/doc_rules_check.py --staged               # 按暂存区里将要提交的版本整份扫描、不读工作区（提交闸门调用的就是这条命令）
uv run python tools/doc_rules_check.py --uncommitted          # 暂存区、工作区改动与未跟踪文件的并集整份扫描（提交闸门遇到上述写法时调用）
uv run python tools/doc_rules_check.py docs/internals/x.md    # 指定文件全扫
```

输出形态 `路径:行号: 类别 · 原文`；退出码 0 无命中、1 有命中、2 脚本自身出错；两道 hook 只在退出码 1 时阻断，工具自身出错时不阻断（工具自身的故障不应阻塞编辑），而是把错误信息作为提示转给 agent，让它知道这次改动或提交未经检查。加一条规则的顺序：先在规则所属的 ADR 立决策（口吻类归 ADR 0045 决策六；术语类归决策八，先改 `CONTEXT.md` 词表；产品文案类归 ADR 0039），再在 `_doc_rules.py` 加正则或扩扫描面（固定词进 `COLLOQUIAL` / `RETIRED_TERMS_WORDS`，后者要先在 CONTEXT 某条 `_Avoid_` 登记；新形态的启发式单独命名并在 `scan()` 里挂到对应的面），把当前命中清零后再加词——护栏当场失败属于设计内行为；最后检查 CLAUDE.md 对应条能否精化为「判据 + 指针」。豁免与盲区：`SELF_FILES` 与 `COINAGE_DISCUSSION` 两个集合（定义禁词表、讨论这些词本身的文件不扫自己）；「绿≠对」是 CLAUDE.md 立的判据名、排版学义的「同形字符」与「协同调度」放行；启发式认不出等号紧贴英文或全角括号这类非汉字字符、两侧都不留空格、写成 `==` 或跨行的写法与模板字符串里的中文，清扫时由人工扩大范围逐项补查，护栏只保证命中必为真；注释层不用退役表里指一次 run 的「批」义三词（与 Stream 事件批撞词），注释里这类残留交由 code-health 复盘处理；提交闸门按命令文本识别提交，`git -C <dir> commit`、`git -c <key>=<value> commit`、git 别名与脚本内部发起的提交不经过它，`git mv`、`git apply --cached` 这类 `git add` 以外修改暂存区的命令与提交写在同一条命令里时也只扫暂存区，这些情形由测试兜底；代码块、行内代码、机读键名、命令示例里的符号不计入，表格单元格仍在扫描范围内。

**复核轮闸门（ADR 0046 决策 6）**：同僚复核的做法写在 [`docs/ai-eng/peer-review.md`](./docs/ai-eng/peer-review.md)，agent 在长任务中途会多次发起复核。这篇文档只在被读到时才在 agent 的上下文里；会话的上下文被压缩之后，agent 往往凭摘要里的转述继续工作，不再重读它。实际发生过的一次：同一批改动来回复核了六轮没有收敛，回查会话记录，那段时间 agent 连续送了 12 轮复核，没有一次打开过这篇文档。因此把检查做进「送出复核轮」这个动作本身：经 Codex CLI 的复核轮都用 `tools/codex_review.py` 送出，它在执行时读简报文件，按 `--round` 声明的轮次检查：首轮与换了上下文的后续轮要有一行顶格、以 `#` 加空格开头、含「基准」的标题（其下写受审对象要做到什么），后续轮要有一行含「趋势」与各轮意见条数、一行「上轮流程处置」抄复核者上一轮的原判，上一轮暂停的再加一行「解除依据」；缺了就不调用 codex，并提示先读方法文档第三、四节；通过后在简报后附一段请复核者先读熔断各条的固定提示，以固定的只读沙箱参数调用 codex。Claude Code 里另有一道兜底 hook，[`review-round-gate.sh`](./.claude/hooks/review-round-gate.sh)：Bash 命令以直接的 `codex exec` 开头时拦下，提示改用发送工具。三点边界：只覆盖经 Codex CLI 发起的复核，改用别的复核方式时不起作用；检查的是简报里有没有这几项，轮次由作者声明，写得对不对、要不要熔断仍靠复核者与作者判断；hook 只认命令开头这一种直接写法，别的写法认不出、放行。自检在 `cli/tests/test_codex_review.py` 与 `cli/tests/test_review_round_gate.py`。最初的做法是让 hook 在命令执行之前从命令文本里认出简报并检查，两处修正各带出新的误拦或漏检之后改成现在的分工，经过记在 ADR 0046 决策 6。同类问题的通用结论也在那里：方法文档要有使用时刻的入口（命令、skill、工具或 hook），只留一句「细则见某文档」不够；另外三篇方法文档的入口分别是两条复盘命令与 `doc-diagram` skill。

## Spike（可独立运行的技术验证脚本）

```bash
# Midscene 引擎三段隔离自检（模型连接 / 浏览器连接(CDP) / 两者联合；另有 04 planning 探针 / 05 负向断言 / 06 Device Farm 加 Appium 的移动真机探针（设备按分钟计费，运行方式见脚本头注释），见 engines/midscene/DEVELOPMENT.md）
cd engines/midscene && AWS_REGION=us-east-1 node_modules/.bin/tsx spikes/01-model-sigv4.ts
# 02-agentcore-cdp.ts / 03-midscene-grounding.ts 同理

# Nova Act 引擎对标 spike
AWS_REGION=us-east-1 uv run python engines/novaact/spikes/wikipedia_benchmark.py   # 用仓库根 .venv（novaact 无独立 venv）
AWS_REGION=us-east-1 uv run python engines/novaact/spikes/negative_assertions.py   # 负向断言（对标 midscene 05）
```

## 知识图刷新（graphify）

`graphify-out/`（`graph.json` / `GRAPH_REPORT.md` / `wiki/`）是给 AI agent 的代码 + 文档知识图（CLAUDE.md「graphify」节要求 agent 先查图再读源码）。维护分两层：

- **AST 层自动**：`graphify hook install` 安装的 post-commit hook 在每次含代码文件的 commit 后重新抽取代码、重新聚类；不调用 LLM。hook 装进 git 当前生效的 hooks 目录：启用了上文「开发环境」节的 `core.hooksPath tools/git-hooks` 后，`.git/hooks/` 里已装的 hook 不再执行，需重新执行 `graphify hook install`，它会把 `post-commit` / `post-checkout` 写进 `tools/git-hooks/`（入库目录，`.gitignore` 已忽略这两个生成文件）。
- **LLM 层手动、周期性**：文档语义抽取与社区命名需要 LLM（AWS Bedrock），hook 不覆盖这一层；修改了 ADR / README / `docs/` 下的页面，或报告里社区名退化成文件名（hook 按枢纽节点生成的临时名）时，运行：

```bash
tools/graphify_refresh.sh            # 抽取到收敛 → LLM 命名社区 + 重生成报告 → 导出 wiki（顺序有意义，env 默认值见脚本头注释）
tools/graphify_refresh.sh --force    # 全量重抽（清残留节点时；费用按全仓文档量计）
```

- **提交前刷新与 hook 的关系**：改完 code 先执行 `PYTHONHASHSEED=0 graphify update .`（与 hook 共用 AST 重建实现，seed 相同聚类结果才一致；命令行走全量路径，工作区里尚未提交的代码也会进图，分批提交时留意），让 `graphify-out/` 随同一提交入库，提交命令带 `GRAPHIFY_SKIP_HOOK=1`，hook 就不再后台重建。未在提交前刷新时，hook 后台改写的产物在下次提交并入；不要等它的日志判断重建何时结束，那是用户级追加写的共享文件，也记排队与失败。

扫描范围由 `.gitignore` + 根 `.graphifyignore` 决定：评测 fixture（`skills/gherkai-evals/fixtures/`，运行产物快照、截图是 PNG 占位却带 .jpg 扩展名，提交 Bedrock 会被拒绝并导致整块抽取失败）、评测 workspace、演示材料的媒体文件（`docs/presentations/**` 下的 pptx / mp4 / srt / zip，内容由 Markdown 讲稿保留）与演示制作工具的图标素材（`tools/presentations/assets/`）排除在图外。需要 Bedrock 凭证，且 env 里有 `AWS_REGION` 或 `AWS_PROFILE`（脚本会回落 `aws configure get region`）。本机没有凭证时到有凭证的机器上运行：用 rsync 把工作区同步过去（排除 `.git` / `.venv` / `node_modules`，**带上 `graphify-out/`** 以复用增量缓存）→ 运行脚本 → 用 rsync 回传 `graphify-out/`，回传时**排除 `.graphify_root`**（其中存的是绝对路径，回传会导致本地 hook 重建失败）→ commit `graph.json` / `GRAPH_REPORT.md` / `manifest.json` / `wiki/`（其余是缓存与滚动备份，`.gitignore` 已排除）。

## 发布与版本

**推送 tag `vX.Y.Z` 不触发 CI、直接进入发布链**（`.github/workflows/release.yml`；CI 的分支过滤把 tag 排除在外）：发布路径上只有下述三道检查（版本与变更说明的 gate、版本号递增的检查、发布前镜像 gate），不运行 `pytest` 与 `npm test`，因此测试与本地校验必须在推送 tag 之前全部完成并通过。

**版本真源只有 git tag `vX.Y.Z`**——五个 Python 发行包、npm 包 `@gherkai/worker-midscene`、两个 worker 基础镜像都使用这个版本号（ADR 0037 决策 2b/7）。五个发行包的 pyproject 都把 `version` 列进 `dynamic`、没有版本字段（版本号由 uv-dynamic-versioning 从 tag 计算；依赖兄弟包的 `gherkai` / `gherkai-runtime` / `gherkai-deploy-aws` 另把依赖也声明为动态，同版本 pin 由同一 metadata hook 在构建时渲染；不发行的 workspace 根另固定为 `0.0.0`）；`engines/midscene/package.json` 只留占位 `0.0.0-dev`，发布链在 `npm publish` 前按 tag 改写它，该行不应由人工维护。发布因此是一个动作，前提是该版的变更说明已写就：

```bash
git tag vX.Y.Z && git push origin vX.Y.Z   # GitHub Actions 接手：gate（tag 形态 + 版本号大于已有的正式发行 tag + CHANGELOG 有本版节 + README 的 skill 安装命令钉本版 tag + 产物校验，断言清单见 .github/scripts/check_dist_metadata.py）→ 镜像 gate（local 态构建两个基础镜像，不推送）→ PyPI → npm → GHCR 基础镜像 → GitHub Release
```

发版前写 `CHANGELOG.md` 的该版节（Keep a Changelog 形态、使用者语言：小节名用 新增 / 变化 / 移除 / 修复，外加本项目自加的 升级须知；需要暂停使用才能完成的升级在升级须知里放在最前，写明影响与做法，判据见 ADR 0037 决策 7「后端形态变更的迁移口径」），并把根 `README.md` 里 `npx skills add …/tree/vX.Y.Z/…` 命令的 tag 改成本版；发布 gate 校验本 tag 在 changelog 里有非空节、README 的这条命令钉的是本版，任一不满足则发版失败（ADR 0043 决策三）；GitHub Release 正文由该节加 `.github/release_body_footer.md` 的固定块组成，由 `.github/scripts/release_notes.py` 渲染（ADR 0045 决策五）。

**发行按版本号递增、一次只发一个版本**：上一个 tag 的发布链结束之后再打下一个。构建之前检查本次 tag 的版本号大于仓库里其它每一个 `vX.Y.Z` tag，不满足即不发行（脚本 `.github/scripts/check_release_version.py`），给较旧的版本补发不支持；日常 CI 的发布 gate 演练打下本地 tag `v99.0.0` 之后同样执行这项检查。这项检查只证明版本号递增，不证明 tag 打在哪个分支上，所以发版照本节的步骤串行做。规则与理由见 [ADR 0037 决策 8](./docs/adr/0037-distribution-and-packaging.md)「tag 触发全链」。由此有两条操作上的约定：

- 打了而没有发出任何产物的 tag（gate 失败，要改提交或换版本号重发）先从远端与本地删去，再重新打：`git push --delete origin vX.Y.Z && git tag -d vX.Y.Z`。留着它，同号重发打不上 tag。
- 已发出部分产物的版本（如「PyPI 已发、镜像缺失」）不删 tag，在那次运行里只单独重新运行失败的 job。对已有更新 tag 的旧版本选 Re-run all jobs 会重新执行 build job，在版本号那一步被拒。

发版后的验证中有一项需手动执行：把新版本部署到验证环境后，用 agent skill 的云端命令链（`doctor --backend cloud --prefix <前缀>` → `plan` → `submit` → `status --wait` → `explain`）在有凭证的机器上完整执行一次；云端后端这一侧是 skill 评测里唯一没被真实数据覆盖的部分（评测舞台刻意不配凭证），结论回填 ADR 0043「验证」节。

另一项是 Midscene 的真机验收矩阵，按条件触发而不是每版必做：升级 Midscene SDK 或 WebdriverIO，或 Device Farm 的 Appium 服务端版本变化时，由人在真机上执行一轮——Android 加两代 iOS、网页目标加应用目标、故障演练，iOS 26 的整条链路单列一行。执行矩阵之前先用 `tools/device_reprobe.mts` 在每个平台上重新探测一次，差集不为空时先修适配器与快照。矩阵、每一行的判据与结论回写到哪条 ADR，见 [`engines/midscene/DEVELOPMENT.md`](./engines/midscene/DEVELOPMENT.md)「真机验收矩阵」节；它需要远程访问会话与模型费用、失败要人判断是平台变化还是用例问题，所以不进 CI（ADR 0052 决策 8）。

CI（任意分支的 push、PR、手动触发）运行四项检查：全成员 `pytest`、midscene 的 `npm ci && npm run build && npm run typecheck:test && npm test`、`uv build --all-packages` 的打包元数据 smoke + 发布 gate 演练（打本地 tag `v99.0.0` 之后先执行版本号递增的检查，再构建并校验版本与 tag 一致），以及用后两项的产物按 local 态构建两个基础镜像的镜像 gate（与发布链同一道，两处 gate 与发布链推送基础镜像都经镜像构建 action `.github/actions/build-worker-image`）。一次性人工前置（PyPI trusted publisher、npm trusted publisher、GHCR 可见性核对）、TestPyPI 演练，以及**不推 tag 也可做的本地静态校验**，全在 [`.github/workflows/README.md`](./.github/workflows/README.md)；决策与理由在 [ADR 0037 决策 8](./docs/adr/0037-distribution-and-packaging.md)。

## 文档去哪读

全部文档的地图是 [`docs/README.md`](./docs/README.md)（按读者分类、每类的入口与 owner 表）。四层分工，决策与理由见 [ADR 0045](./docs/adr/0045-documentation-layering-and-placement.md)：

| 层   | 位置                                                                                                                                      | 内容                                                                                                     |
|------|-------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------|
| 决策 | [`docs/adr/`](./docs/adr/)                                                                                                                | 稳定决策的 what / why / trade-off，每篇带 Status 头、Accepted 的自包含。与其它文档冲突时以 ADR 与 code 为准 |
| 机理 | [`docs/internals/`](./docs/internals/README.md)                                                                                           | 给想懂机理的技术读者的横切解读：只讲 how、不复述 why，正文带 ADR 指针                                       |
| 使用 | [`docs/user-guide/`](./docs/user-guide/README.md)、根 [`README.md`](./README.md)、各包 `README.md`、`CHANGELOG.md`、随 CLI 发行的 agent skill、演示材料 [`docs/presentations/`](./docs/presentations/README.md) | 使用者与替使用者操作的 AI agent 读：产品说明口吻、零内部指代、包页面只作入口                                |
| 参与 | 本文、各包 `DEVELOPMENT.md`、[`.github/workflows/README.md`](./.github/workflows/README.md)                                                 | 在本仓库中的工作方式：布局、环境、测试、发布链                                                               |

另外两处：术语在 [`CONTEXT.md`](./CONTEXT.md)；contributor 侧 AI agent 的工作文档在 [`docs/ai-eng/`](./docs/ai-eng/README.md)，含外部一手来源 [`REFERENCES.md`](./docs/ai-eng/REFERENCES.md) 与两条复盘方法。

- 复盘方法（给 contributor 侧 AI agent 执行的任务指令，不是人手工清单）：[`docs/ai-eng/doc-health-review.md`](./docs/ai-eng/doc-health-review.md)（全部文档对照 code 去漂移）/ [`docs/ai-eng/code-health-review.md`](./docs/ai-eng/code-health-review.md)（全部生产代码查死代码 / 过时 / 违背 ADR）。事件驱动：显著构建里程碑或一批 ADR 增改后运行，不做周期性空转。Claude Code 里执行 `/doc-health-review`、`/code-health-review`（入口在 [`.claude/commands/`](./.claude/commands/)，作用是把方法文档提供给 agent 并强调不可跳过的步骤）；其它 AI coding 工具把对应方法文档整份作为任务指令即可。客观类问题由 agent 直接修改，主观类问题输出报告待批。
- 独立复核与同僚复核的工作约定：[`docs/ai-eng/peer-review.md`](./docs/ai-eng/peer-review.md)（何时做与怎么做见上文「如何参与」）。

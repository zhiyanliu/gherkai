# 开发笔记（contributor）

> 使用者向文档是 [user guide](../../docs/user-guide/README.md)，同目录的 [`README.md`](./README.md) 是它的入口页（逐字用作 PyPI 页面）；contributor 的总入口是根 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)。**本文件面向 contributor**，不随包发行。

## 包身份

本目录即发行包 **`gherkai-worker-novaact`**（import 名 `gherkai_worker_novaact`、console script `gherkai-worker-novaact`，见 [ADR 0037](../../docs/adr/0037-distribution-and-packaging.md) 决策 3）：worker 代码位于 `gherkai_worker_novaact/`，`spikes/` 与 `tests/` 不进发行包（安装后的包内没有这两个目录；sdist 也按 hatch 白名单 `include` 只收源码目录与 README / LICENSE / pyproject）。

> 目录名取 `novaact`（无下划线），以避开与 pip 包的 import 名 `nova_act` 同名。

## 模块

```
gherkai_worker_novaact/
├── __init__.py             ← 包级契约：零 `gherkai_core` / `gherkai_runtime` 依赖、必须是被组合根直接 spawn 的那个进程（ADR 0024）；修改本包前先阅读该文件
├── __main__.py             ← 包入口，argv 直通 `run_scope.main`（console script 指向同一个 main，零包装）
├── run_scope.py            ← 薄 worker 主流程：读一个 scope 的 job 并逐个执行其 scenario（含建连重试）、step 派发、会话与信号收尾、两个非 job 入口的分派
├── deterministic.py        ← 确定性 step 注册表：`@deterministic` 登记、单条匹配与批量 match
├── deterministic_steps.py  ← 包内建脚手架：只有内建导航一条（Given / When 后整句是一个地址；判定类示范进 features/steps/ 模板）
├── user_steps.py           ← 使用方 `steps/` 目录的加载（fail-loud，退出码 `EX_STEPS_LOAD = 2`）
├── evidence.py             ← step 级机读证据：Nova trajectory 裁成自有 schema 的 `evidence.json`，写出的是 UTF-8 的标准 JSON（取自轨迹的非有限数换成 null，不成对的代理项写成 JSON 的转义）（[ADR 0042](../../docs/adr/0042-step-evidence-and-explain.md)「产什么」）
└── lib/                    ← I/O 边缘与常量：`job_source.py`（job 入口）· `event_sink.py`（事件出口）· `event_bounds.py`（发出事件之前把说明截到 8192 字节、设备型号与系统版本各截到 255 字节之内，先脱敏再按 UTF-8 字节截断，截断前的完整说明写进 worker 日志；与 Midscene 的 `lib/event-bounds.mts` 共用跨语言夹具 `engines/fixtures/event-truncation-cases.json`，[ADR 0024](../../docs/adr/0024-worker-core-protocol.md)「字段语义」节「单条事件的大小」条）· `artifact_upload.py`（产物上传）· `output_encoding.py`（标准输出、标准错误与事件流写出的文本一律按 UTF-8，代理项写成 JSON 的转义，见下文「执行形态」一节）· `redact.py`（凭据脱敏，事件、evidence 与 stderr 出口共用）· `precheck.py`（建会话前的自检，也是读 job 行的唯一一处：`job_source.py` 交来原始字节，这里解码之后先做文本预检（嵌套至多 32 层、数字字面量至多 64 个字符，与 core 读事件行的文本预检同一条规则；两个上限远低于两个 worker 的 JSON 解析器自身的上限，那些上限随版本、设置与调用栈的余量变，碰得到时两个 worker 对同一行的结论可能不同），再解成 JSON 对象，先核 `schemaVersion`，再核 job 行的形态（必有键、取值、整数按字面量，数值的绝对值不超过 2 的 53 次方，与 core 读事件行同一条范围），最后按自己的 targets 核对 job 的目标与墙钟预算；同一行 job 与 Midscene 的 `lib/precheck.mts` 给出同一个放行或拒绝、拒绝说明逐字相同，由跨语言夹具 `engines/fixtures/worker-refusals.json` 对拍；匹配查询（`--match-steps`）的输入也经这里的解码、文本预检与解析（UTF-8 严格解码，上限与 job 行相同，`NaN`、`Infinity` 一类不属 JSON 的字面量不收），不是 UTF-8 文本、超出文本预检的上限、不是标准 JSON 的输入在两个 worker 上同样整批拒绝；worker 协议版本常量 `WORKER_PROTOCOL_VERSION` 也在这里，能力自述的 `schema_version` 与匹配查询的拒绝说明都取自它）· `workflow_setup.py`（workflow definition 的 create-if-not-exists）· `tunnel_warmup.py`（隧道会话预热：第一个 scenario 之前对预热地址导航一次，并按页面的可见结果归因，ADR 0051 决策 13）· `constants.py`（`MODEL_ID` / `WORKFLOW_DEF` / `NOVA_GRACE_MARGIN_S` / `SESSION_STOP_BUDGET_S`，以及隧道会话预热的常量，与组合根同值）；`__init__.py` 说明这组为何单独成子包
```

`tests/` 是 pytest 用例（`fixtures/` 中是真产物裁出的 trajectory 与一个中断用 worker），`spikes/` 是可独立运行的对标脚本。

## 环境

**本目录没有自己的 `.venv`**：它是 repo 根 uv workspace 的一个成员，worker 装进**与 CLI 同一个 venv**。依据见 ADR 0037 决策 3：「安装」与「拉起」正交；同 venv 使组合根可用 `[sys.executable, "-m", "gherkai_worker_novaact"]` 直接拉起，无包装进程，EVENTS_FD 经 `pass_fds` 直达。

```bash
uv sync            # 在 repo 根运行一次，五个 workspace 成员（core / runtime / cli / 本 worker / deploy_aws）一并装为 editable
```

依赖与版本锁定（`pyproject.toml`）：`requires-python = ">=3.13"`；SDK **锁定精确版本** `nova-act==3.4.187.0`，直接使用的 `bedrock-agentcore==1.22.0` 同样钉精确版本（worker 直接调它的 `BrowserClient`，nova-act 对它只给范围）
（升级的步骤是改 pin → 全套测试 + 模型评测集实际运行 → 随发版说明，见 [ADR 0042](../../docs/adr/0042-step-evidence-and-explain.md) 决策六），
`boto3>=1.34`、`botocore>=1.34`、`urllib3>=2` 直接声明，不经 nova-act 或 boto3 传递依赖：worker 直接 import 的包都自己声明（ADR 0037 决策 2c；对 Playwright 私有错误类型的导入带 ImportError 回退、属可选探测，不在此列）；包版本由 git tag 经 uv-dynamic-versioning 算出，不写入文件（ADR 0037 决策 2b）。

## 执行形态：薄 worker（pytest-bdd 已退役）

执行入口是包入口 `python -m gherkai_worker_novaact`（即 `gherkai_worker_novaact/run_scope.py` 的 `main()`），它是被组合根 spawn 的薄 worker：core 自解析 `.feature`，把每个 step 经 [ADR 0024](../../docs/adr/0024-worker-core-protocol.md) 协议派发给 worker（[ADR 0022](../../docs/adr/0022-bdd-runner-retired-core-parses-thin-worker.md)）。**pytest-bdd 入口（`bdd/` 层）已随 v0.x BDD 层退役删除**。

`python -m gherkai_worker_novaact` 与 console script `gherkai-worker-novaact` 是**同一个 `main()`**（worker 定位链第二、三级，ADR 0037 决策 3），行为逐字一致；**入口不做任何包装**（不起子进程、不改 fd）：worker 必须是组合根直接 spawn 的那个进程，中间的包装层可能使 fd3 丢失（EVENTS_FD 经 `pass_fds` 继承，ADR 0024 三通道；`npx` 实测会丢失，`uvx` 实测原样传递 fd3，是下文定位链第四级的依据）。

常规路径是经 `gherkai` CLI 运行；调试时也可手动直接运行 worker（下列命令从 repo 根执行；`<job json>` 的字段说明与可直接改用的样例见 [ADR 0024](../../docs/adr/0024-worker-core-protocol.md)「输入（core → worker）」一节）：

```bash
echo '<job json>' | AWS_REGION=us-east-1 RUN_ID=<本次运行的编号> uv run python -m gherkai_worker_novaact

# 两个非 job 入口（不建会话、不执行 job、零 AWS，[ADR 0036](../../docs/adr/0036-deterministic-capability-discovery.md)）；cli 的 `list-deterministic` / `doctor` / `list-engines` / run 前置 / plan 标注即转述它们：
uv run gherkai-worker-novaact --capabilities                          # 能力自述：{schema_version, engine, min_grace_s, targets, deterministic_steps, model_id, session_warmup}（清单每项 pattern、description、example、keywords、targets）
echo '[{"keyword":"Given","text":"\"https://example.com/\""}]' | uv run python -m gherkai_worker_novaact --match-steps   # 批量查询这些 step 各命中什么（内建导航在表里）
```

worker 侧**只有这两个 flag**：确定性清单是 `--capabilities` 对象的 `deterministic_steps` 键，**没有 `--list-deterministic` 入口**（加键不加入口，ADR 0036「5.」）；未识别的 flag 会进入 job 模式并读取 stdin，不会输出不完整的自述。

worker 写到标准输出、标准错误与事件流（`EVENTS_FD`）的文本一律按 UTF-8 写，不随本机的区域设置与 `PYTHONIOENCODING`：`main()` 开头先设好标准输出与标准错误（启动时关着的流不动），事件流按 UTF-8 打开（`lib/event_sink.py` 的 `EventSink.from_env`，这一写法的依据见 `lib/output_encoding.py` 的模块头）。UTF-8 写不出的只有代理项（U+D800 至 U+DFFF 的码点，使用方 step 的模式可以带它），逐个写成 `\udXXX` 这样的 JSON 转义，其余字符照原样写出；事件行在 `EventSink.emit` 里先经 `utf8_writable` 写好转义，再写到事件流或云端的事件表（`EVENTS_DDB_TABLE`），两种事件通道写下的是同一行。能力自述、匹配查询的回答与事件行因此仍是标准 JSON，这三处与 Midscene 的 worker 写法相同（[ADR 0037](../../docs/adr/0037-distribution-and-packaging.md) 决策 7「标准 JSON」条）。事件行里的数字同样是标准 JSON：`step_done` 的 `cost.time_worked_s` 取自 SDK，SDK 给出无穷或非数时按没有取到处理，不写进 cost（`run_scope._cost_from_result`）。不成对的代理项读回的值与原值相同；一个高代理项紧跟一个低代理项时，读的一方把这两个转义读成一个基本平面之外的字符。事件行里带代理项时 core 按协议拒收这一条（ADR 0024「事件的读法」条第 13 项），转义只让 worker 不以编码错误结束。手动验证时，`PYTHONIOENCODING=latin-1` 改的是三个标准流的编码；事件流不写明编码时会取区域设置的编码，`LC_ALL=C PYTHONCOERCECLOCALE=0 PYTHONUTF8=0` 把区域设置的编码设成 ASCII，用来核对写明编码之后事件流写出的字节不受它影响。两种设置下 worker 写出的字节都不变。

引擎特定的 env（worker 侧读取；`lib/constants.py` 与 `run_scope.py`）。使用者向的完整 env 清单与「在哪里设才生效」见 [`docs/user-guide/configuration.md`](../../docs/user-guide/configuration.md)，取值的权威在 code 与该页；下表只补充 contributor 需要的定位：常量所在文件、缺省值的标定依据。

| env | 缺省 | 作用 |
|---|---|---|
| `NOVA_MODEL_ID` | `nova-act-v1.0`（`lib/constants.py` 的 `MODEL_ID`） | 传给 `Workflow(model_id=...)` 的模型 id，同时是 `--capabilities` 的 `model_id`。默认锁定 GA 版本、不用 `nova-act-latest` 别名，更换默认值须随发版评估（[ADR 0044](../../docs/adr/0044-engine-model-selection-and-override.md) 决策 1/2 两引擎规则一致，现值登记在该 ADR）；Nova 侧的选型证据见 [ADR 0004](../../docs/adr/0004-novaact-iam-auth-via-workflow.md)「模型版本选择策略」 |
| `NOVA_ACT_TIMEOUT_S` | `120`（`run_scope.ACT_TIMEOUT_S`） | 单个 `act` / `act_get` 的超时上界（SDK 允许 [2,1800]）；真值在组合根，由它注入 worker（[ADR 0024](../../docs/adr/0024-worker-core-protocol.md) act 有界返回） |
| `NOVA_SESSION_STOP_BUDGET_S` | `8`（`lib/constants.py` 的 `SESSION_STOP_BUDGET_S`） | worker 自己调 StopBrowserSession 的预算：超过即记为释放失败、以退出码 1 退出，线程留给进程退出回收；须小于 `NOVA_GRACE_MARGIN_S` 减去截图排空的 6 秒（[ADR 0028](../../docs/adr/0028-transient-network-ssl-resilience.md) 会话泄漏防护） |
| `NOVA_GRACE_MARGIN_S` | `30`（`lib/constants.py`） | 自报 grace 下限的收尾余量：`min_grace_s = NOVA_ACT_TIMEOUT_S + NOVA_GRACE_MARGIN_S`。30 由真容器标定得出（会话释放 ≤9 秒 + 截图队列退出段排空 6 秒，留约两倍余量；推导写在该常量旁注） |
| `NOVA_LOGS_DIR` | 无（不设即回落 SDK `mkdtemp` 出的临时目录） | Nova SDK 的 trajectory 落点，组合根注入 `<report_dir>/<run_id>/nova-trajectories` 绝对路径（子目录名的单一真源是 `runtime/gherkai_runtime/names.py` 的 `ARTIFACT_SUBDIR`）；worker 主流程与 uploader 都读它 |
| `RUN_ID` | 无（缺失时 worker 在执行前自检之后、建会话之前以 1 退出，不发事件） | 本次运行的编号，编码 StartBrowserSession 请求名的 run 段（见下文「浏览器会话与会话事件」节，[ADR 0051](../../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 3、4）；本机由组合根注入，云端由 RunTask overrides 注入（[ADR 0024](../../docs/adr/0024-worker-core-protocol.md)「run_id + scope_id 注入 worker」条）；有 `EVENTS_DDB_TABLE` 时事件出口也读它（`lib/event_sink.py`） |
| `AWS_REGION` | 无（模块级读一次；未设时建 AgentCore 浏览器会话即失败：`BrowserClient` 只认显式的 region 字符串、不读 profile 配置；boto3 默认链里也没有 region 时，更早在 `ensure_workflow_definition` 处报 `NoRegionError`） | Workflow / AgentCore 会话 / 三条 I/O 边共用的 region，由组合根落实后注入（见 `run_scope.REGION`） |
| `GHERKAI_EXTRA_HTTP_HEADERS` | 无（未设即零行为变化） | JSON 对象；组合根在 `--expose-local` 方式下注入，worker 在 browser context 级设为额外请求头（[ADR 0035](../../docs/adr/0035-local-app-testing-via-tunnel.md)） |
| `GHERKAI_SESSION_WARMUP_URL` | 无（未设即不预热） | 隧道会话预热地址；组合根在 `--expose-local` 方式下与 `GHERKAI_EXTRA_HTTP_HEADERS` 一并注入，worker 在第一个 scenario 之前对网页目标导航一次以换取会话 cookie；只有额外请求头而没有预热地址时记 `precheck_failed`、不建会话（[ADR 0051](../../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 13）；常量在 `lib/constants.py`，预热逻辑在 `lib/tunnel_warmup.py` |
| `GHERKAI_PARENT_PID` | 无（不设即不核验所属进程；容器主进程与手动直接运行都不设） | 本机启动方（core 的子进程 adapter）传入的所属进程号；worker 进入 job 模式时起守护线程，立即核验一次，此后每 `run_scope.PARENT_POLL_S`（5 秒）核验一次，所属进程已退出即按收到 SIGTERM 协作停止并释放会话（[ADR 0024](../../docs/adr/0024-worker-core-protocol.md) 终止契约「父进程消失视同停止信号」条） |

使 CLI 指向本 checkout（dev 覆写，worker 定位链第一级）：`export GHERKAI_WORKER_NOVAACT_CMD="$(pwd)/.venv/bin/python -m gherkai_worker_novaact"`；workspace 已装 editable 时通常**不需要**（第二级同 venv 即命中）。本引擎还有**第四级**：CLI 版本是纯发行版、且 `uvx` 在 PATH 时，回落到 `uvx gherkai-worker-novaact==<CLI 版本>` 拉起（uvx 虽是包装进程，实测不丢弃 fd3，也转发 SIGTERM）；midscene 没有这一级（`npx` 实测会替换 fd，事件全部丢失）。

## 鉴权（纯 IAM，不用 NOVA_ACT_API_KEY）

复用本机 AWS 凭证，经 Nova Act 的 `Workflow` 构造（见 [ADR 0004](../../docs/adr/0004-novaact-iam-auth-via-workflow.md)）：

- `model_id=MODEL_ID`（`lib/constants.py` 里锁定的 GA 版本 `nova-act-v1.0`，env `NOVA_MODEL_ID` 可覆盖，[ADR 0004](../../docs/adr/0004-novaact-iam-auth-via-workflow.md)「模型版本选择策略」），`boto_session_kwargs={"region_name": <AWS_REGION>}`（region 不硬编码：由组合根落实后经 `AWS_REGION` 注入，见 `gherkai_worker_novaact/run_scope.py` 的 `REGION`；[ADR 0016](../../docs/adr/0016-execution-architecture-core-lib-run-model.md) 决策 C / [ADR 0033](../../docs/adr/0033-iac-aws-backend-and-composition-wiring.md)）
- workflow definition：**代码自动 create-if-not-exists**（`gherkai_worker_novaact/lib/workflow_setup.py` 的 `ensure_workflow_definition()`，worker 与 spike 已接入），无需手动执行 CLI。boto3 调用与 `aws nova-act create-workflow-definition` 等价。
- **实测约束**：`NovaAct` 依赖 contextvar 识别 workflow（`get_current_workflow()`），因此须使用 `@workflow` 装饰器或手动调用 `set_current_workflow(wf)`；worker 使用 `with Workflow`，故须手动调用（见 `gherkai_worker_novaact/run_scope.py` 的 `with _WorkflowGuard(wf)` 与 `set_current_workflow`；`_WorkflowGuard` 使退出时更新工作流运行状态的那次调用失败只记日志、不改变退出码）。AgentCore 会话的 Start / Stop 由 worker 直接经 bedrock-agentcore 的 `BrowserClient` 持有、不经 SDK 的 `cdp_session`（ADR 0028「会话泄漏防护」）。

## 浏览器会话与会话事件

worker 为自己持有的每个 AgentCore 浏览器会话向 core 成对发出 `session_opened` / `session_closed`，与 Midscene worker 是同一套事件、同一条配对与释放判定（[ADR 0051](../../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 决策 4）。实现集中在 `run_scope.py` 的 `_BrowserSession`：

- **发出时机**：`StartBrowserSession` 返回后、取连接头与建立 NovaAct 连接之前发 `session_opened`（`origin: created`，`sessionId` 与 `name` 都取 AgentCore 会话 id，不带 `device`）；正常收尾、停止信号、会话预热失败、建连重试丢弃的 attempt 这几条收尾路径都为每个会话发恰一条 `session_closed`。`StopBrowserSession` 在 `NOVA_SESSION_STOP_BUDGET_S` 内成功返回记 `release: confirmed`，否则记 `unconfirmed` 并以退出码 1 退出。桌面会话的 `session_closed` 不带 `observedS` 与 `providerMinutes`，job 也因此没有设备计量两键（决策 7）。
- **请求名**：每次 `StartBrowserSession` 都带会话名，格式与 Midscene 的 `src/device/session-name.mts` 相同：`gherkai:<run_id>:<scope 哈希>:<尝试序号>:<scope_id 百分号编码>`，长度上限按 AgentCore 的约束取 100，超长只截最后一段。尝试序号从 1 起，建连重试每发一次 Start 加一。规则在本 worker 里另有一份 Python 实现（`run_scope.session_request_name`），改规则时两处同改，单测用同一组期望值。
- **会话超时**：每次 `StartBrowserSession` 同时带 `sessionTimeoutSeconds`，取 job 的墙钟预算（`timeoutS`）向上取整加 120 秒、限制在 60 到 28800 秒之间，预算为空时不传、保持服务默认（协议仍允许空预算，core 不再产出；`run_scope.browser_session_timeout_s`；用途是收紧泄漏会话的计费上界，见 [ADR 0024](../../docs/adr/0024-worker-core-protocol.md) 终止契约「泄漏兜底」条）。三个数与 Midscene 桌面 worker（`engines/midscene/src/worker/surface-desktop.mts` 的 `browserSessionTimeoutS`）取值相同，两边的单测都读 `engines/fixtures/browser-session-timeout.json` 核对，改动时两处一起改。
- **停止时仍在途的 Start**：停止信号到达时 Start 尚未返回，worker 再等 `run_scope.START_SETTLE_S`（1.5 秒）；仍未返回即发一对 `origin: attempted` 的事件（`sessionId` 为 null，`name` 取请求名）并记为释放失败，以退出码 1 退出。这段等待只在没有 act 在途时出现，已含在 `NOVA_GRACE_MARGIN_S` 的余量之内。Start 在等待窗口内返回、或停止信号落在 Start 返回之后与 `scope_started` 之前时，会话已建起：发出 `session_opened` 后直接释放并发 `session_closed`，不取连接头、不建 NovaAct 连接（Start 返回时已停止的情形）、不发 `scope_started`，退出码按释放结果取 0 或 1。
- **依赖 `RUN_ID`**：请求名的 run 段取 env `RUN_ID`（见上文 env 表）。经 CLI 运行时由组合根注入，手动直接运行 worker 时须自行设置（见上文命令）。

## 确定性 step：内建脚手架 vs 使用方的 `steps/`

确定性注册表由两部分组成：**本包内建脚手架**（`gherkai_worker_novaact/deterministic_steps.py`，只有内建导航一条；曾内置的「页面地址匹配」已退役，示范进仓库 `features/steps/`）**与使用方项目里的 `steps/` 目录**（ADR 0037 决策 4）。使用方**不修改包内文件**（包内文件是发行内容，修改等同于 fork）；使用方侧的写法见 [user guide](../../docs/user-guide/writing-deterministic-steps.md)。

steps 目录 worker **只认环境变量 `GHERKAI_STEPS_DIR`**：`--steps-dir` flag、提交时 CLI 进程的 env `GHERKAI_STEPS_DIR`、项目配置文件 `gherkai.toml` 的 `steps-dir`、默认 `./steps` 依次取第一个给出的值，由 CLI 侧（组合根）解析、随 run definition 持久化后注入（配置文件那一层见 ADR 0053 决策 2），worker 不自行推断路径（ADR 0037 决策 4）。手动直接运行 worker 时须自行设置该 env：

```bash
GHERKAI_STEPS_DIR=$PWD/steps uv run gherkai-worker-novaact --capabilities   # deterministic_steps 含使用方 step
```

自动加载的筛选与顺序**两引擎同一条规则**：按相对 steps 根的路径排序递归遍历 `*.py`，排除路径任一段以 `_` 开头的文件或目录（供其它 step 文件 import 的辅助模块，`_pages/` 整棵目录跳过）与 `test_*.py`（使用方自己的测试），再逐个按文件路径加载。排序的目的是使注册顺序可复现，进而使能力清单与 conflict 清单可复现。

加载实现（`gherkai_worker_novaact/user_steps.py`）的两条不变量，各有实测依据：

- **steps 根不进 `sys.path`**：否则使用方目录里的一个 `json.py` / `re.py` 即遮蔽标准库，且症状与原因相距极远。故按文件路径 `spec_from_file_location` 加载，模块名置于合成命名空间 `gherkai_user_steps.*` 下；合成包的 `__path__` 指向 steps 目录本身，使 step 文件间的**相对** import（`from . import _helpers`、`from ._pages import selectors`）可用；被排除在自动加载之外的 `_` 前缀文件 / 目录正是这类辅助模块。
- **加载失败 fail-loud**：任一文件 import 失败或目录不存在 → 非 0 退出（`EX_STEPS_LOAD = 2`）并指名文件。绝不静默跳过：跳过等同于把确定性 step 替换为 AI catch-all，且 run 仍可能判为「通过」。注册入口（`deterministic.py` 的 `deterministic()`）的校验在 step 文件顶层执行，失败同样落在这一条：description 与 example 必填（省略这个参数、`None` 或空串算缺，都说缺的那一句；别的不是字符串的值说类型不对，不按真假值区分，两种语言里哪些值为假不同）；pattern、description、example 都须是字符串，说明点名这条模式与不合的那一项，与 Midscene 侧逐字相同（[ADR 0036](../../docs/adr/0036-deterministic-capability-discovery.md)「边界与互链」节）；句柄形态的校验见 [ADR 0050](../../docs/adr/0050-deterministic-step-handles-and-testing.md) 决策 1。类型在注册入口核，是因为别处接不住：编译好的正则对象能通过 `re.compile`，要到能力自述序列化时才以回溯结束；不是字符串的 description、example 会原样进能力自述，命令行工具核对条目时拒掉整个引擎，说明里没有文件与模式。

Nova 侧**不需要** midscene 那条「加载完某文件若零注册即报错」的校验：同进程 + 绝对包 import 恒命中同一 module 对象，不存在 midscene 的「模块双实例导致注册写入一张不会被读取的表」风险。

云端后端同样**只认 `GHERKAI_STEPS_DIR`**，但取值来自定制 worker 镜像的 `ENV GHERKAI_STEPS_DIR=/app/steps`（steps 随 `COPY` 构建进镜像），不由本机 shell 或 CLI 注入（[ADR 0038](../../docs/adr/0038-worker-image-delivery.md)）。

## 运行测试

从 **repo 根**执行（本目录没有独立 venv）：

```bash
uv run pytest -q engines/novaact/tests     # 只运行本引擎
uv run pytest -q                           # 运行全 workspace（根 testpaths 已含本目录）
```

## 运行 spike（可独立运行，不进 wheel）

```bash
AWS_REGION=us-east-1 uv run python engines/novaact/spikes/wikipedia_benchmark.py    # 对标基准（维基百科端到端）
AWS_REGION=us-east-1 uv run python engines/novaact/spikes/negative_assertions.py    # 负向断言探针：构造必假断言，验证失败能被判为失败（对标 midscene 05）
```

## 报告落点

Nova Act 每次 `act`/`act_get` 各产出一个 trajectory HTML。落点分两种：

- **正常经 cli 运行**：组合根经环境变量 `NOVA_LOGS_DIR` 注入 run 专属持久目录 `reports/<run_id>/nova-trajectories`，worker 原样交给 `NovaAct(logs_directory=...)`（[ADR 0027](../../docs/adr/0027-runreport-aggregation-index.md)；scope 级 `session_summary.json` 落同一 base）；产物再经 `ArtifactUploader` 传 S3（[ADR 0029](../../docs/adr/0029-engine-artifacts-to-s3.md)）。
- **手动直接运行 worker / spike**（不设 `NOVA_LOGS_DIR`）：回落 SDK 默认的系统临时目录 `$TMPDIR/..._nova_act_logs/`（会被系统清理）；需持久化时自行传入 `NovaAct(logs_directory=...)`（见 [ADR 0010](../../docs/adr/0010-spike-as-apples-to-apples-benchmark.md)）。

`--no-report` 方式由组合根经 env `GHERKAI_NO_ARTIFACTS=1` 告知：worker **不收集、不上报**引擎原生产物（不带 `session_summary.json`、不发任何 reportRef、不产 step 级 evidence）。Nova Act SDK 没有关闭 trajectory 的开关，此方式下 worker 不传 `logs_directory`，SDK 仍把 trajectory 写入自己 `mkdtemp` 出的临时目录；这是 SDK 内部行为、不进项目（ADR 0037 决策 3）。一次 run 的全部产物落点（两引擎横向、local 与 cloud 两个后端）见 [`docs/internals/artifacts-and-evidence.md`](../../docs/internals/artifacts-and-evidence.md)。

## 容器镜像（面向发布方）

`Dockerfile` 构建的是云端后端（Fargate）的 worker **基础镜像**（`gherkai-worker-novaact` + SDK 运行时 + 协议层，**零使用方内容**）；使用方的定制层模板（`FROM <基础镜像>` + `COPY steps/` + `GHERKAI_STEPS_DIR`）与推送流程见 [ADR 0038](../../docs/adr/0038-worker-image-delivery.md)（包 README 已降为入口页、不再带模板）。

同一份 Dockerfile 有**两态**，由 `--build-arg WORKER_SOURCE=` 选择（ADR 0037 决策 5）：

- `index`（默认；发布链推往 GHCR 的构建用此态）：按 `--build-arg WORKER_VERSION=X.Y.Z` 从 PyPI 安装已发行包；本态不 COPY，build context 任意。
- `local`（发行前本地验证镜像；CI 与发布链的镜像 gate 也用此态，经镜像构建 action `.github/actions/build-worker-image` 构建，见 [`.github/workflows/README.md`](../../.github/workflows/README.md)）：安装 build context 里的 wheel；容器内无 git 元数据，`pip install .` 无法算出版本，故先执行 `uv build`，再用本机构建的脚本 `image_gate.sh` 构建（它与 action 共用挑产物与读回标注的脚本；从 repo 根执行，要 docker 与 uv）：

```bash
rm -rf dist/image   # 先清空：dev 版本号随提交变化，目录里留着别的版本的 wheel 时脚本拒绝构建（它要求恰有一个）
uv build --package gherkai-worker-novaact --out-dir dist/image
bash .github/scripts/image_gate.sh novaact dist/image   # 只把匹配的 wheel 拷进临时 context；镜像 tag 为 gherkai-worker-novaact:gate
```

基础镜像带两个镜像标注（worker 协议版本与能力，[ADR 0038](../../docs/adr/0038-worker-image-delivery.md)「概念模型」节下「镜像标注」段），取值以构建参数传入，没给、与 worker 的能力自述不一致或能力自述不是标准 JSON（读出的值还须写得回标准 JSON 的 UTF-8 文本，与 `.github/scripts/worker_labels.py` 同一条规则；命令行工具读能力自述照收不成对的代理项、这里不收）时 final stage 的冒烟让构建失败，所以不直接 `docker build` 整份 Dockerfile：脚本先只构建安装阶段、在里面执行能力自述算出两个取值，再构建整份文件，之后读回镜像上的两个标注与传入的取值比对（做法与 index 态的手动构建见 `.github/workflows/README.md`「两态基础镜像 Dockerfile 的本地态 build」节）。

实际构建已验证的三条约束：

- **必须 `--platform linux/amd64`**：Fargate task-def 固定 X86_64；在 arm Mac 上不加该参数会 build 出 arm64 镜像，容器启动期报 `exec format error`、无法启动（ADR 0033/0038）。
- **经典 builder（无 buildx）会连未选中的 stage 一并执行**，故两个 stage 都对「本 stage 的参数未给」保持容忍（`if [ -n … ]`）；把关点在 final stage 的冒烟（`--capabilities`，不需要 AWS）：未给 build-arg 时在此处 fail-loud，不延后到 Fargate 启动期。
- wheel 必须以**原文件名**安装：pip 从文件名解析发行名 / 版本 / tag，改名后 pip 以「Invalid wheel filename」拒绝安装。

**不装 chromium 二进制**：worker 连接的是 AgentCore 云浏览器（`BrowserClient` 取 CDP 连接头 → NovaAct `connectOverCDP`），playwright 只作 CDP 客户端库、不 launch 本地 chromium；镜像因此省下几百 MB，已实际运行验证。

## 相关 ADR

[0004](../../docs/adr/0004-novaact-iam-auth-via-workflow.md) IAM 鉴权 ·
[0010](../../docs/adr/0010-spike-as-apples-to-apples-benchmark.md) spike 作同题对标 ·
[0016](../../docs/adr/0016-execution-architecture-core-lib-run-model.md) 执行架构 ·
[0020](../../docs/adr/0020-step-phrasing-default-ai-deterministic-scaffold.md) step 措辞与角色边界 ·
[0022](../../docs/adr/0022-bdd-runner-retired-core-parses-thin-worker.md) 薄 worker ·
[0024](../../docs/adr/0024-worker-core-protocol.md) worker↔core 协议 ·
[0027](../../docs/adr/0027-runreport-aggregation-index.md) 报告聚合 ·
[0028](../../docs/adr/0028-transient-network-ssl-resilience.md) 网络韧性与退出码 80 ·
[0029](../../docs/adr/0029-engine-artifacts-to-s3.md) 产物上传 ·
[0033](../../docs/adr/0033-iac-aws-backend-and-composition-wiring.md) IaC 与装配 ·
[0035](../../docs/adr/0035-local-app-testing-via-tunnel.md) 本机应用隧道 ·
[0036](../../docs/adr/0036-deterministic-capability-discovery.md) 能力自述 ·
[0037](../../docs/adr/0037-distribution-and-packaging.md) 分发与打包 ·
[0038](../../docs/adr/0038-worker-image-delivery.md) 镜像交付 ·
[0042](../../docs/adr/0042-step-evidence-and-explain.md) step 级证据与 SDK 版本锁定 ·
[0044](../../docs/adr/0044-engine-model-selection-and-override.md) 模型选择与覆盖 ·
[0051](../../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 会话事件、会话请求名与隧道会话预热

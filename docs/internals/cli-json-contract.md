# gherkai CLI 的 `--json` 字段契约

> **定位**：`--json` 字段的参考页，面向用它编写脚本或 agent skill 的读者（ADR 0041 决策五）。**权威在 code**：`core/gherkai_core/serialize.py`
> 与 `cli/gherkai_cli/render.py`（渲染器）、`runtime/gherkai_runtime/compose.py`（`artifacts` 四键的落点拼装：`local_artifact_locations` / `cloud_artifact_locations`；`list-runs` 与 `settle-runs` 的顶层落点：`local_run_list_location` / `cloud_run_list_location`）、`runtime/gherkai_runtime/settle.py`（`settle-runs` 每项的 `outcome` 与 `reason`）、`core/gherkai_core/adapters/run_store/run_dir.py`（`staging_dirs[]` 每项的 `outcome` 与 `reason`）、`cli/gherkai_cli/__main__.py`（`doctor` / `list-engines`，另注入 `artifacts.worker_log`；`list-runs` 的清单口径与合并）、
> `deploy_aws/gherkai_deploy_aws/workers.py`（`list-workers`）；worker 侧两组：`engines/novaact/gherkai_worker_novaact/evidence.py`
> 与 `engines/midscene/src/worker/evidence.mts`（`evidence` 的固定键，两引擎结构相同）、`engines/novaact/gherkai_worker_novaact/deterministic.py`
> 的 `list_registry()` 与 `engines/midscene/src/worker/deterministic.mts` 的 `listRegistry()`（`list-deterministic` 每项的键，worker 自述、CLI 转述；唯一例外 `available_targets` 由 CLI 调用 `runtime/gherkai_runtime/compose.py` 的 `available_targets()` 求交集后附加）。
> 本页与 code 的一致性由护栏保证：`cli/tests/test_cli_json_contract.py` 与 `deploy_aws/tests/test_workers.py` 用真渲染器生成样例
> （`explain` 的 `evidence` 用一份与两引擎映射测试结构相同的手写夹具）、递归收集全部键名（引擎原样透传的 `actions[].args` 与 `acts[].result`、对本工具不透明的 `sessions[].provider_minutes` 与 `sessions[].device`、`deploy list-workers` 原样带出的 `variants[].capabilities` 五个节点不向下递归）、
> 逐个断言出现在本页对应命令的那一节里，漏键即测试失败（按 `## ` 标题分节，别节写过的同名键不计入本节；某节对与别节形状相同的结构只写一句「形状同 …」时，该结构以下的键在本节或被引用的节里写出即可，这类引用在 `cli/tests/test_cli_json_contract.py` 里逐条登记）；`doctor` 另把查本机与查云端两边各检查项的 `section` 与 `name` 值（按引擎后缀归一为 `<engine>`）与本页 `doctor` 一节列出的集合逐项对照。本页只说明有哪些字段、各自的含义与出现条件，不说明理由——理由在 ADR。
> **agent skill 里的那份是本页的确定性转换副本**（`cli/gherkai_cli/skills/gherkai/references/cli-json-contract.md`，随 CLI wheel 发行）：
> 由 `tools/render_skill_contract.py` 生成，去掉本引用块与下方的姊妹页导航段，并把仓库内指针与内部用词改写成使用方可访问的形态；
> 本页改动后需重新运行生成器，`cli/tests/test_skill.py` 断言副本与转换结果相等（不用链接、不人工维护第二份的理由见 ADR 0043 决策四）。

姊妹页分工（本页只讲字段）：字段背后的判定语义（四层归约 / 状态 / 退出码）见 [`verdict-model.md`](./verdict-model.md)；`artifacts` 各键指向的落点与证据见 [`artifacts-and-evidence.md`](./artifacts-and-evidence.md)；推进链与收尾的写序见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md)。

通则：`--json` 下 **stdout 只有一个 JSON 文档**，诊断与进度一律输出到 stderr；`null` 表示「无此值」（如无成本、未落值），
省略键表示「此形态下不存在」（各节注明）。标准输出的编码是 UTF-8 时，写不出的字符（不成对的代理项）写成 `\uXXXX` 转义；编码不是 UTF-8 时（如 latin-1 或 ASCII 终端），输出只写 ASCII，非 ASCII 字符一律写成 `\uXXXX` 转义，基本平面之外的字符写成一对代理项的转义。这样的字符只出现在字符串里，文档仍是标准 JSON，按 UTF-8 读回的值不变。退出码非 0 的前置 / 读取失败路径 stdout 可为空、诊断输出在 stderr；`run` 以非零退出码结束时 stdout 也可能为空（见下方 `run` 一节末段）。因此**须先按退出码分流，stdout 非空时再解析**。
退出码含义见 `docs/user-guide/running-and-results.md`「退出码」。

## `gherkai run … --json`

`run` 只有本机后端：给出 `--backend cloud`（命令行上，或项目配置文件 `[common]` 的 `backend` 为 `cloud`）时在开始执行之前以退出码 2 结束，stdout 没有输出，stderr 说明云端后端的执行经 `gherkai submit --backend cloud`；云端 run 的机读结果用 `status --json` 读取。

顶层由三部分组成：RunResult（判定）、`run_meta`（definition）、`artifacts`（落点）。判定部分从这个 run 的记录得出：run 与各 job 的状态、没有判定明细的 job 的说明都取自运行状态记录（与 `status --json` 读到的相同），启动过、得出了结果的 job 另带它的判定明细；`--no-report` 不写记录，按同一套规则在内存里得出。

| 键 | 类型 | 含义 |
|---|---|---|
| `run_id` | string | 本次 run 的 id（可排序时间戳前缀 + 随机后缀） |
| `status` | `passed` / `failed` / `error` / `aborted` | run 级状态，取自运行状态记录。由各 job 的状态得出，按序取第一条成立的：有 job 为 `error` 则 `error`；否则有 job 为 `failed` 则 `failed`；否则有 job 为 `aborted` 或 `skipped` 则 `aborted`（这个 run 没有执行完，例如被使用方中断）；否则 `passed` |
| `message` | string \| null | run 级说明：余下的 job 为什么没有启动，取自运行状态记录，键恒在，没有时为 null。run 结束时还有 job 没有启动才有值，取值是下列之一：「已超过允许运行的时间」（离 `run_meta.deadline_at` 不到 60 秒时不再启动 job，到了 `deadline_at` 执行中的 job 被停下）、「有 job 出错，余下的 job 不再启动（fail-fast）」、「收到中断信号，余下的 job 不再启动」（Ctrl-C 或 SIGTERM）；几种情形先后发生时取最先发生的那一种。这些 job 在 `jobs[]` 里记为 `skipped`，各带一句说明 |
| `duration_ms` | number \| null | run 级墙钟（含并发，不等于各 job 之和） |
| `total_tokens` / `total_time_worked_s` | number \| null | 跨 job 的引擎原生量合计（Midscene 上报 tokens、Nova 上报 agent 工作秒），只计有判定明细的 job；无引擎上报时为 null，**不折算为美元** |
| `device_observed_s` / `device_observed_missing` | number / int \| 省略 | 仅当 run 含设备目标 job 时出现：有判定明细的各设备 job 的 `device_observed_s` 之和，与 `origin` 为 `created` / `discovered` 而 `observed_s` 为 null 的会话总数（不计入合计；`attempted` 的尝试两键都不计）；设备 job 全部没有启动时两键都是 0。执行中被结束、没有判定明细的设备 job 不计入：它的占用时长在 run 结束之后才有，用 `explain` 查看 |
| `jobs[]` | array | 运行定义里的全部 job（即每个 scope），按 `run_meta.jobs` 的次序各一项，见下 |
| `run_meta` | object | 本次 run 的 definition（提交时固定），见下 |
| `artifacts` | object | 产物落点，见下；`--no-report` 时**省略**（例外：`--no-report --quiet` 仍保留 `worker_log` 一个键） |

`jobs[]` 每项有两种形态。启动过、得出了结果的 job 带下表的全部键，状态取自运行状态记录，其余各键取自它的判定明细。没有判定明细的 job（没有启动，或这个 run 被结束时它还没有结果）只有 `scope_id`、`status` 与 `message` 三个键，三者都取自运行状态记录，`message` 是 run 结束时为它写下的说明（如「fail-fast：其他 job 出错，本 job 没有启动」）：

| 键 | 类型 | 含义 |
|---|---|---|
| `scope_id` | string | scope 键：`@scope:` 的值，或未标 scope 时的 scenario id（形态见下文 `scenario_id`） |
| `status` | `passed` / `failed` / `error` / `skipped` / `aborted` | job 的状态，与 `status --json` 的 `jobs[].status` 相同。`aborted` 表示已启动、执行中被停下而内容不完整：`--fail-fast` 中止这个 run、使用方中断（Ctrl-C / SIGTERM），或被这个 run 允许运行的时间截断。`skipped` 表示没有启动（`--fail-fast`、使用方中断或超过允许运行的时间之后余下的 job），这样的 job 没有判定明细 |
| `duration_ms` | number \| null | scope 墙钟：从 `scope_started` 到 `scope_done`，不含建立会话的时间（设备目标也不含获取设备的时间）；未收到 `scope_started` 或 `scope_done` 时为 null（执行前失败、超时、worker 异常退出、被中止） |
| `total_tokens` / `total_time_worked_s` | number \| null | 本 job 的原生量合计（失败的 act 也计入） |
| `session_id` | string \| null | 云端浏览器会话 id（血缘；两个引擎都是 AgentCore 浏览器会话 id，可与 worker 日志对应；Nova Act 的轨迹目录按另一种会话 id 命名，worker 日志里有两者的对应行）；设备目标为 Device Farm 远程访问会话的 ARN |
| `sessions[]` | array \| 省略 | 本 job 开过或尝试过的每个会话一项：设备目标是 Device Farm 远程访问会话，桌面目标是 AgentCore 浏览器会话（两个引擎的桌面 worker 都报出会话的建立与停止）；没有会话记录的桌面 job 省略此键。每项含 `session_id`（结果未知的创建尝试为 null）、`name`（会话名；桌面目标与 `session_id` 相同，结果未知的创建尝试为这次请求携带的会话名）、`origin`（`created` / `discovered` / `attempted`；两个桌面 worker 不报 `discovered`）、`release`（`confirmed` / `unconfirmed`）、`observed_s`（worker 观察到的占用秒数，缺则 null；两个桌面 worker 不报，为 null）、`provider_minutes`（服务商回报的 `{total, metered, unmetered}` 快照，缺则 null；两个桌面 worker 不报，为 null）、`device`（worker 原样报出的设备描述，形如 `{platform, model, osVersion, unit}`、对本工具不透明，缺则 null；两个桌面 worker 不报，为 null；文本输出的「设备」一行与报告页的设备描述由代表会话的这一项派生）。这几项照 worker 报出的记录，本工具不按目标改写或补全 |
| `device_observed_s` / `device_observed_missing` | number / int \| 省略 | 仅设备目标（桌面 job 带会话记录时同样省略）：本 job 各会话 `observed_s` 之和，与 `origin` 为 `created` / `discovered` 而 `observed_s` 为 null 的会话数（不计入合计；`attempted` 的尝试两键都不计，逐条见 `sessions[]`） |
| `error_type` | string \| null | job 级归因（如 `timeout`、`precheck_failed`、`acquire_timeout`、`session_lost`、`release_failed`）；skipped/aborted 恒 null、原因在 `message`。`timeout` 表示 job 自己的墙钟预算到点，`message` 为「job 超时（预算 Ns，已中止）」；被这个 run 允许运行的时间截断的 job 记 `aborted`、没有归因，`message` 为「这个 run 已超过允许运行的时间，job 被中止」。`release_failed` 表示有会话未能确认停止（设备目标与桌面目标都可能出现），`message` 列出会话名，并按目标说明到哪里核对 |
| `message` | string \| null | job 级未达 passed 的原因原文（超时、没有启动、fail-fast、使用方中断或运行时间用尽导致的中止、worker 异常退出等）；passed 时为 null。这个 job 的事件流截断过时（worker 发出的一条事件不合要求，或一条事件写不进本机的事件记录），状态是 `error` 或 `aborted`，说明里带截断的原因（以「worker 异常：」开头，或是写不进事件记录的那一句；判定不出自截断时前面另有「事件流被截断：」）与核对提示「事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对」。**`message` 在本契约里恒表原因**：只出现在非 passed 态上，job 级与 step 级同义 |
| `report_refs[]` | array | job 级原生产物指针：`kind`（`summary` / `report`；设备目标另有 `device_session`，见 `explain` 一节）、`ref`（产物引用，照 worker 报出的原样给出，只保证是字符串）、`label`。两个 worker 写出的 `ref` 有两种：本机产物是 `file://` 直接接本机的绝对路径，路径原样、不做百分号编码（可以含 `#`、`?`、`%`、空格与中文），取回路径时去掉开头的 `file://`，余下的原样就是路径；上传到产物桶的是 `s3://<桶>/<对象键>`，去掉开头的 `s3://` 之后第一个 `/` 之前是桶名、之后原样是对象键。两种都不按 URI 拆分与解码 |
| `scenarios[]` | array | 见下 |

`scenarios[]` 每项：`scenario_id`（`<uri>:<行>[:<example 行>]`——Scenario Outline 展开的每行 example 各成一条，以 example 行号消歧）、`status`（`passed` / `failed` / `error`，或 `skipped`——worker 报告 scope 级 error（scope 未能就绪，或执行中途无法继续，如会话丢失、设备失去响应）后，该 scenario 从未执行、由本工具补记）、`duration_ms`、`report_refs[]`（形状同上；**两个 worker 都不报 scenario 级产物，为空数组**——产物在 step 级与 job 级）、`steps[]`：

| 键 | 类型 | 含义 |
|---|---|---|
| `index` | int | scenario 内 0 起的书写序号 |
| `status` | `passed` / `failed` / `error` / `skipped` | step 判定 |
| `duration_ms` | number \| null | step 墙钟（性能指标，与成本正交） |
| `votes` | object \| null | 票数，照 worker 报出的记录：`yes`（赞成票）、`total`（总票数）；两个 worker 只在 AI 断言步上报，确定性步与动作步为 null。本工具只核两项是非负整数、`total` 至少为 1、`yes` 不超过 `total`，不核票数与这一步的 `status` 是否相容（`status` 为 `error` 的步也可能带票数：票已投完，之后这一步出了错） |
| `error_type` | string \| null | `assertion_failed` / `engine_error` / `network_error` / `timeout` / `session_lost` / `capability_unavailable`（设备目标：这一步需要的能力在该设备上不提供，重试不会变）… |
| `message` | string \| null | step 级失败原因原文（如「AI 断言未过多数票（0/1）：<断言文>」、act 异常的 `类型: 信息`）；passed 步为 null。旧 run 的落盘记录中无此键 |
| `report_refs[]` | array | step 级产物指针：两引擎都有 `kind=evidence`（gherkai 自有格式的机读证据，由 `gherkai explain` 读取，见下节）；Nova 另有每次 act 的轨迹页 `kind=trajectory` |
| `shortcircuited` | bool | true 表示上游 step error 后被跳过、未执行（此时 status 为 skipped）；status 为 skipped 而此值为 false 表示 worker 报告 scope 级 error 后这一步从未执行，由本工具补记 |

`run_meta`（definition；下列各键恒在，不适用的值为 `null` 而不是省键）：`schema_version`（这个 run 整套记录的 run 记录格式版本，整数，提交记录与运行状态记录都归它管、只存在提交记录里，当前为 2；`status`（`--wait` 时在开始等待之前）/ `explain` 读到与本机不同的值以退出码 2 结束，说明两边的记录格式版本与写出它的 gherkai 版本，`settle-runs` 把这样的 run 记为跳过、`reason` 为 `other_version`）、`cli_version`（写出这份记录的 gherkai 版本，只记录；取不到时 null）、`worker_protocol_version`（这个 run 的 worker 协议版本，整数，恒有值：本机执行时是本工具的，云端提交时是后端记下的，提交时已与本工具、所选镜像的比过、三者相同；`explain` 从事件流补取之前拿它与本工具的比，不同即不补取，见 `explain` 一节的 `aborted_hint`；云端后端推进时拿它与后端的比，不同即把这个 run 记为 `error`，见 `status --json` 的 `message`；它缺失、为 null 或不是整数时提交记录不完整或形态不对，`explain` 以退出码 2 结束）、`run_id`、`created_at`、`deadline_at`（这个 run 允许运行到的时刻，UTC 的 ISO 时刻；建 run 时由各 job 的墙钟预算推出，之后不变；执行到期时的表现见顶层 `message`）、`max_concurrency`、`steps_dir`（使用方确定性 step 目录的绝对路径；没有时 null；cloud 后端恒 null，steps 构建在镜像里）、
`worker_variant` / `worker_task_defs`（cloud 后端：提交时解析的 variant 与各引擎 task-def revision ARN；local 后端 null）、
`extra_http_headers`（`--expose-local` 注入的请求头，无则 null）、`session_warmup_url`（`--expose-local` 下本次 run 的会话预热地址，输出时令牌参数的值已替换为 `***`；无则 null）、`jobs[]`：

| 键 | 类型 | 含义 |
|---|---|---|
| `scope_id` / `scope_name` | string | 机器键 / 人可读名（`@scope:` 原值或 scenario 标题） |
| `engine` | `novaact` / `midscene` | 该 scope 的引擎 |
| `assertion_votes` | int | AI 断言投票次数 |
| `timeout_s` | number | job 墙钟预算秒，恒有值、不超过 7200；`--default-job-timeout <=0` 时取 7200 |
| `target` | object | 测试目标（桌面网页也写出 `desktop` / `web`）：`device`（`desktop` / `android` / `ios`）、`ui_kind`（`web` / `app`）；`ui_kind` 为 `app` 时另带 `app`（`alias`、`bucket`、`key`、`sha256`、`app_id`：安装包在 S3 的完整位置与包名或 bundle id；`plan --json` 里只有 `alias` 与 `app_id`，安装包在 `run` / `submit` 时才上传，位置三项恒省略） |
| `device_request` | object \| null | 设备目标的设备请求，桌面目标为 `null`：`provider`（当前只有 `aws-device-farm`）、`device_arn` 或 `os_version`（二选一）、`billing_method`（`METERED` / `UNMETERED`）、`project_arn`、`acquire_timeout_s`；`plan --json` 里恒为 `null`（plan 不解析设备请求） |
| `scenarios[]` | array | `id`、`name`、`steps[]`：`index`、`keyword`（Given/When/Then）、`text`、`argument`（多行参数：`kind` 为 `docString` 时带 `content`，为 `dataTable` 时带 `rows`；无则省略） |

`artifacts`（全 URI；`run` 只有本机后端，四键都是 `file://`；`status --json` 给云端 run 的同名键时是 `s3://` 与 `ddb://`）：

| 键 | 含义 |
|---|---|
| `run_meta` / `run_state` | definition / 运行态的落点 |
| `jobs_dir` | 判定明细的存放处：每次保存一个文件，同一个 job 可能有多份，用哪一份由运行状态记录点名（`status --json` 的 `jobs[].result_id`）；文件的存放形态不是对外的约定，读明细用 `explain --json` |
| `report_index` | RunReport `index.html`；报告写失败被隔离时**省略** |
| `worker_log` | worker 日志落点；仅 `--quiet` 时出现 |

本次执行结束之前这个 run 已被记为已结束（运行态记录里的 run 级状态已是终态）时，本次执行不覆盖那条记录、不生成报告，stdout 没有输出，说明在 stderr，退出码为 1（处理过使用方中断时仍为 130 或 143）。本次执行在这之后得出的结果不写进记录，记录用 `status --json` 读取。

运行期间读写这个 run 的记录失败时（如磁盘已满、报告目录没有写权限），执行中的 job 被停下，stdout 同样没有输出，stderr 说明发生了什么、记录在哪里、可以怎么办，退出码非零（处理过使用方中断时为 130 或 143）；这时执行中的 job 在记录里仍为 `running`，记录用 `status --json` 读取。结果已全部写进记录、只是输出之前读回记录失败时，出口相同（stdout 为空、退出码非零），stderr 的说明改为写明记录已是这个 run 的最终状态、不必重新执行，用 `status --json` 读取结果。

## `gherkai plan … --json`

| 键 | 类型 | 含义 |
|---|---|---|
| `default_engine` | string | 未标 `@engine` 的 scope 使用的引擎 |
| `job_count` / `scenario_count` | int | 筛选后的数量（`--scope` / `--tags` / `--scenario` 生效后；多个筛选 flag 同时给出时需全部满足） |
| `device_session_count` | int | 这次 run 将建立的远程访问会话数：一个设备目标的 scope 一个会话，全部桌面时为 0 |
| `devices` | object | 各平台的设备选择，只列这次 run 里出现的平台（键为 `android` / `ios`）：指定一台时含 `arn`（设备 ARN）与 `source`，按系统版本挑选时含 `os_version`（要求的系统版本）与 `source`，没有任何来源指定时为 `null`（`run` / `submit` 会以退出码 2 结束）；`source` 是来源说明（选项名、环境变量名或配置文件的节与键）。全部桌面时为 `{}` |
| `jobs[]` | array | 与 `run_meta.jobs[]` 结构相同；每个 step **可能**额外带一个 `deterministic` 键（出现条件见下） |

`steps[].deterministic` 四态：至少一个引擎的确定性命中查询成功时，该键在**每个** step 上都出现。`null` 表示该 step 交由 AI 执行；带 `pattern` 与 `description`
表示命中该确定性 step（命中条目在该 scope 目标上的交集条目带前提时另带 `requires`（字符串数组，当前取值只有 `web_context`：设备不提供时这一步会记 error、不转 AI），无前提时省略该键；命中的模式在该 scope 的目标上没有实现时同样为 `null`，stderr 说明走 AI 的原因）；带 `conflict`（命中的模式列表）表示多条模式同时命中，实际执行该 step 会记 error（需先调整模式或 step 措辞）；带 `keyword_mismatch`（命中的模式）与 `keywords`（该 step 接受的关键字）表示这条写法在当前关键字下无意义，实际执行会记 error（如 Then 后只写一个地址）。
**全部引擎的确定性命中查询都取不到结果时该键在每个 step 上一律省略**（不是 null；stderr 有「标注降级」提示；取不到指该引擎的 worker 未能定位、起不来、超时、输出不是 UTF-8 编码的文本、输出不是合法 JSON，或输出里有按双精度读成无穷的数字、超出可读范围的整数；回答读得出而不合约定时 `plan` 以退出码 2 结束，不属这一类）。部分引擎的命中查询取不到结果时，该引擎的 step 同样是
`null`、机读层与「交由 AI」不可区分；降级的引擎名见 stderr 的提示行。命中查询成功而能力自述取不到的引擎，命中的 step 不按 scope 目标核对、一律带 `pattern` 与 `description`（stderr 同样有「标注降级」提示）。
其余失败不降级：worker 起来了但非零退出（如使用方 steps 加载失败）、能力自述与命令行工具不兼容（读不出它的 worker 协议版本、两者的 worker 协议版本不同，或其余部分不合约定）时，`plan` 以退出码 2 结束、stdout 没有输出。

## `gherkai status <run_id> --json`

顶层由三部分组成：RunState（控制面运行态）、附加的 `deadline_at`（取自提交记录）与附加的 `artifacts`：

| 键 | 类型 | 含义 |
|---|---|---|
| `run_id` | string | |
| `status` | `pending` / `running` / `passed` / `failed` / `error` / `aborted` | run 级。全部 job 都结束时 run 到终态，取值由各 job 的状态得出，取法同 `run --json` 顶层的 `status`（有 job 为 `error` 则 `error`，否则有 `failed` 则 `failed`，否则有 `aborted` 或 `skipped` 则 `aborted`，否则 `passed`）；`submit` 提交的 run 在后台读到不能执行的提交记录时为 `error`（见 `message`）。未到终态时，只要有 job 离开 `pending`（被认领、开始执行或已有判定），run 级即为 `running`、不再回到 `pending`；所以 run 级为 `pending` 表示还没有 job 离开 `pending`。反过来不成立：run 级为 `running` 时 job 仍可能全为 `pending`，要查看各 job 当前记录的状态，读 `jobs[]` |
| `started_at` / `ended_at` | ISO 8601 \| 省略 | `ended_at` 只在终态出现 |
| `high_water_mark` | int \| 省略 | 已投影的事件水位（诊断用）；仅经推进器投影写入的 run 有（`submit` 的本机后台推进与云端推进链），同步 `run` 写出的 run_state 无此键 |
| `claim_count` | int | 这个 run 上 job 已被成功认领的次数（诊断用）；恒有，建 run 时为 0，每成功认领一个 job 加一 |
| `message` | string \| 省略 | run 级说明：这个 run 在还有 job 没有结果时为什么结束，没有时省略。取值有三类：余下的 job 不再启动的原因，与 `run --json` 顶层的 `message` 同一组句子（「已超过允许运行的时间」由前台 `run` 写下，也由 `submit` 提交的 run 在后台推进到期时写下；fail-fast 与中断的两句只来自前台 `run`）；run 由 `settle-runs` 或 `status --wait` 记为已结束时写下的原因，「执行这个 run 的 gherkai 进程已退出（已记为已结束）」（只在本机后端）或「已超过允许运行的时间（已记为已结束）」（两个后端；云端后端在允许运行的时间之后再过 5 分钟仍没有结束时自己记下的也是这一句），这时执行中的 job 记 `aborted`、没有启动的记 `skipped`，`jobs[].message` 是对应的那一句；`submit` 提交的 run 在后台读到不能执行的提交记录（记录格式版本不是后端的、提交记录不完整或形态不对、运行定义记下的 worker 协议版本不是后端的、没有记下 worker 镜像）时写下的原因，这时 run 级为 `error`，还没有结束的 job 都记 `error`，`jobs[].message` 是同一句。job 级原因看 `jobs[].message` 与 `explain --json` |
| `jobs[]` | array | `scope_id`、`status`（含 `pending` / `running` 前置态）、`session_id`（未建立会话时为 null，键恒在）、`claimed_at`（被认领的时刻：前台 `run` 在起 worker 之前认领，`submit` 提交的 run 在后台推进时认领；job 墙钟预算的起算点；未认领时**省略**）、`message`（没有判定明细的 job 在 run 结束时写下的说明，如「这个 run 已超过允许运行的时间，job 没有启动」；没有时**省略**，其余 job 的原因看 `explain --json`）、`result_id`（这个 job 的判定明细的标识：job 由执行结果结束时，写下它的终态的同一次写记下所用的那一份判定明细；没有判定明细的 job 与还没有结束的 job **省略**。读明细用 `explain --json`，不按它拼文件路径） |
| `deadline_at` | ISO 8601 \| 省略 | 这个 run 允许运行到的时刻（UTC），取自提交记录，与 `run --json` 的 `run_meta.deadline_at`、`list-runs --json` 每项的 `deadline_at` 同一值；提交记录读不到或其中没有这一项时省略。不另给是否已超过的键：拿它与当前时刻比较，晚于它再过 5 分钟仍没有结束的 run 可以用 `settle-runs` 或 `status --wait` 记为已结束 |
| `artifacts` | object | 与 `run` 同键（`run_meta` / `run_state` / `jobs_dir` / `report_index`）；是**约定落点**，不论 run 是否结束都给出，不表示落点上已有内容：报告在 run 结束之后才生成，结束之后也可能一直没有（例如报告写入失败，或 run 已记为结束、报告还没生成时中断）；判定明细在每个 job 得出结果时写入，前台 `run` 与 `submit` 提交的 run 相同，run 还没结束时已结束的 job 即已有；没有启动的 job，以及这个 run 被结束时还没有结果的 job，没有判定明细 |

以退出码 2 结束时 stdout 没有输出，原因在 stderr。`status --wait --json` 把这个 run 记为已结束时（见 `message`，两个后端相同），文档照常给出，stderr 不另说明（报告没有生成时 stderr 有一句原因）；记为已结束之后显示不了、以退出码 2 结束而没有文档时，stderr 那一句说明里写明本命令已把它记为已结束。

## `gherkai list-runs --json`

一个对象：顶层是所查的落点、执行这次清单的 gherkai 版本与它读写的 run 记录格式版本，`runs[]` 是找到的 run，按 run_id 降序（即按创建时间从新到旧，创建时间取执行 `run` 或 `submit` 的那台机器的时钟；同一秒内创建的 run 之间先后不定）。默认列出这个后端全部未结束的 run（`pending` / `running`）与最近创建的 `--limit` 条已结束的 run（默认 20 条）；给了 `--status` 时只列这些状态的 run，其中已结束的状态仍受 `--limit` 约束。**不表判定**：退出码只有 `0`（读到了清单；清单为空时 `runs` 是空数组，含 `unreadable` 项的清单同样为 `0`）与 `2`（参数不合法或读不到这个后端，stdout 没有输出）；`--json` 下不输出人读提示，读取方凭顶层的落点分辨「这里没有 run」与「查错了地方」。

| 键 | 类型 | 含义 |
|---|---|---|
| `backend` | `local` / `cloud` | 所查的后端，恒有 |
| `report_dir` | string | 仅本机后端：所查的报告落点目录（各层取值解析后的绝对路径；目录不存在时同样给出） |
| `prefix` / `region` / `ddb_table` | string | 仅云端后端：所查部署的资源名前缀、region 与运行状态表名（前缀与 region 是各层取值解析后的值，不区分来自选项、环境变量还是配置文件；表名由前缀推出）。不带 profile（它是执行这条命令的环境里 AWS 配置中的名字，不是所查后端的位置），不带云端的报告前缀（清单不读报告） |
| `cli_version` | string \| null | 恒有：执行这次清单的 gherkai 版本，取不到时为 null。只作事实，不用来判断能否查看或处置哪个 run |
| `run_record_format_version` | int | 恒有：执行这次清单的 gherkai 读写的 run 记录格式版本，是 `runs[]` 各项同名键的比对对象（见下） |
| `runs[]` | array | 每个 run 一项，见下 |

`runs[]` 每项是下面三种形态之一：

- 记录格式与本机相同（项的 `run_record_format_version` 与顶层的相同）的可读项：带下表除 `unreadable` 之外的键，各按出现条件。
- 记录格式与本机不同，或提交记录不存在或读不出（项的 `run_record_format_version` 与顶层的不同或为 null）的可读项：只带 `run_id`、`status`、`started_at`、`ended_at`、`message`、`job_counts`、`cli_version` 与 `run_record_format_version`，不带 `detached` 与 `deadline_at`。除两个版本键外，这几项取自运行状态记录里各个记录格式共有的部分。
- 无法读取的项：只含 `run_id`、`unreadable`、`cli_version` 与 `run_record_format_version`，其余键省略。

| 键 | 类型 | 含义 |
|---|---|---|
| `run_id` | string | 恒有 |
| `status` | 同 `status` 一节 | 可读的项恒有：run 级状态，取值与 `status --json` 的 `status` 相同；是读回时的当前状态 |
| `started_at` / `ended_at` | ISO 8601 \| 省略 | 无值时省略 |
| `message` | string \| 省略 | 含义同 `status --json` 的 `message`，无值时省略 |
| `job_counts` | object | 可读的项恒有：按 job 状态计数，形如 `{"passed": 2, "failed": 1}`：键取 job 级状态值 `pending` / `running` / `passed` / `failed` / `error` / `skipped` / `aborted`，只含出现的状态，缺的状态按 0 读。逐个 job 的状态用 `status --json` 的 `jobs[]` 取（形状不同，所以键名不复用） |
| `deadline_at` | ISO 8601 \| 省略 | 这个 run 允许运行到的时刻（UTC），取自提交记录，与 `run --json` 的 `run_meta.deadline_at` 同一值；只对记录格式与本机相同的项给出，提交记录读不到、记录格式与本机不同或其中没有这一项时省略。不另给是否已超过的键：拿它与当前时刻比较，晚于它再过 5 分钟仍没有结束的 run 可以用 `settle-runs` 或 `status --wait` 记为已结束 |
| `detached` | bool \| 省略 | 记录格式与本机相同的可读项恒有，其余的项省略：true 表示这个 run 由 `submit` 提交，false 表示由前台 `run` 执行。只作描述，不参与任何判断：执行它的进程已不在的未结束 run，不论这一项取什么，都由 `settle-runs` 或 `status --wait` 以同一种方式记为已结束 |
| `cli_version` | string \| null | 恒有，无法读取的项同样有：写出这个 run 的 gherkai 版本，取自提交记录；提交记录不存在或读不出、其中没有写出版本或写出版本不是字符串时为 null。只作事实，不用来判断能否查看或处置这个 run |
| `run_record_format_version` | int \| null | 恒有，无法读取的项同样有：这个 run 的 run 记录格式版本，取自提交记录；提交记录里没有这个号的（1.5 之前写出）为 0，提交记录不存在或读不出（含这个号不是整数）为 null。与顶层的 `run_record_format_version` 比较：是整数而与顶层的不同，即这个 run 由别的记录格式写出，本机的 gherkai 不能查看细节或处置它；为 null 时不能据此判断，能否查看与处置以 `status` 与 `settle-runs` 给出的为准 |
| `unreadable` | `true` \| 省略 | 只在这一项无法读取时出现，有两种情形：记录格式与本机相同，而运行状态记录读不出（记录可能已损坏）；记录格式与本机不同，或提交记录不存在或读不出，而运行状态记录里各个记录格式共有的部分或要列出的字段读不出 |

`unreadable` 的项同样按 run 级状态参与 `--status` 过滤：run 级状态读得出的（项里不带 `status`，清单仍按它判断）属于所请求的状态才列出，已结束的不占 `--limit` 的名额；run 级状态也读不出的没有状态可归，不参与 `--status` 过滤与 `--limit` 截取，找到即列出。

清单不带产物落点、任务定义的内容、事件水位与认领计数：对选中的 run 用 `status --json` 与 `explain --json` 取。云端后端按状态找 run 的那一步是最终一致的，刚结束或刚建的 run 偶尔会在一次清单里缺席，稍后再查即可见；各项的状态、时刻与 job 计数以读回的运行态为准。

`unreadable` 的项出自被手工改动、写出它的程序有缺陷或环境损坏（如掉电截断）的记录。两个后端找 run 的途径不同，遇到的这类记录不一定相同：run 级状态读不出的记录，本机后端每次都列出；云端后端按记录里记下的状态分类找 run，只在它所在的那一类被查到、并且在凑满 `--limit` 条之前读到时才列出（未结束的 run 不受 `--limit` 限制，都会读到），记下的分类与 run 级状态不符的可能出现在别的状态下，或者找不到。run 级状态读得出、读了提交记录之后才发现无法读取的记录，两个后端都只列出在凑满该状态的 `--limit` 条可读 run 之前遇到的，排在其后的不列出。

## `gherkai settle-runs [<run_id>] --json`

一个对象：把执行它的 gherkai 进程已不在（本机后端）、或已过允许运行的时间之后再过 5 分钟仍没有结束的 run 记为已结束，逐个给出处置结果；本机后端不给 run_id 时另给出清理暂存目录的结果。`--dry-run` 只判断、不改动。两个后端都接，各键见下表。**不表判定**，退出码：`0`（执行完成，含一个都没有处理与各种跳过）、`2`（给出的 run 不存在、报告目录的路径太长或路径里有一层名字太长、报告目录所在的文件系统不受支持、云端的部署前缀不合取值规则、云端的报告前缀与产物桶的保留前缀重叠、云端后端读不到数据版本或接口版本不同、云端的 run 清单索引不可用、云端的报告前缀与后端所用的不一致或读不到两个推进 Lambda 的配置、读写记录失败）、`130`（被 Ctrl-C 打断、还有没处理的项；收到 SIGTERM 时为 `143`；处理最后一项期间或输出期间才收到的中断不改变退出码）。读写记录失败、云端报告前缀比对不通过（`2`）与被打断（`130` 或 `143`）时 stdout 同样有这一个对象，只含已处理的部分；其余以 `2` 结束的情形 stdout 为空。

| 键 | 类型 | 含义 |
|---|---|---|
| `backend` | `local` / `cloud` | 所查的后端，恒有；取值来源与 `list-runs` 相同 |
| `report_dir` | string | 本机后端：所查的报告目录（各层取值解析后的绝对路径；目录不存在时同样给出），与 `list-runs --json` 的 `report_dir` 同一取法。云端后端：这条命令写报告所用的报告前缀，写成 `s3://<产物桶>/<报告前缀>/`；两个后端里它都是记为已结束之后报告写到的位置 |
| `prefix` | string | 只在云端后端出现：部署前缀，与 `list-runs --json` 同一取法 |
| `region` | string \| null | 只在云端后端出现：解析后的 region，与 `list-runs --json` 同一取法 |
| `ddb_table` | string | 只在云端后端出现：运行状态表名（由前缀推出），与 `list-runs --json` 同一取法 |
| `dry_run` | bool | 恒有：这次是否只判断、不改动 |
| `runs[]` | array | 处理过的 run，按 run_id 降序，每个 run 一项，见下；处理期间被删去的 run 不出现 |
| `staging_dirs[]` | array \| 省略 | 只在本机后端、不给 run_id 时出现：清理暂存目录的结果，按名字升序，见下；报告目录不存在时为空数组。云端后端没有暂存目录，恒不带这一项 |

`runs[]` 每项：

| 键 | 类型 | 含义 |
|---|---|---|
| `run_id` | string | 恒有 |
| `outcome` | `settled` / `would_settle` / `skipped` | `settled`：已记为已结束；`would_settle`：`--dry-run` 下会记为已结束、没有改动；`skipped`：没有改动 |
| `reason` | 见下 | 取第一条成立的：`other_version`（这个 run 的记录格式版本与本机不同，由别的格式写出）、`unreadable`（运行状态记录读不出）、`already_finished`（已结束，含处理期间被别处先记为已结束）、`unsupported_filesystem`（run 目录所在的文件系统不受支持）、`advancer_exited`（执行它的 gherkai 进程已退出）、`past_deadline`（已过允许运行的时间之后再过 5 分钟）、`lock_held`（执行它的 gherkai 进程还在，或另一个 gherkai 命令正在处理它）、`undetermined`（本机：无法确认执行它的进程是否还在，也还不能按时间记为已结束；云端：提交记录读不出，不知道它允许运行到什么时候）、`within_deadline`（云端：还没有到允许运行的时间之后再过 5 分钟）。云端后端没有 `advancer_exited`、`lock_held` 与 `unsupported_filesystem`，`within_deadline` 只在云端出现。`advancer_exited` 与 `past_deadline` 的 `outcome` 是 `settled`（`--dry-run` 下 `would_settle`），其余都是 `skipped` |
| `report_written` | bool \| 省略 | 只在 `outcome` 为 `settled` 时出现：报告是否生成。为 `false` 时原因写在标准错误（例如提交记录读不出，报告无从按它列出 job） |

`staging_dirs[]` 每项（建立 run 时中断留下的暂存目录，名字以 `.gherkai-creating-` 开头）：

| 键 | 类型 | 含义 |
|---|---|---|
| `name` | string | 暂存目录在报告目录里的名字 |
| `outcome` | `removed` / `would_remove` / `skipped` | `removed`：已删去；`would_remove`：`--dry-run` 下会删去、没有改动；`skipped`：没有删去 |
| `reason` | string \| null | `removed` 与 `would_remove` 时为 null；`skipped` 时为 `held`（另一个 gherkai 进程正在使用它）、`unsupported_filesystem`（所在的文件系统不受支持）、`lock_unavailable`（加锁失败）、`unopenable`（无法打开）、`remove_failed`（删除中途出错，已删去的部分不恢复，再执行一次会接着删） |

暂存目录的各种跳过都不改变退出码。处理期间已不在、或已改名成 run 的暂存目录不出现。

## `gherkai explain <run_id> [<scope_id>] --json`

step 级证据视图：判定树（**骨架是提交时的 job 定义**）与每个 AI step 的机读证据（设备目标上另含判为 failed / error 的确定性与导航 step，其 `acts` 为空数组）。**不表判定**：退出码只有 `0`
（渲染成功，即使全部 step 没有证据、判定明细尚未落地）与 `2`（参数错 / run 或 scope 不存在 / 运行状态记录读不出 / 运行状态记录点名的那一份判定明细读不到或内容不完整、形态不对 / 提交记录不存在、读不到其中的 job 列表或形态不对（含运行状态记录里已结束的 job 在其中找不到）/ 云端不可用）；
表判定的退出码由 `run` 或 `status --wait` 给出。`--json` 下 stdout 只有这一个文档，「run 仍在运行」这类提示一律不输出（机读侧从顶层 `status` 读运行态）。

| 键 | 类型 | 含义 |
|---|---|---|
| `run_id` | string | |
| `status` | 同 `status` 一节：`pending` / `running` / `passed` / `failed` / `error` / `aborted` | run 级运行态；未到终态时文档只含已结束的 job（有没有判定明细都在） |
| `scopes[]` | array | 不给 `scope_id` 时每个已结束的 job 一项，按 `scope_id` 排序，见下；给了时只有那一个。指定 `--scenario` / `--step` 时**无一命中的 scope 整条不出现**（不产生空条目），此时条数可更少 |

各 job 的 `status` 都取自运行状态记录，与 `status --json` 的 `jobs[].status` 一致；有判定明细的 job，scenario、step、归因与说明取自判定明细。已结束而没有判定明细的 job（没有启动，或这个 run 被结束时它还没有结果）与有判定明细的 job 形状相同：`scenarios[]` 按提交时的 job 定义列出，没有补取到的 step 都是 `record_missing: true`；`status`、`message` 与 `session_id` 取自运行状态记录（没有说明时 `message` 为 null），`engine` 取自 job 定义，`error_type` 为 null，`report_refs[]` 为空数组，`has_step_records` 为 false；执行中被结束的（`aborted`；云端后端读到不能执行的提交记录而把 run 记为 `error` 时，这类 job 的状态是 `error`）从事件流补取已执行 step 的记录（见下 `recovered_steps`）。没有启动过的 job（`status --json` 里不带 `claimed_at`）没有会话：设备目标的两个计量键为 0，`sessions[]` 为空数组；不补取，`aborted_hint` 为 null。启动过、执行中被结束的 job，会话与设备计量同样从事件流补取，只给出读到的：读到了会话记录时 `sessions_source` 为 `events`，收到会话关闭事件的会话计入占用秒数；只有开启事件的会话记为 `release: unconfirmed`、`observed_s: null`，计入 `device_observed_missing`，`message` 之后追加与 `release_failed` 同一句的提示（可能仍在计费、到哪个控制台核对，并列出会话名），`status` 与 `error_type` 不变；没有读到会话记录时（读到了这个 job 的事件而其中没有会话记录、没有读到它的任何事件、读不到，或不补取：这个 run 记下的 worker 协议版本与本工具不同，或云端过了事件保留期）两个计量键为 null、`sessions[]` 为空数组、`sessions_source` 为 null，原因见 `aborted_hint`，已读到的 step 照常补上。null 表示不知道，不等于 0：job 被非正常结束时事件记录可能缺条（例如执行它的进程被强制结束，或磁盘已满时这个 job 被停下、它的结果也没能写下），没有读到会话记录说明不了没有开过会话。这类 job 的事件流截断过时（worker 发出的一条事件不合要求，或一条事件写不进本机的事件记录），不论读没读到会话记录，`message` 之后先追加截断的原因与核对提示（之后开过的远程会话可能没有记全、需要时到控制台核对；与判定明细里事件流截断过的 job 同样的两句），再追加上面那句会话提示；第一条事件就不合要求、没有读到它的任何事件时同样追加，`status` 与 `error_type` 不变。本机连截断这一事实也没能写下时（例如事件记录所在的磁盘已满）不追加。云端后端下 events 表的记录只保留 7 天、按写入时刻逐条过期：这个 job 开始执行（`status --json` 的 `claimed_at`）已超过 7 天时，它的记录已开始过期、随时可能被删除，本工具不从中补取，`aborted_hint` 写明原因；`claimed_at` 缺失或读不出时同样不补取。这一条对有判定明细、因有无记录的 step 而要补取的 job 同样适用，那时只是 step 不补，`sessions[]` 与两个计量键照旧取自判定明细（`sessions_source` 为 `verdict`）。执行中被结束的 job 的占用秒数要等 worker 收尾时写下会话关闭的记录之后才有，在此之前这个会话显示为未确认停止；本机后端下执行这个 run 的 gherkai 进程已退出时，在用会话的关闭记录不会写进事件库，只能看到它未确认停止。run 未结束时，点名的 job 已结束即照常给出它的判定明细（判定明细在每个 job 得出结果时写入）；还没有结束的 job 没有判定明细，按判定明细尚未落地处理（`scopes[]` 为空，退出码为 0）。读这个 run 的提交记录失败（云端后端下读不到其中的 job 列表，例如凭证缺 `definitions/` 前缀上的读对象权限）时以退出码 `2` 结束，stdout 为空，不输出只含部分 job 的文档。

`scopes[]` 每项包含 `scope_id`、`engine`、`status`、`error_type`、`message`、`session_id`、`sessions[]`（出现条件与形状同 `run --json`；设备目标恒有）与 `device_observed_s` / `device_observed_missing`（仅设备目标，形状同 `run --json`，另可为 null，见上）、`sessions_source`（随 `sessions[]` 出现，见下）、`console_url`（仅当 `session_id` 是 Device Farm 远程访问会话的 ARN 时出现：控制台里该会话页面的链接，录像与日志在那里看）、`report_refs[]`（形状同 `run --json`，
原样取自判定明细中的指针，不做解析；设备目标另有 `kind=device_session`，指向这个 scope 的设备诊断文件 `device-session.json`（能力探测结论、所用会话与设备、换台记录与各阶段时刻），只给链接、不解析）、`scenarios[]`，另加：

| 键 | 类型 | 含义 |
|---|---|---|
| `sessions_source` | `verdict` / `events` \| null | 随 `sessions[]` 出现：`sessions[]` 与两个计量键的来源。`verdict` 取自判定明细；`events` 取自事件流补取（启动过、执行中被结束而没有判定明细的 job），只是查看时的视图，不写回任何记录，随查看时刻变化（会话关闭的记录写下之后才有占用秒数；云端这个 job 开始执行超过 7 天之后不再补取；这个 run 记下的 worker 协议版本与本工具不同时不补取）；取自事件流的计量只含读到的会话，某个会话的记录不在事件流里时，它不在 `sessions[]` 里、`device_observed_missing` 里也没有它；null 表示没有可取的来源：没有启动过（两个计量键为 0），或这次没有取到会话记录：不补取，或补取而没有读到（两个计量键为 null，原因见 `aborted_hint`） |
| `aborted_hint` | string \| null | 非 null 表示该 job 终态是 `aborted` 或 `error`、骨架里有无记录的 step 或要取会话记录，而本工具**没能**或**不**从事件流补取它们（前半句只说没有取到的那几项，不说状态：会话取自判定明细的写「…已执行 step 的记录与证据」；要取会话记录的 job 这次补取没有结果（读不到事件、不补取、没有读到它的事件、读取或归约事件时意外出错）时写「…的记录、证据与会话记录」，读到了它的事件、step 已补上而没有会话记录时写「…的会话记录」；后半句写明原因，只陈述读到了什么：这个 run 记下的 worker 协议版本与本工具不同（写出两边的值；这时一个 job 都不补取，判定明细与运行状态照常显示，它先于下面事件保留期的判断）、这个 run 没有事件流记录、事件流里没有读到这个 job 的事件、读到的这个 job 的事件里没有会话记录、本机事件库读取失败、云端 events 表读不到或缺权限（这两种原因末尾提示重新执行 `explain`）、云端没有找到 events 表（写出它由前缀拼出的名字；只说没有找到，不断定这张表是不存在、正在建立还是正在删除，不提示重新执行）、读取或归约事件时意外出错（本工具自身的问题，重新执行仍是同一结果）、云端这个 job 开始执行已超过 7 天（events 表的记录已开始过期、随时可能被删除，不补取）、运行状态记录里的 `claimed_at` 缺失或读不出）。要取会话记录的设备 job 这次没有取到会话记录时（不补取，或补取而没有读到），不论是哪一种原因，原因之后都另接一句：需要时到设备控制台核对会话是否开启过、是否已经停止；只有云端这个 job 开始执行已超过 7 天的不接，那时会话早已到时长上限停下。一次查看里的读取中途失败或读取时意外出错时，这次要补取的各 job 给同一句原因；归约某个 job 的事件时意外出错，只记在那个 job。worker 发出的不合要求的事件不算补取失败：事件流在那一条截断，补取读到它之前为止，截断的原因与核对提示在 `message` 里（见上）。补取成功时为 null（要取会话记录的 job 还要读到了会话记录），补到的 step 见 `steps[].record_source`，补到的会话见 `sessions_source`。不应据此判断终态，终态见同层 `status` |
| `recovered_steps` | int | 这个 job 从事件流补取到的 step 数（按整个 job 统计，不随 `--scenario` / `--step` 筛选变化；筛后文档里 `record_source` 为 `events` 的 step 可能少于它）；为 0 且 `has_step_records` 为 false 时文本形态才指去看 worker 日志（只对开始执行过的 job，即 `status --json` 里带 `claimed_at` 的） |
| `has_step_records` | bool | 该 job 在判定明细里是否有任何 step 记录（按整个 job 统计，不随 `--scenario` / `--step` 筛选变化；含本工具在 scope 级 error 后补记的 skipped 记录）；false 表示判定只有 job 级一层 |

`scenarios[]` 每项包含 `scenario_id`、`name`、`status`（**null 表示这条 scenario 没有判定记录**：worker 被外部中止时，未执行完的 scenario 不进入判定明细）、`unfinished`（bool：true 表示这条 scenario 没有判定记录也没有 `scenario_done`，但事件流里有它已执行 step 的记录、已补进 `steps[]`（给了 `--step` 筛选时只出现被筛到的那一步）；判定明细缺这条 scenario 而事件流里有 `scenario_done` 时，`status` 取事件流里的判定、`unfinished` 为 false，其 step 的 `record_source` 仍为 `events`）、`steps[]`：

| 键 | 类型 | 含义 |
|---|---|---|
| `index` / `keyword` / `text` | int / string / string | 来自 job 定义（骨架）：0 起的书写序号、Given/When/Then、step 原文 |
| `status` / `votes` / `error_type` / `message` / `shortcircuited` / `duration_ms` / `report_refs[]` | | 同 `run --json` 的 `steps[]`；`record_missing` 为 true 时 `status` / `votes` / `error_type` / `message` / `duration_ms` 为 null、`report_refs` 为空数组、`shortcircuited` 恒 false（类型始终是 bool；判断有无记录一律以 `record_missing` 为准） |
| `record_missing` | bool | true 表示骨架里有这一步，判定明细里没有它、从事件流也没补到（未执行、被中止时还没上报完成记录，或事件流读不到——这种情形所属 scope 的 `aborted_hint` 带原因） |
| `record_source` | `verdict` / `events` \| null | 这一步记录的来源：`verdict` 来自判定明细；`events` 是 job 被中止后从事件流补取的（这条 scenario 不在判定明细里，这一步已执行完并上报），字段与判定明细里的相同；`record_missing` 为 true 时为 null |
| `evidence` | object \| null | 这一步的机读证据全文（固定键见下）；为 null 时原因见 `evidence_missing`；`record_missing` 为 true 时恒为 null |
| `evidence_missing` | `no_ref` / `unreadable` / `unsupported_schema` \| null | null 表示证据已读取。`no_ref` 表示这一步没有证据指针，三种情形在此字段上无法区分：确定性步 / 导航步本不产出证据（设备目标上只有 passed 的确定性步 / 导航步如此）、AI 已执行但抽取失败、或这一步没有判定记录（`record_missing` 为 true）；区分「未执行」与「已执行但未产出证据」一律以 `record_missing` 为准；`unreadable` 表示指针存在但读不到，或内容按标准 JSON 读不成（不是 JSON，或任何位置有 NaN、Infinity 这类字面量、超出双精度浮点数范围的数字或超出可读范围的整数；字符串里不成对的代理项照常读出，在本文档里写成 `\uXXXX` 转义）；`unsupported_schema` 表示证据的格式版本当前 CLI 不识别 |

### `evidence` 的固定键

一个 AI step 一份（设备目标上判为 failed / error 的确定性与导航 step 也有一份），由 worker 在该 step 结束时从引擎产物中抽取，两引擎结构相同。**字段全部可选容缺**（缺则给 `null` /
空数组）：格式只承诺键名与类型，不承诺每个引擎每次都填写完整。

| 键 | 类型 | 含义 |
|---|---|---|
| `schema_version` | int | 证据格式版本，当前 `1`；无法识别的版本由 explain 报 `unsupported_schema` |
| `engine` | `novaact` / `midscene` | 产出该证据的引擎 |
| `scope_id` / `scenario_id` / `step_index` | string / string / int | 这份证据所属的 step（与判定树冗余，用于使文件自包含） |
| `step` | object | `keyword` + `text`：该 step 的原文 |
| `status` / `message` | 同 `steps[]` 的两个同名键 | 与判定记录中同一步一致 |
| `acts[]` | array | 本 step 中的每次 AI 调用一项（N 票断言对应 N 项），见下；设备目标上判为 failed / error 的确定性与导航 step 也有一份证据，此时为空数组 |
| `step_kind` | `ai` / `deterministic` / `navigation` \| 省略 | 仅设备目标：这一步的执行方式；据它区分「没有 act 是正常的」与「证据抽取失败」 |
| `url` / `url_missing` | string \| null / string \| null | 仅设备目标：step 结束时的页面地址；取不到时 `url` 为 null 并由 `url_missing` 说明原因（`no_web_context` 设备不提供网页上下文、`not_applicable` 应用目标、`timeout`、`error`） |
| `controls` / `controls_missing` | object \| null / string \| null | 仅设备目标且仅 failed / error 步：`controls` 是一个对象，含 `items[]`（每项 `type` / `id` / `text` / `a11y_id`，空数组表示采集成功但这一屏没有可识别控件）、`total`（采到的控件总数）与 `truncated`（`items[]` 是否因上限被截断）；采集失败时 `controls` 为 null、`controls_missing` 为 `timeout` 或 `error`；passed 步与桌面目标省略 |
| `page_source` / `page_source_truncated` | string \| null / bool | 仅设备目标且仅 failed / error 步：原始控件树文件的地址（`file://` 或 `s3://`，写法与取回办法同 `run --json` 的 `report_refs[].ref`；只给地址不内嵌；采集或写盘失败时为 null）与它是否因超过大小上限被截断；云端后端若 worker 中途被强制终止，该地址可能取不到对象（同 `frames[].screenshot`，按「读不到」处理） |

`acts[]` 每项：

| 键 | 类型 | 含义 |
|---|---|---|
| `index` | int | 本 step 内的调用序号（0 起） |
| `prompt` | string \| null | 提交给引擎的指令（step 文本 + 多行参数），不含引擎追加的输出格式样板 |
| `vote` | bool \| null | 本次调用计入判定的票值；null 表示非投票调用（Given/When 的动作步） |
| `url` | string \| null | 页面地址：Nova 引擎给的是该次调用末 frame 的地址；Midscene 引擎给的是本 **step** 结束时读取的一次地址（桌面为 `page.url()`；设备目标为网页上下文里读到的地址，与证据顶层 `url` 同值，取不到时为 null、原因见顶层 `url_missing`），同 step 各 act 共用同一值 |
| `frames[]` | array | 引擎内部逐步的「观察—思考—动作」，见下 |
| `result` | object \| null | **引擎原样返回值**：内部键随引擎版本变化，**不属本契约**，只供阅读；票值见 `vote` |
| `error` | string \| null | 本次调用抛出的错误（`类型: 信息`）。Nova 出错的调用没有 frames（引擎不写轨迹文件），这是正常形态、不是抽取失败 |
| `time_worked_s` | number \| null | 本次调用的 agent 工作秒（Nova 上报；Midscene 恒 null——其计时属另一种量、不混用） |

`frames[]` 每项：

| 键 | 类型 | 含义 |
|---|---|---|
| `url` | string \| null | 该 frame 的页面地址（只有 Nova 有；Midscene 恒 null） |
| `thought` | string \| null | 模型这一步的推理原文；判定理由通常在最后一段 |
| `screenshot` | string \| null | 该 frame 的截图（`file://` 或 `s3://`，写法与取回办法同 `run --json` 的 `report_refs[].ref`）；只有被截图策略选中的 frame 有，其余 null。**只记录地址、不内嵌图像**；云端后端若 worker 中途被强制终止，该地址可能取不到对象（按「读不到」处理，同 `unreadable`） |
| `actions[]` | array | 每项 `name`（动作名）+ `args`（**引擎原样透传的参数对象**：内部键随引擎版本变化、**不属本契约**） |

文本形态（未给 `--json`）是摘要，不是证据全文转写：超长推理会截断，并提示改用 `--json` 或直接读那份证据文件；需要完整证据时使用 `--json`。`--all` / `--full` 的语义见 `docs/user-guide/running-and-results.md` 的 `explain` 一节。

## `gherkai list-engines --json`

数组，每引擎一项。每个引擎是三种状态之一：可用；定位到 worker 而不可用（`reason` 有值）；没有定位到 worker（`cmd` 为 null、`hint` 有值）。判断与 `doctor` 的 `engines.<engine>` 行、`run` 与本机 `submit` 的执行前检查相同，为此每个定位到的 worker 都被拉起问一次能力自述（带着这次解析到的 steps 目录）。

| 键 | 含义 |
|---|---|
| `engine` | `novaact` / `midscene` |
| `available` | bool：这个引擎在本机能否使用，即 worker 定位到了、带着这次解析到的 steps 目录问到的能力自述取得到并且合约定。为 false 时，`run` 与本机 `submit` 用到它时在执行之前以退出码 2 结束 |
| `cmd` / `cwd` | 启动命令（数组）与工作目录：定位到 worker 即有，与可用与否无关；`cwd` 只在给了工作目录时有值（经环境变量 `GHERKAI_WORKER_<ENGINE>_CWD`）、否则为 null；没有定位到时两者都为 null |
| `source` | 命中 worker 定位链的哪一级（`env …` / `同 venv 模块 …` / `PATH 可执行 …` / `uvx 兜底拉起 …`）；没有定位到时为 null |
| `hint` | 没有定位到时的处置指引（没装时是安装方法；显式覆写的环境变量解析不了时是修正它的办法）；定位到时为 null |
| `reason` | 定位到而不可用时的原因，与 `doctor` 的 `engines.<engine>` 行写的同一句：只陈述事实，如能力自述里不合约定的是什么、协议版本不同时两边的值、以非零退出时的退出码与 worker 报错的尾部；可用或没有定位到时为 null |

退出码：恒为 0（引擎不可用或没有定位到是要展示的信息）；只有入口校验不过时为 2，这时标准输出为空：steps 目录有误（`--steps-dir`、环境变量 `GHERKAI_STEPS_DIR` 或配置文件的 `steps-dir` 给出的路径不存在或不是目录），或项目配置文件没有通过校验。

## `gherkai list-deterministic --engine <名> --json`

顶层 `engine` + `deterministic_steps[]`，每项 `pattern`（正则，命中即按确定性 step 执行）、`description` / `example`（测试开发登记的说明与示例；
写 `.feature` 时以 `example` 的表述为准）、`keywords[]`（这条 step 接受的 Gherkin 关键字，缺省为 Given、When、Then 全部）、`targets[]`（worker 原样报出的该 step 有实现的目标：每项 `device`、`ui_kinds[]`，可带 `requires[]`）与 `available_targets[]`（由本工具与该引擎支持的目标求交后的结果，形状相同；声明了但该引擎不支持的目标不在其中）。

## `gherkai doctor --json`

顶层 `ok`（全部 `required` 项通过，也是退出码 0/2 的依据）+ `checks[]`，每项：

一次只查一边：命令行与项目配置文件合成之后给出云端后端（`--backend cloud`，或配置文件 `[common]` 的 `backend` 为 `cloud`）或给了 `--prefix` 时查云端，否则查本机；配置文件写 `backend = "local"` 而命令行给了 `--prefix` 时查云端。命令行上同时给了 `--backend local` 与 `--prefix` 时两者相抵：在入口以退出码 2 结束，stdout 没有输出、不出检查项，stderr 一句说明两种改法。查云端而部署前缀不合取值规则（只许小写字母、数字与连字符，长度有上限；前缀依次取自 `--prefix`、环境变量 `AWS_RESOURCE_PREFIX`、配置文件 `[cloud]` 的 `prefix`，都没有给时是缺省的 `gherkai-`）时同样在入口以退出码 2 结束，stdout 没有输出、不出检查项，stderr 一句点名这个前缀取自哪一处；前缀合规则而查云端的报告前缀（`--report-dir`，或配置文件 `[common]` 的 `report-dir`）等于产物桶的保留前缀 `definitions` 或 `apps`、或落在它们之下时也是如此，stderr 一句点名这个报告前缀与它落进的那个前缀。要确定所查的是哪一边的调用方显式给出 `--backend` 或 `--prefix`，文档里没有表示这一点的顶层键。

| 键 | 含义 |
|---|---|
| `section` | `cli` / `config` / `engines` / `steps` / `aws` / `backend` / `provider`。查本机出 `cli`、`config`、`engines`、`steps` 与 `aws`（只有 `region` 一行）；查云端出 `cli`、`config`、`aws`（`region` 与 `identity`）、`backend` 与 `provider`。另一边的各组不出现，也没有它们的占位行 |
| `name` | 项名：`cli`：`version`；`config`：`file`（本次加载的项目配置文件 gherkai.toml 的绝对路径，或「未使用配置文件」；纯展示，required=false）；`engines`（查本机）：`novaact` / `midscene`（这个引擎在本机能否使用，判断与 `list-engines` 的 `available` 相同：可用时 ok=true；定位到而不可用时 ok=false，detail 在定位结果之后写原因，与 `list-engines` 的 `reason` 同一句；没有定位到时 ok=false，detail 是处置指引；required=false）/ `any`（由各引擎行推出：有一个引擎可用即 ok=true；没有可用的而有未查的即未查；都不可用即 ok=false，这时 detail 末尾给出查云端的 `gherkai doctor --backend cloud --prefix <前缀>`，带上这次解析出的 region 与 profile（解析出了就带）；required=true）/ `model.<engine>`（本机该引擎 worker 自报的模型 id（云端 job 使用镜像内的模型），只对可用的引擎出现；纯展示，required=false）/ `targets.<engine>`（该引擎 worker 支持的测试目标清单，带会话上限的目标附分钟数；只对可用的引擎出现；纯展示，required=false）；`steps`（查本机）：`dir`（解析到的 steps 目录，或没有 steps 目录；显式给出的路径不存在或不是目录时 ok=false、required=true；查云端不解析 steps 目录）/ `load.<engine>`（这个引擎加载的确定性 step 条数，含内建；只对可用的引擎出现；纯展示，required=false。使用方 step 加载失败让这个引擎不可用，原因写在 `engines.<engine>` 行）；`aws`：`region`（两边都出，required=true：先在本机核所用的 profile 存在，再解析 region；通过时 detail 给出 region 与它取自哪一层，profile 不存在、本机的 AWS 配置读不懂、region 解析不出时 ok=false；只读本机的配置，不取凭证、不发 AWS 请求）/ `identity`（只在查云端、且 `region` 通过之后出现：凭证身份，取不到凭证或身份探针失败时 ok=false、required=true）；`backend`（查云端）：`data_versions`（必修：本机的 run 记录格式版本、worker 协议版本与云端后端接口版本是否都与后端记下的相同；detail 逐号列出后端与本机的值和两边的发行版本；参数不存在或读不懂为 ok=false，读取失败同样 ok=false、detail 点名参数与原错误）/ `resources` / `worker.default` / `worker.<engine>`（默认 variant 在这个引擎上的镜像能否用于云端提交：有效登记、镜像的 worker 协议版本与后端记下的相同、对应关系记录里的能力对象合本机的约定时 ok=true，detail 带上镜像的 worker 协议版本；否则 ok=false，detail 写没有有效登记的那一句、两边的协议版本或不合约定的项，读对应关系记录、revision 或镜像本身出错（如缺读权限）时是原错误；required=false）/ `worker.any`（至少一个 `worker.<engine>` 为 ok=true；required=true）/ `worker.grace`（本机 worker 自报的收尾宽限与云端 `stopTimeout` 的对比，缺口 ok=false/required=false）/ `reachability`（`aws.region` 或 `aws.identity` 没有通过时的占位，恒为未查）/ `devices.project`（设备支持是否已部署：部署时建立的 Device Farm 项目 ARN 是否记在 SSM 中，记着合法的项目 ARN 时 detail 给出它；未部署、读 SSM 失败、记着的值不是合法的项目 ARN（detail 点名参数路径与读到的值）均为 ok=false/required=false）/ `devices.sessions`（读到合法的项目 ARN 才出现：该项目里未到 COMPLETED 的远程访问会话，含排队中的；detail 给出会话数，以及每个会话的 ARN、状态（服务返回名称与创建时间时一并给出）、控制台链接与停止命令；没有会话 ok=true，有残留或列举失败（含无权限）ok=false/required=false）；`provider`（查云端）：`deploy-aws`（provider 不可用时的占位：未安装，或装了多个部署 provider 而未指名时为未查；已安装但加载失败时 ok=false、required=false）、provider 自报的 `node` / `cdk` / `container-engine`，或 provider 自身的 `name`（provider 未提供自检时以它作项名、为未查；自检抛错时同样以它作项名、ok=false） |
| `ok` | 这一行没有报告问题；查过且通过要同时看 `skipped` 为 false。false 专指这一行自己报告了问题 |
| `required` | true 表示必修项，没通过时退出码为 2；false 表示可选项，没通过只表示可选能力缺失（另一个引擎未安装、部署工具链缺项或加载失败），不影响退出码。未查的行恒为 false |
| `skipped` | bool，恒有：true 表示这一行没有执行检查，原因在 `detail`，这时 `ok` 恒为 true、`required` 恒为 false；其余行为 false |
| `detail` | 一句说明：通过时给事实（命令、版本、ARN），失败时给处置办法，未查时给没有检查的原因 |
| `data_versions` | 只在 `backend.data_versions` 一行出现：`cli` 与 `backend` 各是三个数据版本的对象，键为 `run_record_format` / `worker_protocol` / `backend_interface`，值为正整数；后端没有记下、记下的内容读不懂或读取失败时 `backend` 为 null |

未查的行：steps 目录有误（`steps.dir` 为 ok=false）时定位到 worker 的 `engines.<engine>` 行与 `engines.any`（这时没有问能力自述，可用与否没有判断；两个引擎都没有定位到时 `engines.any` 照常为 ok=false）；查云端而 `aws.region` 或 `aws.identity` 先失败时的 `backend.reachability`（失败本身由其上的 `aws` 段必修项报出）；`backend.data_versions` 没有通过时其后的 `backend.resources`、`backend.worker.default` 与 `backend.devices.project`（失败本身由 `backend.data_versions` 报出；默认 variant 与设备支持之下的各行这时不出现）；没有可比对的引擎时的 `backend.worker.grace`（没有解析到镜像的引擎，或解析到的引擎本机都取不到最短收尾宽限：没有定位到 worker、不可用或协议版本不同；比了一部分时按已比的部分给结果、`skipped` 为 false，没有比的引擎与原因写在 `detail`）；`provider` 段的占位行在未安装部署 provider、装了多个而未指名、或装上的 provider 不提供自检时。整体能否运行看顶层 `ok` 与退出码，只取决于必修项；某一行查过且通过是 `skipped` 为 false 且 `ok` 为 true；按 `required` 为 true 且 `ok` 为 false 挑阻塞项，不必另看 `skipped`。

## `gherkai deploy list-workers --json`

| 键 | 含义 |
|---|---|
| `prefix` | 后端前缀 |
| `backend_worker_protocol_version` | 后端记下的 worker 协议版本（正整数），取自这条命令开头读到的后端数据版本。后端记下的发行版本不在 `--json` 里，只在文本输出的表头 |
| `default_variant` | 默认指针读到的值，原样给出、不去首尾空白，不一定是合法的 variant 名（不合法时文本输出的表头写明这一点，并紧接一行写明参数、读到的值、应有的形态与由谁写入，表中也不标出任何一行）；未初始化为 null |
| `engines` | 按引擎名分组的对象，每个引擎一项（下面各行是它的子键） |
| `engines.<engine>.family` / `ecr_repo` | task-def family 与 ECR 仓库名 |
| `engines.<engine>.variants[]` | 这个引擎的全部 variant，按名字排序：`variant`、`tag`（ECR 里的 tag，即 variant 名）、`digest`、`pushed_at`（记录里的原串；记录里没有记下或不是字符串时为空串）、`revision_arn`、`template_arn`、`worker_protocol_version`（这个镜像的 worker 协议版本，正整数，可能与 `backend_worker_protocol_version` 不同）、`capabilities`（这个镜像的能力对象）。后两项取自后端 SSM 参数 `/<prefix>backend/worker-variant/<engine>/<variant>` 里这个 variant 的记录，原样给出，不按本工具的契约解读或校验：能力对象的格式归它自己的 worker 协议版本，可能带本工具不认识的键，本页不列它的子键。记录读不懂的 variant 不列，判据与云端提交时读这条记录相同：记录不是 JSON 对象（记录的文本按标准 JSON 读，任何位置有 NaN、Infinity 这类字面量、超出双精度浮点数范围的数字、不成对的代理项或超出可读范围的整数的同样读不懂），或缺少必有的键、键的值形态不对（必有的键是 `revision_arn`、`digest`、`template_arn`、`worker_protocol_version` 与 `capabilities`，其中 `revision_arn` 须是这个引擎的 task-def family 的完整 revision ARN，协议版本须是正整数，能力须是 JSON 对象）；参数路径末段不是合法的 variant 名的同样不列 |
| `engines.<engine>.pending_cleanup[]` | 待清理 revision，只列没有被引用的那些：后端 SSM 参数 `/<prefix>backend/worker-variant/` 下任一参数的值是 JSON 对象、其中的 `revision_arn` 是非空字符串，它所指的 revision 就算被引用，不论参数路径的形态，也不论这个值能不能读成一条对应关系记录（被引用的 revision 不是清理的候选，不列）：`revision_arn`、`reason`、`variant`、`retired_at`、`registered_at`。`reason` 取 `retired` 或 `orphan`：`retired` 表示已记下退休时刻，`retired_at` 即这个时刻，从它起满静默期、且没有未到终态的 run 引用之后，清理回收它；`orphan` 表示还没有记下退休时刻（`retired_at` 为 null），后续清理在满足条件时（它的注册时刻早于那一次清理开始读取映射的时刻）补记，此后列为 `retired`。`registered_at` 是注册时刻，取不到时为 null |

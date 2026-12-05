# 一条确定性 step 的生命周期：从写下正则到云端命中

> 本文讲**机制如何运转**，不讨论为什么这样设计：设计决策与理由在各 ADR，本文只给指针；与代码或 ADR 不一致时以它们为准。确定性 step 的机制被切在七个 ADR 里（注册表在 0022、可发现性在 0036、目标自述在 0049、句柄与关键字声明在 0050、定制面在 0037、镜像交付在 0038、产物缺口在 0027），而实际要回答的是一条纵向问题：一个正则从写下到在云端命中，要经过什么。本文即这条纵切面。

## 0. 全景：四段路径，一张注册表

一条确定性 step 的生命周期只有四段，全程以**worker 进程里的那张注册表**为中心：

| 段 | 发生在哪 | 做什么 |
|---|---|---|
| ① 写 | 使用方项目的 `steps/*.py`（Nova）/ `steps/*.mts`（Midscene） | `@deterministic(正则, description=…, example=…, keywords=…)` / `deterministic(正则, handler, {description, example, keywords})`；第二参也可以是按句柄种类分键的字典 / 对象（`playwright` 与 `webdriver` 条目，条目的 `uiKinds` × `devices` 覆盖全部组合、可带 `requires`），注册期校验与 step 级 `targets` 的推出规则归 ADR 0050 决策 1，`keywords` 可选 |
| ② 装 | worker 进程启动的第一件事 | 内建导航条目先注册（脚手架模块 import 副作用），再按 env `GHERKAI_STEPS_DIR` 排序递归加载使用方的文件，注册进**同一张**表 |
| ③ 查 | `list-deterministic` / `plan` 标注 / 查本机的 `doctor`（查云端只在停止宽限比对时问本机 worker） / `list-engines` / `run`·`submit` 的执行前预检（本机后端） | 这些入口都 spawn 一次瞬时 worker（自述或 match 查询），查询的都是这张表 |
| ④ 执行 | worker 派发每个 step | 先查这张表（内建导航也是表里的一条），命中后按当前目标取句柄（`selectHandler` / `select_handler`）再调用；命中但目标上没有句柄、或未命中，落到 AI |

handler 怎么写（签名、`ctx` 提供什么、正则具名组如何传参）**不在本文范围**，见使用者向的 [`docs/user-guide/writing-deterministic-steps.md`](../user-guide/writing-deterministic-steps.md)（Python 与 TypeScript 两侧并排）。本文讲的是这四段之间的接缝，例如 handler 抛异常后如何落成判定（见 §1 的映射表）。

![使用方的 step 与内建脚手架在 worker 启动时注册成同一张注册表，查清单与逐 step 派发查询的都是它](../diagrams/deterministic-steps-registry-overview.svg)

图注：三个入口各自的 flag 与输出形状见 §2 表。内建导航也是注册表里的一条，图上归入「内建脚手架」、不单列。

> 权威：[ADR 0022](../adr/0022-bdd-runner-retired-core-parses-thin-worker.md)（注册表即扩展点）、[ADR 0020](../adr/0020-step-phrasing-default-ai-deterministic-scaffold.md)（默认 AI / 少数派显式、角色边界）、[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4（`steps/` 定制面）。

## 1. 派发决策链：一条 step 文本进入 worker 之后

worker 收到的只有 `keyword` + 裸 `text`（+可选多行参数）。派发是**两级、短路、无优先级配置**（Nova `run_scope.py` `_run_step`、Midscene `run-scope.mts` `runStep`，同序）：

1. **确定性注册表**：`match(text, keyword)`（Midscene 侧以 `matchDeterministic` 之名导入），以**裸 step 文本**扫描全表（不 unquote、不拼接多行参数）；关键字不进匹配，只在命中后核对条目声明的 `keywords`。命中一条且关键字相符 → 按当前目标取句柄（desktop/web 取 `playwright`，设备目标取覆盖该（设备, 界面类型）组合的 `webdriver` 条目）调用，**不投票**；目标上没有句柄时走 AI、不顺延到别的模式、不记 error（ADR 0050 决策 1）。内建导航（`Given` / `When` 后整句是一个地址）就是表里的一条，带内建标记（Midscene `registerBuiltin("navigation", …)`，run-scope 据此把它的 `step_kind` 记为 `navigation`）。它有两种句柄：`playwright` 句柄调 `ctx.navigate(url)`（Nova `go_to_url` / Midscene `page.goto`）；Midscene 另有两条 `webdriver` 条目（设备网页、设备应用各一条），它们不从七字段的 ctx 取导航原语，而经设备接缝在 acquire 就绪时注入脚手架模块的私有通道（`injectDeviceNavigate`）调接缝的 `navigate`：网页目标按能力探测结论在网页上下文调 url、或交给系统浏览器，应用目标经 DeepLink 交给被测应用（ADR 0050 决策 1、ADR 0052 决策 4 与 6）。命中但关键字不符 → `DeterministicKeywordMismatch` → 记 `error`、不转 AI、不顺延到别的模式；命中且目标上有句柄的 step 带 DataTable / DocString → 记 `error`（没有句柄、走 AI 的照常把参数交给 AI）。plan 侧对「命中但该 scope 目标上没有实现」的 step 不标「确定性」、`deterministic` 为 null、stderr 说明走 AI（`__main__._probe_deterministic_dispatch` 用自述清单的交集目标核对，ADR 0049 决策 3、6）。
2. **AI catch-all**：`Then` → 断言 + N 票；`When`/`Given` → 动作。

命中之后的判定映射（两引擎逐条对齐）：

| handler 的行为 | step 判定 | `error_type` |
|---|---|---|
| 正常返回 | `passed` | — |
| 抛 `AssertionError`（Nova）/ `DeterministicAssertion` 或 `name === "AssertionError"`（Midscene；设备目标上若命令守卫已在该异常上挂了会话丢失或结果未知的归类标记，按标记记 `error`，见下一行） | `failed` | `assertion_failed` |
| 抛其它异常（含 Nova 的「handler 是 async」→ `TypeError`） | `error` | Midscene 先认异常上的归类标记（命令守卫与设备接缝挂上的 `session_lost` / `engine_error` / `capability_unavailable`，`readClassification`），认到即按它归类，设备路径因此没有 `network_error`；读不到标记时（桌面路径的异常）两侧都经瞬时网络白名单判定（Nova `_classify_act_error` → `_is_transient_network`、Midscene `isTransientNetwork`），命中则细分 `network_error`（细分口径见 [`verdict-model.md`](./verdict-model.md) §3b），否则 `engine_error` |
| 一条 step 命中多条模式 → `DeterministicConflict` | `error` | `engine_error`，在派发处直接记、不经瞬时网络白名单；冲突模式清单在 `message` 里 |
| 命中一条模式但关键字不在其 `keywords` 里 → `DeterministicKeywordMismatch` | `error` | `engine_error`，消息给出该条目接受的关键字 |
| 命中、且在当前目标上有句柄的 step 带 DataTable / DocString | `error` | `engine_error`，确定性 step 不接收多行参数（目标上没有句柄、走 AI 的 step 把参数照常交给 AI） |
| Midscene 设备目标上命中的 `webdriver` 条目声明了 `requires: ["web_context"]`，而能力探测确认设备不提供网页上下文、或探测出错（1.5 只有 Midscene 有设备路径） | `error` | 不提供时 `capability_unavailable`、探测出错时 `engine_error`；handler 不被调用、不转 AI（设备接缝的 `bindHandler` 抛出带归类标记的异常，按上面「抛其它异常」一行的标记优先规则归类） |

两处容易误解的机制事实：**匹配是未锚定的 `search` / `exec`**（子串匹配，不是整句 `fullmatch`），**因此**模式写得过宽既容易误命中、也容易产生冲突（内建导航的模式自带 `^…$` 锚定，那是条目自己写的、不是匹配面的规则）；**内建导航在注册表里**，因此它出现在 `list-deterministic` 清单、也被 `plan` 标注。1.4 及之前版本它是独立于注册表的一级，两处都看不到它。

**匹配面只有 worker 一份**：CLI 与 `core` 不持有任何 step 正则，`core` 只下发裸 step 文本，命中与否全由 worker 的表判定（此项分工的理由见本节末权威行 ADR 0022「匹配放 worker，不放核心」条）。由此带来一条约束：两侧正则写法不同（Python `(?P<n>)` vs JS `(?<n>)`），CLI 侧任何「复刻一份匹配」的实现都会在某天与实际运行结果不一致。

> 权威：[ADR 0022](../adr/0022-bdd-runner-retired-core-parses-thin-worker.md)「设计要点」节「匹配放 worker，不放核心」条与冲突规则、[ADR 0020](../adr/0020-step-phrasing-default-ai-deterministic-scaffold.md) 第 3 条（导航判据）、[ADR 0050](../adr/0050-deterministic-step-handles-and-testing.md) 决策 1（关键字声明与前提声明 `requires`）、[ADR 0048](../adr/0048-test-targets-device-and-ui-kind.md) 决策 6（声明了前提的确定性 step 在网页上下文不可用时记 error、不转 AI）、[ADR 0052](../adr/0052-appium-interface-adapter-and-platform-differences.md) 决策 5 与 6（网页上下文不可用时的归类、设备路径的归类标记优先）、[ADR 0024](../adr/0024-worker-core-protocol.md)（worker 收到的 step 形态）。判定语义（`failed` vs `error`、votes）见 [`verdict-model.md`](./verdict-model.md)。

## 2. 三个入口，一张表：为什么清单、标注、实际执行不可能分叉

同一个 worker 二进制有三个入口，全部在 `main()` 里**先加载 steps 目录、再分流**（Nova `run_scope.main()` 顶部；Midscene `run-scope.mts` `main()` 的 `await loadUserSteps()`）。加载位置本身即契约：

| 入口 | 调用者 | worker 做什么 |
|---|---|---|
| `--capabilities`（自述） | `gherkai list-deterministic`、`gherkai plan` 在发匹配查询之前对每个引擎取一次（`_plan_capabilities`，先核 worker 协议版本、不兼容以退出码 2 结束；同一份结果供目标核对（不受支持的目标以退出码 2 结束）与派发标注里按 scope 目标核对命中的 step（`_available_step_targets`））、`doctor` 的 `engines.<engine>`、`list-engines` 与 `run` / `submit` 在本机后端的执行前预检判这个引擎可用与否（三处同一个判断 `compose.check_engine`：定位到、带着 steps 目录取到的自述合约定才算可用；执行前预检共用 `_plan_and_preflight`，`run` 侧同一次 spawn 兼定 grace 下限）、`doctor` 对可用引擎另出的 `steps.load.<engine>`、`engines.model.<engine>` 与 `engines.targets.<engine>` 三项（取自判定它可用的那一次自述）、`doctor --backend cloud` 比对云端停止宽限、本机后端 `submit` 的后台推进进程启动带墙钟预算的 job 前取 grace 下限（`detached.assemble_local_run` 把 `compose.engine_min_grace` 交给 launcher；这一处不带 steps 目录） | 输出一个 JSON 对象即退出：`deterministic_steps`（`list_registry()` / `listRegistry()`，每项 `pattern` / `description` / `example` / `keywords` / `targets`）+ `targets`（该 worker 支持的测试目标）+ `session_warmup`（是否支持隧道会话预热，本机后端在 `--expose-local` 下的执行前预检据此放行）+ `min_grace_s` + `model_id`（该 worker 起 job 时真会用的模型 id，`doctor` 的 `engines.model.<engine>` 行取它）+ `engine` / `schema_version`；先加载 steps 目录，加载失败同样 fail-loud |
| `--match-steps`（查询） | `gherkai plan` 的派发标注 | 自 stdin 读入原始字节，按与 job 行相同的读法（UTF-8 严格解码、解析之前的文本预检、标准 JSON）解出 `{keyword, text}` 数组（`match_query` / `matchQuery`）→ `match_batch` / `matchBatch` → 输出一行 JSON 即退出；输入不合时一条也不回答、以 2 退出 |
| job 模式（无 flag） | `run` / `submit` 实际执行 | 建立会话、按 §1 派发 |

不可能分叉的两道结构保证：

- **同一张表**：内建脚手架（Nova `deterministic_steps.py` / Midscene `deterministic.steps.mts`）靠模块顶层 import 的副作用注册，使用方的 `steps/` 靠 `load_user_steps` / `loadUserSteps` 注册，两者写进的是同一个 `_REGISTRY` / `REGISTRY`；三个入口都在加载之后才分流。所以清单列出的、`plan` 标注的、实际执行时派发的，是同一份真值，**没有第二事实源可漂移**（这也是「外置清单文件」被拒的理由，见 ADR 0036 被拒方案）。
- **同一个扫描面**：`match()` 与 `match_batch()` 共用 `_hits()`（Nova）、`match()` 与 `matchBatch()` 共用 `scan()`（Midscene）。两个消费者只在「命中数与关键字如何处置」上分叉（实际执行时抛 `DeterministicConflict` / `DeterministicKeywordMismatch`，用例预检的 match 查询返回结构化 `{"conflict": [...]}` / `{"keyword_mismatch": …, "keywords": […]}`），匹配语义本身只有一份实现。

`plan` 因此仍然是**零 AWS、零花费、零副作用**，但它确实会启动进程：CLI 按引擎分组 step 文本，每个引擎会 spawn 一到数次瞬时本地 worker：match 查询一次（`compose.match_deterministic` → `compose._ask_worker`，带 `timeout_s` 预算，默认值见 code）；能力自述（`compose.query_capabilities`）成功后按引擎与 steps 目录缓存、目标核对与命中的目标核对共用一份，自述失败（超时、输出不合契约）不写缓存，后一步再问一次。自述入口不建立浏览器会话、不访问 AWS、秒级返回，因此「plan 不花钱」这一承诺仍然成立；不再成立的只是早期的「plan 不起 worker」。

文本视图只标注少数派：命中标 `← 确定性: <description>`、冲突与关键字不符标 `← ⚠`，走 AI 的**不标**（噪声控制，`render.py` `_dispatch_hint`）。`--json` 的 `deterministic` 键是四态（`null` / 命中 / `conflict` / `keyword_mismatch`），在每个 step 上一律省略也有含义；字段级语义见 [`cli-json-contract.md`](./cli-json-contract.md)，本文不重复。冲突与关键字不符在 `plan` 只产生 ⚠ 与 stderr 警告，**退出码仍 0**：feature 作者手上能做的只有改 step 措辞，修注册表不是他能做的动作。

> 权威：[ADR 0036](../adr/0036-deterministic-capability-discovery.md)（决策 1-5：元数据必填、清单是自述对象的一个键、CLI 子命令、plan 标注与降级、`--capabilities` 契约）、[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4（自述入口与 job 模式同样先加载 steps 目录）、[ADR 0049](../adr/0049-worker-capabilities-targets-keys.md) 决策 1（自述对象的目标键与会话预热支持键）。

## 3. 两个真值源、一个岔口：为什么「改了 steps，云端没变」是设计

同一件事（「这个 run 用哪套确定性 step」）在两个执行后端里由**不同的载体**决定，岔口在提交时刻：

| 后端 | 真值源 | 解析规则与落点字段 |
|---|---|---|
| local（`--backend local`，含 `submit` 的后台推进） | 本机目录 | `--steps-dir` > env `GHERKAI_STEPS_DIR` > 项目配置文件 `[common]` 的 `steps-dir`（相对配置文件所在目录）> `./steps`（相对**提交时** CWD、存在时才采用），写入 `RunMeta.steps_dir` |
| cloud（`--backend cloud`） | **variant 镜像里构建进去的 `/app/steps`** | 解析出各引擎的 task-def revision；`RunMeta.steps_dir` 不写入 |

![local 后端提交时解析一次目录、路径随 definition 持久化；cloud 后端把 steps 构建进 variant 镜像，提交侧只解析镜像名](../diagrams/deterministic-steps-truth-sources.svg)

图注：本机一侧起 worker 的宿主都用提交时解析出的那个路径：同步 `run` 与 `submit` 的后台推进进程用自己生成的那份运行定义，两处都经同一个 env 注给 worker。cloud 那条链在提交之前就完成：镜像由测试开发按模板 build，推送与登记归部署方，两步都不在一次 run 的时间线上。提交侧解析 variant 时的存在性/一致性校验、两个后端各自的失败形态与提示，见下文与 §4 表。

local 侧两处宿主（同步 `run`、`submit` 的后台推进进程，见 [`execution-and-reconciliation.md`](./execution-and-reconciliation.md) §3 与 §4a）都不重新解析 `./steps`，**解析只做一次**，路径随运行定义走，同一个 run 只用一套 step。落点：解析只在提交侧（`run` / `submit` 的 CLI 进程）做一次；`submit` 把解析出的绝对路径经标准输入交给后台推进进程，它写进自己生成的运行定义、不再解析；同步 `run` 与后台推进进程都用自己生成的那份运行定义里的 `meta.steps_dir`；注入与清除同名变量在 `compose.build_engines` / `scrubbed_environ`。**每个**宿主构造 env 时都先清除自己环境里的同名 `GHERKAI_STEPS_DIR`；definition 优先于 export，worker 只读这一个 env、不回落 `./steps`。

cloud 侧的关键是**镜像是唯一载体**：使用方的 `steps/` 靠三行 Dockerfile（模板唯一真源在 [ADR 0038](../adr/0038-worker-image-delivery.md)「概念模型」节）构建进一个 **variant**，由部署方 `gherkai deploy push-worker` 推送；镜像里已设定与本机后端**同一个** `GHERKAI_STEPS_DIR`，容器里的 worker 加载的就是构建进去的那份。提交时 `compose.resolve_worker_variant` 只做三环存在性/一致性校验（三环各查什么、缺哪一环怎么报，见 [`cloud-backend-carriers.md`](./cloud-backend-carriers.md) §5），**不读取 steps 内容的任何一个字节**。

由此得出两条对使用者最重要的推论：

- **`--backend cloud` 下 `--steps-dir` 不生效**（`_resolve_steps_dir_for_backend`）：路径存在时只输出一句提示（配置文件里的 `steps-dir` 同样只提示），definition 里也不写这个字段，因为本机路径无法进入容器；但**路径不是目录仍以退出码 2 结束**（那道校验排在清零之前，两个后端共用，见下 §4 表）。
- **「改了 `steps/`，云端结果不变」是设计而非 bug**（新写的 step 会静默落到 AI，改过的 step 仍按镜像里的旧版本运行）：提交侧不比对镜像里 steps 的新旧（比对等于替使用方判断），改完必须重新 build + `push-worker`。要确认云端实际加载的是哪一套，唯一可靠的方式是向镜像里的 worker 查询，而非向本机查询。

variant / 默认指针 / revision / digest 这些载体本身（SSM 键、ECR tag、退休与清理）见 [`cloud-backend-carriers.md`](./cloud-backend-carriers.md) 与 [`docs/user-guide/cloud-backend.md`](../user-guide/cloud-backend.md)。

> 权威：[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4（解析在组合根、随 definition 持久化、worker 只认 env；cloud 后端 steps 构建进镜像）、[ADR 0038](../adr/0038-worker-image-delivery.md)（定制镜像模板、preflight variant 解析、「不比对 steps 内容」的不变量与被拒方案）、[ADR 0034](../adr/0034-detached-batch-reconciler.md)（三个宿主与各自 CWD）。

## 4. 响亮失败：症状 → 原因 → 处置

**本机后端**这条链上所有「可能把确定性判定静默换成 AI」的路径都做成了显式失败，因为静默降级的后果是**run 仍可能「通过」**（假绿），这是本项目最需要避免的形态。**cloud 后端留了一处不做显式失败**：提交侧只解析 variant、不看镜像里 steps 的内容（见 §3），所以本机新写或改了一条确定性 step、未重新 build + `push-worker` 就提交 cloud 时，镜像里查不到它 → 这一步静默落回 AI，没有任何显式失败；确认云端实际加载的是哪一套只能向镜像里的 worker 查询。

| 症状 | 原因 | 处置 |
|---|---|---|
| 注册时报「缺 description/example」 | 注册即暴露：元数据必填，缺失则这条 step 不进能力清单、feature 作者无法发现它 | 补一句说明 + 一条可直接复制的 step 文本 |
| 注册时报「deterministic(…) 的 pattern 不是字符串」，或「… 的 description 不是字符串」「… 的 example 不是字符串」 | 注册入口核这三项的类型：pattern 写成了编译好的正则、正则对象、数字或列表，或 description、example 写成了数字、列表、对象 | 改成字符串：模式写成字符串形式的正则表达式，description 与 example 写成文字 |
| worker 启动即非零退出、stderr 指出某个文件 | 目录里**任一**文件 import 失败（语法/依赖错） | 修复该文件；Nova 用 `EX_STEPS_LOAD`（即 2）、Midscene 由 `bin.mts` 统一返回非零退出码（有意不用 `80`，那是网络故障退出码） |
| `--steps-dir` / `GHERKAI_STEPS_DIR` / 配置文件的 `steps-dir` 指向的目录不存在 → 退出码 2 | 显式指定了一个位置，而该位置不存在或不是目录，即配置错误（`_steps_dir_or_error`） | 改为正确路径。缺省的 `./steps` 不存在**不算错误**，多数项目本就没有确定性 step |
| `plan` 直接以退出码 2 结束，提示「引擎 X 的 worker 自述失败，plan 拒绝出结果」，后接 worker 的报错与成因提示（使用方 steps 加载失败，或这个 worker 不认能力自述这个入口）；或只有一句说明：「引擎 X 的 worker（<拉起命令>）报出的 worker 协议版本是 A，本机 gherkai V 是 B，没有用它执行。数据版本相同的两方才能一起使用。」，或「引擎 X 的 worker 的能力自述不合 worker 协议版本 B 的约定：…。没有用它执行。」，或「…读不出它的 worker 协议版本。没有用它执行。」 | `plan` 在发匹配查询之前对每个引擎取一次能力自述（`--capabilities`，`_plan_capabilities` → `compose.query_capabilities`）：worker 非零退出（`WorkerSelfDescribeError`）与自述不兼容（`WorkerIncompatibleError`：读不出协议版本、协议版本不同（子类 `WorkerProtocolMismatchError`）、其余部分不合约定）都在这一步结束、不发匹配查询——匹配查询的输入不带版本号，旧 worker 对它的回答形状可能完全合法，只有先核自述才看得出不兼容。不兼容的那一句由 `query_capabilities` 一处给出，`run` / `submit` 在本机后端的执行前预检（`_preflight_worker_runtimes`；两命令共用 `_plan_and_preflight`）与 `list-deterministic` 原样输出同一句。自述通过之后的标注探活（`--match-steps`，`_probe_deterministic_dispatch` → `compose.match_deterministic`）若非零退出，或回答读得出而不合约定（`WorkerAnswerError`：不是与 step 逐条对应的数组，或一条回答不是三种命中结果之一），提示改为「向引擎 worker 查询确定性 step 失败，plan 拒绝出结果」，后接 worker 的报错或是哪一条回答的哪一处不合 | 同上，修复该文件；协议版本不同时换用与命令行工具的 worker 协议版本相同的 worker（与命令行工具同一个发行版本的 worker 包即是）。`plan` 对这两类失败都**不降级**：降级为「无标注」等于让读者误以为那些 step 会走 AI |
| `plan` 在 stderr 输出一行「（标注降级）引擎 X … 无派发标注」（有非桌面 scope 时，此前目标核对那一步另输出一行「（目标核对降级）引擎 X 的能力自述取不到…」），或在匹配查询成功时输出「（标注降级）引擎 X 的能力自述取不到，命中的确定性 step 不按 scope 目标核对…」，计划本体照常输出 | 该引擎的 worker 取不到结果（`WorkerUnavailableError`）：未能定位（worker 定位链逐级都未命中，Midscene 没有第四级）、起不来、超时、输出不是 UTF-8 编码的文本、输出不是合法 JSON（含 NaN、Infinity 这类不属 JSON 的字面量），或有按双精度读成无穷的数字、超出可读范围的整数，属环境问题（输出里不成对的代理项照常读出，不在此列） | 安装该引擎，或忽略（`plan` 只对取不到结果 best-effort，自述取不到时匹配查询照发；`run`/`submit`/`list-deterministic` 对同一件事以退出码 2 结束） |
| 某 step 实际执行时记 `error`，`message` 里列出多条模式 | 一条 step 命中多条模式 | 收紧模式，或改 step 措辞避开；`plan` 会提前用 ⚠ 标出 |
| `submit --backend cloud` 以退出码 2 结束，提示没有读到这个变体在某个引擎上的有效登记 | 请求的 variant 在该引擎上未推送过 / revision 已清理 / digest 已删除（几种缺失是同一句，点名记录的参数路径） | 由部署方 `push-worker` 推送，或改用另一个已推送的 variant 提交 |
| Midscene 报「某文件一条确定性 step 都没注册」 | 双实例守卫：裸 specifier 若解析到第二份包副本，注册会写进 worker 永不读取的表 | 确认文件 import 的是 `@gherkai/worker-midscene`，且在顶层调用了 `deterministic(...)` |

最后一条需要单独说明：Midscene 侧的正确性依靠**两道防线**。一是 `bin.mts` 注册的 resolve hook，把裸 specifier 固定到 worker 自身已加载的那个 URL（禁止从 cwd/argv 推算）；二是 `user-steps.mts` 的零注册检查，把「静默落回 AI」转成「启动失败」。Nova 侧没有这个风险（同进程、绝对包 import 命中同一 module 对象），因此也没有这一层防护，这是**有理由的不对称**，不是遗漏实现。

另有两条筛选规则（自动加载会跳过的文件，跳过它们是约定而非降级）：Nova 排除 `_*`（供相对 import 的辅助模块）与 `test_*`；Midscene 同样排除 `_*`（同一语义的辅助模块面）与 `*.test.*`，只收 `.mts` / `.mjs`。两侧的 `_` 都判定在**路径任一段**上：`_selectors.mts` 与 `_pages/selectors.mts` 同权，辅助模块可按目录分组（被排除的目录整棵目录树不进收集，对它的相对 import 照旧生效）。自查当前状态：`gherkai doctor --backend local --steps-dir …` 的 `steps.dir` 与各引擎行即这条链的自检：使用方文件加载失败的引擎带着 steps 目录以非零退出，记为不可用、原因在 `engines.<engine>` 行；可用的引擎另出 `steps.load.<engine>`（可选的展示项）给出加载到的条数。

> 权威：[ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4（加载失败 fail-loud、提交侧同样前置、裸 specifier 解析与双实例不变量）、[ADR 0036](../adr/0036-deterministic-capability-discovery.md) 决策 4（`plan` 的降级与例外）、[ADR 0038](../adr/0038-worker-image-delivery.md)（variant 解析的存在性一项与缺失时的说明）。

## 5. 两引擎对称，与一处已知缺口

**对称是要求，不是巧合**：同一份 `.feature` 要能在两个引擎上表现出同样的行为，故注册表 API（`deterministic` + 必填 `description`/`example` + 可选 `keywords`）、加载规则（排序递归、fail-loud）、派发顺序、判定映射、两个非 job 入口（`--capabilities` / `--match-steps`）的 flag 与输出形状，两侧逐条对齐；各自语言的实现细节（`re` vs `RegExp`、`**groups` vs groups 对象、同步 vs 可 `await`）随语言。跨引擎**不共享 code**：两个 worker 的实现代码分属各引擎，共享面只有 `.feature` 与使用方项目里的 `steps/` 目录约定（两引擎扫描同一目录、各取自己的扩展名、正则成对）。

**缺口（已知、非缺陷）**：桌面目标上确定性 step **不产任何产物**。它不调用 AI，因此没有 trajectory、没有引擎原生报告页，也不产 `kind=evidence` 的机读证据（Nova `_attach_evidence` 在 `acts` 为空时直接返回；Midscene `stepEvidenceRef` 在「无新 execution 且 prompt 为 null」时返回 null）。设备目标是例外：判为 failed / error 的确定性与导航 step 产一份 `acts` 为空的 evidence，带 `step_kind`、`url` / `url_missing`、控件摘要与原始控件树（`stepEvidenceRef` 按快照上的 `step_kind` 判别），passed 的仍不产，下面的后果链因此只对桌面目标与设备上 passed 的确定性 step 成立（ADR 0051 决策 8、ADR 0042 决策一的设备例外；落点见 [`artifacts-and-evidence.md`](./artifacts-and-evidence.md) §2）。后果链：

- 判定**不丢失**：RunReport 的判定树、`jobs/*.json`、退出码里，这一步的 `passed`/`failed`/`error` 与时长都在；
- 但「它当时检查了哪个 URL、断言了什么」**不留痕迹**，只含确定性 step 的用例，其报告的人读部分是空的；
- `gherkai explain` 里这一步的 `evidence_missing` 是 `no_ref`，与「AI 执行过但抽取失败」在机读层取同一个值，无法区分。

「确定性 step 产物可观测性」这个缺口是**有意保留**的（保留的方向是让 handler 可选地产一条轻量产物，如当时 URL / 截图 / 检查描述），不是遗漏。证据/产物这一层的全貌见 [`artifacts-and-evidence.md`](./artifacts-and-evidence.md)。

> 权威：[ADR 0013](../adr/0013-cross-engine-sharing-boundary.md)（跨引擎共享止于 `features/` + `steps/` 约定面）、[ADR 0022](../adr/0022-bdd-runner-retired-core-parses-thin-worker.md)（两引擎对称但各自语言）、[ADR 0027](../adr/0027-runreport-aggregation-index.md)（「纯确定性用例 → 空 report_index」节与「留口子」节）、[ADR 0042](../adr/0042-step-evidence-and-explain.md)（证据形态与 `explain`）。

## 6. 延伸阅读

| 想深入的主题 | 去哪读 |
|---|---|
| handler 怎么写（签名、正则、报错语义、上云） | [`docs/user-guide/writing-deterministic-steps.md`](../user-guide/writing-deterministic-steps.md)（Python 与 TypeScript 两侧并排） |
| 注册表即扩展点、匹配为何在 worker、冲突规则 | [ADR 0022](../adr/0022-bdd-runner-retired-core-parses-thin-worker.md) |
| 默认 AI / 少数派显式、QA 与测试开发的角色边界 | [ADR 0020](../adr/0020-step-phrasing-default-ai-deterministic-scaffold.md)、[ADR 0040](../adr/0040-consumer-role-model-and-terminology.md) |
| 能力自述、`list-deterministic`、`plan` 标注与降级 | [ADR 0036](../adr/0036-deterministic-capability-discovery.md) |
| 按句柄种类分键的注册面、关键字声明、测试分层 | [ADR 0050](../adr/0050-deterministic-step-handles-and-testing.md) |
| 能力自述里的测试目标、step 级目标与交集 | [ADR 0049](../adr/0049-worker-capabilities-targets-keys.md) |
| `steps/` 定制面、加载机制、fail-loud、裸 specifier 解析 | [ADR 0037](../adr/0037-distribution-and-packaging.md) 决策 4 |
| variant 镜像、推送注册、preflight 解析 | [ADR 0038](../adr/0038-worker-image-delivery.md)、[`cloud-backend-carriers.md`](./cloud-backend-carriers.md) |
| `--json` 里 `deterministic` / `list-deterministic` / `doctor` 的字段 | [`cli-json-contract.md`](./cli-json-contract.md) |
| step 判定怎么算（`failed` vs `error`、votes、短路） | [`verdict-model.md`](./verdict-model.md) |
| 产物与证据（谁产什么、落在哪、怎么读） | [`artifacts-and-evidence.md`](./artifacts-and-evidence.md) |
| 本机前台、本机后台、云端后台三种组合下谁起 worker、definition 如何随 run 传递 | [`execution-and-reconciliation.md`](./execution-and-reconciliation.md) |

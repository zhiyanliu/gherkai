# 执行架构：核心库（窄腰）+ Run 数据模型 + 留好状态存储的口子

> **Status:** Partially-superseded-by 0034/0037 ——（本 ADR 亦与 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md) 一并部分取代 [0006](./0006-form-a-two-subprojects-no-orchestrator.md)：反转其「不设统一编排入口/两套 runner 各自加载」操作立场。）核心架构（窄腰/注入/数据模型/三层切分）及 (a) 类后端替换「加 adapter+换注入、核心不动」仍成立；仅「无状态化=核心不动」对**无状态批量运行**的前瞻断言被 [0034](./0034-detached-batch-reconciler.md) 纠正为分层两真值（详见下「这样上云…」处的 ⚠️ 分层注；版本切分 v1.1 行与「现在不做」条回指该注）。**[0037](./0037-distribution-and-packaging.md) 反转三处**：下「cli `--backend {local,cloud}`」节 `build_cloud_stores` 条的「cli 主依赖不含 boto3，走 `cli[aws]→core[aws]` extra」；「工程布局」树 `cli/` 行的「gherkai/core 作 path 依赖」；工程布局的目录/发行名/import 名重排（旧 import 名 `core` / `gherkai` / `cli`；现行三名对照见下「工程布局」节「三名分离」条）。**上述三处的正文已随 0037 的发行重组校准。**分层/窄腰/注入红线/决策 A-C 不动。这一篇描述的设计有一部分尚未实装，code 跟上之前，实际行为以 code 为准。

界定 v0.x/v1.0 起、并向云端无缝演进的执行架构。本 ADR 是多轮形态讨论的总成，约束 lib 的设计，确保本地与云端、CLI 与 WebUI 不埋返工雷。

## 分层：核心库是窄腰，CLI/WebUI 是可替换前端

```
  CLI(人/CI/skill)   WebUI 后端        ← 前端「皮」（薄）；都直接调核心，平级
        └──────┬──────┘
          执行核心库 core/（窄腰：解析 .feature → 分组 scope → 调度 → 收集结果；零引擎依赖）
                │  Engine port：run_scope(job) → 0024 事件流
        ┌───────┴───────┐                ← 同一个 SubprocessEngine，两个引擎只是 cmd 不同（形状本就一致）
   spawn Node worker  spawn Python worker   按 job.engine 经 EngineResolver 选 cmd，讲同一套 0024 协议
   (midscene 引擎)       (novaact 引擎)
        │                 │
   AgentCore 会话A    AgentCore 会话B      ← 会话生命周期在 worker 内（已验证）
```

- **窄腰是「核心库」`core/`，不是 CLI**。CLI 是核心的第一个、最薄的前端；WebUI 是另一个前端，**直接调核心、不 shell-out CLI**（后者才是"难集成"的错误做法）。
- CI / AI-skill 通过 CLI 这个皮间接用核心；都契合"调命令→等结果→看退出码"。
- **阻塞 vs 非阻塞是调用方的选择，不是核心的属性**：CLI 可轮询到完成（像阻塞）；WebUI 提交即返回 runId、之后轮询。同一核心两种皮都满足。云端后端只有非阻塞一种：`submit` 提交即返回，要等到完成用 `status --wait` 轮询（决策 A）。

### 核心语言 & 两个引擎都子进程（见 [0023](./0023-novaact-acting-python-locked-no-ts-core.md)）

两个引擎各自语言锁死（Midscene 锁 TS、Nova Act acting 锁 Python，[0023](./0023-novaact-acting-python-locked-no-ts-core.md) 证伪了「全 TS 核心」），故**无论核心用哪个语言，必有一个引擎跨进程**——这是「双语言裂缝」（[0006](./0006-form-a-two-subprojects-no-orchestrator.md)）的必然。

**决定：两个引擎都作为子进程 worker，核心不 import 任何引擎；核心语言选 Python。**
- **两个引擎都子进程**（而非一个引擎进程内）：两个 `Engine` adapter 形状**完全一致**（spawn worker + 讲同一套 JSON 协议），核心不碰任一引擎 API，AgentCore 会话生命周期留在各自 worker（现 `engines/novaact/gherkai_worker_novaact/run_scope.py` / `engines/midscene/src/worker/run-scope.mts`（Nova 侧会话的建立与释放由 worker 自己持有，见 [0028](./0028-transient-network-ssl-resilience.md)「会话泄漏防护」与「Nova 会话由 worker 自己持有」条）；早期在 BDD 的 `generic.steps.ts` Before/After、`nova_ctx` fixture 验证过，BDD 直跑层已由 0022 退役）。这才是对称 `Engine` port 最干净的形态；一个引擎进程内会让 adapter 出现两种形状、核心 venv 被引擎依赖树绑死。
- **核心语言 = Python**：两个引擎都子进程后，核心是无重型引擎依赖的薄编排层，语言成为低风险自由选择；选 Python 因 boto3 生态成熟（便于未来云 adapter）+ 官方 `gherkin-official` 解析。
- **核心自解析 Gherkin + 薄 worker（B1）**：核心拥有解析（单一事实源），worker 只派发 step → act/assert，**退役 cucumber 补丁与 pytest-bdd 路由 hack**。详见 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)。

## 数据模型（现在钉死；耐久，决定 DDB 表 / WebUI / 报告）

| 概念 | 是什么 | 产出 |
|---|---|---|
| **Step** | scenario 内单步 | passed/failed/error（+ scope 内短路的 `skipped`，带正交 `shortcircuited` 标记，见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定六；scope 级 error 后 core 为零事件 scenario 的全部 step 合成 `skipped`（`shortcircuited=False`），见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4）、投票 tally、原生报告引用（两引擎 evidence + Nova 每 act trajectory，见 [0042](./0042-step-evidence-and-explain.md)/[0027](./0027-runreport-aggregation-index.md)）、墙钟时长（`StepResult`，core 首次保留 step 级粒度） |
| **Scenario** | Gherkin 单个 `Scenario:` | passed/failed/error（三态，见 [0024](./0024-worker-core-protocol.md)「`status` 三态」条；scope 级 error 后 core 为零事件的 scenario 合成 `skipped`，见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4、[0031](./0031-job-lifecycle-states-and-severity.md) 决定一）、A/B 断言、抖动数据（投票）、原生报告引用（字段保留、当前两引擎都不填——已下沉 step 级与 scope 级，见 [0027](./0027-runreport-aggregation-index.md)/[0042](./0042-step-evidence-and-explain.md)）、墙钟时长 |
| **Feature**（`.feature`） | 含 1..N scenario | **组织轴**（正交，非执行单元） |
| **Scope**（session scope） | 共享操作上下文的 scenario 分组 | **执行单元**：scope 内串行、scope 间并行；产出原生量成本合计 + 原生报告引用（Midscene report + Nova session 汇总）+ 墙钟时长 + 会话记录（桌面与设备 job 都有，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4）+ 设备 job 的设备占用时长（决策 7） |
| **Job** | 提交给执行面的单元 | **= Scope**（被 session-scope 语义强制：若 job=scenario，有依赖的 scenario 会被拆到不同 microVM 无法共享会话） |
| **Run** | 一次执行，封装多个 job | `runId`、总状态、起止、墙钟时长、**RunResult**、**RunReport** |

- **RunResult** = 机器可读汇总判定（退出码 / CI / WebUI 状态）= **definition（`run_meta`）、运行态与判定明细的组装**（见下「三层切分」；组装只有一处，见 [0027](./0027-runreport-aggregation-index.md)「ReportStore 接口：整 run 一次写」节「RunResult 的组装只有一处」条）。字段构成：`run_meta` + 运行态（run 级 status 由 job 的终态算出，取法见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定三；有记录时就是记录里的运行态，[0030](./0030-realtime-persistence-seam.md) 决定三）+ run 级说明 `message`（结束的原因，由结束写写下，见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定三「结束写」小节）+ 运行定义里的每个 job（状态取运行态，由执行结果结束的 job 附上它的判定明细，形态见 [0041](./0041-agent-facing-cli-affordances.md) 决策三的 `jobs[]`）+ `total_tokens`/`total_time_worked_s` 两个原生量各自跨 scope 合计 + `duration_ms` 总墙钟 + 设备计量的 run 级合计 `device_observed_s`/`device_observed_missing`（run 里没有设备 job 时为 None，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 7）。其下 `JobResult` → `ScenarioResult` → `StepResult` 三层结果（core 保留 step 级粒度），各级带 `duration_ms` 墙钟时长（性能指标，与成本的 `time_worked_s` **正交**，见 [0024](./0024-worker-core-protocol.md)）。
- **RunReport** = 人看的归集报告（把两个引擎割裂的 Midscene html / Nova trajectory 归到一处）。**这是「报告统一」的归宿**——**v1.0 已实现（[0027](./0027-runreport-aggregation-index.md)）**：定为**跨引擎归集索引**（`manifest.json` 机器可读 + `index.html` 人可导航入口），**只索引/链接原生产物、不解析融合其内容**；新引擎报任意 `kind` 零改 core。由 `ReportStore` 一次归集（由谁、在何时、从什么生成见 [0027](./0027-runreport-aggregation-index.md)「ReportStore 接口：整 run 一次写」节；`run` **默认生成**，`--no-report` 跳过）。

### 三层切分：definition / 控制面运行态 / 数据面判定（数据流向不从结果反推）

一次 run 的数据按**何时产生、谁拥有**切成三层，对应三种类型与三个 store：

| 层 | 内容 | 何时 | 类型 | store |
|---|---|---|---|---|
| **definition（前置身份）** | run_id + created_at + 跑哪些 job（完整 `Job`：scope/engine/scenarios/steps + 投票次数 `assertion_votes` + job 墙钟预算 `timeout_s` + 测试目标 `target` 与设备请求 `device_request`（[0048](./0048-test-targets-device-and-ui-kind.md) 决策 3），"要跑什么"，[0019](./0019-feature-tags-scope-and-engine.md)/[0034](./0034-detached-batch-reconciler.md)「job timeout」节）+ run 级执行参数 `extra_http_headers`（隧道等 context 级请求头，[0035](./0035-local-app-testing-via-tunnel.md)）、`max_concurrency`（本 run 几个 job 并行，[0034](./0034-detached-batch-reconciler.md) 机制四）、`steps_dir`（使用方确定性 step 目录的绝对路径，[0037](./0037-distribution-and-packaging.md) 决策 4；云端后端恒 None——steps 烙进定制镜像，[0038](./0038-worker-image-delivery.md)）与会话预热地址 `session_warmup_url`（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 13）——这几项 core 都只搬运不消费语义，消费者是各推进器组合根；definition 另带写端版本 `cli_version`（只记不比，[0037](./0037-distribution-and-packaging.md) 决策 7）与提交时的 worker 协议版本 `worker_protocol_version`（本机记 CLI 的值、云端记后端的值）。对它分两层：键的形态由读整份运行定义的公共读端核对（`serialize.run_meta_from_dict`，两个 store 的 `load_run_meta` 都经它），必有键，缺键、为 null 或不是整数即定义违约，读整份定义的各入口都经这一处；比它的值的只有后端的闸与 `explain`。各入口遇到定义违约怎样处置、各拿什么值比，见 [0037](./0037-distribution-and-packaging.md) 决策 7「各入口比什么」里「运行定义记下 `worker_protocol_version`」一段 | **执行前**确定（plan 产出 + 组合根生成 run_id） | `RunMeta`（持有 `tuple[Job,...]`，不另造 JobMeta） | `RunStore`（控制面） + 云端后端的 worker 选择 `worker_variant`（人读）/ `worker_task_defs`（引擎 → task-def revision ARN；运行时只用它、永不用 family，[0038](./0038-worker-image-delivery.md)）|
| **控制面运行态** | 总 status / 各 job status / 会话血缘 sessionId / 起止；job 与 run 状态的权威（[0030](./0030-realtime-persistence-seam.md) 决定三） | **执行后**产生（实时写下随进度增量刷，[0030](./0030-realtime-persistence-seam.md)） | `RunState`（`jobs: Map<scope_id, JobState>`，按 scope_id 定位单 job 实时刷；落盘 JSON 仍 list） | `RunStore`（控制面） |
| **数据面判定明细** | 每 scenario/step 的 pass-fail、投票、cost、报告指针 | **执行后**产生 | `JobResult`→`ScenarioResult`→`StepResult` | `ResultStore`（数据面，对 scenario、step 与归因负责；同一个 job 可有多份，用哪一份由 job 的终态点名，[0030](./0030-realtime-persistence-seam.md) 决定三） |

- **数据流向单向、不从结果反推**：`features → plan → Job[] → 组合根生成 run_id → RunMeta → schedule(run_meta) → Execution`。`RunMeta`（definition）是 schedule 的**输入**、不是从结果反抽——run 的身份执行前就定了。`schedule` 把 `run_meta` 原样放进 `Execution`（执行事实，[0026](./0026-schedule-module.md)「接口」），并归约出各 job 的判定。**RunState 由 `RunPersistence` 逐 job 写下**（[0030](./0030-realtime-persistence-seam.md) 决定三）：job 与 run 的状态以运行态为准，有记录时 `RunResult` 由落库服务从运行态与判定明细组装，各输出里的状态都取自它（同上决定三）。
- **`RunResult` 是 `RunMeta`、运行态与判定的组装**：`JobResult` **持有 `Job`**（definition）而非重复抄它的 scope_id/scope_name/engine——消除「抄字段抄漏」（旧版抄了 engine 漏了 scope_name），存储唯一、读法经 property 稳定；RunResult 里的每个 job 同样持有它的 `Job`，状态取运行态里的那一项。
- **status 不进 `RunMeta`**：status 是判定派生（执行后），属控制面运行态/数据面，不是 definition。
- **「执行中实时更新状态」靠 schedule 的旁路注入点（`on_event`/`on_job_complete`）让组合根落库，不靠 schedule 持有 store**：schedule 保持纯归约、不依赖任何 store；落库编排收在组合根注入的 `RunPersistence`（[0030](./0030-realtime-persistence-seam.md)）。**已落地**——cli 经此实时写 RunState（RUNNING 中间态）+ ResultStore（每 job 判定），WebUI 轮询面可直接复用。（早期设计曾设想让落库走 sink，已被 [0030](./0030-realtime-persistence-seam.md) 否决——sink 被 sink_lock 串行化、只留给进度显示，落库走独立的 on_event/on_job_complete。）

**已定 = 概念/层级（上表 + 三层切分）+ 协议层字段（[0024](./0024-worker-core-protocol.md)）**：每 scenario 判定（status 三态）、抖动投票 tally、规范化 errorType、cost 信封、报告产物指针（reportRefs）等 **scenario/scope 级字段已由 worker↔core 协议钉死**——它们是 RunResult/RunReport 的字段来源。**仍未定 = 持久化层的 jobId 与 WebUI 读取面**（原同列的 runId / 会话血缘 sessionId / 起止时间 / DDB 表结构均已定型：`RunMeta.run_id`、`JobState.session_id`、`RunState.started_at`/`ended_at`、DDB 单表 META/STATE item 见 [0030](./0030-realtime-persistence-seam.md)/[0033](./0033-iac-aws-backend-and-composition-wiring.md)）：有意留到真实跑批逼出（"报告要展示什么、CI 要读什么"届时自然浮现），避免现在纸上列错。（原计划在 v0.x 逼出，但 v0.x 判「方向已证」未做真实用例验收，顺延 v1.0，见下「版本切分」。）**其中「轮询读取面」+ `RunState` 的 `high_water_mark` 由 v1.2 无状态批量运行逼出并定型**（[0034](./0034-detached-batch-reconciler.md)：`status` 命令只读 `RunState`、reconciler 从 events 全量重放推演、HWM 挡并发 stale 覆盖；退出码取值——cloud 由退出观察者从 ECS STOPPED 事件 payload 读 `exitCode` 写 `task_exited`、local 由后台推进进程 `proc.wait()` 读，非靠 `DescribeTasks` 轮询）——印证「留到真跑逼出」的克制。

## 引擎选择 & 并发（已定）

- 用例可配"用哪个引擎"（默认单引擎），经 `@engine:` tag 选引擎（ADR 0019）。**双引擎交叉验证 v1.0 不做**（价值可疑、复杂度高，见 ADR 0019）；未来若需，在跑批层展开两次独立运行。
- 并发：**scope 内串行**（上下文依赖），**scope 间并行**（互相独立）。

## 留口子：核心注入接口（ports），组合根注入

可替换的外部依赖不散落成 `run_scope` 的一堆参数，而是收成一组**核心注入接口**（业界称 ports & adapters 模式，此处只借其形）：导出稳定接口，核心只依赖接口、不知实现是谁。

**按关注点拆成独立 port（不揉成上帝 module）**：
- `Engine` —— 真正跑一个 scope 的地方（名 `Engine`，对齐 CONTEXT 「引擎」术语）。**实装收敛为单个参数化 adapter `SubprocessEngine`**（`core/gherkai_core/adapters/subprocess_engine.py`）：以 `cmd`/`cwd`/`env` 参数化,既能 spawn Node worker 也能 spawn Python worker——因两个引擎"spawn 子进程 + 讲同一套 0024 协议"的形状本就完全一致（[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)），无需 `MidsceneEngine`/`NovaActEngine` 两个类。哪个引擎由组合根传不同 `cmd` 决定（`EngineResolver` 按 `job.engine` 选）。**执行引擎 port 与执行后端不同层**：port 是核心之下的接缝、实装由组合根注入，执行后端是使用方可见的那一个选项 `--backend`（见下决策 A）。
- `RunStore` —— **控制面**：持 **definition（`RunMeta`，执行前确定的身份 + `Job[]`）+ 运行态（`RunState`：status、起止、会话血缘 sessionId；job 与 run 状态的权威，[0030](./0030-realtime-persistence-seam.md) 决定三）**（频繁读写：轮询/续跑/WebUI 进度）。读写接口：①按生命周期的写入口（[0030](./0030-realtime-persistence-seam.md) 决定四）`create_run`（开始：写 definition + 初始全 pending；只在 run 不存在时成立）→ `update_job_state`（按 scope_id 写单 job 执行中的状态）与 `commit_job_states`（把由执行结果结束的 job 记为终态，一次写可记多个），run 的状态在同一次写里按 [0031](./0031-job-lifecycle-states-and-severity.md) 决定三的取法写下 → 结束写（结束一个仍有未结束 job 的 run）：两种做法各是一个入口，`end_run` 按本格式的模型算出各 job 的终态，另一个只写运行态的公共部分、给运行定义不可用与别的数据版本写出的 run 用（error 变体，只有云端推进器用它，所以只在 DDB adapter 上、不在端口上），定义与各自的来路见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定三「结束写」小节；②认领与投影（[0034](./0034-detached-batch-reconciler.md) 机制三）`try_claim_job`（条件写 pending→running，只在 run 未结束时成立，严格并发闸）/ `project_state`（HWM 条件写投影：只前进、不写 job 终态，其余字段保留库中值，挡 stale 覆盖）；③读回 `load_run_meta`/`load_run_state`，以及先按 run 级状态判断是否已结束的 `load_run_state_unless_finished`（只对未结束的 run 动作的调用方用它，[0030](./0030-realtime-persistence-seam.md) 决定四）。每个写入口对并发的别的写入方都是安全的（不是事务保证，见 [0030](./0030-realtime-persistence-seam.md) 决定三与 [0034](./0034-detached-batch-reconciler.md) 机制三），run 到终态之后运行态的任何写都不成立（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策五），端口没有整份重写运行态或无条件改写终态的方法（[0030](./0030-realtime-persistence-seam.md) 决定四）。另有 `peek_definition_header`（只取 run 记录格式版本、写出版本与期限，`status`/`explain` 读任何别的东西之前先核这个 run 的记录格式版本，[0037](./0037-distribution-and-packaging.md) 决策 7），以及只读的 `list_runs`（按状态列出 run，每项返回 `RunListing`，供 `list-runs` 用，[0041](./0041-agent-facing-cli-affordances.md) 决策七）。探活 `preflight()` 不在端口上，是本机 store 的另一个接口（[0030](./0030-realtime-persistence-seam.md) 决定七：begin 前探底层可达，本机 no-op）。definition 与运行态生命周期不同（前者执行前定、后者执行后产/随进度刷，见上「三层切分」）。**这才是未来 DynamoDB 真正要存的东西**（可恢复、可轮询）。
- `ResultStore` —— **数据面**：每 scenario/step 的 pass/fail、投票抖动、归因、原生报告指针（追加为主），对 scenario、step 与归因负责，用哪一份由 job 的终态点名；job 与 run 的状态不取自它（[0030](./0030-realtime-persistence-seam.md) 决定三）。`save_job_result`/`load_job_result` 按 job 粒度、带点名的标识读写，端口没有列举全部明细的读法（读者只认被点名的那一份，同上决定三）。云端后端 **S3**（键形态见下三层 store 选型 + [0030](./0030-realtime-persistence-seam.md) 决定六）。
- `ReportStore` —— 把 `RunResult` 归集成 RunReport（manifest + index，派生只读导航视图；文件型 → 云端 **S3**）。**已实装** `LocalReportStore`（[0027](./0027-runreport-aggregation-index.md)）。
- （其余按需，如凭证源；保持各自独立、生命周期不同）

> **`RunStore` 与 `ResultStore` 分立的理由**：控制面（状态/血缘，频繁读写、撑轮询续跑）与数据面（结果落地，追加为主）访问模式与生命周期不同，拆成两个 port 更内聚——也让「DDB 存什么」清晰（DDB 主要服务 `RunStore`）。

> **三层 store 后端不对等——按访问模式各选、不建全网格**（v1.1 云端选型的定调）：三个 store 存的数据性质不同，天然后端也不同，**不是**每层都配 Local/DDB/S3 三个 adapter 的笛卡尔网格。
> - **`RunStore`（记录型：小、频繁更新 pending→running→终态、要轮询/查询）→ DDB**。不会有 `S3RunStore`（S3 不适合频繁更新的小记录）。definition 里建 run 之后不变、随用例内容增长的 jobs 整份另放 S3，runs 表里只留它的头（[0030](./0030-realtime-persistence-seam.md) 决定六）。
> - **`ReportStore`（文件型：manifest + `index.html`，给人看/serve/下载）→ S3**（静态托管 / presigned URL）。不会有 `DDBReportStore`（DDB 存 HTML 页荒谬）。
> - **`ResultStore`（每个 job 的 `JobResult` JSON，每次保存一份）→ S3**（已定，[0030](./0030-realtime-persistence-seam.md) 决定六）：它两可——既像「记录」（`run_id` 加点名的标识作键）又像「文件」（自包含 JSON blob）。读者先从运行态取 job 点名的标识，再按键直接取那一个对象（键形态见 [0030](./0030-realtime-persistence-seam.md) 决定六）→ S3 对象足够；将来若真需要「跨 scope 查询/过滤」（列出某 run 所有 failed scope 等）→ **加一个 DDB 索引层**，是加法不返工。
> 即云端 adapter 是「Run→DDB、Report→S3、Result 两选一」，而非九宫格。

> **worker 产物持久化 ⊥ store（两条正交轴，别混）**：
> - **worker 产物落点**：由**组合根注入的 S3 落点配置**驱动（有→worker 上传 S3 报 `s3://`、无→报 `file://`），落点由**注入驱动、不跟"worker 在哪跑"走**（[0029](./0029-engine-artifacts-to-s3.md)）——用户侧 `--backend cloud`=Fargate 强制注入（上传）、`--backend local`=subprocess 不注入（报 `file://`）；`subprocess + 注入 S3 落点` 也上传（**内部预演路径 / e2e_harness，Fargate 忠实预演**，非使用方可选的组合，见下决策 B）。**产物怎么持久化是 per-worker by-design 的事，不归 store**。
> - **store adapter**（Local/DDB/S3）——只持久化 **core 自己的序列化数据**（RunMeta/RunState/JobResult/RunReport），并**不透明搬运** worker 报的 `ref`（`ResourceUri`，[0027](./0027-runreport-aggregation-index.md)）。store **不上传 worker 产物**。
> - 二者是**矩阵不是绑定**：如 Local store + Fargate worker 合法（core 数据落本地、worker 产物在 S3）。**注意这是组合根内部/e2e 可拼的矩阵、非用户 CLI 旋钮**——面向用户 `--backend` 一个开关同时定 store 与执行（决策 A：cloud⇒Fargate 执行+云存储）。报告的自包含/可移植由 `index.html` 的 `href` 相对化达成（不拷贝产物；产物拷贝式 materialize 已否决，见 [0027](./0027-runreport-aggregation-index.md)「被拒方案」）——与 worker 把产物放哪正交。

**adapters 按 port 分子目录**（多后端时不按后端混放；`_` 前缀 = adapter 间共享的私有件、非 port 实装）——下为按 port 分目录的示意，文件级叶子名单以 `core/DEVELOPMENT.md`「模块」节为准：

```
core/gherkai_core/
├── ports.py                 ← 接口定义（Engine / WorkerHandle / EngineResolver / Sink / JobSink（0030）/ RunStore / ResultStore / ReportStore）
└── adapters/
    ├── subprocess_engine.py              ← Engine 实装：单个参数化 adapter（spawn node / python 皆可）
    ├── fargate_engine.py                 ← 云端执行 adapter `FargateEngine`：只有 `start_scope`（job-in 走 S3、events-out 走 DDB events 表），不实装 `Engine` port，经 `cloud_launcher.py` 接入后台推进（0024/0032/0033；边界见 0034「Engine port 演进」节）
    ├── report_store/{local.py, s3.py}    ← RunReport 归集（manifest+index）（0027；s3 见 0030）
    ├── run_store/{local.py, ddb.py}  ← 控制面（ddb=DynamoDBRunStore，提交记录的 jobs 对象经另接的 S3 存取读写）（0030）
    ├── result_store/{local.py, s3.py, retrying.py}  ← 数据面（s3=S3ResultStore；retrying=本机组合根套在本地文件存储外的保存退避重试，非独立后端）（0030）
    ├── event_log/{sqlite.py, ddb.py, recording.py}  ← EventLog port（无状态批量运行的写模型：local SQLite / cloud DDB events 表）（0034）；recording.py 非 port 实装：把 SubprocessEngine 的原始事件行与退出记录旁路写进 SqliteEventLog（`make_raw_sink` 供 SubprocessLauncher 用，`EventRecordingEngine` 包本机同步 run 的引擎）（0042 决策七）
    ├── cloud_launcher.py                 ← Launcher port cloud 实装（ECS RunTask；对位 runtime/gherkai_runtime/detached.py 的 SubprocessLauncher）（0034）
    ├── _boto.py                          ← 云端 adapter 共享的 boto3 依赖守卫（非 port 实装，冗余兜底：主拦截在组合根）
    └── _atomic.py                        ← 本地 store 写面共享的原子落盘（tmp + `os.replace`；非 port 实装，三个写面的并发读者见模块头）
```

**`EventLog` / `Launcher` 两个 port 定义在 `core/gherkai_core/reconcile.py`、不在 `ports.py`**（[0034](./0034-detached-batch-reconciler.md)）：它们服务推进路径（reconciler 读全量 events 重放 / 认领成功后起一个 job）、不服务同步 schedule，与 `ports.py` 那批「同步 `run` 也用」的口生命周期不同；实装各两个（`SqliteEventLog`/`DdbEventLog`、`SubprocessLauncher`（在 `runtime/gherkai_runtime/detached.py`）/`CloudLauncher`），同样组合根注入。本机同步 `run` 只借 `SqliteEventLog` 实装，经 `EventRecordingEngine` 旁路记录事件流供 `explain` 读（云端后端的事件流本就在 events 表，`explain` 经 `DdbEventLog` 读；[0042](./0042-step-evidence-and-explain.md) 决策七），不涉这两个 port 的推进语义。

**当前实装**：四个 port 的 local adapter **均已建**（`subprocess_engine.py` / `run_store/` / `result_store/` / `report_store/`，方法签名以代码与上「按关注点拆 port」节的契约描述为准）。判定结果不再仅在内存，cli 跑完落 `<report-dir>/<run_id>/`（`run_meta.json` + `run_state.json` + `jobs/` + RunReport）。**克制**：store adapter 只忠实持久化已成形的 `RunMeta`/`RunState`/`JobResult`（复用 `serialize` 单一序列化真理源），**v1.0 只写 local adapter 时未发明** jobId/DDB 表/轮询续跑读取面那些字段——留给真实续跑/轮询/WebUI 需求逼出（见上「数据模型」节字段级 schema 顺延）；其中 DDB 表结构与轮询读取面已分别由 v1.1/v1.2 逼出并定型（[0030](./0030-realtime-persistence-seam.md)/[0033](./0033-iac-aws-backend-and-composition-wiring.md)/[0034](./0034-detached-batch-reconciler.md)），jobId 与 WebUI 读取面仍 defer。云端 DDB/S3/Fargate adapter 现已填齐（见下「rule-of-three 克制」条）。

**选实现 = 组合根注入，不是 module 自选**（关键，避开 env-sniff 全局单例反模式——见下 `GlobalConfigManager` 条）：
- 接口定义在 `ports`；**具体 adapter 由调用方（CLI 的 main / WebUI 的 bootstrap = 组合根）在启动时注入**给核心。核心只认接口。
- **禁止** ports module 内部用全局单例 + `env`-sniff 自选实现——那正是本项目踩过的 Midscene `GlobalConfigManager` 反模式（import 时缓存 env、运行时改不动、难测）。注入式可测、无隐藏全局。

**rule-of-three 克制**：接口 v1.0 先定（廉价，还逼清边界）、只写 local adapter；v1.1 云端真需要时填云端 adapter——**云端 adapter 现已填齐**：store 层（RunStore→DDB、Result/ReportStore→S3，[0030](./0030-realtime-persistence-seam.md) 决定六）+ 执行面 `FargateEngine` 与组合根接线/建资源的 IaC（[0032](./0032-fargate-execution-environment.md)/[0033](./0033-iac-aws-backend-and-composition-wiring.md)，真部署真跑）——`--backend cloud` 现已绑定 Fargate 执行（见下「决策 A」）。

这样上云、WebUI 接入都成了"加 adapter + 组合根换注入"，核心与接口不动。**⚠️ 但「无状态化」是例外、须分层看**（[0034](./0034-detached-batch-reconciler.md) 纠正）：**(a) store/engine 后端替换**（local↔DDB/S3、subprocess↔Fargate）= 注入、核心不动（[0033](./0033-iac-aws-backend-and-composition-wiring.md) 已证）；**(b) 无状态提交-收集**（CLI 提交即走、事件驱动 reconciler）= **驱动模型演进**（同步 ThreadPool 循环解体为无状态 tick、抽纯 `project`/`plan_next`、FargateEngine 增出 `start_scope` fire-and-forget 形状、严格并发从进程内线程池迁到 store CAS）——**核心与接口要动**，非「只加 adapter」。已作为 v1.2 实装真跑通（[0034](./0034-detached-batch-reconciler.md)，见下版本切分 v1.2.0）。

### cli `--backend {local,cloud}`：组合根按开关注入 store 与执行 adapter（兑现「换 adapter 核心不动」）

云端 store adapter（DDB/S3，[0030](./0030-realtime-persistence-seam.md) 决定六）落地后，cli 加 `--backend {local,cloud}`（默认 `local`；`submit`/`status` 有，`run` 也收它但只有本机后端（决策 A），读判定的 `explain` 也有（[0042](./0042-step-evidence-and-explain.md) 决策四）、`doctor` 也收它但只切换查哪些检查项、不注入 store（[0041](./0041-agent-facing-cli-affordances.md) 决策四），`list-runs` 与 `settle-runs` 也收它、与 `status` 同样按三项定位参数选定后端（[0041](./0041-agent-facing-cli-affordances.md) 决策六）；`plan` 纯本地不落库、不加）在组合根按开关选注入哪套 adapter。`RunPersistence`/`schedule` 只认 Store **port**，local↔cloud 切换**零改** core——这正是本 ADR「选实现=组合根注入」的第一次真实兑现。

**单一开关换齐存储三层与执行、第一版不开混搭**：`--backend cloud` 一次把 RunStore→DDB（提交记录的 jobs 对象在 S3）、ResultStore/ReportStore→S3 三层存储全换，执行随之在 Fargate 上：推进器 Lambda 一侧的组合根装配 `FargateEngine`，经 `CloudLauncher` 接入后台推进，不经同步 `run` 所用的 `Engine` port（见下「决策 A」与「cloud 配置来源 + 落点语义」条；边界见 [0034](./0034-detached-batch-reconciler.md)「Engine port 演进」节）。理由：三层存储后端不对等（上文已证不存在 `S3RunStore`/`DDBReportStore`），无有意义的混搭矩阵；「Local store + Fargate worker」是 **store⊥worker 正交轴**（上文「worker 产物 ⊥ store」）、是**组合根内部/e2e 可拼的矩阵、非用户 CLI 旋钮**，不需要 `--run-backend`/`--result-backend` 拆开（那是提前盖机器 + 组合爆炸测试负担）。

#### 决策 A：`--backend cloud` = 存储上云 + Fargate 执行（单一选项，不暴露正交）

**面向用户，`--backend cloud` 是单一选项，同时定存储（DDB/S3）与执行（Fargate）**——不把「执行环境（subprocess/fargate）」与「存储 backend（local/cloud）」拆成两个正交旋钮暴露给用户。使用方可选的后端只有两个：

- **`--backend local`** = subprocess 执行 + 本地盘存储（`Local*Store`）——**「本机」只指 worker 进程与本次运行的状态、产物落在本机、不等于全程在本机**：AgentCore 浏览器会话与引擎模型都在云端，故本机后端同样需要云端凭证；本机后端的报告目录及其中的 run 目录要在本机文件系统上（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策四）；
- **`--backend cloud`** = Fargate 执行（`FargateEngine`）+ 云存储（DDB/S3），执行只经 `submit`（见下条）。

**云端后端只支持 `submit`**：执行方式与执行后端有三种组合，即本机前台（`run`）、本机后台（`submit --backend local`）、云端后台（`submit --backend cloud`），云端后端只有后台。命令行给出 `run --backend cloud` 时以退出码 2 结束并指向 `submit`；配置文件把后端设为云端时与命令行给出时相同（[0053](./0053-project-config-file.md) 决策 3）。这一句请人用 `submit --backend cloud` 提交（按要提交到的后端给出前缀、region 与 profile），再用提交成功时给出的 `status` 命令查看，句里不另给一条 `status` 示例：查看的命令要带提交之后才有的 run 标识与那次提交解析出的定位，这时拼不出一条照抄能用的（[0041](./0041-agent-facing-cli-affordances.md) 决策六「照抄的云端命令」）。前台才有的几样（逐步的进度、`--fail-fast`、使用方中断、网络故障时整个 job 重试）云端暂时没有，后台取消是之后要补的第一项。理由：前台云端执行是唯一由本机进程推进、执行在云端的组合，后端无从知道推进它的进程是否还在；不支持它，云端的推进器只有后端自己（[0034](./0034-detached-batch-reconciler.md)「推进器与触发源」）。

**为何不暴露正交**：技术上执行环境与存储确实正交（组合根内部/e2e 能任意拼，见上 store⊥worker 与下决策 B），但把四象限（subprocess/fargate × local/cloud）全摆给用户会**参数爆炸、增加理解负担**，且用户实际只需要「本地跑 / 云上跑」两种心智模型。故 CLI 只暴露 `--backend` 这一个选项，`cloud ⇒ Fargate 执行 + 云存储`绑定。

> **被拒方案护栏（防未来重复进坑）**：曾考虑让**执行环境 ⊥ 存储 backend 完全正交**、用户可任意组合（如 `subprocess + cloud`、`fargate + local` 都作为面向用户的 CLI 后端）。**否决**——参数爆炸 + 用户困惑，收益（灵活性）用户实际不需要。**内部矩阵仍正交**（组合根/e2e 可拼），只是 CLI 不把这层正交暴露成用户旋钮。若未来有人再提「为什么不让用户自由组合执行×存储」——答案在此：不是技术做不到，是用户体验刻意收窄。

**重议闸门**：出现前台云端执行的需要（逐步进度、中断）时，再议以 `submit` 加等待与取消的组合补上，而不是让本机进程推进云端的 run。

#### 决策 B：`subprocess + 注入云存储` 降为内部预演/测试手段（非使用方可选的组合）

`subprocess worker + 注入 S3 落点/DDB events`（旧称「subprocess+cloud」）**不再是面向用户的 CLI 后端**（决策 A 下 `--backend cloud` = Fargate），而是**内部预演/测试手段**——即 `tools/e2e_harness.py` 与开发验证用的路径：本地 subprocess worker 注入云存储落点，真跑验证上传链/events 链/S3 key 等，为 Fargate 忠实预演，不必等真容器。

**预演的价值论证仍完全成立**——「上传与安全点提前上传的能力提前在 subprocess 环境建好并验证、为 Fargate 铺路」（见 [0029](./0029-engine-artifacts-to-s3.md)/[0032](./0032-fargate-execution-environment.md)）；变的只是承载它的 `subprocess + 注入云存储` 的定位：从「命令行使用方可选的一个后端」改为「e2e_harness/开发预演手段」。

**承载机制 = `tools/e2e_harness.py` 自拼 worker env，不由 `compose.build_engines` 暴露形参**：`build_engines` 曾留一个 `artifact_s3=(bucket, prefix)` 形参做这件事，决策 A 落地后它**零生产/工具调用点**（云端后端恒走 `build_fargate_engines` 自算落点、本机后端恒不注入、e2e_harness 自己拼 `ARTIFACT_S3_*` 后 Popen），且其 docstring 反过来声称「跟 `--backend cloud` 走、由组合根注入」——与决策 A 相反的长期漂移源，故删。**护栏（防未来重复进坑）**：上面「内部矩阵仍正交（组合根/e2e 可拼）」不变——真要从组合根再拼这个组合时，重加形参是加法、不返工；但**别把它当「云端后端的注入点」复活**（那是 `build_fargate_engines` 的职责，两处都注入即双真源）。

#### 决策 C：执行配置走组合根注入（Fargate 配置只在后端一侧装配，region/profile 贯通到 worker）

Fargate 执行环境配置（cluster / task-def / subnet(s) / security-group(s) / assign-public-ip / events 表名 / container-name 等）**走组合根注入 `FargateEngine` 构造，且只在后端一侧装配**：云端后端只有 `submit`（决策 A），起 worker task 的只有推进器 Lambda，它的组合根读部署时由 IaC 注入的环境变量，为每个 run 构造 `FargateEngine`（IaC 注入哪些项、各项的来源见 [0033](./0033-iac-aws-backend-and-composition-wiring.md)「组合根接线（非 IaC）」节「Fargate 配置参数」条）。命令行一侧的组合根只装配 `SubprocessEngine`，命令行不带这批参数。与命令行一侧的 `--prefix`/`--region`/`--profile` 同为「组合根注入、非 adapter sniff env」模式，只是组合根不同（见下「cloud 配置来源 + 落点语义」条与注入红线）。**不走 adapter 内部读 env**：读 env 的是组合根，读到的值经构造参数交给 `FargateEngine`；adapter 内部读 env 正是本 ADR「禁止 ports module 内部 env-sniff」红线点名的反模式。（「注入、非 env-sniff」内核本就是本 ADR 注入红线 + [0024](./0024-worker-core-protocol.md)「DynamoDB 作 events-out 传输」节「run_id + scope_id 注入 worker」条的既有决策，`FargateEngine` 构造签名已兑现。）

**注（并非每项都来自环境变量，注入内核不受影响）**：task-def 经 `--worker-variant` 在提交侧解析成**显式 revision ARN** 写进 definition（`RunMeta.worker_task_defs`），推进器从 definition 读，运行时只用 revision、永不用 family（[0038](./0038-worker-image-delivery.md)）；container-name 由命名真源 `names.container_name(engine)` 算出、assign-public-ip 取推进器组合根的缺省值，两者同样经组合根注入 `FargateEngine` 构造。

**`--region`/`--profile` 必须真正贯通到 worker（不止 store 侧）——但 region 与 profile 是「正确的非对称」，不是机械对称**：worker 侧建 boto3/aws-sdk client（EventSink DDB / JobSource S3 / ArtifactUploader / Nova `Workflow` + bedrock-agentcore 的 `BrowserClient`）都靠 `AWS_REGION`/boto 默认凭证链（读 `AWS_PROFILE`）解析 region/凭证。store 侧经显式 `Session(profile_name=…, region_name=…)` 用上 `--region`/`--profile`；subprocess worker 若只靠 `env={**os.environ}` **裸继承**父进程 env，`--region us-west-2` 而 shell `AWS_REGION=us-east-1` 时 **store 与 worker 分叉**（core 落 west、worker 走 east），`--profile` 同理。Fargate 容器不继承本机 env，region 只能经注入拿到。

**决策（region 与 profile 分开处理，因两者的 worker 环境本质不同）**：

- **region — 组合根落实成具体字符串、两路（subprocess + FargateEngine）都注入，来源按组合根分**：命令行组合根的解析链 `--region` 显式 > `AWS_REGION` > `AWS_DEFAULT_REGION` > **`boto3.Session(profile_name=<解析 profile>).region_name`（profile config 兜底）**。（[0053](./0053-project-config-file.md) 决策 2 在 `AWS_DEFAULT_REGION` 与 profile config 之间加入项目配置文件的 `region` 一层；region 在注入前落实成具体字符串、两路都注入的决策不变。）**最后这一环是关键**：Nova worker 用的 bedrock-agentcore `BrowserClient` 在 `__init__` 里调 `validate_region(region)`，**要求显式合法 region 字符串、根本不查 boto 默认链/profile config**——若组合根只解析到 env（不回落 profile config）、profile-only 用户下 worker region=None 会直接 `InvalidRegionError` 崩（每个 run 必经 AgentCore 建连）。故组合根必须把「profile config 里的 region」在**注入前**解析成具体字符串（用 boto3 Session），使 store 与 worker 真正同区、AgentCore 拿到合法 region。解析出的 region 非 None 时写进 subprocess 的 env；仍可为 **None=真无 region（无 --region/env/profile-region）→ 不写入 → worker fail-loud（`NoRegionError`/`InvalidRegionError`），不硬编码 east**（对齐 store 的宽容边界）；profile config 这一级惰性导入 boto3 读取，机器上没有它时这一级按读不到处理，与真无 region 同样不写入。FargateEngine 的 region 由推进器的组合根取部署所在区域（IaC 注入，见 [0033](./0033-iac-aws-backend-and-composition-wiring.md)「组合根接线（非 IaC）」节「Fargate 配置参数」条）、写进 RunTask overrides，推进器自己的 store 句柄也用它，store 与 worker 因此同区；`validate_region` 要显式字符串对这一路同样成立。
- **profile — 仅 subprocess 注入，Fargate 绝不注入**：解析 `--profile` 显式 > `AWS_PROFILE` > 项目配置文件的 `profile`（[0053](./0053-project-config-file.md) 决策 2 加入；Fargate 不注入 profile 的非对称不变）。**subprocess worker 继承本机 `~/.aws`、profile 名合法** → 注入 `AWS_PROFILE` 让 `--profile` 真覆盖。**但 Fargate 容器没有 `~/.aws`、用 task role 凭证链**——注入一个容器内不存在的 profile 名会让 boto3 在 **client 创建期**直接抛 `ProfileNotFound`（真跑证实，非「无害忽略」），且 `ProfileNotFound` **盖过 task role 凭证链**（profile 优先级高于 `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`）→ worker 起不来。故 **FargateEngine 不接收、不注入 profile**——这不是遗漏，是 subprocess 与容器凭证环境本质不同的**正确非对称**：region 两路都要（容器也需显式 region），profile 只 subprocess 要（容器用 task role、profile 是本机概念）。
- **证据边界（绿≠对）：profile-only 端到端已真验 ✅**。上面 region 解析链的「profile config 回落」那一环（前面各级都没有取到时用 `boto3.Session(profile).region_name`）的单测只锁逻辑（`resolve_region` 用 fake Session），显式 region 的真跑也走不到这条；它是「AgentCore `validate_region` 不吃 profile config、回落失败即每个 run 崩」的关键机制，须真跑。**真验（profile-only run）**：`--profile default`（region=us-east-1 只在 profile config、非 --region/env）+ **env `AWS_REGION`/`AWS_DEFAULT_REGION` 均 unset** + 不给 `--region`，两引擎 ×（确定性+AI）**全 passed、零 `InvalidRegionError`/`NoRegionError`**——证明 region 真从 profile config 经 `boto3.Session` 解析出、store 与 worker 同区、**Nova AgentCore `validate_region` 收到注入的合法 region 字符串没崩**（Nova 一侧真起了 AgentCore 会话并执行了 AI act）。mock 之外的真实行为（真 boto3 读真 `~/.aws/config` + 真 worker 消费注入的 region）已验，边界闭合。

- **worker 侧「Nova region 去硬编码」（配合上面 region 落实）**：Nova worker 曾用 `REGION = os.environ.get("AWS_REGION", "us-east-1")` 的**硬编码 `us-east-1` 兜底**——会在 profile-only 时抢在 profile config 前跑错区（与 store 不一致）。改为 `os.environ.get("AWS_REGION")`（可为 None）：组合根已把 profile-region 落实进 `AWS_REGION` 注入，故正常路径 worker 拿到具体 region；真无 region 时 None→fail-loud（`NoRegionError`，或 AgentCore 那条路径的 `InvalidRegionError`——**AgentCore `validate_region` 不吃 profile config、要求显式 region 字符串**，这正是组合根须在注入前落实 region 的原因）。**代价**：裸跑（无 env 无 profile region）不再兜 east、fail-loud——对齐 store，别静默跑错区。

**装配两个后端都下沉 compose（可复用）**：`build_local_stores` + `build_cloud_stores` 都放 `compose.py`——组合根装配是任何前端（cli / 未来 WebUI）都要的逻辑，收在 compose 让两个后端都能被复用（cli 只是第一个调用者，WebUI 直接复用同两个函数、不经 cli）。这兑现「compose = 可复用组合根」的定位。
- **`build_local_stores(*, report_dir, detached=False, lock_holder=None) -> (run_store, result_store, report_store, make_artifacts)`**：new 三个 `Local*Store(root)`（`lock_holder` 是生命期锁的持有者，原样交给 run 存储：只有推进这个 run 的进程——前台 `run` 与本机后台推进进程——传 `compose.process_lock_holder()`，不传的存储不能建 run，[0030](./0030-realtime-persistence-seam.md) 决定四；`detached` 与下面 cloud 相同：只有 `submit` 这一路传 `True`（本机由 `submit` 启动的后台推进进程建 run，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策三），`run_state.json` 带后台执行标记；标记只作描述、不参与任何判断（[0034](./0034-detached-batch-reconciler.md) 端到端 cloud 第 1b 步），进 `list-runs --json` 的 `detached`（[0041](./0041-agent-facing-cli-affordances.md) 决策七）），返回三 store + `make_artifacts` 工厂函数（见下第四返回值说明）。
- **`build_cloud_stores(*, table, bucket, prefix, region=None, profile=None, detached=False, ddb_table=None, s3=None) -> (run_store, result_store, report_store)`**，另有一项入参表明要不要给 run 存储接上 jobs 对象的存取（下「jobs 对象的存取」条）：`detached` 同上：只有 `submit` 传 `True`，`create_run` 写的 STATE 带后台执行标记，只作描述（[0034](./0034-detached-batch-reconciler.md) 端到端 cloud 第 1b 步）。`import boto3` 惰性收在函数体内（原设「cli 主依赖不含 boto3，走 `cli[aws]→core[aws]` extra」——**已被 [0037](./0037-distribution-and-packaging.md) 决策 2c 反转**：CLI 发行包 `gherkai` 硬依赖 `gherkai-runtime[aws]`、裸装即可 `--backend cloud`，库层 `gherkai-core[aws]`/`gherkai-runtime[aws]` extra 只留给库消费者；**「local 路径不硬依赖 boto3」这条不变量仍成立**——靠惰性导入，与安装期装没装 boto3 正交）。造 boto3 句柄抽成可 patch 的小钩子；**句柄亦可注入**（`ddb_table`/`s3`，未给则走钩子）——推进器 Lambda 组合根据此复用它已为 engine / events 表建的那批句柄，不必重造本函数的装配（重造那份里 prefix 规范化与 jobs 对象存取的装配会各自漂）。只返回三 store：云端 run 的落点由 `compose.cloud_artifact_locations` 给出（见下「artifacts 落点指针按 backend 分支组装」条）。
- **两种 boto3 句柄别混**（静默出错高危）：`DynamoDBRunStore` 吃 `resource.Table`（内部 `self._table.put_item`/`.meta.client`），S3 一侧的三处（ResultStore、ReportStore 与 jobs 对象的存取）**共享一个** `client`；events 表的 `DdbEventLog` 吃低层 DynamoDB `client` 加表名，不吃 Table 资源、也不借 Table 资源的 `.meta.client`（两者都把查询返回的条目转成语言里的值，读端要原始形态，[0024](./0024-worker-core-protocol.md)「DynamoDB 作 events-out 传输」节「条目形态」条）。喂错句柄类型运行时才 AttributeError、moto/cli 都测不到。
- **jobs 对象的存取按命令装配**：云端的 run 存储把提交记录的 jobs 整份放在产物桶里，读写它经另接的存取，由 `build_cloud_stores` 的那一项入参决定接不接；建 run 与读整份运行定义的命令（含 `explain`）给、只读头的命令可以不给，各命令归哪一侧、漏给时怎样报错与理由见 [0030](./0030-realtime-persistence-seam.md) 决定六「云端提交记录」条的「装配」一项。
- **测试注入锚 = `compose.build_local_stores`（或其内部构造钩子），cloud 同理 patch `compose` 的 boto3 钩子**：cli 侧据此验写序 / --no-report 不构造 / running→final，且**只验接线层**（backend 选对了、构造了正确 adapter + 参数对 + 各命令给没给 jobs 对象的存取），不引 moto——adapter 行为已由 core 包 moto 全覆盖，cli 再测是重复且破窄腰。
- **trade-off**：把 local 装配从 `__main__` 迁进 `compose` 要改现有 3 个 `monkeypatch m.Local*` 测试的注入点——换来 compose 两后端对称可复用（WebUI 两路都能直接复用），值得。

**cloud 配置来源 + 落点语义**：
- 表/桶经参数注入：名字由组合根按 `--prefix` 推出、交给 adapter（`--prefix` 的取值来源见 [0053](./0053-project-config-file.md) 决策 2；没有给表或桶单独起名的参数，[0033](./0033-iac-aws-backend-and-composition-wiring.md)「命名」节）；adapter 假定表/桶已存在（建表建桶归 IaC）。
- **Fargate 执行配置**：只在后端一侧装配，见上决策 C。**接线点在 `compose.build_fargate_engines`**（对称只产 SubprocessEngine 的 `build_engines`）：推进器为每个 run 把 run_id 连同这批 task 配置一起传进 `FargateEngine()`（run_id 是拼 events 表 PK 所需，对称 artifact 落点注入）。这批参数的具体形状（哪些必填、默认值）以 code 为准，不在此焊死以免漂移。adapter 假定 cluster/task-def/events 表已存在（建表建 task-def 归 IaC）。
- **`--region`/`--profile` 可选**：都传给 `boto3.session.Session(profile_name=..., region_name=...)`（都为 None = 默认行为，不显式介入）。**凭证仍不硬编码**——profile/region 是运维配置（选哪个 AWS 账户/区域），不是把 access key 写进代码，不违背「组合根不持 IAM 知识」。两者的解析链与真无 region 时的 fail-loud 见上「`--region`/`--profile` 必须真正贯通到 worker」条。
- **单 S3 桶 + `--report-dir` 复用为 key 前缀**：Result(`jobs/`)、Report(`index.html`) 两者在报告前缀下 key 天然不撞；提交记录的 jobs 对象也在这个桶里，放在专放运行定义的 `definitions/` 前缀之下，不随 `--report-dir` 变化（[0030](./0030-realtime-persistence-seam.md) 决定六）；共用一个桶最简；不新增 `--s3-prefix`——local 的 `<report-dir>/<run_id>/…` 与 cloud 的 `s3://bucket/<report-dir>/<run_id>/…` 布局工整对应。**分隔符规范化**：`--report-dir` 默认 `reports`（无尾 `/`），组合根在传给 S3 adapter 前补 `/`（非空且不以 `/` 结尾则补），否则 `S3*Store` 拼 `f"{prefix}{run_id}"` 会静默生成粘连 key `reports<run_id>/…`。真需分桶（report 公开 serve vs result 私有的生命周期策略）再拆，加法不返工。

**artifacts 落点指针按 backend 分支组装、全 URI 化（不硬编码本地路径「说谎」）**：`--json` 的 `artifacts` dict（`report_index`/`run_meta`/`run_state`/`jobs_dir`）指向这些数据的落点，cloud 下它们落 DDB/S3、没有本地路径——故按 backend 分支组装（已实装，落点算式收在 `compose.local_artifact_locations`/`cloud_artifact_locations` 单点）：
- local：四项均 `file://` 完整路径（从裸路径升级为 URI，与 cloud 写法一致、更工整）。
- cloud（由 `status --json` 给出，云端后端只有 `submit`，决策 A）：`report_index`/`jobs_dir` = `s3://…`；`run_meta`/`run_state` = 自造 `ddb://<table>/<run_id>#META|#STATE` 诊断指针（与 s3:// 写法相同、纯展示、不被任何代码解析）；`run_meta` 只指向提交记录的头，jobs 部分在产物桶里、不在这个指针之内（[0030](./0030-realtime-persistence-seam.md) 决定六「云端提交记录」条）。
- `build_local_stores` 的第四返回值是 **`make_artifacts(run_id, report_index) -> dict` 工厂函数**（非现成 descriptor）——须在 finalize 拿到 `run_id` 与 `report_index` 后才能组装（`report_index` 可能因 write 失败被隔离而为 None，此时省略 `report_index` 键）；由它返回（它组装本机后端的 `file://` 落点；`build_cloud_stores` 没有这一项，云端由 `status` 经 `compose.cloud_artifact_locations` 组装），`_cmd_run` 调它填 artifacts——**不给 Store port 加 `describe_artifacts`**（凭空扩接口面、6 个 adapter 全要实现，过度设计）。
- `finalize()` 给出的报告位置为 None（`ReportStore.write` 失败被 `RunPersistence` 隔离，[0030](./0030-realtime-persistence-seam.md) 决定三）时 `report_index` 键不放裸 `'None'`——省略该键。（曾设 `_report_error` 字段留 traceback 供 cli 可选打 stderr，但 cli 从不消费、已删该悬空字段——写失败被静默隔离；报告由谁、从什么生成见 [0027](./0027-runreport-aggregation-index.md)「ReportStore 接口：整 run 一次写」节。）

## 工程布局：core / runtime / cli / deploy_aws / engines 平级对标

**本树的包级布局是当前实装真值**；各包的模块叶子名单只在该包 `DEVELOPMENT.md` 维护（与下面 engines 两行同一做法），树里列出的模块是说明分层所需的主干、不是全集。

**三个目录 = 三个发行包 = 三名分离**（[0037](./0037-distribution-and-packaging.md) 决策 2）：`core/`=发行名 `gherkai-core`=import 名 `gherkai_core`；`runtime/`=`gherkai-runtime`=`gherkai_runtime`；`cli/`=`gherkai`（命令同名 `gherkai`）=`gherkai_cli`。三者是根 uv workspace 的成员，各自带 `pyproject.toml`（发行元数据 + 从 git tag 派生的 dynamic version）+ `README.md`/`LICENSE`/`tests/`；**lock 只有根一份**。`engines/novaact`（`gherkai-worker-novaact`）与 `deploy_aws`（`gherkai-deploy-aws`）同为根 workspace 成员、同守三名分离，完整清单见 [0037](./0037-distribution-and-packaging.md) 决策 2a。

```
./
├── pyproject.toml       ← uv workspace 根（虚拟根、不发行）：成员 = core/runtime/cli/engines/novaact/deploy_aws（engines/midscene 是 npm 包、不在 workspace），dev 依赖与 pytest 配置在此（0037）
├── uv.lock              ← 五成员共用的单一 lock（成员各自的 lock 已删）
├── core/                ← 发行包 gherkai-core：窄腰，纯编排，零引擎依赖
│   └── gherkai_core/    ← import 名（模块文件名不变，0037 决策 2）
│       ├── model.py · parse.py · scope.py · schedule.py · project.py · reconcile.py · persist.py · wire.py · serialize.py · ports.py · errors.py——叶子名单见 `core/DEVELOPMENT.md`
│       │     （wire.py=worker 协议单向序列化；serialize.py=领域模型双向持久化的单一真理源，二者分工不同）
│       │     （project.py=events→RunState/JobResult 的纯归约投影 · reconcile.py=无状态推进 tick（含 EventLog/Launcher 两 port）· persist.py=实时写编排 RunPersistence；见 0030/0034）
│       └── adapters/    ← 按 port 分（清单见上「adapters 按 port 分子目录」）：subprocess_engine.py（单 adapter 参数化，非 midscene.py/novaact.py 两文件）· fargate_engine.py · cloud_launcher.py · event_log/ · run_store/ · result_store/ · report_store/ · _boto.py · _atomic.py
├── runtime/             ← 发行包 gherkai-runtime：产品本体 = 组合根共享层（见下「演进」节；cli/Lambda/WebUI 的共同地基。原 `gherkai/`，0037 改名让位给 CLI 发行名）
│   └── gherkai_runtime/{compose.py（组合根/引擎注册表 + `resolve_cloud_target` 云目标解析）· deadline.py（运行期限的算式与建 run 用到的各个时刻，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策二）· detached.py（local 无状态批量运行宿主）· handoff.py（`submit` 与它启动的两种后台进程之间的交接协议，0035 决策 3）· names.py（资源命名真源）· settle.py（run 处置的判定与动作，`status --wait`、`settle-runs` 与云端的后端到期结束三方共用，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八）· tunnel.py（`--expose-local` 隧道 provider，0035）· tunnel_host.py（隧道宿主编排与云端隧道守护进程的主体，0035）· devicefarm.py（部署与诊断用的 Device Farm 客户端：项目找回与核对、未结束会话列举，0051）· app_upload.py（安装包上传到 S3 应用前缀，0051）· textui.py（cli 与 deploy provider 共用的人读表格、树与语义颜色，0047）}——叶子名单见 `runtime/DEVELOPMENT.md`
├── cli/                 ← 发行包 gherkai：纯皮 argparse + 渲染 + 项目配置文件读取（[0053](./0053-project-config-file.md)）+ deploy provider 分派 + 包内 skill 安装（workspace 成员；对兄弟包的依赖在 build 时渲染成 `==` 同版本 pin，[0037](./0037-distribution-and-packaging.md) 决策 2）
│   └── gherkai_cli/{__main__.py（argparse 皮）· deploy.py（`gherkai deploy`/`destroy` 的皮：provider 发现 + flag 贴接 + 分派，不含 IaC 知识，[0037](./0037-distribution-and-packaging.md) 决策 6）· render.py（事件/RunResult/RunState 渲染）· skill_install.py（`gherkai skill install`：整目录收敛把包内 skill 源文件装进使用方项目 / 用户级 agent 目录）· skills/gherkai/（随 wheel 发行的 agent skill 源文件：SKILL.md + references/，[0043](./0043-agent-skill-for-driving-gherkai.md)）}——叶子名单见 `cli/DEVELOPMENT.md`
├── deploy_aws/          ← 发行包 gherkai-deploy-aws：AWS provider（**import 名 `gherkai_deploy_aws/`**：`stack.py`/`app.py`=CDK · `names.py` · `cli.py`=Provider · `lambdas/{reconciler,exit_observer}.py` 作 Lambda asset 原料 · `workers.py`/`container.py`=worker 镜像族与容器引擎口，[0038](./0038-worker-image-delivery.md)），经 entry point group `gherkai.deploy` 被 cli 皮发现（[0037](./0037-distribution-and-packaging.md) 决策 6）
└── engines/             ← 两个可插拔引擎，与 core 平级对标
    ├── midscene/        ← npm 包 @gherkai/worker-midscene（ESM，0037 决策 3）        worker：engines/midscene/src/worker/run-scope.mts
    │   ├── src/bin.mts（入口：进程内注册 tsx 与 resolve hook）· src/index.mts（使用方 step 文件的 import 面）· src/resolve-hook.mts（裸 specifier `@gherkai/worker-midscene` 的解析 hook，[0037](./0037-distribution-and-packaging.md) 决策 4）· src/worker/（薄 worker：入口 `run-scope.mts`；`evidence.mts`=step 级机读证据抽取/落盘，供 `gherkai explain` 消费，见 [0042](./0042-step-evidence-and-explain.md)）· src/lib/（引擎内共享；其中 `error-text.mts`=失败原因压成一行有界文本，与 Nova 侧 `run_scope._error_text` 对称，见 [0042](./0042-step-evidence-and-explain.md)）· src/device/（设备目标的设备模块：Device Farm 会话、Appium 建连与驱动适配器、界面接缝的设备实现，划分见 [0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 3）——叶子名单见 `engines/midscene/DEVELOPMENT.md`
    │   └── （node_modules / dist / spikes 随迁；tsconfig 入库）
    └── novaact/         ← 发行包 gherkai-worker-novaact（0037 决策 3）              worker：engines/novaact/gherkai_worker_novaact/run_scope.py
        ├── gherkai_worker_novaact/（薄 worker：入口 `run_scope.py`；`evidence.py`（与 midscene 侧对称，[0042](./0042-step-evidence-and-explain.md)）。确定性注册表已拆出：deterministic.py=注册表+匹配、deterministic_steps.py=内建导航条目（注册表里唯一的内建条目，0020 第 3 条；产品不内置有措辞的 step，0020 第 2 条）、user_steps.py=加载使用方 steps/ 目录，两引擎对称，见 0022/0036/0037；仅 ai_steps 的进一步拆分仍是留口子）——叶子名单见 `engines/novaact/DEVELOPMENT.md`
        └── gherkai_worker_novaact/lib/（引擎内共享）· tests/（无独立 venv：随 CLI 的 [local] extra 装进根 .venv）
```

- **`engines/{midscene,novaact}` 提升为与 `core/` 平级**（不再各藏一个 `worker/` 子目录）：引擎子工程必须连同其依赖环境（`node_modules`+`agentcore-sigv4.mts` / `workflow_setup.py`，当时还有 novaact 自带的 `.venv`；[0037](./0037-distribution-and-packaging.md) 决策 2 起 novaact 并入根 workspace、改用根目录的单一 `.venv`，见上树 novaact 行）整体存在，故**整体**移到 `engines/` 下，既对称又不把代码与依赖环境拆开。
- **目录名用 `engine` 而非 `worker`**：对齐 CONTEXT 「引擎」与 `Engine` port；worker 是运行时角色（被 spawn 的进程），engine 是领域概念——`engines/midscene/` 内**含**一个 worker 入口。
- **窄腰目录名 `core`、不叫 `lib`**：`lib` 已被各引擎子级占用（`engines/midscene/src/lib/`、`engines/novaact/gherkai_worker_novaact/lib/` 放引擎内共享模块），复用会混淆。散文里称「核心库 / core 包」无妨（它确是 cli/未来 WebUI 依赖的可导入库），但**目录**是 `core`（import 名另按三名分离取 `gherkai_core`，见 [0037](./0037-distribution-and-packaging.md) 决策 2）。

### 演进：组合根共享层抽为平级产品本体包 `gherkai/`（v1.2 后布局重构）

> **命名注**：本节沿用抽包当时的名字（产品本体包 `gherkai/`、皮 `cli/`）。后随 [0037](./0037-distribution-and-packaging.md) 的发行重组，产品本体目录改名 `runtime/`+import 名 `gherkai_runtime`、皮的包目录改名 `gherkai_cli`（模块文件名一律不变）——下文出现的 `gherkai/xxx.py` / `cli/xxx.py` 按此换算，上「工程布局」树是当前真值。

初版把 `compose.py`（组合根/引擎注册表）放在 `cli/` 包内、以「WebUI 复用 cli.compose」的方式共享——**该安置已被三个非-CLI 消费者的真实代价证伪**：① `lambdas/reconciler.py` 直接 `from cli import compose`，Lambda zip 被迫打包整个 cli 包（含它永远不用的 argparse/render）；② `iac_aws_backend/names.py` 因「CDK 独立工程、不能 import cli」被迫**复刻**命名函数（双写 + ADR 0033 护栏测试防漂移的持续成本）；③ lambda handler 的测试因 `lambdas/` 无依赖闭包而寄居 `cli/tests/`。按本 ADR 自己的 rule-of-three：消费者已 3 个、WebUI 是可预见的第 4 个——到线。

**解法 = 抽平级工程 `gherkai/`（产品本体包，与产品/CLI 同名）**：`compose.py`（引擎注册表/装配）+ `detached.py`（local 无状态批量运行宿主）+ `names.py`（资源命名纯函数，从 compose 拆出、零依赖——供 iac 轻依赖消复刻）移入；`cli/` 退成纯皮（argparse + render）。此后新增的产品本体知识按同一归属直接落在此层——`tunnel.py`（`--expose-local` 的隧道 provider，[0035](./0035-local-app-testing-via-tunnel.md)）即例：隧道生命周期是产品的事、不是 CLI 皮的事。分层语义随之更诚实：**`gherkai/` 知道产品的一切（引擎、云资源、run 生命周期），cli/Lambda/WebUI 只是它的入口皮**。依赖方向：`皮 → gherkai → core`（窄腰红线不动——引擎知识仍不进 core，只是从「寄居 cli」升为「产品本体」）。**命名护栏**：不叫 `composer`（PHP 生态撞名）、不叫 `engine_worker`（与 0024 的 worker 术语撞车且语义反——本层是 worker 的装配者非 worker 本身；且层内一半内容与 engine 无关）。

**归属清算（同一判据的第二轮应用）**：初版抽包只搬了 `compose`/`detached`/`names`，隧道编排与云目标解析仍住 cli 皮内——按上面判据是错位（未来 WebUI/Lambda 两张皮得各复刻一遍，正是抽包时被三个非-CLI 消费者证伪的那个安置模式）。已按同一判据归位：

- **云目标解析** → `compose.resolve_cloud_target(...) -> CloudTarget`（吃入口皮给出的 prefix、region、profile 的选项值与配置文件值，吐由前缀推出的表、桶、cluster 与三 Lambda 名，以及 region/profile）；`compose` 的 `_BASE_*` 私有别名（抽 `names.py` 时为「保既有引用不动」留的兼容残留，却被皮当公共面消费）一并删掉，命名真源只余 `gherkai_runtime.names.BASE_*` 一处。
- **隧道宿主编排** → 新 `tunnel_host.py`：起隧道 + 映射 definition + 隧道模式的额外请求头（[0035](./0035-local-app-testing-via-tunnel.md) 决策 4），以及云端隧道守护进程的主体 `hold_tunnel_for_cloud_run`：起隧道、回报、等 run 的标识、轮询到终态或到点时刻、关闭会话（守护进程何时退出见 0035 决策 3「云端 `submit`」一条）。**命名同上护栏**：叫 host（宿主，取自 0035 决策 3 的表头术语），不叫 worker——0024 的 worker 专指被 spawn 跑 scope 的引擎进程。
- **云错误归类** → `compose.is_botocore_error`。
- **反向也校准**：`render_run_state`（`status` 的 RunState 人读渲染）从 `gherkai/detached.py` 移回 `cli/render.py`——**渲染是皮的事**；这条判据两个方向都得用，否则「下沉」会退化成「往 gherkai 里倒东西」。

此后新增的同类知识直接按同一判据落位：**交接协议**在 `handoff.py`——`submit` 与它启动的两种后台进程（本机后台推进进程、云端隧道守护进程）之间的消息、编解码与原始描述符的读写，含判断对端还在不在的那条判据（0035 决策 3）。消息的形态与对端判据属于 run 的提交流程，不属于哪一张皮：别的入口启动同样的后台进程时用的是同一份协议；它只依赖标准库与 core，不知道 argparse。**run 处置**在 `settle.py`：一次处置的判定与动作（各步的次序与 `reason` 的取法，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八）只有这一处，`status --wait` 与 `settle-runs` 两个入口和云端的后端到期结束（推进 Lambda 在运行期限加 300 秒那一次定时触发里做，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策九第 1 条）都调它，Lambda 这张皮只保留后端各入口共用的闸、等待与清扫，不另写一份判定；它把 run 记录、判定明细与报告三个存储和锁的试拿（云端没有锁可试拿）装配在一起，属于 run 的生命周期，CLI 皮只保留逐个调用的循环、输出与退出码：处理哪些 run、按什么次序、每一个怎样判定在 `settle.py`，不给 run 标识时逐个处置与逐个清理暂存目录的循环在皮里，每一项之后看一次中断的标志（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八「中断」）。被拒：把循环放进 `settle.py`、由皮把对中断的处置作为参数交进去——循环被中断或读写失败打断时不会正常返回，已处理的部分要靠皮事先传进去的容器带出，信号的处置与部分输出这两件皮的事由此渗进这个模块，而循环本身只有「已不在的略过、读写失败即停」两条。

结果：**可复用的产品知识**（云资源定位/隧道生命周期/交接协议/云错误归类/run 处置）全在 gherkai，cli 皮保留 argparse 声明 + 打印/渲染 + 退出码映射，以及**装配编排的调用序**（解析 → 调 compose/detached 各 build → 注入 core——每张皮都要自己走一遍这个序，序本身不是可下沉的共享物；隐藏子命令同理，argparse 入口必须在皮里、下沉的是主体：`_tunnel_watch` 只读输入、调 `tunnel_host.hold_tunnel_for_cloud_run`；`_reconcile` 的步骤 `_advance_submitted` 本身就是建 run 的调用序（取时刻、起隧道、生成 definition、建 run、装配、回报、推进），留在皮里，它调用的各块在 gherkai。启动这两种后台进程的 `Popen` 也在皮里：被启动的模块名 `gherkai_cli` 是皮自己的知识）。

## 版本切分（按完成线，非时间；版本号用 SemVer）

> 版本号语义：`0.x` = 内部验证、API 不稳；`1.0.0` = 团队日常可用的第一个稳定承诺；云端化是**非破坏增量**（加 adapter、核心 API 不动），故为 minor bump `1.1.0` 而非 major——这本身印证了「留口子」设计对。

- **spike — ✅ 已完成**：技术链路全通，由 `spike-validated` tag 封存。
- **v0.1.0（核心假设验证）— ✅ 方向已证，正式验收顺延 v1.0.0（见下决定）**：糙、小范围、本地执行。
  - **核心假设（可证伪）**：QA **只写 `.feature`、零 step 代码**，靠通用 step（`When {自然语言} → aiAct`）即可跑通用例。
  - **原验收标准**：≥3 个**真实业务用例**（含不同动作类型）全部 QA 零 step 代码跑通；每处破例写代码记为反证；破例过多 → 假设不成立。
  - **实际达成**：用**探针用例**（wikipedia / example.com，见 CONTEXT「探针用例」）覆盖了单步/多步复合/开放动作/AI 布尔·否定·取数·取串断言/主观判定/tag 路由，**全程 QA 零代码**，两个引擎都跑通——可行性**方向已证**。
  - **决定（边界，务必读）**：**v0.1.0 判「方向已证」，不补真实用例即进 v1.0.0**。理由——① 团队当前**拿不到真实业务用例**（站点登录态等不可得），强等是空等；② 没有真实用例 → 破例无从触发 → **「破例清单」这条验收无法在 v0.x 执行**。故把「真实业务用例验收 + 破例记录」**顺延并入 v1.0.0**：待有真实用例时在 v1.0 里跑出破例、据以校验「QA 零代码」承诺。**已知风险**：v1.0 架构基于「探针用例都很顺」的乐观假设设计，真实用例的破例（登录 / HITL / 动态内容 flaky）可能反过来要求调整 v1.0 架构——接受此返工风险，因前置条件（真实用例）确实不具备。
  - **报告**：v0.x 原目标含「报告能看」，当时**决定先「散着」**（手动查目录够用），归集形态待要求清晰再定。**v1.0 已落地为 RunReport 归集索引**（[0027](./0027-runreport-aggregation-index.md)）：不重渲染原生产物、只归集成统一清单 + 导航入口——回答了「先散着」时悬而未决的形态问题（索引而非融合）。
- **v1.0.0（团队 QA 日常可用）— ✅ 完成（架构与实现均已落地，本 ADR + 0022/0023）**：跑批入口（CLI 阻塞跑一批）、scope 调度、抖动治理（投票）落地；本地执行。**唯一未结项 = 承接 v0.x 顺延的「真实业务用例验收 + 破例清单」**——前置条件（可得的真实业务用例）仍不具备，见上 v0.1.0「决定（边界）」条及其已知返工风险；同顺延项里的 RunReport 归集已落地（[0027](./0027-runreport-aggregation-index.md)）。（「多用例组织」中的按 tag / scenario 选子集已由 [0041](./0041-agent-facing-cli-affordances.md) 决策一落地，见下「现在做 / 现在不做」节。）
- **v1.1.0（云端执行）— ✅ 完成**：CLI 提交 → Fargate 跑 → 轮询收集，**job = scope** 粒度（上云时坐实，见 [0017](./0017-cloud-execution-fargate-over-runtime.md)）；外置状态存储（DDB，主要服务 `RunStore`）+ 无状态核心。**存储后端 / 执行引擎替换=加 adapter+换注入、核心不动**（已证）；**但无状态提交-收集是驱动模型演进、核心要动**（[0034](./0034-detached-batch-reconciler.md) 纠正，见上「这样上云…」处的 ⚠️ 分层注）。**决策 A：`--backend cloud` = 存储上云 + Fargate 执行绑定**（单一选项、不暴露 subprocess×cloud 等正交的使用方可选组合，见上「cli `--backend {local,cloud}`」节）。**已落地**（清单以各权威 ADR 为准）：实时写存储接缝 + 云端 store adapter（[0030](./0030-realtime-persistence-seam.md) 决定六）+ job 生命周期态/severity（[0031](./0031-job-lifecycle-states-and-severity.md)）+ `FargateEngine` 执行 adapter 与 Fargate 特有韧性校准（[0024](./0024-worker-core-protocol.md)/[0032](./0032-fargate-execution-environment.md)，4 次真跑标定）+ 组合根接线与 CDK 工程（v1.1 时为顶层独立工程 `iac_aws_backend/`，[0037](./0037-distribution-and-packaging.md) 后收编进发行包 `gherkai-deploy-aws`=`deploy_aws/`；[0033](./0033-iac-aws-backend-and-composition-wiring.md)，真部署真跑）——坐实了「换 adapter 核心不动」，真跑通 local↔cloud 端到端。曾是唯一剩项的**无状态批量运行（CLI submit → 事件驱动推进 → 轮询收集，job = scope 粒度）已作为 v1.2 完成、真部署真跑通**（见下 v1.2.0 行 + [0034](./0034-detached-batch-reconciler.md)）。
- **v1.2.0（无状态批量运行）— ✅ 完成**：**「CLI 提交完就走、异步收集」**（`submit`、`status [--wait]` 与同步 `run` 各自做什么见 [0034](./0034-detached-batch-reconciler.md)「命令形态」）——CQRS + 无状态事件驱动 reconciler。**驱动模型演进、非只换 adapter**（见上「这样上云…」处 ⚠️ 分层注的 (b)）：抽纯 `project`/`plan_next`（core，local/cloud 共用）+ `reconcile.tick`（幂等、多触发源、CAS/HWM 条件写）。local=后台推进进程（`setsid` 脱离）+ SQLite events sink；cloud=三 Lambda 事件驱动链（kicker 冷启动 / reconciler 主推进 / 退出观察者）+ DDB Stream + EventBridge（[0033](./0033-iac-aws-backend-and-composition-wiring.md) IaC 扩展）。**真部署真跑通**（真实 AWS 账户 us-east-1：local+cloud 两路 submit→推进→passed）。演进 0016/0024/0026/0031（Partially-superseded-by 0034）+ 0030（重议条落地）。
- **v1.3.0（本地应用测试 + 能力可发现）— ✅ 完成**：`--expose-local` 经隧道把开发机上的被测应用暴露给云端浏览器（[0035](./0035-local-app-testing-via-tunnel.md)：URL 映射在组合根做，worker 与隧道的边界见其「边界与不变量」；新增 `runtime/gherkai_runtime/tunnel.py`+`tunnel_host.py` + `RunMeta.extra_http_headers` 搬运 context 级请求头）；确定性能力暴露（[0036](./0036-deterministic-capability-discovery.md)：注册即暴露——`@deterministic` 的 description/example 必填，worker 两个非 job 入口 `--capabilities`（自述，清单住 `deterministic_steps` 键）/`--match-steps`，CLI `list-deterministic --engine` + `plan` 的派发标注与冲突预检；匹配语义仍 100% 在 worker，不复刻进 core/CLI）。
- **v1.4.0（阅读理解层 + agent skill + 分发与打包）— ✅ 完成**：完成线三项齐备——`docs/internals/` 给人的阅读理解层（已建，篇目与主题归属见该目录索引；层定位与判据见 CLAUDE.md 文档纪律 internals 条）；agent skill（工具中立的一份 `SKILL.md` + references，随 CLI wheel 发行、`gherkai skill install` 装进使用方项目——[0043](./0043-agent-skill-for-driving-gherkai.md)）；分发与打包（PyPI 多包 uv workspace，git tag 唯一版本真源 + `==` 同版本 pin、worker 定位链取代 `repo_root()`、`steps/` 定制面、GHCR 基础镜像 + 使用方定制镜像（交付机制见 [0038](./0038-worker-image-delivery.md)）、`gherkai deploy`——[0037](./0037-distribution-and-packaging.md)，PyPI 首发即 1.4.0、已随该 tag 全链发行）。
- **v2.0.0（规模化）— ⬜ 留口子不实现**：WebUI 前端（直接调核心）。

## G1/G2 解析前置（声明语法已定，调度实现已落地）

G1/G2 是 v1.0 核心库 `.feature` 解析的前置——其声明语法**现已定（ADR 0019）**：

- **G1 — session scope 声明**：✅ `@scope:<name>` tag（相同值同 scope、串行共享会话；不同值并行；未标各自独立）。tag 两个引擎可读已验证。
- **G2 — 引擎选择**：✅ `@engine:<x>` tag 选引擎（scope 级属性、容错缺省、冲突报错）；v1.0 只选引擎不交叉。两个引擎路由已验证。
- 声明语法（[0019](./0019-feature-tags-scope-and-engine.md)）与**调度实现**（scope 串/并行、会话共享、冲突校验）均已落地：scope 分组 + engine/target/timeout 冲突校验见 [0025](./0025-plan-module-feature-to-jobs.md)（多值直接 `FeatureContractError`；测试目标 `@device`/`@app` 的规则见 [0048](./0048-test-targets-device-and-ui-kind.md) 决策 2），job 间并发/失败隔离/超时兜底见 [0026](./0026-schedule-module.md)；scope 内串行由 worker 消化。

## 现在做 / 现在不做

- **现在做（v1.0）**：核心库 `core/` 可被调用（逻辑不焊死在 CLI main 里）；钉死上面数据模型；定义 ports 接口（`Engine`/`RunStore`/`ResultStore`/`ReportStore`）+ 组合根注入；核心自解析 Gherkin + 薄 worker（[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)）。模块设计：worker↔core 协议见 [0024](./0024-worker-core-protocol.md)；plan 模块见 [0025](./0025-plan-module-feature-to-jobs.md)；schedule 模块见 [0026](./0026-schedule-module.md)。
  - **ports 落地状态**：四个 port 的 local adapter 均已建（详见上「留口子：核心注入接口（ports）」节）。**两个引擎 worker 均已落地**（落点见上「工程布局」树），两个引擎对称、同讲 0024 协议。
- **现在不做**：无状态机制 / WebUI ——接口已留好，等云端真需要时填 adapter + 组合根换注入。**避免为想象中的云端预先盖机器。**（**已越过**：云端 store/执行 adapter + 组合根接线 + IaC 在 v1.1 填齐、**无状态批量运行机制 v1.2 已实装真跑通**——清单见上「版本切分」的 v1.1.0/v1.2.0 行；但无状态批量运行**不止「填 adapter」**、是驱动模型演进，故当初「等填 adapter」的乐观预期对它不成立，见上「这样上云…」处的 ⚠️ 分层注。）
- **G1/G2**：声明语法（[0019](./0019-feature-tags-scope-and-engine.md)）与调度实现（[0025](./0025-plan-module-feature-to-jobs.md)/[0026](./0026-schedule-module.md)）均已落地——分工枚举见上「G1/G2 解析前置」节。
- **多用例组织**：跑批入口（CLI 按路径跑一批）已落地；**按 tag / scenario 选子集已落地**——`--scope`/`--tags`/`--scenario` 三个可重复 flag 在 run/plan/submit 写法相同，谓词由皮组装、core `plan(features, config, select=…)` 在「scope 分组与 engine/target/timeout 解析之后、Job 组装之前」施加（不变量：筛选只减少「跑哪几条」，见 [0041](./0041-agent-facing-cli-affordances.md) 决策一）。旧的 cucumber `--tags` 选子集约定随 BDD runner 一并退役（见 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)）。**当初把它整体推给核心库的理由已被兑现**：选子集依赖核心库的调度层，在（已退役的）bdd 直跑层做只是临时件、核心库终究会重做；当初「真需要时加 CLI 选择面 + plan 入口过滤、是加法」的成本判断也应验了——0041 落的正是这个形状，`select` 缺省 None 即不筛，既有调用点不受影响。`features/` 目前是 v0.x 打磨用例 + v1.0 起补的手工真跑验证夹具（并发/scope 共享、确定性 step），仍未做目录/命名的有意组织。

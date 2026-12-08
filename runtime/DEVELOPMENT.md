# runtime 包 —— contributor 文档

同目录的 [`README.md`](./README.md) 是发行包的入口页（逐字发布到 PyPI，只保留定位 / 安装方式 / 最小用法与外链），使用者的用法见 [`docs/user-guide/`](../docs/user-guide/README.md)；本文件面向修改本包的 contributor，不进发行包。

发行名 `gherkai-runtime` / import 名 `gherkai_runtime`（ADR 0037 决策 2a「三名分离」；发行名 `gherkai` 归 CLI 包）。

`cli`、部署 provider `deploy_aws`（含其中的 Lambda handler `gherkai_deploy_aws/lambdas/`）与未来 WebUI 的**共同地基**（ADR 0016「演进」节）：本包持有产品级知识——两个引擎的注册与拉起、
云资源命名、run 的装配与推进；各入口只做参数解析与呈现。依赖方向：`入口 → gherkai_runtime → gherkai_core`
（窄腰红线不变：引擎知识不进 core）。

## 模块

包内十三个模块（`__init__.py` 只有包说明、无逻辑）：

- `compose.py` —— 组合根/引擎注册表，按职责分四组：
  - **worker 拉起**：`resolve_worker_cmd`（四级 worker 定位链，ADR 0037 决策 3——env 覆写 `GHERKAI_WORKER_<ENGINE>_CMD`（+ 可选
    `_CWD`）> 同 venv `-m`（仅 Python 引擎）> PATH 上 `gherkai-worker-<engine>` > `uvx` 按命令行工具的发行版本临时拉起（**仅 novaact**；
    midscene 无本级，理由见下；这个版本由调用点经 `version` 传入，`build_engines`、`query_capabilities`、`match_deterministic` 与
    `engine_min_grace` 同样带着它，取不到时传 None、跳过本级）；解析结果是 `WorkerCmd`，四级均未命中时抛 `WorkerNotFoundError`，交由调用点分叉）/
    `is_pure_release`（版本是否为纯发行版，第四级的门槛之一；部署 provider 判断是否同步基础镜像时也用它）/ `build_engines`（local 后端）/
    `build_fargate_engines`（cloud 后端，只由推进器 Lambda 调用，ADR 0016 决策 C；接受**显式 task-def revision ARN** 的映射，ADR 0038）/ `make_resolver`（把引擎映射包成 core 要的
    `EngineResolver`）。注入 worker 的 env 由本模块独占（`GHERKAI_STEPS_DIR` / `GHERKAI_NO_ARTIFACTS` / `GHERKAI_EXTRA_HTTP_HEADERS` /
    `GHERKAI_SESSION_WARMUP_URL` / `RUN_ID`：前四个有值显式注入、无值显式清除，`RUN_ID` 是 `build_engines` 的必给参数、恒注入；`scrubbed_environ` 继承 `os.environ` 并先清除这些键，是每次注入的起点，
    `tools/e2e_harness.py` 也复用它）。`nova_act_timeout_s` 是 Nova 单 act 上界（注入的 `NOVA_ACT_TIMEOUT_S`）的单一取值点：惰性取值并缓存，
    坏值抛 `ValueError`；两个 builder 遇到坏值时把 Nova 那一项装配为一用即抛的占位项，只用 Midscene 的 run 不受影响。
  - **worker 的两个非 job 入口**（ADR 0036「4.」「5.」）：`query_capabilities`（spawn `worker --capabilities` 读取自述对象——
    steps 加载结果 / 确定性 step 清单 / grace 下限 / 模型 id / 支持的测试目标（顶层 `targets`，缺键按不合约定拒绝）/ 会话预热支持键 `session_warmup`（`SESSION_WARMUP_KEY`）；先核 `schema_version`（worker
    协议版本），再按能力对象的契约核其余各键，不合契约不写缓存；进程内按「引擎 + steps 目录」缓存；`engine_min_grace` 从中取下限，Nova 查询时注入 `NOVA_ACT_TIMEOUT_S` 使两端同源）与 `match_deterministic`
    （spawn `worker --match-steps` 做 plan 标注，plan 先取自述核过协议版本才发）。两者共用 `_ask_worker` 中的一份 spawn 与诊断实现；失败按成因分三类、
    各一个异常类，调用点据类分叉、不解析消息（ADR 0036「5.」末段）：worker 已启动但非零退出（最常见的成因是使用方 `steps/` 加载失败）抛
    `WorkerSelfDescribeError`（带退出码与 worker 报错的尾部，尾部去掉末尾的换行；能力自述这一步的失败，`run`、`submit`、`plan` 与
    `list-deterministic` 在它之后另起一行写成因，doctor 与 `list-engines` 的不可用原因把成因接在同一句里，`plan` 的匹配查询非零退出时只转述、
    不接成因）；自述取到了、与命令行工具不兼容抛 `WorkerIncompatibleError`（读不出协议版本、或协议版本相同而其余部分不合约定；
    `reported_protocol_version` 是自述报出的协议版本，读不出时为 None），其中协议版本不同是子类 `WorkerProtocolMismatchError`（带引擎、worker 的
    拉起命令、两边的协议版本与命令行工具的发行版本）；`reason` 只陈述不合的是什么，消息（`str(e)`）是停下的入口原样输出的整句，在原因之后
    接「没有用它执行。」，协议版本不同时另接数据版本的固定话；取不到（起不来、超时、输出读不成：先按 UTF-8 严格解码，不是 UTF-8 的说明说输出不是 UTF-8 编码的文本；
    再按只供显示的内容的标准 JSON 读法读（`wire.read_display_json`），NaN、Infinity、-Infinity 不收，说明点名是哪一个；按双精度读成无穷的数字与
    超出可读范围的整数也读不成，说明照实写是哪一种、不说成非 JSON；不成对的代理项照常读出）抛 `WorkerUnavailableError`；匹配查询的回答取到了而不合约定（不是与查询的 step 逐条对应的数组，
    或一条回答既不是 null、也不是三种命中结果之一）抛 `WorkerAnswerError`，与自述不兼容同一类，`plan` 不降级。定位不到的
    `WorkerNotFoundError` 是它的子类（定位链第 1 级的值解析不了是再下一层的子类 `WorkerOverrideUnparsableError`，调用方据类区分没装与覆写无效，
    不解析指引的文字）。前两类在各调用点都不降级（命令以退出码 2 结束），只有 `plan` 对取不到降级。能力对象的契约校验是纯函数
    `capability_violations(能力对象, engine=期望的引擎)`：只核本机自述、镜像的能力标注与对应关系记录共有的键（`engine`、`targets`、会话预热支持键），
    返回结构化的不合项 `CapabilityViolation`（`key` 是从顶层起的路径，`rule` 是 `CapabilityRule` 里不合的那一条，`describe()` 给出说明里描述那一项的
    一段），整句由各调用方拼；自述另有的三个必有键（下限、清单、模型）在 `_self_description_violations` 里核。自述对象里测试目标的读取与取交集由同组的纯函数提供（`worker_targets` / `step_targets`（step 未声明目标时视为只在桌面网页上有实现）/ `available_targets`·`unsupported_targets`（声明目标与支持目标的交集、差集）/ `target_supported`·`target_session_limit`，ADR 0049 决策 2、3），plan / list-deterministic / doctor / 执行前预检只调用这些函数、不各自取交集。测试目标的产品语言名称（`target_label` / `targets_label` / `requires_label`，ADR 0049 决策 6）也在这一组，命令行工具与部署包的 `list-workers` 共用；对应关系记录里能力对象的人读呈现是 `record_capability_labels`（记录里的协议版本与本方的不同、或能力对象有不合项时为 None，调用方在能力各列显示 `-`）。
  - **一个引擎在本机可用的判断**（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）：`check_engine(engine, cli_version=, steps_dir=)`
    先定位、定位到再经 `query_capabilities` 问一次自述，结果是 `EngineCheck`（`worker` 是定位链的结果、`not_found` 是没有定位到时的异常、
    `capabilities` 是判定它可用的那一次自述、`failure` 是问自述的那一次失败；`available`、`judged` 与只陈述事实的 `reason` 由它们推出）。
    doctor 的引擎行、`list-engines` 与 `run` / `submit` 的执行前预检都用它，前两者写 `reason`，执行前预检按自己既定的写法转述 `failure`；
    `locate_engine` 只定位、不问自述，doctor 在 steps 目录有误时用它。`plan` 与 `list-deterministic` 直接调 `query_capabilities`：两项同时
    出错时（定位链第 1 级的值解析不了，`NOVA_ACT_TIMEOUT_S` 又取值不合法），它们先报后者，执行前预检先报前者，三者都以退出码 2 结束。
  - **存储与云端目标装配**：`build_local_stores`（关键字参数 `lock_holder` 原样交给 core 的 `LocalRunStore`：推进这个 run 的进程，即前台
    `run` 与本机后台推进进程，传 `process_lock_holder()`，查询命令不传，拿到的 RunStore 不能建 run）/ `process_lock_holder`（建 run 的进程用的生命期锁
    持有者，返回 core 的 `run_dir.HoldUntilExit`：收下的描述符不关闭也不交出，锁随进程退出释放；「从建 run 起持锁到进程退出」是组合根对进程的
    装配决定，所以由这里给出，ADR 0054 决策三「持锁的描述符」、ADR 0030 决定四；每次调用新建一个，调用方不依赖是不是同一个实例）/
    `build_cloud_stores` / `local_result_store`（本机推进器用的判定存储：本地文件存储外面套 core 的 `RetryingResultStore`，保存失败按 1、2、4 秒退避重试；`build_local_stores` 与 `detached.assemble_local_run` 都经它装配，云端的组合根不套，ADR 0030 决定三「保存明细失败」条）/ `resolve_cloud_target`（返回 `CloudTarget`：由前缀推出的云资源完整名称 +
    region/profile 一处解析，没有单个资源的覆盖）/ `resolve_aws_identity`（profile 与 region 解析链的唯一实现，返回 (region, profile)，三层都没有给 profile
    时为 None；`resolve_cloud_target` 与本机后台宿主都经它）/ `resolve_prefix` 与 `PrefixSource`（部署前缀取值顺序的唯一实现，返回解析出的前缀连同它取自哪一层；只解析、不核取值规则；`resolve_cloud_target` 与两侧命令入口的前缀检查都经它，ADR 0053 决策 2）/ `copyable_option`·`backend_locator`·`deploy_command`（给人照抄的命令里的「选项加值」、
    定位一套云端后端的一段与 `gherkai deploy` 一族命令：解析出的 profile 不论来源都带、为 None 时不带，`backend_locator` 的前缀为 None 时写占位 `<前缀>`；`deploy_command` 的 `provider` 形参是
    `--provider` 的取值，运行侧传 `names.CLOUD_DEPLOY_PROVIDER`，部署侧传前端交来的 entry point 名，ADR 0041 决策六「照抄的云端命令」「照抄的部署命令」
    两条）/
    `resolve_region` / `check_aws_region`（doctor 的 `aws.region` 一行：先在本机核所用的 profile 存在，再按同一条解析链解析 region，交出
    region 与 profile 各自取自哪一层（`RegionSource`·`ProfileSource`）；不取凭证、不发服务请求，结果为 `RegionCheck`）/ `read_device_farm_project`（读 SSM 记录的云端 Device Farm 项目 ARN，参数不存在时返回
    None）/ `preflight_cloud_resources`（提交前的资源存在性检查：两张表、cluster、本 run 用到的 task-def、三个 Lambda，不探测产物桶）/ `reserved_prefix_of`（云端的报告前缀落进的保留前缀，`names.RESERVED_BUCKET_PREFIXES`；命令行入口据此在读任何云端资源之前拒绝，ADR 0033「资源清单」3.）/ `report_prefix_mismatch`·`check_advancer_report_prefix`（命令行一侧的报告前缀与两个推进 Lambda 的 `REPORT_DIR` 比对：前者是比法与说明，`submit` 的提交前检查与云端两个处置入口三处共用；后者是处置入口读两个推进 Lambda 的配置再比，ADR 0054 决策八「云端处置方的报告前缀」）/ `missing_resource`·`unreadable_resource`·`table_probe_failure`·`lambda_probe_failure`·`runs_table_probe_failure`（探测一项后端资源失败时的一句：不存在与读不到分开说、点名名字怎样由前缀拼出；提交前检查的各项、处置入口读两个推进 Lambda、核对 runs 表索引共用这一套，ADR 0033 preflight 节）/ `probe_aws_identity`（查云端的 doctor 的 `aws.identity` 一行）/ `is_botocore_error`（入口据此把云端故障归到
    自己的退出码层）/ `read_resource`（`file://` 与 `s3://` 同一读入口）/ `local_artifact_locations`·`cloud_artifact_locations`（产物落点清单）/
    `events_db_path`·`build_local_event_log`·`build_cloud_event_log`（一个 run 的事件流落点与两个后端的读取入口）/
    `report_dir_too_long`（本机后端报告目录的路径长度检查，通过为 None，不打印、什么都不建：总长超出 `REPORT_DIR_MAX_BYTES` 为
    `ReportDirPathTooLong`（带字节数与上限），某一层名字被文件系统答「名字太长」为 `ReportDirNameTooLong`（带那一层的名字）；上限由
    core 的 `sqlite.DB_PATH_MAX_BYTES`、`RUN_ID_BYTES` 与 `EVENTS_DB_NAME` 推出，推导在常量旁的注释里，ADR 0030 决定四「报告目录的路径长度」条）/
    `build_cloud_run_list_store`（`list-runs` 用的只读云端 RunStore：先经 `check_run_list_index` 按 DescribeTable 的 `IndexStatus` 判列举所读的状态分组索引
    是否就绪，缺失、`CREATING`、`DELETING`、不认识的状态与没有给出状态都抛 `RunListIndexUnavailable`（带事实，给列举者的整句由它的 `message` 拼出），`ACTIVE` 与 `UPDATING` 放行；
    就绪检查在列举的装配路径上，不并入 `preflight_cloud_resources`，ADR 0041 决策七。读法与判据是 `describe_run_list_index` 给出的
    `RunListIndexState`（索引在不在、状态、`queryable`），`deploy` 数未结束的 run 用同一份，拦下之后的归类与句子由它自己定）/ `local_run_list_location`·`cloud_run_list_location`·`cloud_settle_location`
    （`list-runs` 与 `settle-runs` 所查落点的单点，`--json` 顶层与空清单提示都从这里取值，与 `cloud_artifact_locations` 同一做法）。只有
    `build_cloud_run_list_store` 与带 `listing=True` 的 `build_cloud_stores`（不给 run 标识的云端 `settle-runs`）把列举索引名（`names.RUNS_STATUS_GROUP_GSI`）注入 `DynamoDBRunStore`（core 不认 runtime 的命名真源），两条都先过就绪检查；不带它的 `build_cloud_stores` 得到的 store 不能列举。
  - **variant 解析与默认指针、停止宽限的读取、时钟与 feature 加载**：`resolve_worker_variant`（提交侧解析 variant → 各引擎 revision，结果为 `WorkerResolution`；失败抛 `WorkerVariantError`，消息本身是给使用方看的整句）/
    `check_variant_image`（纯函数：拿一条解析结果里镜像的 worker 协议版本与后端的比，相同之后经 `capability_violations` 校验记录里的能力对象，
    结果为 `VariantImageCheck`，`capability_reason` 拼能力对象不合约定时的原因；云端提交与 doctor 的默认变体逐引擎行用同一个判断，协议版本不同时
    的那一句在 `data_versions.variant_image_mismatch` 与 `submit_image_mismatch_message`）/
    `read_worker_default`（部署级默认 variant 指针，doctor 也读它）/ `read_task_def_stop_timeout`（doctor cloud 侧读该 revision 上
    worker container 的 `stopTimeout`，作 grace 下限比对的对照值；没设或 task-def 里找不到该 container 时为 None）/ `new_run_id`·`now`·`now_iso`（run_id 与时钟：`now` 是
    唯一的墙钟读取点，前台 `run` 把它作为调度循环的墙钟注入，`now_iso` 是它的记录写法；读回记录里的时刻用 core 的
    `serialize.instant_from_iso`）/
    `load_feature`（入口共用的工具函数）。
- `detached.py` —— local 无状态批量运行宿主（ADR 0034）：`SubprocessLauncher`（起 worker、旁路落事件与退出记录；构造时注入墙钟，
  每个执行中的 job 一个检查线程按墙钟比对 tick 交来的截止时刻、到点按停止宽限停 worker，ADR 0054 决策二）+ `run_reconcile_loop`
  （本机后台推进进程的推进循环；`clock` 与判定存储必传，组合根传 `compose.now` 与经 `compose.local_result_store` 装配的判定存储；按 `tick` 交回的 `TickResult.outcome` 分支（结果里事件流截断、仍在执行的 job 在本机恒为空，不用：启动器遇到截断即停掉 worker、在它退出之后写下带截断的退出记录），只在这一方的写使 run 成为终态时经 core 的 `reconcile.write_report_from_record` 从记录生成报告（读运行态、按点名的标识读回判定明细），读运行态、读明细与写报告的失败都被隔离；run 级墙钟由 core 的 `project.run_duration_ms` 从运行态的起止算出）+
  `assemble_local_run`（按传入的运行定义装配推进一个 run 所需的各部分：事件库、RunStore、启动器、判定存储与报告存储，结果是 `LocalAdvancer`；
  不启动子进程，后台推进进程在回报 `submit` 之前调用它；装配出的 RunStore 不带锁的持有者、不能建 run，后台推进进程在调用它之前已经建好 run）+ `advance_local_run`（后台推进进程推进一个 run：用它自己生成的那份运行定义，
  不从记录读回，ADR 0035 决策 3「本机 `submit`」）。后台推进进程是它推进的 run 唯一的推进器，没有别的进程接着推进：它退出之后 run 不续，
  由处置方结束（`settle.py`，ADR 0034「推进器与触发源」与被拒方案「本机接力，及其改法」）。本包的模块都不导入 cli 的包，后台推进进程因此
  不读项目配置文件（ADR 0053 决策 1，结构断言在 `tests/test_detached_launcher.py`）。`_pump` 写退出记录时只记事实：超时标志只由检查线程置，退出时刻是拿到退出码之后读一次注入的墙钟；
  worker 在截止时刻之后自己退出时是否按超时处理由 core 的投影判断。事件流出异常（`EventStreamFailed`：事件写不进事件库，或事件行解析不出、那一行不进库）时
  `_pump` 先落定这一刻、再按停止宽限停掉 worker，退出记录写退出码未知、原因取异常那一句，投影与前台同一判定（ADR 0042 决策七第 1 条）；退出记录写不进时只记一行日志、
  照常返回，这个 job 停在 running、由处置结束（日志给出带这个 run 的标识、`--backend local` 与报告目录的 `settle-runs` 整条命令：启动器构造时收下 run 标识与报告目录，命令经
  `compose.settle_runs_command` 拼出，可以记为已结束的时刻经 `settle.overdue_phrase`）
- `settle.py` —— run 处置的判定与动作（ADR 0054 决策六到八），等待中的 `status --wait`、`settle-runs` 与云端的后端到期结束（推进 Lambda 在期限加 300 秒那一次定时触发里做的处置）三方都调它：`settle_run`
  按决策八「处置的次序」做一次处置（读一次提交记录，记录格式版本与本机不同的即 `other_version`；经 `RunStore.load_run_state_unless_finished`
  读一次运行态，先按公共部分读出的 run 级状态判断，已是终态即 `already_finished`、不解析其余部分，读不出即 `unreadable`；本机经
  `LocalRunStore.probe_run_dir` 打开 run 目录、做边界检查、不阻塞地试拿；`decide` 由锁与期限取 reason，墙钟读一次、结束时刻共用这个读数；
  结束写；写成之后经 core 的 `reconcile.generate_report_from_record` 按被处置的 run 标识生成报告；锁持有到报告生成之后），结果是
  `SettleResult`（`outcome`、`reason` 与判定用到的结构化字段，报告是否生成与没有生成的原因 `ReportNotWritten` 的类别与说明分开）。这个名字下
  已没有 run 抛 `RunGone`，读写本身的失败包成 `RecordAccessFailed`（带结构化的类别、「jobs 对象取不到」与「写成与否不确定」两项事实，后者只看失败是不是出在结束写这一步、不分类别与后端，归类只在 `record_access_failure` 一处，入口按类别选说明；读提交记录本身失败时照常读运行态，已结束（同样按 run 级状态）即 `already_finished`），结束写写不成时重读一次分出已结束与已不在（`_end`，与读运行态那一步同一种读法；响应丢失、SDK 重发被条件挡下的同样按已结束给出、不生成报告，与推进器一侧同一口径），生成报告的失败隔离在处置之内、不记日志。处置目标（`SettleTarget`）按后端装配：
  `local_target` 是本机的（`run_dirs` 为本机 run 目录的专属入口），`cloud_target` 是云端的（经 `compose.build_cloud_stores`，RunStore 带 jobs
  对象的存取，判定与报告存储在产物桶的报告前缀下，`run_dirs` 为 None），推进 Lambda 的后端到期结束与命令行一侧的云端处置共用它；`listing=True` 时装配先过索引就绪检查、能列举。不给 run 标识时要处置哪些 run 由 `unfinished_run_ids`
  给出（范围按列举项读回的 run 级状态定：未结束的与 run 级状态读不出的在其中，已是终态的不在；按 run 标识降序；云端索引滞后时列出、读回已结束的不列）；逐个处置与逐个清理暂存目录的循环在 cli 的 `settle-runs` 里，不在本模块（ADR 0016
  「run 处置」一句与紧邻的被拒方案）
- `deadline.py` —— 运行期限的算式（ADR 0054 决策二）：`compute_deadline_at` 在建 run 时由创建时刻、各 job 的墙钟预算与每 job 尾段算出
  `deadline_at`，写进运行定义；每 job 尾段在本机后端取 `local_per_job_tail_s`（`2 × G + 10` 秒，G 为停止宽限），在云端后端取
  `CLOUD_PER_JOB_TAIL_S`（210 秒，由超时触发的调度精度 60 秒、Fargate 停止宽限上限 120 秒与事件链尾延迟约 30 秒组成，最后一项是经验值、
  不是硬上界）；一次性余量 `STARTUP_MARGIN_S` 为 900 秒。`run_times` 由创建时刻那一次读数算出建 run 用到的各个时刻（`RunTimes`：创建
  时刻与它的记录写法、运行期限、隧道边缘的到点时刻即期限加 300 秒），前台 `run`、本机后台推进进程与云端 `submit` 都经它取
- `data_versions.py` —— 数据版本（ADR 0037 决策 7）在 runtime 的一处：`local_data_versions` 给出本方的三个值，键是数据版本参数里的三个键（`names.DATA_VERSIONS_FIELDS`），值取 core 的 `serialize.RUN_RECORD_FORMAT_VERSION`、`wire.WORKER_PROTOCOL_VERSION` 与 `names.BACKEND_INTERFACE_VERSION`；供 stack 写数据版本参数与各入口比较后端的值时取本方一侧。`read_backend_data_versions` 读一次数据版本参数，分出三种读数（`BackendDataVersions`：三个值、参数不存在、读不懂并留原值的前 200 个字节），读参数本身失败抛 `DataVersionsReadError`（说明点名参数与区域；`fact` 是不带处理办法的前一半）；`compare_data_versions` 逐对比较、给出不合项（`DataVersionsComparison.mismatches`），`compare_with_backend` 是两者连起来；`read_backend_release` 在比不上时与要显示后端发行版本时（doctor、`list-workers` 的表头）另读版本戳，三种读取结果见 `ReleaseRecord`，AWS 错误不抛，`backend_release_fact` 是单独显示它时的那一句；`interface_problem_message`（云端命令开头，含 `push-worker` 与 `list-workers`）、`submit_mismatch_message`（云端 submit 另比的两项）与 `push_mismatch_message`（`push-worker` 另比的命令行工具的协议版本）拼比不上时的说明，`doctor_detail` 拼 doctor 的 `backend.data_versions` 一行（不带固定话），`deploy_report` 拼 deploy 入口检查与 `--diff` 的表头、三行与后端无值时那一句（不带固定话），`deploy_after_cdk_message` 拼 deploy 在 cdk 之后的三步开头比不上时的一句（带固定话、不给重新执行的提示）；命令行工具的发行版本由调用点传入，「gherkai <发行版本>」一段经 core 的 `data_versions.gherkai_release` 拼出（取不到时写「未知」，与后文之间的空格也由它定）。云端后端接口版本的常量、数据版本参数的名字 `DATA_VERSIONS_KEY` 与三个键名在 `names.py`，说明末尾的固定话在 core 的 `data_versions.DATA_VERSIONS_MUST_MATCH`
- `devicefarm.py` —— 部署与诊断用的 Device Farm 客户端（ADR 0051 决策 10「调用归属」「项目」、决策 6）：`project_name`（项目名 `{prefix}devices`）/ `read_project_arn`（从后端区域的 SSM 读项目 ARN，ssm client 由调用方注入）/ `resolve_or_create_project`（供 `deploy` 在 cdk 之前找回或建立项目；记录的项目已不存在时经 `warn` 回调立即发出警告）/ `verify_project`（供 `diff` 用 GetProject 只读核对 SSM 记录的项目：存在为 True，NotFound 为 False，不按名称列举、不建立）/ `list_open_sessions`（供 `doctor` 列出未到 COMPLETED 的会话）/ `is_access_denied`（provider 判定读 SSM 失败是否为无权限，与本模块共用一份错误码集合）；无权限归为 `DeviceFarmAccessDenied`（记录的项目已不存在而找回或新建又被拒时带 `stored_project_missing`）、同名项目多于一个归为 `AmbiguousProject`，其余 botocore 异常原样抛出。Python 侧唯一构造 devicefarm 客户端的地方，区域恒为 `names.DEVICE_FARM_REGION`（构造点、区域与延迟导入的护栏在 `tests/test_devicefarm_client_placement.py`）；不创建、不停止会话（护栏在 `tests/test_devicefarm.py`）
- `app_upload.py` —— 安装包上传到 S3 应用前缀（ADR 0051 决策 9）：按内容哈希定键、managed 桶打标签与按保留承诺同键刷新、本机应用桶只做存在性复用；s3 client 由调用方注入
- `names.py` —— 资源命名真源（零依赖；`deploy_aws/gherkai_deploy_aws/names.py` 直接 re-export 后再加 provider 特有常量，
  避免复刻）：资源名（含 Device Farm 项目名与固定区域 `DEVICE_FARM_REGION`）/ 部署前缀取值规则的唯一判定 `validate_prefix`（只许小写字母、数字与连字符，长度不超过 `prefix_max_len()`；用到前缀的部署命令与运行侧的云端命令在入口调它，合成期的 stack 也调它，ADR 0033「命名」节）/ SSM 路径 / Device Farm 项目 ARN 校验与会话 ARN 前缀、交互端点资源的推导（task role 授权用）/ 安装包在产物桶里的键前缀、标签与过期和保留天数（`APP_OBJECT_*`，IaC 与上传侧共用）/ 引擎产物子目录名 `ARTIFACT_SUBDIR` / ECR repo 名 / 血缘 tag 键 / worker 镜像 variant 名与对应关系记录的键（`validate_variant`
  是 variant 名的**唯一校验点**，variant 名就是 ECR 里的 tag，不带发行版本；`worker_variant_key` 拼 `worker-variant/<engine>/<variant>`，ADR 0038）
- `tunnel.py` —— 隧道 provider（ADR 0035；鉴权按 ADR 0051 决策 13）：`TunnelProvider` 两个入口，前置检查 `check_prerequisites`（真正导入一次
  SDK、查环境变量 `NGROK_AUTHTOKEN`）与起隧道 `start(local_origin, *, closes_at, timeout_s)`。`NgrokTunnel` 经 ngrok 官方 Python SDK 在宿主进程里
  建会话（不启动 ngrok 可执行文件，隧道事实里没有进程号）：每个 run 生成访问令牌与会话 cookie 值、渲染五条规则的流量策略（最前面一条在到点
  时刻之后一律拒绝）、给出会话预热地址；SDK 建立监听的调用在守护线程里执行、按 `START_TIMEOUT_S` 放弃等待，迟到建成的监听由那个线程关闭；
  `TunnelInfo.close()` 关闭会话（可重复调用、按 `CLOSE_TIMEOUT_S` 放弃等待、失败不外抛）。模块顶层不导入 SDK，前置检查与起隧道都经
  `_load_sdk` 导入（ADR 0037 决策 2c），测试的自动夹具对其中的 `_import_sdk` 打桩 + job 文本里 origin 的带边界替换（`replace_origin` /
  `map_origin_in_jobs`，
  替换成干净的隧道地址；core 对隧道无知、worker 只做一次预热导航）；边缘契约常量中，预热路径、校验路径、令牌参数名与 cookie 名只在本模块持有，
  页面标题与正文标记与两个 worker 中消费它们的那份同值（Nova 只持标题，Midscene 持标题与正文标记），由 `engines/fixtures/tunnel-warmup.json` 对拍
- `tunnel_host.py` —— 隧道**宿主**编排（ADR 0035 决策 3）：`start_tunnel_for_jobs`（起隧道再映射 definition，映射失败时先关闭会话；前台 `run`
  与本机后台推进进程用它）与 `map_jobs_to_tunnel`（映射与隧道模式下恒同时给出的额外请求头 `TUNNEL_EXTRA_HTTP_HEADERS`；云端 `submit` 拿到
  守护进程回报的地址之后直接调用它）；会话预热地址在 `TunnelInfo.warmup_url`（经 `TunnelSetup.info` 取得）。云端 `submit` 的隧道守护进程的
  主体 `hold_tunnel_for_cloud_run`（起隧道、回报、等 run 的标识、轮询到终态或到点时刻、关闭会话；隐藏子命令 `_tunnel_watch` 的入口在 cli）
  与它的轮询 `watch_cloud_run`（间隔 `WATCH_POLL_INTERVAL_S`，到点时刻即运行期限加 300 秒、按墙钟判断；每次读在一个守护线程里进行，轮询分段
  等它的结果，一次读不返回时照样在到点时刻结束；读法是 `RunStore.load_run_state_unless_finished`，是否已结束只看 run 级状态；读不到与读失败
  （含未结束而运行态读不出）按情形的种类记一句）
- `handoff.py` —— `submit` 与它启动的两种后台进程（本机后台推进进程、云端隧道守护进程）之间的交接协议（ADR 0035 决策 3）：四种消息
  （`AdvancerInput` / `AdvancerReport` / `WatchInput` / `WatchReport`，各为一行 JSON）与编解码，读不出的一行（不是 UTF-8 编码的文本、
  按标准 JSON 读不成、不是对象或键不符、`jobs` 不是数组或其中的 job 过不了 definition 的结构校验、一行之后还有字节；其余字段的取值不核）
  抛 `HandoffUnreadable`，它的 `said` 是给使用者那一句里陈述是哪一种的半句，cli 的四个读入口据它以一句说明与退出码 2 结束；原始描述符的读写
  （`read_line` / `write_all` / `wait_readable` / `close_quietly`，以及对端还在不在的判据 `peer_closed`：对一条由对端独占写端的管道的读端做一次非阻塞读）；回报之后把输出
  改接日志（`open_log` / `redirect_output`）与守护进程日志的落点 `watch_log_path`；`WatchChannel` 是云端 `submit` 一侧持有守护进程两个描述符
  的句柄。只依赖标准库与 core，两端的入口在 cli
- `textui.py` —— 人读输出的呈现件（ADR 0047）：`render_table` / `render_tree` / `TreeNode` / `status_text` / `styled` / `plain`
  与 re-export 的 `Text`；框线、宽度（终端宽度或不折行的名义宽度）、哪些列可折行、颜色开关（`use_color`：环境变量 `NO_COLOR` /
  `FORCE_COLOR` / `TERM=dumb` 的判定取自 `gherkai_core.termcolor`、与 worker 日志前缀共用一份，本模块再看标准输出是否为终端）与状态色映射 `STATUS_STYLE` 都由本模块提供；cli 与部署 provider 只经本模块使用 rich。
  表格的格与树的节点里有标准输出写不出的字符时，排版之前先经 `unwritable.as_written` 写成与流上相同的转义（样式随字符移到转义之后的位置），列宽按写出来的字符算（ADR 0041 决策三「写不出的字符」条）；先用圆角框线与线条字符的引导线排，标准输出写不出排出来的结果时（这时写不出的只有框线或引导线）那张表或那棵树改用 ASCII 字符的框线与引导线重排（rich 按排版落点报的编码替换），所以表格与树各按自己用到的字符判断：Shift_JIS 一类写不出圆角的编码上表格用 ASCII 框线、树照旧用线条字符，GBK 一类写得出全部框线的非 UTF 编码照原样；写得出的内容照原样排版、字节不变。编码在排版的那一刻取自标准输出，写在标准错误上的 deploy 数据版本表同样按它
  人读输出（表格的格、说明的句子）里的时刻都经 `local_time_text` 按那个时刻在本机时区里的偏移换算、写成 `YYYY-MM-DD HH:MM:SS`；记录里的值怎样读成带时区的时刻由调用方定（`list-runs` 把运行态里不带时区的时刻按 UTC 读，别处不带时区的不换算），读不成时原样给出。照记录回显的键值行（`status` 文本形态的 `ended_at=`）与 `--json` 的时刻字段保留原值、不经它；`--json` 里的说明（如 `doctor` 各项的 `detail`）与文本形态是同一句，其中的时刻经它、随本机时区而不同
- `unwritable.py` —— 输出流写不出的字符怎样写（ADR 0041 决策三「写不出的字符」条）：编码错误处理函数的登记名 `ESCAPE_ERRORS`（每个码点写成 `\uXXXX`，基本平面之外的写成一对代理项的转义，不用解释器自带的 backslashreplace；导入本模块即登记）与 `as_written`（一段文字在给定编码的输出流上写出来的样子）。规则只在这里：命令行工具的两个输出流按它写（`gherkai_cli.console`），`textui` 在排版之前按它转义。只依赖标准库

## 从 checkout 运行 / 测试

```bash
uv sync                          # 仓库根：一次安装五个 workspace 成员 core/runtime/cli/engines/novaact/deploy_aws（editable）
uv run pytest -q runtime/tests   # 仓库根：只运行本包单测（`uv run pytest` 不带路径 = 覆盖全部成员）
```

`uv sync` 按根依赖装上本包的 `tunnel` 组件（ngrok 的 Python SDK，ADR 0037 决策 2c）；真实执行带 `--expose-local` 的命令另要设环境变量
`NGROK_AUTHTOKEN`，不需要 ngrok 可执行文件。单测从不起真实隧道：`tests/conftest.py` 的自动夹具把 `tunnel._import_sdk` 换成一被调用即让
用例失败的函数；`NGROK_AUTHTOKEN` 与别的环境布置（凭证与 AWS 配置文件、发往真实端点的请求、生产代码读的别的环境变量、终端尺寸、颜色与宽度、解释器的输出设置、SIGINT 的处置、日志的状态、模块级的缓存与 boto3 的缺省会话）由各包共用的
`cli/tests/_test_environment.py` 固定，这里的 `conftest.py` 导入它的夹具。要用假 SDK 的用例经 `NgrokTunnel(load_sdk=...)` 注入。交接协议的用例用真实的 `os.pipe`
与线程，`redirect_output` 这类改接本进程描述符的在子进程里验证。

本机建 run 的用例同在 `tests/conftest.py`：夹具 `lock_holder` 是测试用的持有者，要建 run 的 `LocalRunStore` 与 `build_local_stores`
传入它，它在用例结束时关闭收下的描述符（生产用的持有者没有放开锁的方法）；自动夹具把边界检查取文件系统类型的一步换成本平台清单的
第一项，结论不依赖宿主的文件系统，带 `real_filesystem` 标记的用例不替换、用宿主真实的取法。规则与 core 的测试夹具相同。

`build_cloud_stores` 与云端各入口（提交前检查、variant 解析、数据版本参数与版本戳的读取等）的 boto3 import 惰性收敛在 `_make_*` 钩子内：**local 路径不硬依赖
boto3，靠惰性导入**（ADR 0037 决策 2c）；local 路径上用到它的 `resolve_region`（region 回落到 profile 配置）与 `check_aws_region`（doctor 的
`aws.region` 一行）同样在函数体内导入，没有它时各按自己的 docstring 处理。`build_fargate_engines` 不建句柄：`ecs` / `s3` 由推进器 Lambda 建好传入。修改这些函数时须保持 `import boto3` 不上移到模块顶层。`devicefarm.py` 同理：boto3 只在 `_make_devicefarm_client` 内 import，CLI 与 deploy 的 `--help` 不为它拉起 AWS SDK。

worker 定位链第四级（`uvx`）与 fd 传递的相互作用是实际运行得出的约束：`uvx` 穿透 fd3，`npx -y` 会替换 fd
并导致事件全部丢失（因此 midscene 无第四级）。细节与实测证据见 `resolve_worker_cmd` 的 docstring 与 ADR 0037 决策 3。

## 相关 ADR

- [0016](../docs/adr/0016-execution-architecture-core-lib-run-model.md) 执行架构 / 组合根注入 /「演进」节（本包为何从 cli 拆出）
- [0024](../docs/adr/0024-worker-core-protocol.md) worker 与 core 的协议（单 act 上界注入、引擎自报 grace 下限、`RUN_ID` 注入）
- [0026](../docs/adr/0026-schedule-module.md) schedule 契约（engines 注入形状）
- [0030](../docs/adr/0030-realtime-persistence-seam.md) 实时写接缝（两套 store 装配复用同一写序）
- [0033](../docs/adr/0033-iac-aws-backend-and-composition-wiring.md) 云端资源清单与命名契约
- [0034](../docs/adr/0034-detached-batch-reconciler.md) 无状态批量运行（`detached` 宿主、推进触发源、job timeout）
- [0035](../docs/adr/0035-local-app-testing-via-tunnel.md) 隧道暴露本机应用（`tunnel` / `tunnel_host` / `handoff`）
- [0036](../docs/adr/0036-deterministic-capability-discovery.md) 确定性能力自述
- [0037](../docs/adr/0037-distribution-and-packaging.md) 分发与打包（三名分离、worker 定位链、数据版本）
- [0038](../docs/adr/0038-worker-image-delivery.md) worker 镜像交付（variant → 显式 revision、variant 名校验）
- [0047](../docs/adr/0047-cli-human-readable-tables-with-rich.md) 人读输出的表格、树与状态颜色（`textui`）
- [0049](../docs/adr/0049-worker-capabilities-targets-keys.md) 能力自述的测试目标键（`compose` 的 targets 契约校验与交集）
- [0051](../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 远程访问会话的生命周期与应用分发（`app_upload` 的应用前缀与保留承诺、`devicefarm` 的项目找回与会话列举）
- [0053](../docs/adr/0053-project-config-file.md) 项目配置文件（region / profile 解析链里的配置文件层）
- [0054](../docs/adr/0054-run-deadline-lifetime-lock-and-settling.md) 运行期限、生命期锁与 run 处置（`deadline` 的算式与建 run 的各个时刻、`compose.process_lock_holder`、`settle`）

参与开发的总入口（环境、测试、发布链、文档地图）见根 [`CONTRIBUTING.md`](../CONTRIBUTING.md)；执行与推进的机理解读见
[`docs/internals/`](../docs/internals/README.md)。

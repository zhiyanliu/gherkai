# cli 包 —— contributor 文档

用户面文档有两处：同目录的 [`README.md`](./README.md)（发行包入口页，逐字上 PyPI）与 [`docs/user-guide/`](../docs/user-guide/README.md)（流程与选项细节的 owner）。本文件面向改动本包的 contributor，不进发行包。

发行名 `gherkai` / import 名 `gherkai_cli` / 命令 `gherkai`（ADR 0037 决策 2a「三名分离」）。

`core/` 是执行核心库（窄腰、零引擎依赖；编排模块不访问文件系统，读 `.feature` 与选择 Store adapter 都由组合根负责，文件读写只在 `adapters/` 下的本机 adapter 里）。**cli 是它的第一个前端**：解析参数 → 经产品本体
`gherkai_runtime.compose` 读 `.feature`、装配引擎与 Store adapter 注入给 core → 把 `RunResult` 渲染供人或 CI 消费。
WebUI 将来是另一个前端，**直接调 core、复用产品本体 `gherkai_runtime`（compose 等组合根逻辑所在的平级包 `runtime/`，ADR 0016「演进」节）**，不经本 cli。

设计见 [ADR 0016](../docs/adr/0016-execution-architecture-core-lib-run-model.md)（执行架构 / 组合根注入）；
无状态批量运行（`submit`/`status` 的「提交完就走 → 事件驱动推进 → 轮询收集」）见 [ADR 0034](../docs/adr/0034-detached-batch-reconciler.md)。

## 模块

```
cli/gherkai_cli/
├── __main__.py   ← argparse 前端：run/submit/status/explain/list-runs/settle-runs/plan/list-engines/doctor/list-deterministic/deploy/destroy/skill（嵌套 `skill install`），外加两个内部隐藏子命令（靠不传 `help` + 收窄 subparsers 的 `metavar` 隐去，**不应改用 `argparse.SUPPRESS`**——它会以「==SUPPRESS==」出现在 `--help` 里，理由见 `__main__.py` 该处注释；由 submit 以新会话、`python -P -m gherkai_cli` 启动，经标准输入交出输入、经 `--report-fd` 给的回报管道收结果，交接协议在 `gherkai_runtime.handoff`，不供用户直接调用）：`_reconcile`（本机后台推进进程的入口，步骤 `_advance_submitted` 是建 run 的调用序：起隧道、生成运行定义、建 run（含报告目录的边界检查与取生命期锁，ADR 0054 决策三、四）、装配、回报、推进，ADR 0035 决策 3「本机 `submit`」）/ `_tunnel_watch`（云端 submit 的隧道守护进程的入口，主体是 `gherkai_runtime.tunnel_host.hold_tunnel_for_cloud_run`，ADR 0035 决策 3「云端 `submit`」）——解析 → 调 gherkai_runtime.compose/gherkai_core → 注入 RunPersistence 实时落库 → 调 render；定义退出码
├── config.py     ← 项目配置文件 gherkai.toml 的定位、读取与形态校验（ADR 0053）；不知道命令与 argparse
├── settings.py   ← 配置文件合成进命令行选项（选项 > 环境变量 > 配置文件 > 内建默认，ADR 0053 决策 2、3、6）；argparse 的私有访问集中于此；「这条命令按云端后端处理」的判据也只在这里（`uses_cloud_backend`：[cloud] 节是否生效、report-dir 是否绝对化、部署前缀取值规则的入口检查、保留前缀检查与 doctor 查哪一边共用）；doctor 命令行上 `--backend local` 与 `--prefix` 相抵在合成之前判（`__main__._doctor_sides_gate`，这时 `args.backend` 只是命令行上的值，argparse 缺省为 None）
├── submission.py ← 提交准备（`Prepared`）与 definition 填完的两个入口（本机 / 云端），次序在此成契约：本机为账号比对 → 设备请求 → 安装包上传 → 写前校验，云端为读 SSM 取项目并填设备请求 → 安装包进产物桶 → 写前校验（ADR 0048 决策 3、0051 决策 9、0053）
├── console.py    ← 进度与诊断输出到 stderr（`__main__` 与编排模块共用）；两个输出流遇到写不出的字符时写成 JSON 的 `\uXXXX` 转义（规则在 `gherkai_runtime.unwritable`，表格与树在排版之前经 `gherkai_runtime.textui` 按同一条规则转义；`escape_unencodable_output`，`main` 进门调用一次，部署命令与 submit 启动的两种后台进程都经这个入口，ADR 0041 决策三「写不出的字符」条）；带 `--json` 的命令在标准输出的编码不是 UTF-8 时只写 ASCII，非 ASCII 字符一律写成转义（`write_json_output_as_ascii_unless_utf8`，`main` 解析完参数、看到这条命令带 `--json` 时调用一次，同一条）
├── device_selection.py ← 设备选择与设备请求的解析，以及本机后端项目 ARN 与应用桶的取值（选项 > 环境变量 > 配置文件，三处来源的顺序只写在这里；ARN 只核服务与资源类型段；ADR 0053 决策 2、3、4、0048 决策 3），纯函数、不连 AWS
├── deploy.py     ← deploy/destroy 的命令面 + 部署 provider 发现（entry point group `gherkai.deploy`）；**零 IaC 知识**、不 import aws_cdk（ADR 0037 决策 6）
├── render.py     ← 表层渲染：0024 事件 → 进度行；plan 的 scope/job 分组 → 文本 / JSON；RunResult → 树形汇总 / JSON；RunState → status 视图（表格与树经 `gherkai_runtime.textui` 渲染）；
│                    JobResult + evidence → explain 的文本/JSON（两形态同源，见模块内 explain 节的注释）；RunListing → list-runs 的表格 / JSON（写出版本与记录格式版本两形态共用 `listing_versions`，人读的记录格式标注在 `record_format_mark`）
├── skill_install.py ← `gherkai skill install`：importlib.resources 定位包内 skills/gherkai/、整目录收敛 + `.gherkai-skill-version` 标记、`--print`（ADR 0043 决策三）
└── skills/gherkai/  ← 随 wheel 发行的 agent skill（SKILL.md + references/；hatchling 把包目录内的非 `.py` 文件一并收进 wheel；sdist 侧由 `include` 白名单整目录收录）。references/cli-json-contract.md **不手写**：
                     由 `tools/render_skill_contract.py` 从 docs/internals/cli-json-contract.md 确定性生成（ADR 0043 决策四）
```

组合根逻辑（compose/deadline/detached/handoff/names/tunnel/tunnel_host）位于平级的产品本体包 `runtime/gherkai_runtime/`，**不留在本包里**：Lambda 与 IaC 也要用它，留在前端里会迫使它们依赖 argparse 层（ADR 0016「演进」节）。cli 这个前端只剩 argparse 与标准 IO；表格、树与状态颜色的呈现件同样在 runtime（`gherkai_runtime.textui`，ADR 0047），cli 不直接 import rich；安装包上传到 S3 应用前缀也在 runtime（`gherkai_runtime.app_upload`，ADR 0051 决策 9），由 `submission.py` 调用；`doctor` 的云端自检列出未结束远程访问会话所用的 Device Farm 客户端同样在 runtime（`gherkai_runtime.devicefarm`，ADR 0051 决策 10「调用归属」）。

已安装多个部署 provider（当前只有 aws 一个）时 `--provider <名>` 必给；只安装一个时可省略；未安装任何 provider 时报「装 `gherkai[deploy-aws]`」并以退出码 `2` 结束。

**Node ≥ 22 是 `deploy` 的前置**（与 worker 的 `engines.node` 同一下限）：Python 版 CDK 是 jsii 绑定、import 时即启动
node 子进程，cdk CLI 本身也以 npm 包形式分发；PATH 上存在 `cdk` 即使用它，否则回退到 `npx -y aws-cdk@2`。

## 从 checkout 运行

以下命令均从**仓库根**键入（feature 路径相对当前目录解析）：

```bash
uv sync                                            # 一次安装五个 workspace 成员：core/runtime/cli/engines/novaact/deploy_aws（editable，单一根 uv.lock）
(cd engines/midscene && npm ci && npm run build)   # midscene worker（Node 22）
export GHERKAI_WORKER_MIDSCENE_CMD="node $PWD/engines/midscene/dist/bin.mjs"   # dev 态指向本仓库的 worker

uv run gherkai plan features/wikipedia_generic.feature
uv run gherkai run  features/wikipedia_generic.feature          # 实际运行会产生 AWS 费用：模型调用 + AgentCore 会话

# cloud 后端需要先部署好（部署方执行一次，dev 环境各自部署一套即可）：
uv run gherkai deploy --prefix dev- --vpc default
RUN_ID=$(uv run gherkai submit features/wikipedia_generic.feature --backend cloud --prefix dev-)
uv run gherkai status "$RUN_ID" --backend cloud --prefix dev- --wait
```

带 `--expose-local` 的真实执行：`uv sync` 已按根依赖装上 tunnel 组件（ngrok 的 Python SDK），另设环境变量 `NGROK_AUTHTOKEN`，不需要 ngrok
可执行文件；发行版的使用者装带 tunnel 组件的 gherkai（如 `uv tool install 'gherkai[local,tunnel]'`）。两项缺一时 `run` 与 `submit` 在共用的
前置检查里以退出码 `2` 结束（`_check_tunnel_prerequisites`，排在补全 definition 与上传安装包之前）。单测从不起真实隧道：`tests/conftest.py`
的自动夹具把 `gherkai_runtime.tunnel._import_sdk` 换成一被调用即让用例失败的函数；后台进程的用例经 `tests/_inline_children.py` 替换
`subprocess.Popen`：认出 `_reconcile` / `_tunnel_watch` 的启动命令，在同一进程的线程里执行生产的入口函数（`_cmd_reconcile` /
`_cmd_tunnel_watch`），两端之间是真实的管道，退出码取入口的返回值。要让提交进程本身是真实进程的用例（如对它发真实的 SIGINT）经
`tests/_submit_driver.py` 在子进程里执行一次建成的 `submit`，其中的后台进程仍是这个线程替身；`tests/test_submit_background_process.py`
不换，由生产的 `_start_background` 起一次真实的后台推进进程走完一个 run。
单测同样不带着本机的 AWS 凭证发请求：各包共用的 `tests/_test_environment.py` 的自动夹具（各包的 `conftest.py` 导入它）去掉全部 `AWS_`
开头的环境变量（profile 名、密钥、别的凭证来源、端点覆盖都在其中），把 AWS 的配置文件与凭证文件指向空文件，关掉实例元数据端点，绕开
替身自己建句柄的 code 在发请求之前即以没有凭证失败；摆了假凭证而漏摆 moto 的请求到达 botocore 真实的 HTTP 会话时不发出，用例当场失败。
moto 用例在自己的夹具里盖上假凭证，带 `integration` 标记的用例不受这两项影响。生产代码读的别的环境变量（项目配置文件、隧道令牌、steps
目录、引擎的拉起命令、Nova Act worker 的事件通道与产物落点等，清单是其中的 `PRODUCTION_SETTINGS`）、标准库与解释器读的输出设置（终端
尺寸 `COLUMNS`、`LINES`，`PYTHON_COLORS`，`PYTHONWARNINGS` 一类）与选定 locale 的环境变量（`LANG`、`LC_` 开头的一类，继承测试进程环境
的子进程因此在缺省 locale 下执行）在每条用例开始之前去掉，部署的 CDK 环境查询缓存的位置（`XDG_CACHE_HOME`）指向这条用例自己的临时
目录，颜色与宽度同样由它固定，SIGINT 的处置设成解释器的缺省（测试进程以忽略 SIGINT 的处置启动时也一样）；用例结束之后它把 SIGINT 的处置与各 logger 的状态复原（用例里第一次导入的库在导入时给
自己的 logger 布置的状态留着，与真实进程相同）、把模块级的缓存与状态清空、把 boto3 的缺省会话置空。`typed(…)`、`json_doc(…)`、
`json_lines(…)` 的整份比对失败时，说明先指出第一处不同。
本机建 run 另有两个自动夹具：`lock_holder` 把 `compose.process_lock_holder` 换成测试用的持有者，进程内的 `run`、线程替身里的后台推进进程
主体与用例自己建 run 的 store 都把生命期锁交给它，用例结束时关闭收下的描述符；另一个把边界检查取文件系统类型的一步换成本平台清单的第一项。
带 `real_filesystem` 标记的用例不替换类型（起真实子进程建 run 的用例都带它，子进程在脚本里自己构造持有者）。

云端后端只经 `submit` 执行，`run` 给出 `--backend cloud` 即以退出码 `2` 结束（ADR 0016 决策 A）。
`--backend cloud` 的表 / 桶 / cluster / task-def / 三个 Lambda 与 worker 镜像 variant 指针**全由 `gherkai deploy` 供给**，
手工建一张表和一个桶不足以支撑运行：`submit --backend cloud` 建 run 之前依次通过数据版本比对、资源 preflight（runs 表 + events 表 + cluster +
本 run 每个引擎的 task-def + 三个 Lambda，另比对推进器的报告前缀；不探测产物桶，桶的问题由建 run 时写 jobs 对象那一步报出、点名桶）、variant 解析、填完 definition（读 SSM 的 Device Farm 项目填设备请求、安装包放进产物桶、写前校验，见 `submission.complete_cloud_definition`），任一项失败即以退出码 `2` 结束。在这些之前、合并完各层取值之后先过两道不读 AWS 的入参检查（都在 `main` 里）：部署前缀的取值规则（`_deployment_prefix_gate`，前缀经 `compose.resolve_prefix` 取得、经 `names.validate_prefix` 判定），再是云端的 `--report-dir` 的保留前缀检查（`_reserved_report_prefix_gate`）。资源名一律由 `--prefix` 拼接，
因此 `--prefix` 须与部署时一致；没有给单个资源另起名字的选项、环境变量或配置键（ADR 0033「命名：资源名由一个前缀推出」一节）。
推进器取部署时注入它的环境变量，提交前检查恒按 prefix 推导。各资源名怎样拼出见
[`docs/user-guide/configuration.md`](../docs/user-guide/configuration.md) 的「云端资源名由前缀推出」一节。
部署方的部署与排错步骤见 [`docs/user-guide/cloud-backend.md`](../docs/user-guide/cloud-backend.md)。

> `core/tests/README.md` 的「一次性：建真表 + 真桶」只服务 core 集成测试（同一套表/桶 schema，但不足以支撑
> `--backend cloud`）。

## 运行测试

```bash
uv run pytest              # 仓库根：全部 workspace 成员
cd cli && uv run pytest -q # 只运行本包（cwd 决定收集范围）
```

本包 `tests/` 下有十一份文档与文案护栏：`test_cli_json_contract.py`、`test_engines_matrix.py`、`test_package_readmes.py`、`test_user_docs.py`、`test_release_notes.py`、`test_user_facing_messages.py`、`test_skill.py`（覆盖范围见根 [`CONTRIBUTING.md`](../CONTRIBUTING.md)「测试」节的护栏表），以及 `test_technical_docs.py`、`test_code_comments.py`、`test_adr_hygiene.py`、`test_context_glossary.py`（分工见同页「护栏三层」段）；共用规则源 `_doc_rules.py`。

修改 `docs/internals/cli-json-contract.md` 后执行 `uv run python tools/render_skill_contract.py` 重新生成 skill 副本，否则 `test_skill.py` 的相等性断言会失败。

持生命期锁的进程起的子进程不带着锁（ADR 0054 决策三「不被子进程继承」）：锁按打开的文件描述计，子进程手里还有这次打开的副本时，
持锁的进程退出之后锁仍在。按起子进程的方式有两条做法，都在 core 的 `run_dir.HoldUntilExit` 一侧，不依赖调用方怎样写：经 exec 启动的子进程
（worker）靠描述符不可继承，exec 时即没有它；fork 而不 exec 的子进程（直接 fork、fork 方式的 `multiprocessing`、停在 `preexec_fn` 里的子进程）
靠持有者收下描述符时用 `os.register_at_fork` 登记的钩子，fork 之后在子进程里核对这个号仍指向持锁的目录、是则关掉自己那一份。不经解释器的
fork（C 扩展、`ctypes` 直接调系统库）不触发钩子，不在其内。守它的是 `core/tests/test_run_dir.py` 里真实进程的用例：持有方子进程建 run 之后
以缺省方式经 exec、或以各种 fork 而不 exec 的方式起一个子进程，持有方被 SIGKILL 之后子进程还在、锁随即拿得到；另有钩子不放开持有方的锁、
这个号另作他用之后不被钩子关掉两条。钩子登记之后在进程里撤不掉，所以用到生产持有者的用例都在子进程里执行，测试进程里由 conftest 换成
测试用的持有者。

## 实时落库

`run` 并非等到运行结束才一次性落盘：`__main__` 注入 core 的 `RunPersistence`（组合根注入三个 Store adapter），
run 开始即写 definition 与初始全 pending 态，每个 scope 起 worker 之前先认领（`RunPersistence` 作为 `ScheduleOpts.record` 注入，
认领时刻随认领写下），开始执行时写入 RUNNING，完成即生成一个标识、先存该 scope 的一份判定明细，再以终态写记下它的终态并点名那一份（逐 job 的提交点，ADR 0030 决定三）。
判定存储由 `compose.build_local_stores` 经 `compose.local_result_store` 装配，保存失败时按 1、2、4 秒退避重试、同一个标识，重试在落库服务的锁内。
调度循环的墙钟注入 `compose.now`，与写时间戳的 `compose.now_iso` 同一个读取点，`RunPersistence` 取结束时刻也用它（`clock=compose.now`）。
`schedule` 返回执行事实 `Execution`（判出结果的 job、余下的 job 不再启动的来源、整体墙钟），不给 run 级状态。过了运行期限减 60 秒、
fail-fast 或使用方中断之后不再启动的 scope 留在 pending；`finalize(execution)` 在本进程的终态写没有使 run 成为终态时按那条来路做
结束写，把它们记为 skipped 并写下 run 级说明（ADR 0054 决策二第 1、3 条；ADR 0031 决定三「结束写」小节），本进程使 run 成为终态之后
读一次运行态、按其中点名的标识读回各 job 的判定明细、从记录组装 `RunResult`，文本汇总、`--json`、退出码与报告都出自它。run 级在此之前已被别处记为终态时
（认领被拒、job 状态写得知 run 已结束，调度循环随即停手，此后不存明细、不写终态），`finalize` 不覆盖它、不写报告，抛 `RunAlreadyEnded`，
`run` 在 stderr 说明这一情形、stdout 不输出，以退出码 1 结束（处理过使用方中断时仍按信号取 130 或 143）。运行期读写运行记录失败
（存明细的重试用尽、写运行态、收尾时读回运行态与被点名的明细，后者含那一份读不到）时同样不输出汇总，stderr 给一句说明（发生了什么、记录在哪里、怎么办）、不打回溯，以非零退出码结束。
`--no-report` 时跳过整条落库（零落盘运行路径），只注入墙钟、不认领，运行期限照样生效；汇总由 `result_without_record(execution)`
按同一组作用在内存里算出。

`run` 只有本机后端（ADR 0016 决策 A），文件落解析之后的 `--report-dir`，三个 Store adapter 由 `compose.build_local_stores` 装配，带上
`compose.process_lock_holder()`：建 run 时在暂存目录上取到的生命期锁交给它，持有到进程退出（ADR 0054 决策三）；本机后台推进进程同样如此。
云端的 DynamoDB/S3 adapter 由 `submit --backend cloud` 与查询命令经 `compose.build_cloud_stores` 装配（表/桶需预先建好，由 `gherkai deploy` 供给），
云端 run 的判定与报告由推进器 Lambda 写入。未来 WebUI 复用同一套 `gherkai_runtime.compose` 装配，cli 这个前端的接线不变。

> `--backend cloud` 需要 boto3，**安装 CLI 即已包含**：发行包 `gherkai` 硬依赖 `gherkai-runtime[aws]`
> （已被 ADR 0037 决策 2c 反转：原为「cli 主依赖不含 boto3、cloud 走可选 extra」，库层 `gherkai-core[aws]` /
> `gherkai-runtime[aws]` extra 保留给库消费者）。code 层不变量不变：**local 路径不硬依赖 boto3，靠惰性导入**
> （import 收在用到它的函数体内，如 compose 的 `_make_*` 钩子）。local 路径上用到它的地方（执行时 region 回落到 profile 配置、查本机的
> doctor 的 `aws.region` 一行）没有它时怎样，由各处自己的契约定（ADR 0037 决策 2c）。

### RunReport 内部

- `manifest.json` —— 薄信封（run_id 等）+ 报告产物的扁平清单（引擎原生产物 + step 级 gherkai evidence：每个 AI step 各一份，设备目标上失败或出错的确定性 step 与导航 step 也各一份；设备目标另有 scope 级 `device_session` 诊断文件 device-session.json）。判定、时长、成本**不在此**：
  状态以 `run_id` 经 `status --json` 读运行态，scenario 与 step 的明细经 `explain --json` 读；`index.html` 才含判定明细。
- `index.html` —— 判定明细树 + 每个报告产物（Midscene html / Nova trajectory / step evidence）一行链接，链接打开的是**原样**文件。
  渲染的是从记录组装的 `RunResult`：摘要带 run 级说明（有才给），job 的状态取运行态；没有判定明细的 job（由结束写结束）排在有明细的
  之后、按运行定义的次序，只显示状态与运行态里的说明、没有明细树，与文本汇总同一规则。
  RunReport 只索引与链接、**不解析融合**产物内容；新引擎上报任意 `kind` 都无需改动 core（ADR 0027）。
- index 链接指向产物**原位**（local 为相对链接：产物就在 `reports/<run_id>/` 树内、目录可整体移动；cloud 为 `s3://`）。

## plan 的实现细节

- 派发预期标注靠 worker 自述命中（ADR 0036）：启动本地**瞬时 worker 子进程**做 match 查询，零 AWS 零费用；
  引擎环境未安装则自动降级为无标注。
- 文本模式对 DataTable/DocString 多行参数只标注尺寸（`+dataTable(行×列)` / `+docString(N 行)`）以保持紧凑；
  核对参数**完整内容**须用 `--json`（携带 content/rows 全文）。
- `plan` 的退出码为 0 表示可运行，2 表示用例或配置违约（`FeatureContractError`：uri 冲突 / 同 scope 多 engine / 超出一个 run 的规模上限等；
  规模上限的两个数是 core 常量 `MAX_JOBS_PER_RUN` 与 `MAX_ID_BYTES`，ADR 0025「一个 run 的规模上限」）。`_load_and_plan` 给这类说明加的
  前缀「用例预检未通过，拒绝运行」不预设原因，原因与改法由 core 抛出的说明给出，plan、run、submit 三处同一句。`--assertion-votes` 的取值范围
  （`MIN_ASSERTION_VOTES` 到 `MAX_ASSERTION_VOTES`，ADR 0014「现状与未决」）不在 core 里核，由 `_load_and_plan` 在调 plan 之前核对，
  命令行与配置文件的取值同一处。

## 为何拆 `submit` / `status`

`run` 要求 CLI 全程在线（网断或关机即中止）；`submit` 提交完就走：local 由 submit 以新会话启动的本机后台推进进程建 run 并推进到结束，
cloud 由云端 Lambda 事件驱动链推进（submit 机器无 ECS 写/执行权限，对 ECS 仅做 preflight 的只读探活，可立即关机；带 `--expose-local` 时例外，隧道由本机的守护进程持有，本机须保持开机联网到 run 终态，ADR 0035 决策 3）。
本机的 run 只由持有生命期锁的那一个进程推进（前台是执行 `run` 的进程，后台是本机后台推进进程，ADR 0034「推进器与触发源」）；它退出之后 run 不续，只能由处置方记为已结束：`settle-runs` 与等待中的 `status --wait` 都调 runtime 的 `settle.settle_run`（判定与动作只在那里，ADR 0054 决策八），CLI 只有调用序、中断的检查点、输出与退出码；`settle-runs` 不给 run 标识时，取 `settle.unfinished_run_ids` 之后逐个处置、再逐个清理暂存目录的两段循环在 `_settle_runs_body` 里，每一项之前看一次中断的标志，已处理的部分与列举出的 run 记在命令自己的 `_SettleBatch` 上（ADR 0016「run 处置」一句与紧邻的被拒方案）。中断：前台 `run`（起好隧道之后）、`settle-runs` 与等待中的 `status --wait` 整个命令期间只用一个只记标志的处理器（`_InterruptState`），各步之间看标志，解释器里没有中断引起的异常；`_sigint_deferred` 只在两种 `submit` 给出隧道仍在用的几句时用：云端把交出 run 标识与交成时的几句放在一块里，本机把公网地址那一行与记下它已经给出放在一块里（ADR 0035 决策 3，ADR 0054 决策三「建 run 不被中断打断」、决策八「中断」与「被拒方案」）。两个处置入口在两个后端走同一条路径：`_settle_target` 按后端装配处置目标（云端先比云端后端接口版本），按后端选的说明、查看命令、落点与轮询间隔都在 `_Backend` 上，判断只看处置的结果；等待函数 `_wait_and_settle` 两个后端共用，不调用 kicker（唤醒云端推进的只有流与定时触发）。云端第一次处置只判定，得出要处置或继续等待时经 `compose.check_advancer_report_prefix` 比对一次报告前缀；读写记录失败是 `settle.RecordAccessFailed`，说明按它的类别经 `_Backend.record_failure_remedy` 选句。

`submit` 不收 `--events-table`/`--cluster`/`--subnet`/`--security-group`，CLI 的其它子命令也都不收：cloud submit 不起 task、也不读网络参数：它写 runs 表与产物桶 `definitions/` 前缀下这个 run 的 jobs 对象（提交记录，ADR 0030 决定六），
对 SSM 只读数据版本参数（比不上时另读版本戳）与 variant 映射（带设备 scope 时另读 Device Farm 项目参数），对 ECS 与 ECR 只做只读调用（preflight 探活与 variant 解析），带应用 scope 时另把安装包写进产物桶的 `apps/` 前缀（完整权限面登记在 ADR 0033「编排进程角色」段与「设备目标增量」段）；events 表、cluster 与 Fargate 网络由 IaC 注入 reconciler/kicker Lambda 的 env，与提交记录无关。

cloud submit 的 `--max-concurrency` 受部署侧 cap 钳制（kicker/reconciler Lambda 的 env `MAX_CONCURRENCY`，
由 IaC 设定（`deploy_aws/gherkai_deploy_aws/stack.py` 的 `BackendStack.DEPLOY_SIDE_MAX_CONCURRENCY`），当前为 20；task 计入部署方账单，故设一道上限）；声明值超上限时 preflight 提示「本 run 将按上限并行」、不拦截提交。
local 无此上限（worker 运行在发起 run 的本机、以本机凭证计费）。

## 退出码分层的切分线

失败分层的切分线是 run 是否已真正开始执行：开始执行之前的配置或可达性问题以退出码 `2` 结束（云端 `submit` 的提交前检查不过、建 run 时存储不可达同样如此：出错在写运行态之前的各步时说没有建立 run，出错在写运行态那一步（`errors.RunCreationUncertain`）时说不确定 run 有没有建成、给出与提交成功时同一条 `status` 命令（云端照抄命令里定位后端的一段只由 `_cloud_locator` 拼出：前缀与 region 一律带，profile 解析出了就带、不论取自命令行选项、环境变量 `AWS_PROFILE` 还是项目配置文件，交给 SDK 缺省时不带，查本机的 doctor 在 `engines.any` 失败时请人查云端的那条 `doctor` 命令也经它（不解析前缀，前缀写占位 `<前缀>`），`--backend cloud` 之后这三项经 `compose.backend_locator`，说明里给出的 `gherkai deploy` 一族命令（`compose.deploy_command`）的定位段也经它，并在子命令之前带 `--provider <名字>`：运行侧取 runtime 的常量 `names.CLOUD_DEPLOY_PROVIDER`，部署侧取前端交给 provider 的 `args.provider`，ADR 0041 决策六「照抄的部署命令」一条；说明里在运行时给出的 `aws` 命令（doctor 的停止会话命令、部署命令的查项目与删除项目命令）里的 `--profile` 按同一条规则带；`status` 另由 `_status_cmd` 带上报告前缀；本机照抄命令里定位后端的一段（`--backend local` 与解析之后的报告目录）只由 `compose.local_locator` 拼出，`status`、`list-runs` 与 `settle-runs` 共用；每个「选项加值」经 `compose.copyable_option` 拼出，值以连字符开头时写成 `--选项=值`，doctor 与部署命令给出的 `aws` 命令里的 `--profile` 也经它；ADR 0041 决策六「照抄的云端命令」一条；命令行入口与 runtime 包的源码里别处不另拼照抄的命令由 `test_copyable_commands_are_assembled_only_by_the_shared_helpers` 守，命令行入口与部署命令的源码里除转义 run 标识与部署命令交给 cdk 的解释器路径之外不另做 shell 转义由 `test_copyable_options_are_assembled_only_by_the_shared_helper` 守），`CloudTarget.profile` 为 None 时（命令里没有 profile，交给了 SDK 的缺省）另提醒这条命令没有带 profile，请在环境变量与提交时相同的终端里、同一个项目目录下执行，提交时给过 `--config` 的照样带上（`_cloud_create_uncertain`；中断落在建 run 中间时 `_cloud_submit_interrupted` 给出同一条按 run 标识查看的 `status` 命令，是同一种不确定，两句的提醒同出自 `_reminder_without_profile`），ADR 0030 决定六「建 run 的次序与失败时留下的」一项；本机建 run 失败也是，即报告目录没有通过边界检查、给 run 的目录加锁失败、暂存目录连续被占用、run 已存在与写记录失败，前台 `run` 与后台推进进程经同一个 `_run_record_failure` 给出同一句；`run` 与本机 `submit` 另在共用的前置检查里先做报告目录的路径长度检查、再对报告目录做一次边界检查（`_check_report_dir_boundary`，句子同出自 `_report_dir_too_long_message` 与 `_filesystem_rejected_message`，打不开报告目录时给写记录失败那一句），本机 `submit` 的这一次由提交进程自己做，不过时不启动后台推进进程；凡用本机报告目录的命令都经 `_local_report_root` 解析报告目录并做路径长度检查，ADR 0030 决定四「报告目录的路径长度」条）；开始执行之后的失败只在本机 `run` 出现，stderr 给一句说明、不打回溯，以非零退出码结束（ADR 0030 决定七）。管它的进程退出而 run 未结束的各出口（前台 `run` 与后台推进进程读写记录失败、记录写下之后准备执行用的文件失败）共用 `_unended_run_remedy` 的尾句，给出把它记为已结束的 `settle-runs` 整条命令，前台说重新执行、经 `submit` 报出的说重新提交；本机 `submit` 在回报之前读到后台推进进程退出时不知道 run 标识，给不带标识的那一条（`compose.settle_runs_command`，它同时清理暂存目录；本机后台推进进程写不进结束状态时的日志也经它给出带标识的那一条；ADR 0054 决策八「管它的进程退出而 run 未结束的出口」）。
`submit` 的退出码衡量「提交成功与否」，`status --wait` 衡量「该 run 的判定是否通过」：`run` 在一条命令里合并的
「提交 + 判定」由此被拆开（ADR 0034）。执行前的配置错（投票次数、筛选值、读 feature、plan）以退出码 `2` 结束，这一判定只在 `_load_and_plan` 一处：`_cmd_plan` 直接调用，`_cmd_run` 与 `_cmd_submit` 经共享前置 `_plan_and_preflight` 调用；各写一份必然漂移。

**preflight 次序是有意如此：数据版本 → 资源存在性 → variant 解析。** 这个前缀与区域下没有部署后端时，命令在数据版本那一步结束、
说明点名参数的完整路径与区域，不先报资源不存在（下表「参数不存在」「读参数本身失败」两行：凭证的读权限只授在部署的那个前缀之下时，
前缀写错得到的可能是后者）；数据版本比不上时重推镜像解决不了问题，先报「variant 未推送」只会导致一轮无效的镜像推送。

## 云端命令开头的数据版本比对（ADR 0037 决策 7）

云端的 `submit`、`status`（含 `--wait`）、`explain`、`list-runs` 与 `settle-runs` 开头都经 `_cloud_data_versions_gate`：读一次后端的
数据版本参数 `/{prefix}backend/data-versions`，与本 CLI 的三个值逐对比较（`data_versions.compare_with_backend`），看云端后端接口版本。
`status --wait` 与 `settle-runs` 先装中断处理器再比，其余入口解析完云端目标（不连 AWS）就比；都先于资源 preflight 与任何别的云端读。
不读 AWS 的入参校验在它之前（`main` 里部署前缀取值规则的检查 `_deployment_prefix_gate`，与报告前缀和保留前缀的检查 `_reserved_report_prefix_gate`，前者在先）。

| 读到的 | 结果 |
|---|---|
| 三个值，接口版本相同 | 往下执行，不输出任何提示 |
| 三个值，接口版本不同 | 退出码 `2`，说明写两边的接口版本、两边的发行版本与前缀、区域 |
| 参数不存在 | 退出码 `2`，说明读不到数据版本，点名参数的完整路径与区域 |
| 内容读不懂（按标准 JSON 读不是 JSON 对象、键集不恰为三个、某个值不是正整数） | 退出码 `2`，说明带原值的前 200 个字节 |
| 读参数本身失败（凭证、权限、网络） | 退出码 `2`，说明点名参数与区域，请使用者核对前缀、凭证、权限与区域；不当作比不上，也不当作比得上 |

前三种比不上的情形另读一次版本戳放进说明（`data_versions.read_backend_release`：读到的值、参数不存在、读取出错各写一句，部署时取不到
发行版本而写下的值写成「未知」），结论与退出码不随这次读的结果变；说明末尾带固定话（core 的 `data_versions.DATA_VERSIONS_MUST_MATCH`），
`--json` 下标准输出为空。本机的发行版本取不到（从源码执行）时说明里写「未知」，比较照常进行：没有放行的选项，也不因发行版本取不到或
不是正式发行版本而跳过，所以 editable 树里的云端命令要对着同一组数据版本的后端执行。

云端 `submit` 在接口版本相同之后，用同一次读数接着比 run 记录格式版本与本 CLI 自己的 worker 协议版本（`_cloud_submit_data_versions_gate`），
按这个次序只报第一项不合，退出码 `2`，都在资源 preflight 之前、没有写下任何记录。这两项只看数据版本，与 run 带不带设备目标、
给没给 `--expose-local` 无关。

资源 preflight 之后，`_cloud_worker_variant_gate` 解析所选变体，再逐个用到的引擎核所选镜像（`_cloud_worker_image_refusals`），都在补全
运行定义、起隧道、上传安装包之前，任一引擎不过即退出码 `2`，每个引擎都核、各给自己的说明：

| 核什么 | 判断 | 说明 |
|---|---|---|
| 镜像的 worker 协议版本 | `compose.check_variant_image`：记录里的值与同一次读数里后端的值比 | 有引擎不同时只报这一项，每个不同的引擎一行，另读一次版本戳；「没有写下任何记录。」与固定话在最后一行末尾（`data_versions.submit_image_mismatch_message`） |
| 记录里的能力对象 | 同上，协议版本相同之后经 `compose.capability_violations` 校验 | 点名这个变体在这个引擎上的记录与全部不合项（`VariantImageCheck.capability_reason`），不带固定话 |
| 能力满足这个 run | 与本机执行前预检同一个判断：`submission.session_warmup_rejection`（带 `--expose-local` 时）与 `submission.target_rejections`（只给这个引擎的 job），给出变体名；一个引擎之内的次序也与本机相同，会话预热不满足即不再核这个引擎的目标 | 点名引擎与变体，改法含换用变体（`--worker-variant`），不提发行版本、不带固定话 |

三项都过才打印各引擎解析到的 variant 与 digest。

`doctor` 的必修行 `backend.data_versions`（`_doctor_data_versions`）排在身份一行之后，经同一个 `compare_with_backend` 按云端提交要的条件
比三个值：都相同才通过；参数不存在或读不懂是查过、未通过，读参数本身失败时这一行失败。说明由 `data_versions.doctor_detail` 拼出（逐号列出
后端与本机的一对值和两边的发行版本，读得到参数时总是另读一次版本戳），不带固定话；另带结构化字段 `data_versions`。这一行没有通过时，
其后的资源、默认 variant 与设备支持三组只出头一行、记为未查；通过时交出这一次的比较结果，默认变体的逐引擎行（`_doctor_worker_variants`）
拿其中后端的 worker 协议版本经同一个 `compose.check_variant_image` 判镜像能不能用：协议版本不同或能力对象不合约定时这个引擎是可选项
失败，说明只陈述事实、不带固定话；聚合项 `worker.any` 只计可用的引擎。部署包的 `push-worker` 与 `list-workers` 开头经同一处读与比
（`gherkai_deploy_aws.workers._interface_gate`），见 [`deploy_aws/DEVELOPMENT.md`](../deploy_aws/DEVELOPMENT.md)。

单测里读数据版本参数与版本戳的两步经 `tests/_backend_data_versions.py` 换成替身，缺省读到本方的三个值，比较与说明照常经生产代码；
处置入口的 moto 用例（`tests/test_settle_cloud.py`）在参数存储里写下本方的三个值，走生产的读函数。

## VPC 取值比对

`--vpc` **不给隐式默认、且生效的取值记在后端并在每次 deploy 前比对**，两道缺一不可：只强制显式给值无法防止第二次
deploy 选错取值，而取值一旦不符，就会合成「新建整套 VPC 并替换 worker 安全组」这类危险变更集（实际发生过）。
四种比对结果与各自的放行动作见 [`docs/user-guide/cloud-backend.md`](../docs/user-guide/cloud-backend.md)「VPC 的三种取值」；
比对实现与状态常量在 `deploy_aws/gherkai_deploy_aws/cli.py`（`classify_vpc_state`），contributor 侧说明见
[`deploy_aws/DEVELOPMENT.md`](../deploy_aws/DEVELOPMENT.md)。

`--refresh-context` 丢弃本机缓存的 CDK 环境查询结果（VPC/子网/AZ）并重新查询；缓存位置与首次查询时的 CDK 警告见
[`docs/user-guide/cloud-backend.md`](../docs/user-guide/cloud-backend.md)「首次部署」节。

## 相关 ADR

- [0016](../docs/adr/0016-execution-architecture-core-lib-run-model.md) 执行架构 / 组合根注入 / `runtime` 抽包
- [0024](../docs/adr/0024-worker-core-protocol.md) worker↔core 协议（render 消费的事件）
- [0027](../docs/adr/0027-runreport-aggregation-index.md) RunReport 归集索引 / [0030](../docs/adr/0030-realtime-persistence-seam.md) 实时写接缝
- [0033](../docs/adr/0033-iac-aws-backend-and-composition-wiring.md) 云端资源清单与命名契约（`destroy` 后表/桶/ECR 是 RETAIN）
- [0034](../docs/adr/0034-detached-batch-reconciler.md) 无状态批量运行（submit/status、job timeout 两层声明与三路 enforce）
- [0035](../docs/adr/0035-local-app-testing-via-tunnel.md) `--expose-local` 隧道（会话建在宿主进程里、三种组合的宿主与次序、submit 与后台进程的交接、边缘到点拒绝）
- [0036](../docs/adr/0036-deterministic-capability-discovery.md) 确定性能力自述（`list-deterministic`、plan 标注）
- [0037](../docs/adr/0037-distribution-and-packaging.md) 分发与打包（三名分离 / worker 定位链 / `steps/` 约定 / deploy 进 wheel / 数据版本）
- [0038](../docs/adr/0038-worker-image-delivery.md) worker 镜像交付（variant → 显式 task-def revision、被拒方案）
- [0039](../docs/adr/0039-user-facing-surfaces-no-internal-references.md) 用户可见面不带内部指代与 markdown 强调记号（`--help`、提示与错误文案；护栏 `test_user_facing_messages.py`）
- [0041](../docs/adr/0041-agent-facing-cli-affordances.md) 面向 AI agent 的 CLI 能力（scenario 筛选与空值拒收、`--quiet` 落盘、JSON 覆盖、`doctor` 自检、JSON 字段契约、定位参数、`list-runs` 列出 run）
- [0042](../docs/adr/0042-step-evidence-and-explain.md) step 级机读证据与 `explain`（证据 schema、文本预算、只用 0/2 的退出码）
- [0043](../docs/adr/0043-agent-skill-for-driving-gherkai.md) agent skill（包内源文件随 wheel 发行、`skill install` 整目录收敛、契约页确定性转换副本、护栏与评测）
- [0047](../docs/adr/0047-cli-human-readable-tables-with-rich.md) 人读输出的表格、树与状态颜色（经 `gherkai_runtime.textui` 渲染）
- [0048](../docs/adr/0048-test-targets-device-and-ui-kind.md) 测试目标与执行前预检（目标拒绝、设备请求）
- [0051](../docs/adr/0051-device-session-lifecycle-and-app-distribution.md) 远程访问会话生命周期与应用分发（安装包上传、会话预热地址）
- [0053](../docs/adr/0053-project-config-file.md) 项目配置文件 gherkai.toml（`config.py` / `settings.py` / `device_selection.py`）

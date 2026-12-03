# plan 模块：`.feature` → job 列表（解析 + scope 分组）

> **Status:** Partially-superseded-by 0054 —— [0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策十改写本篇的墙钟预算解析规则与对应的测试契约，均已原位改写：`--default-job-timeout` 的非正值对任何目标都取产品上限 7200 秒（原为非设备 scope 不超时、设备 scope 取设备缺省），tag 或显式正值解析出的有效预算超过上限即报错，本模块产出的预算恒为有限正数、不再有空预算。其余条文不变。

核心库把一组 `.feature` 变成可调度的 **job 列表**的模块。它兑现 [0019](./0019-feature-tags-scope-and-engine.md)/[0016](./0016-execution-architecture-core-lib-run-model.md) 一直 defer 到核心库的「scope 分组 + engine 冲突校验 + Gherkin 解析」。输出的 Job 正是 [0024](./0024-worker-core-protocol.md) worker↔core 协议的输入形状。调度（scope 间串/并行、会话共享）另立 `schedule` 模块，见 [0026](./0026-schedule-module.md)，以本模块输出为输入。**本模块承担用例预检的解析与校验那半**（另一半的派发标注由 worker 自述提供、匹配语义不进 core，见 [0036](./0036-deterministic-capability-discovery.md)）：不执行用例、不连云端、不调模型，故零费用、不需云端凭证、可反复运行。它与执行前预检（preflight，对所选执行后端做只读就位检查，见 [0033](./0033-iac-aws-backend-and-composition-wiring.md)）是两件事，也不是「照原样模拟执行一遍」的 dry-run。

## 接口（深模块，小）

```
plan(features: [{uri, text}], config: {defaultEngine, defaultAssertionVotes,
                                      defaultJobTimeout,        // 显式给出的 --default-job-timeout；未指定为 null
                                      defaultDesktopJobTimeout, // 桌面 scope 的缺省墙钟，CLI 传入
                                      defaultDeviceJobTimeout,  // 设备 scope 的缺省墙钟，CLI 按获取预算算出传入
                                      minDeviceJobTimeout,      // 设备 scope 的墙钟下限，同上
                                      apps},                    // {别名: {平台: 包名或 bundle id}}，CLI 从 [apps] 读出传入；纯数据，不带文件路径
     *, select?: (ParsedScenario, scopeId) -> bool) -> Job[]   // 筛选之后至多 500 个，见下「一个 run 的规模上限」

Job = {
  scopeId,                                      // 至多 255 字节（按 UTF-8 计），见下「一个 run 的规模上限」
  scopeName, engine, assertionVotes,            // votes 维度语义权威在 ADR 0014，本模块只透传
  timeoutS,                                     // job 墙钟预算秒，恒为有限正数、不超过产品上限 7200 秒（ADR 0054 决策十）；tag 语义权威在 ADR 0019、
                                                // 设计取舍与三路 enforce 在 ADR 0034，本模块只解析 + 校验；
                                                // 属 definition 层；1.5 起作为恒在的键进 worker 的 job line（协议允许 null、本模块不产出，键集见 ADR 0024）；worker 不据它计时或自停，只在两处读取：建会话前与 max_session_s 比较作自检（ADR 0051），桌面 worker 另据它设浏览器会话的服务端存活上限（ADR 0024 泄漏兜底条）
  target,                                       // {device, ui_kind, app?}；scope 级，规则与校验见 ADR 0048 决策 2、3。本模块按 config.apps 核对别名
                                                // 与平台、违约抛 FeatureContractError；产出的 app 只有 {alias, app_id}（plan 形态），安装包位置由
                                                // 组合根在 run / submit 上传后补入，device_request 同样由组合根填
  scenarios: [
    { id, name, steps: [ { index, keyword, text, argument? } ] }   // id 至多 255 字节（按 UTF-8 计），见下「一个 run 的规模上限」
  ]
}
```

- **接受 feature 内容（`{uri, text}`）而非路径** → core 不碰文件系统（skill：accept dependencies, don't create them），纯数据 in / 纯数据 out，可被 test 直接喂字符串。读文件是组合根/CLI 的事。
- **输出 `Job[]` 承载 [0024](./0024-worker-core-protocol.md) 协议输入的全部内容（`timeoutS` 恒在、恒为有限正数，worker 只用它作建会话前自检与设桌面浏览器会话存活上限、不据它计时，见 0024 与 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 2）**：一个 Job = 一个 scope = 一个会话边界 = schedule 交给单个 worker 的活。
- **`select` 谓词（可选，[0041](./0041-agent-facing-cli-affordances.md) 决策一追加）**：scenario 筛选施加在**分组与 engine/target/timeout 解析之后、Job 组装之前**。不变量：**筛选只减少「跑哪几条」**——scope 的引擎、测试目标、墙钟预算、会话身份一律按**全量**成员解析，与不筛时逐字一致；整组被筛空的 scope 不进任何 job（且在解析 engine/target/timeout 之前跳过），`_scope_key` 仍对全量成员校验。`None` = 不筛，下文其余语义均按不筛描述；谓词由调用方组装，core 不认 flag 语义——`--scope/--tags/--scenario` 的语义、设计取舍与被拒方案见 [0041](./0041-agent-facing-cli-affordances.md) 决策一。
- **删除测试**：删掉本模块，「按 tag 分组 + engine 校验 + Gherkin 展开」会在 CLI / 未来 WebUI 各写一遍 → 它在挣钱。

## 内部实现（深，但借力官方 Compiler）

两个 internal seam：

### `parse`（藏第三方库 gherkin-official）

- 每个 feature：`Parser().parse(text)` → 原始 AST → `Compiler().compile({**doc, "uri": uri})` → **pickles（完全展开）** → 映射成我们的领域模型 `{id, name, steps:[{index, keyword, text, argument?}]}`。（`Compiler().compile()` **要求 `gherkin_document` 带 `uri` 键**，缺则 `KeyError`——故 `uri` 是 parse 的必填燃料，不只是关联键元数据。）
- **Background / Scenario Outline+Examples / DataTable / DocString 三类结构由 Compiler 展开**（实测 `gherkin-official` 已装版可一步给出：Background 前插每个 scenario、Outline 按 Examples 行笛卡尔展开成 N 个 scenario、`<placeholder>` 已插值、DataTable/DocString 已归入 step `argument`）。**不自己写展开**——其边角（And/But 的 Conjunction keywordType 继承、多 Examples 表 + 三层 tag 合并、Rule 层 background 叠加、占位符转义）cucumber 官方都处理好且有跨语言一致性测试背书，自己重写 = 维护一份 cucumber compiler，不值。
- **step 保持 pickle 内顺序 = feature 书写顺序**（见下「step 顺序」语义）。
- **`keyword` 字段（实测要点，避免踩坑）**：pickle step **不含字面 keyword**，只暴露归一化 `type`（取值 `Context`/`Action`/`Outcome`，And/But 已折叠继承上一条非连接词的类型）。parse 把 `type` 映射成我们领域模型的 `keyword`，**统一取书写词 `Given`/`When`/`Then`**（`Context→Given`、`Action→When`、`Outcome→Then`）与 [0024](./0024-worker-core-protocol.md) 示例一致；worker 派发只用 Given / When / Then 三类（`Then` 走断言；确定性条目可用 `keywords` 声明适用关键字，如内建导航只认 Given / When，见 [0024](./0024-worker-core-protocol.md)「worker 派发」与 [0050](./0050-deterministic-step-handles-and-testing.md) 决策 1），And/But 已折叠成前驱的类，故字面丢失无碍。
- **`index`**：scenario 内 0-based 书写序号，由 parse 合成（pickle step 无此字段），作 [0024](./0024-worker-core-protocol.md) `stepIndex` 的回指键、不参与重排。
- **`argument`**：承载展开后的 dataTable/docString（有则有、无则缺省）；其内部形状（重映射成自有 `{kind, content/rows}`、不透传 pickle 子 dict）见下「第三方库 seam」节。
- **行号来源（id 派生依赖）**：pickle **不带 `location`/行号**，只有顶层 `astNodeIds`。parse seam **内部同时持有 AST**，用 pickle 的 `astNodeIds` → AST 节点 `location.line` 回查行号（供下「id 派生」用）；Outline 展开的 example 行号取 `astNodeIds` 中的 Examples 行节点。行号属 seam 内部细节，不外泄。

### `scope`（tag 分组 + engine/target/timeout 解析与校验）

- 读每个 scenario 的 tag → 按 `@scope:<name>` 分组 → 每组解析 `@engine`、测试目标（`@device`/`@app`，[0048](./0048-test-targets-device-and-ui-kind.md) 决策 2）与 `@timeout` → 产出 Job。
- 语义见下。

## 已定语义

### scope 全局命名空间（跨文件合并，撞名 warning）

- 相同 `@scope:X` 的 scenario 归同一 scope，**无论在哪个 `.feature` 文件**——忠于 [0019](./0019-feature-tags-scope-and-engine.md)「相同值同 scope」字面语义，保住「一条 session 线可跨文件组织」的表达力。
- **跨文件合并时打 warning log**：多人写不同 feature 可能意外撞名 → 意外串到一个会话/串行。warning 给可见信号，不阻断（合并仍按字面语义生效）。
- **未标 `@scope` 的 scenario**：各自独立 = 各自一个**单元素 scope = 各自一个 job/会话**（[0016](./0016-execution-architecture-core-lib-run-model.md) job=scope 的直接推论）。其成本含义（N 个独立 scenario = N 个会话）由 schedule 的并发上限治理，不是 plan 的事。

### 一个 scenario 多个 `@scope` 值 → 报错（feature 级传播允许）

- **背景**：Gherkin 标准里，贴在 **Feature 行**的 tag 会**下传给该 feature 的每个 scenario**（gherkin-official 编译出的 pickle `tags` 已合并 feature 级 + scenario 级）。故一个 scenario 可能同时背 feature 级 `@scope:login` + 自身的 `@scope:checkout` = 两个不同 `@scope` 值。
- **裁决（与 engine 冲突对称）**：一个 scenario 解析出**多个不同 `@scope` 值 → 报错、拒绝运行**。理由同 engine：scope = 会话边界，一个 scenario 只能属一条会话线，同属两个 scope 物理自相矛盾。
- **feature 级 `@scope` 传播仍允许**：在 Feature 行标 `@scope:X` 让整个文件归一个会话，是受支持的便利写法——只要其下没有 scenario 再标一个**不同**的 `@scope` 值（标相同值无害、不算冲突）。
- **裸 `@scope:`（空值）→ 报错**：与 `@timeout` 同一立场（标了 tag 就得给有效值、想走缺省就删 tag）。否则不同文件里的裸 `@scope:` 会被当成同一个 named scope 静默合并进一条会话（code-health 对抗验证发现，曾无声放行）。

### engine 解析（scope 级，规则同 [0019](./0019-feature-tags-scope-and-engine.md)）

本模块兑现 engine 解析的校验实现；规则与否决理由的权威在 0019。三种情形：
- 整 scope 未标 `@engine` → 用 `config.defaultEngine`；
- scope 内任一 scenario 标了 → 全 scope 继承；
- 同 scope 多个不同 engine 值 → 报错拒运行（物理自相矛盾）。
- 裸 `@engine:`（空值）→ 报错（同 `@scope`/`@timeout` 的空值立场；曾静默把 engine 置成空串顶掉 `config.defaultEngine`）。

### timeout 解析（scope 级，规则同 [0019](./0019-feature-tags-scope-and-engine.md)）

本模块兑现 job 墙钟预算（`@timeout:N`）解析的校验实现，与 engine 解析同构；tag 语义权威在 [0019](./0019-feature-tags-scope-and-engine.md)、两层设计取舍与三路 enforce 在 [0034](./0034-detached-batch-reconciler.md)「job timeout」节，本模块只解析定值、填进 `Job.timeoutS`：
- 整 scope 未标 `@timeout` → 用显式给出的 `config.defaultJobTimeout`；显式值缺失时按目标补缺省：桌面 scope 取 `config.defaultDesktopJobTimeout`、设备 scope 取 `config.defaultDeviceJobTimeout`；显式值非正时对任何目标都取产品上限 `MAX_JOB_TIMEOUT_S`（7200 秒）、不报错（没有「不超时」，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策十）；
- 设备 scope 的 tag 或显式正值低于 `config.minDeviceJobTimeout` → 报错（可能还没拿到设备就被判超时）；任何目标的 tag 或显式正值超过 `MAX_JOB_TIMEOUT_S` → 报错（上限是 core 常量，对所有目标同一个数，不经 config 传入）；被检查的是按取值次序解析出的有效预算，被 tag 盖住的显式缺省不检查；目标缺省自身不校验。三个缺省数值由 CLI 算出传入，覆盖顺序与数值归 [0034](./0034-detached-batch-reconciler.md)「job timeout」节与 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 2，本模块不复述；
- scope 内任一 scenario 标了 → 全 scope 继承；
- 同 scope 多个不同 `@timeout` 值 → 报错拒运行（一个 job = 一个预算，同 engine 冲突先例）；
- 值非**有限正数**（非数字 / `<=0` / `nan` / `inf`）→ 报错（标了 tag 就得给出预算——想走缺省就删 tag，非正值不静默改成别的预算）。`nan`/`inf` 须**显式**拒：`float()` 收它们（`nan`/`inf`/`1e400` 都不抛）且都不满足 `<=0`，而三路推进器一律用 `>` 比较 deadline/预算——nan 让比较恒 False、inf 是无穷预算，两者都把「标了 tag」静默变成「永不超时」（校验器用 `math.isfinite` 拦）。

### step 顺序 = 书写顺序，keyword 只决定派发

- worker 拿到的 steps **严格按 feature 书写顺序**，逐条执行；**keyword 不约束顺序、不触发重排**。
- 合法且要支持乱序：`Given→Then→When→Then`（现有 `features/wikipedia_assertions.feature` 就是真实样本）——Then 在 When 前 = 就在那个时点判定。Gherkin 关键字本不强制 Given/When/Then 顺序，我们忠于此。
- keyword 的唯一作用 = worker 派发（先查确定性注册表、命中走精确实现，含唯一的内建条目「导航」：Given / When 后整句只是一个地址；未命中时 `Then`→AI 断言+投票、其余关键字→AI 动作，见 [0024](./0024-worker-core-protocol.md)「worker 派发」/[0020](./0020-step-phrasing-default-ai-deterministic-scaffold.md) 第 3 条）。core 不消费 keyword 的顺序语义。
- **keyword 判不出 = 拒绝猜（fail-fast，首轮 code-health 逼出）**：gherkin Compiler 对 `*` 步骤与「无前驱非连接词」的首条 And/But 给 `type='Unknown'`（实测 gherkin 41.0）——此时派发语义无从判定，曾静默兜底成 Given，会把本该是断言的 step 当动作派发、断言永不执行（假绿方向的静默错标）。现抛 `FeatureContractError` 让用户写明关键字；有前驱的 And/But 照常继承、不受影响。回归护栏 `core/tests/test_plan.py` 的 fail-fast 两用例。

### id 派生（RunStore/RunReport 关联键：稳定 + 可追溯）

**id 是不透明标识符**：`scenarioId`/`scopeId` 只在 JSON / dict key / DB 表键（DynamoDB 与本机 SQLite 事件库；DynamoDB 事件表的键见 [0024](./0024-worker-core-protocol.md)「表键设计」）里用（全支持任意 UTF-8），core **不拿它当路径解析**。**不对 id 做 normalize**——清洗字符（空格→下划线、删非 ASCII 等）会把不同输入映射成同一输出、**制造撞名**，而撞名是静默灾难（schedule 归位错乱、DB 主键冲突），远比「id 含空格/中文」严重。故含空格/中文的 uri **原样保留**。需安全字符 id 的消费层由该层做**可逆**编码（urlencode 等、保唯一），core 一侧不做有损转换——已是既成事实：云端 job 输入对象的键里 scope_id 用 `quote(scope_id, safe="")`（[0033](./0033-iac-aws-backend-and-composition-wiring.md) 资源清单 3），RunReport 的 `#fragment` 锚点 id 用位置序号拼成纯 ASCII（见 [0027](./0027-runreport-aggregation-index.md)「①②双向锚点关联」，理由正是 scope_id 可含中文/冒号）。

**`uri` 约定 + 互异契约**：plan 把调用方传入的 `uri` **原样**用作 id 前缀，**不做路径解析**（plan 不碰 FS、无 base dir）。调用方（组合根/CLI）负责传**稳定可读且互异**的 `uri`。**plan 入口校验 uri 互异——重复 = 接口违约 → 报错**（同一文件喂两遍会撞 scenarioId、结果错乱；这是脏输入，fail-fast，不静默吞）。注意这与「跨文件同 `@scope` 合并」（领域语义、warning）**正交**：前者是 uri 重复（bug、报错），后者是不同 uri 但同 scope 值（有意、合并、warning）。收集去重等便利逻辑由调用方负责，core 窄腰只接 uri 互异的列表。**CLI 侧已履约**：组合根读完 feature 后按 `load_feature` 算出的 uri **保序去重**、并打一行点名被忽略路径的提示（`features/*.feature features/a.feature` 这类 glob 与显式路径并列同给不该撞库级违约）；去重键取 uri 而非原始路径字符串，免得调用方重抄一份路径归一规则（其单一事实源在 `load_feature`）。core 的报错**不是死分支**——uri 互异是库契约，其它调用方（未来 WebUI、直接喂字符串的 test）仍要守；被接受的代价是「路径写法归一不到同一 uri 的混写」两侧都不拦（同一文件的绝对路径与相对路径并列：CLI 去重键不同、core 按「不同 uri 即便内容相同 → 放行」，该文件的 scenario 跑两遍）。下文 id 规则统一以 `<uri>` 表示。

- `scenarioId`：`<uri>:<scenario行号>`；Outline 展开的多个 scenario 共享 scenario 行号，故各自再加 `:<example行号>` 消歧（行号取自 AST，见上「行号来源」）。
- `scenarioName`：Scenario 标题（`<placeholder>` 已插值）；Outline 展开的多个 scenario 若标题模板不含占位符会重名，故**追加 Examples 行标识**（实现用 `[@<example行号>]`，如 `登录 [@15]`）保证可区分、可追溯。
- `scopeId`：有 `@scope:X` → 用 `X`（干净 token）；无标 → 各 scenario 自成单元素 scope，`scopeId` **= 该 scenario 的 `scenarioId`**（直接复用，自动继承上面的 Outline `:<example行号>` 消歧，故未标之间天然不撞）。**两类键共用同一个 `scopeId` 命名空间**：`@scope` 的值撞上某条**未标 scope** 的 scenario 的 `scenarioId` → 报错（撞 `scopeId` = 状态 Map 只剩一个键、两个 job 只记得下一个终态与一份被点名的明细、claim 只过一个 = 静默丢结果，与裸 `@scope:` 同立场）。判据取两类分组键的**键集交**、与遍历顺序无关，且只比**当了分组键**的 id——那条 scenario 自己也标了别的 `@scope` 时它的 id 根本不当键，不误伤。
- `scopeName`：有 `@scope:X` → `@scope` 原值（可含空格/标点的人写名）；无标 → 取该 scenario 的标题（人写名），**不复用机器派生的 `scopeId`**（保持 name = 人写展示名的语义，对齐 [0024](./0024-worker-core-protocol.md)）。
- 行号稳定（feature 不大改即不变）、人可读出来源；更强稳定性靠 `@id:` tag，暂不做（见下「留口子不实现」/「重议」）。

### 一个 run 的规模上限：job 数、scope 标识与 scenario 标识的长度

- **规则**：一个 run 至多 500 个 job，每个产出的 Job 的 `scopeId` 与其中每个 scenario 的 `id`（scenario 标识）各至多 255 字节（按 UTF-8 计）。两个数都是 core 常量，两个执行后端同一个数，不经 config 传入。本模块在组装出 Job 列表之后检查：job 数按筛选之后的计，即这个 run 实际要执行的；scope 标识与 scenario 标识只查产出的 Job 及其中的 scenario，被筛掉的不查（与被筛空的 scope 不拦 tag 冲突同一取法，见上「`select` 谓词」条）。超出即抛 `FeatureContractError`，走计划阶段现有的拒绝出口：`plan`、`run`、`submit`（本机与云端两个后端）以同一句说明、退出码 2 结束，没有开始执行。超长的标识报错，不截断也不改写（有损转换制造撞名，理由同上「id 派生」）。标识编码不出 UTF-8 的（文件路径里有不是 UTF-8 编码的字节）没有字节数可比，同样报错、走同一个出口。
- **说明给出拆分或改名的办法**：job 数超出时，说明给出这次的 job 数、上限与拆成几个 run 的办法（用 `--scope` 或 `--tags` 各选一部分，或分别给出 `.feature` 文件）。标识超出时按来源说：`@scope` 的值超出，换一个较短的名字；scenario 标识（文件路径加行号，上「id 派生」）超出，用较短的相对路径给出 `.feature` 文件。标上 `@scope` 不改变 scenario 标识、绕不开这一项；未标 scope 的 scenario 的 scope 标识就是它的 scenario 标识，按 scenario 标识的说法报。
- **依据**：云端运行态是一条记录，DynamoDB 单条记录至多 400KB，一个 run 的全部 job 条目都在其中；结束写写不进时没有一方能结束这个 run（[0034](./0034-detached-batch-reconciler.md) 机制三②「条目大小」）。job 数上限的依据只有运行态这一条：提交记录在云端只把头留在 runs 表、jobs 整份放在 S3（[0030](./0030-realtime-persistence-seam.md) 决定六），jobs 对象的 job 数受这条上限约束，大小不受单条记录的上限约束。这条上限管的是这个 run 在 runs 表里的记录与 jobs 对象里的 job 数；worker 发出的事件各是 events 表里的一条记录，大小不随 job 数变，约束它的几条上限在 worker 协议（[0024](./0024-worker-core-protocol.md)「字段语义」节「单条事件的大小」条）。真实的表上实测，测到的最坏一格（设备会话 170 字节、scope 标识 255 字节）一条记录装得下 791 个 job；由各格的可装数反推，终态条目约为 scope 标识字节数加会话标识字节数加 92 字节；各格的实测数、反推的算法与结束写所带说明的长度只记在 0034 同一处。上限要成为不随用例内容变化的保证，进条目的每个可变长字段都要有上界：scope 标识的上界在本节，会话标识至多 255 字节在 worker 协议（[0024](./0024-worker-core-protocol.md)「输出」节「字段语义」的 `sessionId` 条），结束写所带说明里取自记录的值（写出版本、记录格式版本数、协议版本数）都按字节截断，整句长度有上界（[0031](./0031-job-lifecycle-states-and-severity.md) 决定三「结束写」小节；上界的字节数与最宽一格的余量见 0034 机制三②的实测项）。以下由这个式子推算：两个标识都取上限时终态条目至多约 602 字节，500 个 job 时每个条目可用约 817 字节（单条上限扣去 job 条目之外的部分之后均分）；被结束写结束的条目不带点名明细的标识而带一句说明，宽于 817 字节的只有运行定义不可用时被结束的执行中的 job（原因按 0034 机制三②实测项里已在真实的表上写成的那一句计，约 1080 字节），它们的个数受部署侧并发上限约束（[0034](./0034-detached-batch-reconciler.md) 机制四「`max_concurrency` 随 definition 走 + 推进器侧 cap」，现为 20），多出的约 5KB 由其余条目留下的余量抵过：同一句结束的没有启动的 job 约 775 字节，其余条目更窄，所以上限之内结束写装得下。约 1080 字节、约 775 字节与约 5KB 三个数取决于原因句的长度：整句的上界随这几句原因的实装定下，这段推算随之重新核对，与 0034 机制三②实测项里 error 变体那一格的重新核对一并更新；两种结束写各取自己最宽的组合在真实的表上整条写成，是 0034 机制三②的实测项。取 500 而不是 1000：1000 个 job 在会话 64 字节、scope 标识 255 字节时已装不下，两个标识的上限之内保证不了；500 个 job 足够现实使用。
- **scenario 标识的依据是事件的大小**：scenario 标识不进运行态，它出现在 scenario 与 step 的每条事件里，本节给它定上限，是 worker 协议里约束单条事件大小的几条上限之一（[0024](./0024-worker-core-protocol.md)「字段语义」节「单条事件的大小」条）；scope 标识的上限同时也是其中一条。
- **两个后端同一个数**：本机后端没有这条存储限制，仍取同一个数，是为了同一条产品规则，即执行方式不改变判定：同一组用例在两个后端要么都能执行，要么都在计划阶段被拒。这条规则成立，也因为在单条记录一级，云端没有只在它那里出现、随用例内容变化的大小上限：提交记录的 jobs 不进 runs 表（上「依据」），单条事件受几条上限约束，按实测的量级远小于单条上限（0024 同一条；样本的量级，不是逐字段推出的上界）。单条记录之外，一个 run 的事件总数随 scenario 与 step 的数目增长，入口不限这两项；推进 Lambda 每次调用全量读这个 run 的事件，它的内存与限时对事件多的 run 留有多少余量，待部署之后实测（推进 Lambda 的内存同样按部署之后的实测定，[0033](./0033-iac-aws-backend-and-composition-wiring.md) 资源清单 12）。
- **被拒：云端提交时按各字段的上界估算记录大小、超出再拒**。每个进条目的字段都要先有上界才估得出；判据随存储布局落进 adapter，条目形态一变规则就跟着变；两个后端的规则因此不同，用户从用例本身看不出能不能执行。
- **被拒：只给云端设上限**。同一组用例一个后端能执行、另一个后端被拒，判定随执行方式变化。

## 第三方库 seam（gherkin-official 藏在 parse 后）

- core 只认我们的领域模型 `{id,name,steps[{index,keyword,text,argument?}]}`；**gherkin 的 pickle dict 形状不外泄**到 core 其余部分。
- **`argument` 是 parse 重映射成的自有形状、不透传 pickle 子 dict**：实测 pickle 的 argument 是 `{docString:{content}}` / `{dataTable:{rows:[{cells:[{value}]}]}}` 这类 gherkin 内部结构；parse 把它归一成我们自有的简洁形状（如 `{kind:"docString", content}` / `{kind:"dataTable", rows:[[cell…]…]}`），避免 pickle 形状经 argument 漏进领域模型。
- 这是个 seam，但**性质 = 单实现（gherkin-official）+ 防御性封装**，**非** [0024](./0024-worker-core-protocol.md) `Engine` port 那种「两个真 adapter」的 seam（那里 engines/midscene/novaact 是两个真实现）。立得住靠两个理由：① [0024](./0024-worker-core-protocol.md) 的 step 领域模型 ≠ pickle 形状，本就要转换层；② 本项目有被第三方解析库行为坑过的教训（cucumber 补丁 [0021](./0021-local-cucumber-patch-step-keyword-disambiguation.md) → 已退役、core 自解析 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)），把库行为收在一个接口后，升级/适配/替换只动 `parse` 内部。（下条的升级回归比对是**同库版本迁移**，非引入第二个解析器实现。）
- 版本（依赖声明）：**core 子工程依赖 `gherkin-official>=31.0.0`，直接用顶层导出 `from gherkin import Parser, Compiler`**（下限 31.0.0 = 该顶层导出的最低版；**不钉具体小版**，实解析版本以 `uv.lock` 为准）。导入名 `gherkin`。（novaact 子工程**不依赖 gherkin-official**——worker **不 import gherkin**、不解析 `.feature`（解析是 core 的事，[0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)），故 core 用哪版 gherkin 与 worker 无版本耦合。）**不依赖 pytest-bdd 的内部解析符号**（已随 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md) 退役，且是非公开 API）。Parser→dict、Compiler→pickles 这套核心契约跨大版本稳定；升级前跑 `core/tests/test_plan.py`（含解析用例），升级后用同一 feature 回归比对一次。

## test cases（护栏，本模块强制）

「三类全支持」必须有测试背书（否则边角易漏）。覆盖：

- Background 前插每个 scenario；
- Scenario Outline 按 Examples 多行展开 + `<placeholder>` 插值；**且展开后 N 个 scenario 的 id 与 name 各自可区分**（id 靠 `:<example行号>`；name 追加 Examples 行标识，避免 N 个同名）；
- DataTable / DocString 进 step `argument`（重映射成自有形状，非 pickle 子 dict）；
- 乱序 `Given→Then→When→Then`（保序、不重排）；keyword 由 pickle `type`（Context/Action/Outcome）映射成 `Given/When/Then`；
- 跨文件相同 `@scope` 合并（+ warning）；
- **重复 uri → 报错**（接口违约；与上一条跨文件 `@scope` 合并正交：那是 warning、这是 error）；不同 uri 即便内容相同 → 放行；
- 同一 scope 多个不同 engine → 报错；
- 一个 scenario 多个不同 `@scope` 值（feature 级传播 + scenario 级）→ 报错；feature 级 `@scope` 传播（无冲突时）→ 正常归一个 scope；
- scope 缺省 engine → 用 defaultEngine；scope 内任一 scenario 标了 → 全 scope 继承；
- 测试目标（[0048](./0048-test-targets-device-and-ui-kind.md) 决策 2）：`@device` / `@app` 按 engine 同样的三条规则归约（排在后面的成员标了、feature 级标了都对整个 scope 生效；不标即桌面网页）；同一 scope 多个 `@device` 或多个 `@app`、`@device` 取值不是 android / ios（含 `@device:desktop`）、`@app` 用在桌面、别名查不到或缺本平台条目 → 报错；plan 形态不带 `device_request`；
- 同一 scope 多个不同 `@timeout` → 报错；`@timeout` 非数字 / `<=0` / `nan` / `inf`（含 `1e400` 溢出成 inf）/ 超过上限 → 报错；
- timeout 缺省兜底 + tag 优先（同一批里标了 `@timeout` 的 scope 走 tag、未标的走 `defaultJobTimeout`）；无 tag 又无显式值 → 桌面 scope 取桌面缺省、设备 scope 取设备缺省；非正显式值 → 任何目标都取产品上限、不报错；tag 或显式正值超过上限 → 报错、被 tag 盖住的超限显式值不报错；设备 scope 的 tag 或显式值低于下限 → 报错；产出的预算恒为有限正数；
- 未标 scope 的 scenario → 各自独立成 job（含未标 scope 的 Outline → N 个 job 不撞 id）；
- **`@scope` 的值撞未标 scope 的 scenario id → 报错**（同文件 / 跨文件、named 在前与在后共四种顺序都报，钉死判定与遍历顺序无关）；值等于某条**自身已标 `@scope`** 的 scenario 的 id → 不报错（钉死不误杀）；
- 裸 `@scope:` / `@engine:` / `@timeout:` / `@device:` / `@app:`（空值）→ 报错，且消息带 `uri:line` 定位；
- Rule 内嵌 scenario：行号经 `astNodeIds` 下钻 Rule 回查到真实行 → 多个 Rule 场景 id 互异、不塌成 `<uri>:None`；
- `select` 谓词（[0041](./0041-agent-facing-cli-affordances.md) 决策一）：筛后 scope 的 engine/target/timeout 与全量解析逐字一致；整组被筛空的 scope 其 tag 冲突不拦本次迭代；
- 一个 run 的规模上限：500 个 job 通过、501 个被拒，说明带这次的 job 数与上限；全量超过 500 而筛选之后不超过 500 时通过；`@scope` 的值 255 字节通过、256 字节被拒（含多字节字符，按 UTF-8 字节数而不是字符数判）；scenario 标识 255 字节通过、256 字节被拒，未标与标了 `@scope` 的 scenario 都查（给超长的未标 scope 的 scenario 标上 `@scope` 之后仍被拒，说明给出较短路径的办法）；被筛掉的超长 scope 与 scenario 不拦；
- id 派生稳定可追溯。

## 现在做 / 留口子

- **现在做**：上文已描述的全部（v1.0 起；`@timeout` 随 [0034](./0034-detached-batch-reconciler.md)、`select` 随 [0041](./0041-agent-facing-cli-affordances.md) 决策一、测试目标随 [0048](./0048-test-targets-device-and-ui-kind.md)、一个 run 的规模上限随云端运行态的记录大小约束（[0034](./0034-detached-batch-reconciler.md) 机制三②）与单条事件的大小规则（[0024](./0024-worker-core-protocol.md)「字段语义」节「单条事件的大小」条）追加）；边界由下条「留口子不实现」界定。
- **留口子不实现**：`@id:` 显式 id tag；Rule 层级的特殊处理（Compiler 已展开；parse 仅为行号回查下钻 Rule 内节点，不把 Rule 概念暴露到领域模型）；feature 级 tag 的更多语义（现有 `@scope`/`@engine`/`@timeout`/`@device`/`@app`，后两者见 [0048](./0048-test-targets-device-and-ui-kind.md) 决策 2）。

## 重议

- 若 Gherkin 特性展开行为随 gherkin-official 升级变化 → 只动 `parse` 内部 + 回归 test cases。
- 若出现 id 跨运行不稳的真实痛点（feature 频繁改行号）→ 引 `@id:` tag。

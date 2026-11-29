# 0042. step 级机读证据（evidence）与 `gherkai explain`

> **Status:** Accepted（2026-09-11）—— [0051](./0051-device-session-lifecycle-and-app-distribution.md) 引入的加法已在本篇原位登记：决策四的 scope 级 error 后合成的 SKIPPED（0051 决策 4，桌面会话预热失败同样产生）；设备目标的例外（0051 决策 8）——决策一（失败的确定性与导航 step 也产 evidence、schema 1 加设备键）、决策二（设备 step 的界面快照采集计入 job 墙钟）、决策四（`step_kind`）、决策五（`device_session` 只作链接）。这一篇描述的设计有一部分尚未实装，code 跟上之前，实际行为以 code 为准。

## 背景

失败证据目前只给人看。一个 step 判 failed / error 之后，能拿到的东西是：

| 引擎 | 原生产物 | 体量 | 机读内容在哪 | 现有 ref |
|---|---|---|---|---|
| Nova Act | 每个 act 一个 `act_<id>_<prompt>.html`；配套 `_trajectory.json` **只在 act 正常返回时落盘**（SDK 的写盘闸门是「结果非空且有 step」；act 抛错时只有 .html，异常对象的 `metadata.trajectory_file_path` 照给路径但文件不存在；唯一例外是 schema 不匹配——结果已就绪才抛，json 仍写） | json 约 300 KB / act（主体是 base64 截图） | json 的 `steps[*].program.calls[name=think].kwargs.value` 是模型逐步推理原文；`steps[*].active_url`、`steps[*].image` | 只指 `.html`（kind=trajectory）；`.json` 随即时上传一起进了产物目录，但无人引用 |
| Midscene | 每个 scope 一个 report html | 约 2.3 MB | 内嵌若干 `<script type="midscene_web_dump">`，`Insight` 类 task 有 `thought` | 指 html（kind=report） |

另外两件事实：

- **step 级失败原因的文字在 core 里丢了。** worker 的 `step_done` 带 `message`（如「AI 断言未过多数票（0/1）：<断言文>」「ActError: …」），`wire` 解析进 `StepDone.message`，但 `StepResult` 没有 `message` 字段、归约时不搬，`jobs/*.json` 的 step 只剩 `error_type` 与链接。只有 job 级失败（超时 / fail-fast / 起 worker 失败）有 message。
- **两引擎的 AI 断言只拿布尔**（Nova `act_get(BOOL_SCHEMA)`、Midscene `aiBoolean`），「为什么判否」只存在于引擎产物里的模型推理文本。

对人，这套够用：点开 html 看。对驱动本工具的 AI agent（[0041](./0041-agent-facing-cli-affordances.md) 的读者），这是排障链上最大的洞：要么教它两套 SDK 内部格式、读兆级文件自己抠，要么它只能看到「failed」两个字。

## 决策

### 一、evidence：worker 在 step 边界产一份 gherkai 自有 schema 的机读证据，挂 step 级 ReportRef（kind=`evidence`）

**谁产**：worker。引擎知识按 [0022](./0022-bdd-runner-retired-core-parses-thin-worker.md)/[0027](./0027-runreport-aggregation-index.md) 只住 worker，而 step 结束那一刻 worker 手里有能拿到的全部材料：Nova 是本 step 各**正常返回**的 act 刚写盘的 trajectory json（抛错的 act 无 json，见背景表）；Midscene 是 `agent.dump.executions` 里本 step 新增的 execution（内存活对象，抛错的 task 仍在数组里、带 `errorMessage`）。**不是** CLI 事后去解析 SDK 产物（见被拒方案）。

**产什么**：每个跑过 AI 的 step 一份 `evidence.json` + 若干截图文件，schema 由 gherkai 定义、两引擎格式相同。**设备目标的例外**（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8）：AI step 各状态都产，含 step 前核对失败、本 step 没调 AI 的情形（`acts: []`）；判为 failed 或 error 的确定性与导航 step 也产一份（`acts: []`），passed 的不产；字段在 `schema_version` 1 上加键——`step_kind`（`ai` / `deterministic` / `navigation`）、顶层 `url` 与 `url_missing`（`no_web_context` / `not_applicable` / `timeout` / `error`）、`controls{items[{type, id, text, a11y_id}], total, truncated}` 与 `controls_missing`、`page_source`（独立文件的 URI，走截图的后台队列）与 `page_source_truncated`；控件摘要与原始控件树只在 failed / error step 上采集，由界面接缝在 step 末采好交给 evidence 模块（[0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 2），evidence 模块保持纯映射、不发 WebDriver 命令；`controls`、`page_source`（独立文件）与顶层 `url` 写盘前都经脱敏出口处理，规则同时覆盖 XML 实体转义形态（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 11）。「act」在此指**一次 AI 调用**（Nova 的 `act`/`act_get`，Midscene 的一次 `ai*`），是 evidence 这份引擎侧产物的结构词，不是 domain model 的字段——与 0027「`act_count` 不进 model」不冲突。

```jsonc
{
  "schema_version": 1,
  "engine": "novaact" | "midscene",
  "scope_id": "...", "scenario_id": "features/login.feature:12", "step_index": 1,   // step_index = scenario 内 0 起的书写序号
  "step": { "keyword": "Then", "text": "页面显示「登录成功」" },
  "status": "passed" | "failed" | "error",      // 与本 step 的 step_done 一致（冗余是为了文件自包含）
  "message": "AI 断言未过多数票（0/1）：…" | null,
  "acts": [
    {
      "index": 0,
      "prompt": "页面显示「登录成功」",         // gherkai 交给引擎的指令（step 文本 + 多行参数），不含 SDK 追加的输出格式样板
      "vote": true | false | null,               // 本次调用计入判定的那一票；null = 本 act 不是投票调用（When/Given 的动作）
      "url": "https://…" | null,                 // 调用结束时的页面 URL（Nova = 末 frame 的 active_url；Midscene = worker 取 page.url()）；写盘前对整份 JSON 经脱敏出口处理（ADR 0035 决策 5 的三条规则：userinfo 段、签名类查询参数与隧道令牌参数的值、Device Farm 端点 /remote-endpoint/ 之后的路径令牌换成 ***）
      "frames": [                                // 引擎内部逐步观察-思考-动作；Nova = TrajectoryStep，Midscene = ExecutionTask
        { "url": "https://…" | null,             // 逐 frame URL 仅 Nova 有；Midscene 的 task 不带 URL → null
          "thought": "I am on the login page. … Returning false." | null,
          "actions": [ { "name": "agentClick", "args": { "box": "…" } } ],   // args = 引擎原样透传的对象，内部键随 SDK
          "screenshot": "file:///…/act-0-frame-4.jpg" | "s3://…" | null }   // 只有被截图策略选中的 frame 非 null
      ],
      "result": <引擎原生返回值原样> | null,     // Nova = return call 的 kwargs；Midscene = 末 task 的 output。仅供阅读，判票看 vote
      "error": "ActError: …" | null,
      "time_worked_s": 9.8 | null                // Nova 的计费量；Midscene 恒 null（其 per-task timing 是另一种量、不混用）
    }
  ]
}
```

字段全部**可选容缺**（缺 → `null` / 空数组），schema 只承诺键名与类型，不承诺每个引擎每次都填满。**error act 的契约**：act 抛错 → 该 act 的 `error` 非空、`prompt` 与 `time_worked_s`（异常 metadata 带）仍填；Nova 侧 `frames: []`（SDK 不落 json），Midscene 侧 frames 通常仍在——但抛错早于 SDK 记下任何 execution（如指令刚发出就断连）时，Midscene 也只留一条只带 `error`、`frames: []` 的 act。这是 SDK 事实、不是抽取失败，`explain` 不报 `evidence_missing`。两引擎在 error step 上**填充不同**，消费端别把空 frames 当 bug。

**引擎映射**（SDK 耦合唯一允许存在的地方：各引擎一个纯函数、用真产物裁成的 fixture 钉住；判别一律按**值**，不按 SDK 的布尔标志——Nova 的 `is_tool` / `is_return` 在真产物里对所有 call 都是 False，按它判会静默取空）：

| evidence 字段 | Nova Act | Midscene |
|---|---|---|
| 来源 | 该 act 的 `_trajectory.json`，路径取 `result.metadata.trajectory_file_path`（沿用 worker 现有的收集逻辑；**不用**公开属性 `ActResult.trajectory_file_path`——会话未开 `replayable` 时它返 None 并喷 SDK 警告，`act_get` 的结果重建时更是恒 None）。**按普通 dict 用 `.get` 链读**；SDK 侧写出它的 pydantic 模型在私有 `impl/` 目录，仅作阅读指针、不 import、不 `model_validate`（其字段无默认值，一处漂移就整份 ValidationError，与「逐字段容缺」相悖） | step 末读 `agent.dump.executions`（公开属性），按 step 起点的数组长度切出本 step 新增的 execution。**不用** `addDumpUpdateListener`：同一 execution 每加一个 task 就回调一次，需去重。**不从 `@midscene/core` import 类型**：`evidence.mts` 自写只含所用字段的结构类型，SDK 耦合只留在这一个模块；格式漂移由真产物裁成的 fixture 守、读取逐字段容缺（决策六），不靠 SDK 的类型声明。`@midscene/core` 成为与 `@midscene/web` 精确锁定同一版本的声明依赖后（[0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 7）这一结论不变 |
| act | 一个 trajectory 文件（一次 act / act_get；N 票断言 = N 个 act） | 一个 execution（一次 `aiAct` / `aiBoolean` / `aiQuery`） |
| act.prompt | worker 自己构造的指令串（同送给 `act` 的那个）；**不取** json 的 `prompt`——`act_get` 时 SDK 在尾部追加了 `, format output with jsonschema: {...}` | worker 自己构造的指令串；`execution.name` 形如「Act - <指令>」「Boolean - <断言>」，是 SDK 展示名、不当真值 |
| act.vote | `bool(r.matches_schema and r.parsed_response)`，与 `step_done` 的票源同一表达式（不要用 `result` 反推：模型回非 JSON 或不过 schema 时 `matches_schema=False` 记 no，而 return call 的 kwargs 里仍留着看似为真的原文） | `aiBoolean` 的返回值 |
| act.url | 末 frame 的 `active_url` | step 末取一次 `page.url()`（同 step 各 act 共用；同一 step 内页面通常不变）；设备目标上由界面接缝采集的快照提供，无可用网页上下文时为 null 并以顶层 `url_missing` 说明（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8） |
| frame | `steps[i]` | `tasks[i]` |
| frame.url | `steps[i].active_url` | null（`uiContext` 只有 shotSize / dpr / screenshot） |
| frame.thought | `steps[i].program.calls` 中 `name == "think"` 的 `kwargs.value`（多个则换行拼接） | `tasks[i].thought` 非空则取之；否则回落 `tasks[i].output.thought`（真产物：`Insight/Boolean` 的推理在 `thought`，`Planning/Plan` 的推理在 `output.thought`；`Planning/Locate` 带空串、`Action Space/*` 无 → null，按值判非空） |
| frame.actions | `calls` 中 `name` 不为 `think` / `return` 者：`{name, args: kwargs}`（如 `agentType`、`waitForPageToSettle`、`takeObservation`） | `{name: "<type>/<subType>", args: param}`（如 `Planning/Plan`、`Planning/Locate`、`Action Space/Tap`、`Insight/Boolean`） |
| frame.screenshot | `steps[i].image`（data URL base64 jpeg）解成 `act-<i>-frame-<j>.jpg` | **不读 `.base64`**：SDK 在每个 task 更新后即 flush 报告，inline 模式下把 `ScreenshotItem` 的 base64 置空、之后读它会对多 MB 的 report.html 做同步全文扫描且找不到即抛。改为给 agent 传 `persistExecutionDump: true`，SDK 把每张截图落成独立文件 `<MIDSCENE_RUN_DIR>/report/screenshots/<id>.<ext>`；evidence 按 `screenshot.id` + 扩展名拼该路径引用，零解码零复制。取哪张：优先 `tasks[i].recorder` 中 `timing === "after-calling"` 的（动作**后**；只有每轮 plan 的末个 task 有），否则 `tasks[i].uiContext.screenshot`（动作**前**）。同一 `ScreenshotItem` 会跨 task 共享（300 ms 复用缓存、只有 Insight 类 task 强制刷新）→ 多个 frame 可指同一 uri。副作用：`persistExecutionDump` 还会在 report 目录写 `<n>.execution.json`，随 scope 末整目录 flush 一并上传，接受 |
| act.result | `calls` 中 `name == "return"` 者的 `kwargs` | 末个 task 的 `output`（`Insight/Boolean` 的 `output` 即该票的布尔） |
| act.error | act 抛出的异常压成**一行** `类型: 信息`（SDK 异常带 `.message`、且它按下文「一行化规则」处理后不是空串时取它，否则取 str()；按该规则取首个非空行、折叠空白、先脱敏再封顶 300 个码点。真跑暴露：`ActTimeoutError` 的 str() 是十几行 repr 加反馈链接，整段进 message 会把 run 文本 / explain / jobs json 的「原因」撑开；同一函数也产 `step_done.message`） | `tasks[*].errorMessage` 首个非空（「非空」指按下文「一行化规则」处理后不是空串），**过与 Nova 同一条一行化规则**；都没有则末个 act 兜住本 step 抛出的异常（`类型: 信息`，同规则、同一份文本也作 `step_done.message`） |
| act.time_worked_s | `metadata.time_worked_s` | null |

**一行化规则（两引擎逐字相同）**。上表 `act.error` 两列与决策三的 `step_done.message` 用同一条规则；worker 把异常文本或服务端返回的多行文本压成一行、嵌进其他消息的地方（如会话预热失败消息里的原因、设备会话消息里 Device Farm 给出的原因）也用它。各处只有封顶长度可以不同（失败原因 300 个码点），一行化本身不随封顶变。封顶长度（第 4 步截断取的 N 个码点）计的是**信息段**（压成一行的异常信息或服务端文本）：`类型: 信息` 的类型前缀在一行化与截断之后再拼上、不计入 N，带前缀的字段因此最长为 N 加类型名与 `: ` 的长度；类名长短随引擎与 SDK 而异，前缀若计入 N，信息段可用的长度就随类名变，同一段信息在两侧会截在不同位置。类型名取异常的类名（Midscene 取异常的 `name` 属性，惯例上即类名），属标识符、不含空白与换行，所以不过一行化，拼上前缀后整个字段仍是一行。**两侧写法一致是要求**：同一份 feature 在两个引擎上跑，`explain` 与报告页的「原因」不该一侧一行、另一侧上千字符（Playwright / Midscene 异常的 `.message` 与 SDK 的 `errorMessage` 惯常拖着多行 call log），同一段异常文本也不该在两侧得出不同的一行。规则按序四步，「行」与「空白」都只认下面显式列出的字符，不用任一语言的缺省语义：

1. **分行只认 CR、LF 与 CRLF**：按正则 `\r\n|\r|\n` 切分（CRLF 先匹配，算一个分隔）。
2. **取首个非空行**：空白字符集 W 为 U+0009 到 U+000D、U+001C 到 U+0020、U+0085、U+00A0、U+1680、U+2000 到 U+200A、U+2028、U+2029、U+202F、U+205F、U+3000、U+FEFF，两侧写成同一个字符类字面量 `[\x09-\x0d\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]`（Python `re` 的 str 模式与 JS 正则对这串转义的解析相同，JS 带不带 `u` 标志都一样；两侧都写转义、不写字符本身：U+2028 与 U+2029 是 JS 源码的行终止符，原样写进 JS 正则字面量即为语法错误）。按原顺序取第一个含 W 以外字符的行；没有这样的行，结果为空串（空值语义由调用方定）。
3. **折叠空白**：该行内 W 字符的每个连续段替换为一个 U+0020，再去掉首尾的 U+0020。
4. **先脱敏再截断**：脱敏按 [0035](./0035-local-app-testing-via-tunnel.md) 决策 5（截在 userinfo 中间会丢掉 `@`、让脱敏规则失效）；截断按**码点**取前 N 个、不按 UTF-16 码元（切在代理对中间会留下孤立代理项，下游把它写进 jobs json / 报告页时 utf-8 编码直接抛，该 run 的判定明细整体落不下去）；截断恰在词间空格之后时去掉末尾这个 U+0020（脱敏不引入空白，所以末尾至多一个），否则下文「交给两种语言的缺省处理都不再变化」不成立，CLI 的防御性折叠会去掉它，run 文本与 jobs json 差一个空格。

**为什么要显式字符集**：规则原先只写「首个非空行、折叠空白」，「行」与「空白」由两侧各自的缺省语义决定（Nova 用 `str.splitlines()` / `str.split()` / `str.strip()`，Midscene 用 `split(/\r\n|\r|\n/)` / `\s` / `trim()`），而两种语言的缺省集合天然不一致（在 CPython 3.9 与 3.13、Node 22 上逐码点枚举核对）：Python 的 `splitlines` 在 CR、LF 之外还把 U+000B、U+000C、U+001C 到 U+001E、U+0085、U+2028、U+2029 当行分隔；Python 的 `isspace` 比 JS 的 `\s` 多 U+001C 到 U+001F 与 U+0085、少 U+FEFF（JS 的 `trim()` 与 `\s` 是同一集合；Python `re` 的 `\s` 对 str 模式与 `isspace` 是同一集合，所以 Python 侧改用正则 `\s` 也不能消除差异）。两侧按缺省语义写的实现因此给出不同结果：`A\u2028B` 在 Nova 得 `A`、在 Midscene 得 `A B`；`A\x85B` 在 Nova 得 `A`、在 Midscene 原样保留 U+0085；`A\x1fB` 在 Nova 得 `A B`、在 Midscene 原样保留 U+001F；开头的 U+FEFF 在 Nova 保留、在 Midscene 被去掉。JS 侧同样写显式字面量、不用 `\s`：W 含 `\s` 以外的字符，且 `\s` 里的 Unicode 空格分隔符部分随引擎所带的 Unicode 版本变化（U+180E 在 Unicode 6.3 之前属于它）。

**W 取两种语言缺省空白集的并集**（Python `isspace` 集合与 JS `\s` 集合之并），它也包含任一语言缺省分行认作行分隔的全部字符。所以输出里除词间的单个 U+0020 外不含 W 的字符，交给两种语言的缺省处理都不再变化：Python 的 `" ".join(s.split())` 与 `s.splitlines()`、JS 的 `s.trim().split(/\s+/).join(" ")` 与按行切分都得到原样的一行。CLI 文本渲染对 step 原因与 `act.error` 另做一次按 Python 缺省语义的空白折叠（防御性），它对按本规则产出的原因因此不起作用，这类原因在 run 文本、`explain` 文本与 jobs json 里逐字相同。这个集合与 [0020](./0020-step-phrasing-default-ai-deterministic-scaffold.md) 地址模式的空白集（U+0009 到 U+000D、U+0020、U+00A0、U+3000，不含 U+001C 到 U+001F、U+0085 与 BOM）不同：那里判的是整句是否恰为一个地址、地址在哪里结束，这里要的是输出在两种语言下都只有一行，两个集合用途不同、不合并。用显式字符类代替 `\s` 的做法与 0035 决策 5 脱敏规则的停止字符一致。

**被拒方案**：①两侧各用语言缺省（旧形态）：即上述分歧。②W 只取 JS 的 `\s` 集合、Python 侧照它写：Python 侧不再处理它原本当作行分隔或空白的 U+001C 到 U+001F 与 U+0085，这些字符留在输出里，而 Python 读者的 `splitlines` 与 CLI 的防御性折叠都把它们当行分隔或空白，输出对 Python 读者不再是一行，CLI 文本也与 jobs json 不一致。③分行取 Python `splitlines` 的集合：U+2028、U+000B 一类分隔符之后的文本整段丢掉，而实际的多行异常文本（SDK 异常的 repr、call log）都以 LF 或 CRLF 分行；把这些少见分隔符当空白折叠同样保证只有一行，还留住了它们之后的文本（仍受封顶约束）。

**对拍**：跨语言夹具 `engines/fixtures/one-line-text-cases.json`（[0013](./0013-cross-engine-sharing-boundary.md) 所说的跨引擎测试数据），两引擎里每一份一行化实现的测试都读它、逐条相等。每条给输入、封顶长度与期望；用例覆盖 W 的每个字符（词间与行首尾）、三种行分隔、Python 缺省认作行分隔而本规则不认的字符（在行内折叠成空格）、开头的空行与全空白行、W 之外看似空白的字符（U+200B、U+180E、U+2060，原样保留）、全由 W 组成的输入（得空串）、带凭据的地址落在截断边界、非 BMP 字符落在截断边界、截断恰在词间空格之后。

**截图策略（有上界）**。单次 AI 调用的帧数由引擎 SDK 的默认步数上限封顶（Nova = 30，worker 不改它），每帧一张截图，再乘 `--assertion-votes`（取 1 到 5，[0014](./0014-ai-first-assertions.md)「现状与未决」），截图不设上界时，Nova 的单个 failed Then 至多 150 帧（每次 30 帧乘 5 票）、按 100 到 200 KB/帧即 15 到 30 MB。故：**frames 列表保留全部 frame 的 thought / actions / url（文本很小），只有 `screenshot` 受限**——failed / error step 每个 act 最多 K = 3 张（末帧、首个含 thought 的帧、出错帧，去重后取前 K；**Nova 侧只有前两项**——frame 自身不带错误标记，抛错的 act 又无 frames（见上「error act 的契约」），无「出错帧」可选，K 仍按 3 留作上界），每 step 总数再封 M = 12；passed step 每 act 只留末帧一张。Midscene 侧按 `ScreenshotItem.id` 去重后计。`--no-report` 方式（`GHERKAI_NO_ARTIFACTS=1`，[0037](./0037-distribution-and-packaging.md) 决策 3）不产 evidence，且此方式下 Midscene 关了 `generateReport`、`persistExecutionDump` 随之不设（SDK 禁止二者组合）。

**落哪、怎么传**。evidence 落在**各引擎自己的产物目录**下：Nova `NOVA_LOGS_DIR/evidence/<scenario 键>/step-<n>/`，Midscene `MIDSCENE_RUN_DIR/evidence/<scenario 键>/step-<n>/`；目录内 `evidence.json`，Nova 的截图 `act-<i>-frame-<j>.jpg`（Midscene 的截图是 SDK 落在 `report/screenshots/` 的文件，只引用）。**`<scenario 键>` 由 `scenario_id`（`<uri>:<行>[:<example 行>]`）派生，不用显示名**：标题不唯一（同文件重名只靠 id 区分、`@scope` 又允许跨文件合并成一个 job），且产物目录按 run 共享、S3 key 按相对 run 目录镜像，同一 run 内所有 scope 共用这一命名空间；派生必须确定性且不二次撞名（分隔符转义 + 尾附 id 短哈希），撞了 key 的表现是 evidence 静默互相覆盖、`explain` 读到另一条 scenario 的 thought 且无从察觉。放在引擎目录内的理由：两引擎上传器的 S3 key 都相对各自 run 目录算，复用 [0029](./0029-engine-artifacts-to-s3.md) 的上传器（key 计算、幂等去重、scope 末整目录递归 flush）而不引入新的注入 env 与上传根。**不是零改动**：① 两引擎的后缀→Content-Type 映射原只有 `.html`，`.jpg` / `.json` 会落成 `binary/octet-stream`、浏览器直开变下载，故各加 `.jpg`/`.jpeg` → `image/jpeg`、`.png` → `image/png`、`.json` → `application/json`，设备目标的原始控件树文件（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8）另加 `.xml` → `application/xml`（目前只有 Midscene 产出，Nova 的映射照样列出，两份映射才不漂移；两边同规则同步改）；② 上传器加一个「只算 ref 不上传」的方法（Nova `ref_for(path)`、Midscene `refFor(path)`），见下。

**上传时机分两类**。`evidence.json` 的 ref 必须随 `step_done` 走 → emit 前经 `to_report_ref` 即时上传拿 ref。**截图不在判定临界路径上传，但也不等到 scope 末**：URI 用上传器同一 key 规则确定性算出（`ref_for`）写进 evidence.json；`step_done` **发出之后**把截图路径交给上传器的**后台队列**（单线程 FIFO、顺序上传、同一 key 规则、成功记入已传集合让 flush 跳过、失败重试一次后记一行日志放弃），主流程立即进下一 step。scope 末与三条提前退出路径（停止信号 / 网络耗尽 / 异常）都对队列做**有界排空**（scope 末 30 s、退出路径 6 s，见下），flush 只兜漏网。**有界的是队列排空、不是 flush**：排空超时后转静默的只有队列线程，scope 末的整目录 flush **不受**该放弃标志约束——排空超时正是「只兜漏网」最该生效的一种情形，若 flush 也被它 gate 掉，整目录一个字节都不再传、也不删（产物随容器盘销毁即永久丢）。被接受的代价：退化网络下 scope 末的墙钟只由「per-file 超时 × 剩余文件数」定界，不再由排空预算定界（[0029](./0029-engine-artifacts-to-s3.md)「上传必须套超时」的有界性论证按此校准）。理由：把 K × 票数次 PutObject 压在判定临界路径上会把已成的判定拖在网络上（[0029](./0029-engine-artifacts-to-s3.md)「上传套超时、退出时间有界」同向），而只靠 scope 末 flush 又有两面风险——中断路径不 flush、正常路径的 flush 原为单次无重试的 best-effort，一次 S3 抖动就是一个永久 404 的 URI（本 ADR 起 flush 与后台队列共用「失败重试一次」，见影响面）。后台队列让字节在下个 step 跑完前多半已到 S3，中断时只剩最后一个 step 的一两张在途；残余风险收窄到「进程被硬杀的那几秒」。**排空的位置守「会话释放优先」**（[0024](./0024-worker-core-protocol.md)）：Nova 在 `_run_session` 释放会话之后、Midscene 在 `shutdownSequence` 的 cleanup 之后，与既有的中断兜底提前上传并列，best-effort、不抛。退出路径的排空预算计入 grace：Nova 落在 worker 侧 margin 内，Midscene 自报的下限相应上调（收尾加数多一项；[0032](./0032-fargate-execution-environment.md) 的 grace 组成随之多一项）。本机后端的 `file://` 上传器是 no-op，队列与排空都直接返回。

**怎么挂**。evidence.json 的 ref 作为 `{kind: "evidence", ref, label: "evidence"}` **追加**进该 step 的 `step_done.reportRefs`（Nova 现有的 trajectory 挂载是整体赋值，两者不能各自赋值互相覆盖）。截图 URI **只写在 evidence.json 内**，不进 reportRefs。协议不变：`ReportRef.kind` 本就是引擎自报的开放字符串（[0027](./0027-runreport-aggregation-index.md)）。**接受的连带影响**：evidence ref 经既有 `collect_report_index` 自动进 manifest 与 index.html 的产物导航节（每个 AI step 多一行 `[evidence]` 链接、计数上升），以及 `run` 文本输出的 step 行下——这正是人/agent 找到证据的入口。

### 二、evidence 是 best-effort，对判定零影响——这是对既有规则开的一个具名例外

evidence 的抽取、落盘、上传任一环失败 → worker 日志一行、本 step 不带 evidence ref，`step_done` 的 status / votes / cost / message 照常发。

**这是例外、不是沿用**：[0029](./0029-engine-artifacts-to-s3.md)「reportRef 指向的文件」条规定 step 内判定现场证据（Nova 每 act 的 `.html` trajectory）上传失败即抛、不吞（落进该 step 的 act 异常分类、step 记 `status=error`，worker 退出码不因此改变）；[0032](./0032-fargate-execution-environment.md)「上传失败处理」只把 **scope 级** report / summary 降为 best-effort，并明文「与 step 内 trajectory 的强保证不同」。本 ADR 把 evidence（json + 截图）这一新的 step 级产物划入 best-effort 侧：trajectory 是报告链接本身、悬空 = 报告坏；evidence 是判定的注释、缺了只损排障便利。trajectory 的强保证不变。

**实现约束（否则「零影响」不成立）**：evidence 的抽取 / 落盘 / `to_report_ref` / 挂 ref 必须整体裹在自己的 try 里，且位于 step 的 act 异常分类路径**之外**——Nova `_run_step` 的外层 `except Exception` 会把 try 体内任何异常经 `_classify_act_error` 转成 `status="error"`，evidence 若裸放进去，一次上传抖动就把已成的 passed 判定翻成 network_error / engine_error。`to_report_ref` 自身的「失败即抛」契约不动，best-effort 由调用方 try + 日志实现，写法对齐两 worker 现有 scope 级 report 的兜法。**承诺边界**：best-effort 只覆盖 evidence 自身失败；S3 整体不可用时同 step 的 trajectory 上传按 0029 原规则仍报错 → 该 step 仍会变 error，本条不承诺那种场景下 step 保持 passed。

代价：evidence.json 在 emit `step_done` 之前落盘并上传一次（小文件）；Nova 侧 passed step 多解一张 base64 图落盘，failed / error step 最多解 min(M, K × 票数) 张；Midscene 侧零解码（引用 SDK 已落盘文件）。每 step 增加的临界路径耗时为一次小文件 PutObject 加本地 IO；截图字节由后台队列在下个 step 期间上传，不占临界路径。**设备目标的例外**：每个产 evidence 的 step（各状态的 AI step，以及 failed / error 的确定性与导航 step）在 `step_done` 之前读一次地址（应用目标与网页上下文不可用时不发命令），failed / error step 另取控件树（原始控件树只在此时取）；读地址与控件树各有一段有界的采集预算、各自计时，这段时间按步累加计入 job 墙钟（passed 的 AI step 也要付读地址的时间，Android Chrome 上每次十秒以上；只在 failed / error step 上读地址的方案已被 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8 拒绝，理由是证据形状在平台与判定之间保持一致），用户文档写明；采集失败照本决策的 best-effort 处理，唯一例外是采集中发现会话丢失（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4）。

### 三、`StepResult` 补 `message`，进 `jobs/*.json`

`StepResult.message: str | None`；`project.py` 从 `StepDone.message` 原样搬入；`serialize` **写读两端同批改**——`job_result_to_dict` 的 step dict 写 `message`，`job_result_from_dict` 重建 `StepResult` 时 `.get("message")`、缺键回 `None`（step 的 `message` 是登记了缺席含义的可省键，缺席即没有值；这条缺省的依据与边界见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定六「判定结果读端对三个明细键的缺省」条，与 `shortcircuited` 同一读法）。读端是 `explain` 的唯一入口（两个 ResultStore 的 `load_job_result` 按点名的标识读回一份明细时都经它，[0030](./0030-realtime-persistence-seam.md) 决定三「点名」条），漏读端则 message 一落盘即丢。`run --json` 走同一份 serialize 自动带上。文本输出（`render.py`）与报告页（`report_store/local.py` 的 step 行，local / S3 共用）在 failed / error step 行下附原因，沿用 job 级 message 的展示方式。零协议改动（`StepDone.message` 早在 [0024](./0024-worker-core-protocol.md) 里）。

护栏盲区两处，手工补：契约页 `run --json` 的 `steps[]` 表加 `message` 行（护栏按裸键名比对、`message` 已在 job 级出现过，step 级漏写不会变红）；round-trip 测试样例须带一个**非默认**的 step message（样例全 None 时 `to_dict(from_dict(to_dict(r))) == to_dict(r)` 照不出漏读端）。

### 四、`gherkai explain <run_id> [<scope_id>]`：把 evidence 与判定树合成一份「哪步、问什么、看见什么、为什么」的文本或 JSON

**输入**。`run_id` 必填（它在哪个后端、哪个落点由定位参数决定，须与产生 run 的命令一致，[0041](./0041-agent-facing-cli-affordances.md) 决策六）；`scope_id` 可选（缺省 = 该 run 全部 job）；`--scenario SEL` 写法与 run / plan 一致（id 全等 / 行号 / 标题子串；可重复、彼此为或；Outline 声明行选中它全部 example）、**可命中多条**；`--step N` 是 scenario 内 **0 起**的书写序号（= JSON 里 step 的 `index`，与 `run` 文本 `step <index>`、`plan` 文本 `[<index>]` 同一口径，explain 不做 +1 展示），按每条命中的 scenario 各取其第 N 步渲染；`--step` 单给退 2（步号没有归属）；**显式点名的那一步一律展开证据**（点名即想看，不必再给 `--all`；发版验证时按 ADR 首版口径需再加 `--all` 才展开、被判反直觉后改）；命中的 scenario 都没有第 N 步 → 退 2 并列出候选 id 与步数。`--all` 也展开 passed step（默认列出全部 step、只对 failed / error / skipped 展开；**无记录的 step 不走证据展开这条路**——它没有任何 ref，只在自己的状态位打一行「无记录（未执行或未上报）」，见下「记录缺口的两种情形」）；`--full` 关闭文本预算（见下）；`--json`。定位 flag 与 `status` 的全集相同：`--report-dir`（local = run 落点；cloud = 报告 / 判定明细前缀）+ 云端后端 `--backend cloud --prefix --region --profile`；表名与桶名由前缀推出、不设 flag。不提供 `--tags`（tags 在 scope 分组后即不进 job 定义）。

**`--scenario` 的匹配器另起、不复用 run/plan 的**：那个谓词按 `ParsedScenario.uri` 切尾、按 `tags` 判（0041 决策一），explain 只读 RunStore / ResultStore、不重解 `.feature`，两者都拿不到。匹配对象 = job 定义里的 `Scenario.id` / `Scenario.name`：id 匹配全等；标题匹配对 `name` 子串；行号匹配从 `scenario_id` 尾部取连续数字段比对（有损：uri 自身以数字冒号段结尾时可能误命中，接受此边角）。

**数据来源**。`--backend cloud` 时**先于任何云端读**比云端后端接口版本；两个后端都在读运行态之前按这个 run 的 run 记录格式版本比（规则与说明见 [0037](./0037-distribution-and-packaging.md) 决策 7，与 `status` 一致），不同即以退出码 2 结束。然后经 RunStore 读运行定义（job 定义 → scenario 名、step 关键字与文本）与运行态（job 的清单与各 job 点名的标识），再经 ResultStore 只读被点名的那一份明细（`JobResult`），不列举目录或前缀，没被点名的明细不读（[0030](./0030-realtime-persistence-seam.md) 决定三「点名」条）。读法与前台收尾、后台报告共用一处（`named_details.load_named_details`，0030 决定三「点名」条的「读法」一项）：分辨由执行结果结束与由结束写结束只看这个 job 在运行态里有没有点名的标识；被点名而读不到（这个标识下没有明细，或读到的那一份不属于这个 job）按记录残缺处理，以退出码 2 结束并说明那一份读不到，不当作没有明细（理由见同一项）；装配走 `compose.build_local_stores` / `build_cloud_stores`。run 与各 job 的状态取运行态（0030 决定三「状态的权威是运行态」条），scenario、step、归因与由执行结果结束的 job 的说明取明细。由结束写结束的 job（[0031](./0031-job-lifecycle-states-and-severity.md) 决定三「结束写」小节）没有明细：以 job 定义为骨架，状态、说明与会话标识取运行态（`engine` 取自 job 定义，`error_type` 为 null、`report_refs` 为空，与有明细的 job 同一形状），已执行的 step 从事件流补取（决策七；云端只补取还在事件保留期之内的 job，规则见决策七「explain 的用法」，保留期见 [0033](./0033-iac-aws-backend-and-composition-wiring.md)「events 表开 TTL」条）。其中带认领时刻的 job 是执行中被结束写结束的，认领过（认领在起 worker 之前：起过 worker，或认领之后、起 worker 之前执行它的一方就已退出），开过的会话只记在事件流里：会话记录与设备计量同样从事件流补取（决策七，形态见下「JSON 形态」）；补到的会话里有未确认停止的，说明之后按终结函数同一条规则追加释放提示（[0034](./0034-detached-batch-reconciler.md) 机制二「U 非空时无论判定为何」条），状态与归因不改。这样同一种会话事实不论落在明细里还是只在事件流里，都给出「可能仍在计费，请到控制台核对」这一句。**对这类 job，explain 只报告读到的，不从「没有读到」推出结论**：读到了会话记录才给出会话与计量；没有读到会话记录（读到了这个 job 的别的事件而其中没有会话事件、一条它的事件都没有读到、读不到、云端过了事件保留期不读）时会话清单为空、设备 job 的两个计量键为 null，并给一句只陈述读到了什么的原因（决策七「explain 的用法」），已读到的 step 照常补上。依据：explain 要为这类 job 读事件流的时候，正是执行它的一方非正常结束的时候，这时事件流的完整性不由任何一方保证——本机一条事件写不进事件库、或 worker 发出的一行解析不出时这个 job 被停下、记为 error，那一条与停下之前 worker 发出的后续事件不在库里（决策七第 1 条；之后它的终态没有写成——退出记录或运行态也写不进——或 run 先已被别处结束时，它就是执行中被结束的）；本机推进进程被强杀时，worker 已发出、还没被读走的事件丢在管道里；云端 worker 在远程访问会话建成之后才写会话开启事件，task 在这两步之间被强制结束时会话开了而事件没有；云端的事件按写入时刻逐条过期。所以「没有读到会话事件」证明不了「没有开过会话」，「没有读到事件」也证明不了 worker 没有启动；把缺席当成没有，会把可能仍在计费的会话说成没有开过，到控制台核对的提示随之消失，而 null 不等于 0（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 7 首条；被拒做法见决策七）。没有认领时刻的 job 没有启动过 worker，没有会话：这由运行态的记录确定，不靠事件。云端读运行定义是读整份定义，要取提交记录的 jobs 对象（[0030](./0030-realtime-persistence-seam.md) 决定六「读整份定义」一项），只读头不够：job 定义是由结束写结束的 job 唯一的骨架来源。取不到 jobs 对象时与用户一侧的处置方同样对待：不论得到的是拒绝访问，还是部署方另授了列举权限时的「键不存在」，都以退出码 2 结束、不显示半份结果，说明与处置方取不到它时相同（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八「读写记录失败的类别」一条；不按错误码分支的理由见 0030 决定六「jobs 对象取不到时」一项）。不显示半份结果，是因为缺了 job 定义，由结束写结束的 job 没有骨架，只渲染有明细的那些 job 会让它们无声缺席。同理，运行态在而提交记录不存在（读不到任何 job 定义），或运行态里已结束的 job 在提交记录的 job 定义里找不到（两份记录对不上，说明与提交记录形态违约同一句），同样以退出码 2 结束、不显示半份结果；前者的说明给出只查看这个 run 的 `status` 整条命令（定位参数的写法同下「未终态的 run」段）。对每个 step 取 `report_refs` 中 `kind == "evidence"` 的 ref，经 `compose.read_resource(uri)` 读取（`file://` 复用 report_store 既有的 URI→路径解析、不写第三份；`s3://` 走 boto `get_object`，client 经 `build_cloud_stores` 已有的钩子拿、boto 仍只惰性 import、`file://` 时零 boto 依赖）。**云端权限面与 `status` 不同**：同样要读数据版本参数（比不上时另读版本戳）+ runs 表 GetItem，另需该桶上两处的 `s3:GetObject`：定义前缀 `definitions/*` 上的（取 jobs 对象，存放形态见 [0030](./0030-realtime-persistence-seam.md) 决定六「云端提交记录」条），与报告前缀上的（判定明细与 evidence 对象）。两处都按键取、不列举前缀，不需要 `s3:ListBucket`；没有它时取一个不存在的键得到的是 AccessDenied 而不是 NoSuchKey，明细的诊断按缺读对象的权限给出，说法仍然属实，jobs 对象取不到时的说法见上。缺哪样退 2、诊断点名。**读到的判定明细一定是完整文件**（写面原子写，[0030](./0030-realtime-persistence-seam.md) 决定三），故 explain 路径**有意不加** `JSONDecodeError` 兜底：兜底会把真损坏的判定真值静默吞成「没得渲染」，该修的层是写面原子性、不是读面容错。

**记录缺口的两种情形，分开表达**：

- **JobResult 只含收到 `scenario_done` 的 scenario，以及 scope 级 error 后由 core 合成的 scenario 级 SKIPPED**（worker 发 `scope_done{status: error}` 后，definition 中无事件的 scenario 与其 step 合成 `SKIPPED`、`shortcircuited=False`，[0031](./0031-job-lifecycle-states-and-severity.md) 决定一；文本打「未执行（scope 级错误，原因见 job 判定）」）——worker 被外部中止（超时 / fail-fast / 信号）时未完成的 scenario 不算判定、其 step 记录不进 `jobs/*.json`。explain 以 job 定义为骨架逐 scenario / 逐 step 渲染，无记录的 step 文本打「无记录（未执行或未上报）」、JSON 给 `status: null` + `record_missing: true`；job 判为 error 且带 error_type 时，文本总打一行「判定：status (error_type: message)」（message 为空时括号里只有 error_type），与有无 step 记录无关（aborted 的 error_type 恒为空，见 [0034](./0034-detached-batch-reconciler.md) 机制二「终结函数与真值表」；它的判定行只在一条 step 记录都没有时打）；job 级 report_refs 恒列在 scope 行下；「诊断细节见 worker 日志」只在判定明细与事件流补取都没有任何 step 记录时打（`has_step_records` 为 false 且 `recovered_steps` 为 0，见决策七），且只对运行态里带认领时刻的 job 打（起 worker 之前先认领）；没有认领时刻的 job（由结束写记 `skipped` 的，以及运行定义不可用时由 `pending` 记 `error` 的）没有启动过 worker：照样以 job 定义为骨架列出它的 scenario 与 step（全部无记录），原因只在判定行（运行态里的状态与说明，没有 error_type），不打这一句，也不从事件流补取（没有 worker 就没有它的事件，补不到时那句带原因的提示只会误导），`aborted_hint` 为 null。认领时刻在运行态里、不进 explain 的文档：文本形态由调用方把这些 job 交给渲染层，JSON 的读者从 `status --json` 的 `jobs[].claimed_at` 得到同一事实；不为这一句往文档里加键，文本与 JSON 仍出自同一个组装器。`has_step_records` 计入 core 合成的 SKIPPED 记录，与 JSON 的 steps 数组一致；全部 scenario 都是合成记录的 job（如 `precheck_failed`）靠判定行显示原因，合成 step 上「原因见 job 判定」的提示由此落到实处。被中止 job 里已跑完的 step 其 evidence 已产且已上传、ref 只在事件流里：explain 从事件流补取，补取失败或不补取时才打带原因的提示（决策七）。
- **step 有记录但无 evidence** → `evidence: null` + `evidence_missing: "no_ref" | "unreadable" | "unsupported_schema"`。`no_ref` 覆盖「确定性 step（含内建导航）本就不产」（设备目标上 failed / error 的确定性或导航 step 缺 ref 则属抽取失败，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8）、「AI 跑了但抽取失败」以及「无判定记录的 step」（没记录自然没指针、与 `record_missing` 同现）三种，结果树分不出前两种；文本打「无 AI 证据」，设备目标上 failed / error 的 step 缺 ref 时改打「证据缺失（设备目标上这一步应产证据，抽取失败）」。设备 evidence 的 `step_kind` 让渲染层区分「无 act 是正常的」与「抽取丢了」。

**未终态的 run**：run 与各 job 是否已结束都按运行态判断，不看明细在不在。三种组合都逐 job 先存明细、再写终态并点名（[0030](./0030-realtime-persistence-seam.md) 决定三），run 未结束时 explain 照常渲染已结束的 job，文本形态经 stderr 提示「run 仍在运行，以下为已完成部分」（stdout 只放核心产出，与 `status` 的提示规则一致）。运行态里还没有已结束的 job 时 explain 退 0、只打一行「判定明细尚未落地，可先用各后端对应的 `status … --wait` 等到终态」，**提示里给出可原样跑通的整条命令**（local 带 `--report-dir`，cloud 带哪些参数见 [0041](./0041-agent-facing-cli-affordances.md) 决策六「照抄的云端命令」一条）：只写 `status <run_id> --wait` 的简写在云端后端会落回本机后端、报「未找到 run」并把人引去查 `--report-dir`。给了 `scope_id` 而这个 job 在运行态里还没有结束时按同一种处理：退 0，提示这个 job 还没有结束、可先等到终态（命令的写法同上），不报「未找到 scope」。已终态的 run 里每个 job 都已结束，由结束写结束的 job 按上「数据来源」段给出运行态里的状态与说明、从事件流补取已执行的 step。让执行中的 job 中途可见需从事件流逐 scope 归约，属另一个决策。`--json` 下不打任何提示行（0041 决策三：stdout 只有一个 JSON 文档），机读侧靠顶层 `status` 自明。

**文本形态**（被短路的 skipped 只由上游 `status == error` 产生，判据是 `StepResult.shortcircuited`、不按 status 顺序猜，作用域是同一 scenario；scope 级 error 后由 core 合成的 skipped（`shortcircuited=False`）打「未执行（scope 级错误，原因见 job 判定）」，见上「记录缺口的两种情形」条；断言 `failed` **不**短路后续 step，见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定六与 [0028](./0028-transient-network-ssl-resilience.md)）：

```
run 20260910T080630Z-9fa261  status=failed
└── scope features/login.feature:6  engine=novaact  status=failed  session=01a0…
    ├── scenario features/login.feature:12  密码错误时不放行  failed
    │   ├── step 0  Given "https://app.example.com/login"  passed  (1.1s)
    │   ├── step 1  When 输入用户名「alice」与密码「wrong」  passed  (9.4s)
    │   ├── step 2  Then 页面显示「登录成功」  failed  votes 0/1  (12.1s)
    │   │   ├── message: AI 断言未过多数票（0/1）：页面显示「登录成功」
    │   │   └── act 0  vote=false  url=https://app.example.com/login
    │   │       ├── thought: I am on the login page. The task asks whether the page shows "登录成功".
    │   │       │            I see an error banner "密码错误" instead. Returning false.
    │   │       ├── screenshot: file:///…/evidence/…/step-2/act-0-frame-4.jpg
    │   │       └── 其余 4 个 frame 已省略（--full 查看）
    │   └── step 3  When 点击「退出」  passed  (3.2s)
    └── scenario features/login.feature:20  锁定账户提示  error
        ├── step 0  Given "https://app.example.com/login"  error  (network_error)
        │   ├── message: worker 建连失败（网络/SSL 瞬时故障）：…
        │   └── 无 AI 证据
        └── step 1  Then 页面提示「账户已锁定」  skipped  ⚠ 因前置 step error 被跳过（未执行）
```

层级由 rich 的树渲染，见 [0047](./0047-cli-human-readable-tables-with-rich.md)；多行推理的续行对齐到 `thought: ` 之后。

**文本 key = JSON 字段名**：`message:` / `thought:` / `screenshot:` / `error:` 与 `vote=` / `url=` / `status=` 同一规则，文本与 `--json` 一一对应、agent 零翻译；中文只用于整句提示（「无 AI 证据」「证据缺失（设备目标上这一步应产证据，抽取失败）」「无记录（未执行或未上报）」「其余 N 个 frame 已省略」「因前置 step error 被跳过」）与 run 的人读文本。

**step 行总显 votes（含 `1/1`）**：`votes` 的存在即「这是 AI 断言」的标记，agent 据此区分 AI 断言与确定性 / 动作步；故 explain 不套人读汇总「`total==1` 不显 tally」的降噪规则（[0014](./0014-ai-first-assertions.md) 那条针对 `run` 的人读输出与报告页），两者有意不同。

**文本预算**：文本形态是给 agent 一次读进上下文的摘要，不是 evidence 全文转写。每个 act 默认只渲染**最后一个带 thought 的 frame**（判否理由通常落在末次观察）及其截图 uri；单段 thought 超过 800 字截断并接一行「…（已截断；完整内容见 --json 或 evidence.json：<ref>）」；被省略的 frame 打一行「其余 M 个 frame 已省略」。`--full` 关闭预算、逐 frame 全文。理由：一个 3 票断言最坏 90 段 thought，文本形态若无预算会一次撑爆 agent 上下文，而它恰是 agent 的首选读法。evidence 缺失的 step 下打一行该 step 的其它原生产物 ref 作兜底指针（该 scope 的原生产物 ref 恒列在 scope 行下）。

**JSON 形态**（筛选生效时无一命中的 scope 不产出空壳条目）：`{run_id, status, scopes: [{scope_id, engine, status, error_type, message, session_id, report_refs, aborted_hint, has_step_records, recovered_steps, scenarios: [{scenario_id, name, status, unfinished, steps: [{index, keyword, text, status, votes, error_type, message, shortcircuited, duration_ms, report_refs, record_missing, record_source, evidence: <evidence.json 全文> | null, evidence_missing}]}]}]}`（`unfinished`、`record_source` 与 `recovered_steps` 见决策七）。有会话记录的 scope 与设备目标的 scope 带 `sessions`（两个引擎的桌面 worker 都报出会话的建立与停止，桌面 job 因此也可带它；设备目标没有会话记录时为空数组），设备目标另带 `device_observed_s` 与 `device_observed_missing`（形状同 `run --json`，只按目标是否为设备给出、不按有无会话记录）。带 `sessions` 的 scope 另带 `sessions_source`，标明会话记录与两个计量键的来源：`verdict` 取自判定明细；`events` 取自事件流补取（没有明细、带认领时刻的 job，决策七），是补取视图，不写回任何记录、不进 RunResult；null 表示没有可取的来源。没有明细的 job 按有没有认领时刻分：没有认领时刻的没有启动过、没有会话，设备 job 两键为 0、`sessions` 为空数组、来源为 null；带认领时刻的从事件流读到了会话记录（会话开启或关闭事件，含结果未知的创建尝试）时取这些会话记录、来源为 `events`，设备 job 由判定明细所用的同一个计量函数算出两键，收到 `session_closed` 的会话计入它的占用秒数，只有 `session_opened` 的会话列为未确认停止、计入缺计量；没有读到会话记录时（读到了这个 job 的别的事件而其中没有会话事件、事件流里一条这个 job 的事件都没有读到、读取事件失败或缺权限、worker 协议版本不同、云端过了事件保留期或认领时刻读不出，见决策七「explain 的用法」）两键为 null、`sessions` 为空数组、来源为 null，原因在 `aborted_hint`，已读到的 step 照常补上；不从缺席推出 0（理由见上「数据来源」段，null 不等于 0 见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 7）。有判定明细的 job 的会话与计量始终取自明细、来源为 `verdict`，为补 step 读过事件流、或因过了保留期而没有补取，都不改变这一点。桌面 job 取自事件流时同样只带 `sessions`，不带两个计量键。本机与云端同一种处理，差别只在读事件的方式与事件会不会过期（决策七）；这类 job 的占用时长只经 explain 给出，run 级合计与报告的处理见 0051 决策 7。`session_id` 是 Device Farm 远程访问会话 ARN 时另带 `console_url`（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4、7、8）；桌面 scope 不带两个计量键与 `console_url`，没有会话记录时也不带 `sessions`。`report_refs` 原样搬既有字段、不解析（含 evidence 之外的 trajectory / report / summary）：explain 已从 ResultStore 读到整个 JobResult、这些 ref 就在手上，云端 `status --json` 只投影 RunState 没有它们，不搬等于让 agent 自己去 S3 抠 `jobs/*.json`。evidence 全文内嵌可以：它不含 base64、只有 uri。**契约页与护栏**：evidence 的固定键单列一节；`frames[].actions[].args` 与 `acts[].result` 是引擎原样透传的对象，内部键随 SDK、不属于本契约，护栏在这两个节点**停止递归**（不是塞 `ignore` 名单——那会连真契约键一起放过），`_sample_keys` 需支持「指定键处停止下钻」；explain 的护栏样例由手搭的 evidence 夹具喂进渲染器生成（形状与两引擎映射测试共用的真产物裁剪版一致），否则 evidence 那批键根本不进比对。

**退出码：只用 0 / 2，不用 1**。explain 是证据渲染器、不重复表判定（判定看 `run` / `status --wait` 的退出码），run 判 failed / error 时 explain 仍退 0；同类先例是 [0041](./0041-agent-facing-cli-affordances.md) 决策四的 `doctor`。0 = 渲染成功（哪怕全部 step 无 evidence、判定明细尚未落地）；2 = 参数错（含 `--step` 未同给 `--scenario`、命中的 scenario 都无第 N 步）/ run 或 scope 不存在 / 运行态读不出（内容解析不了，或读取本身失败；两个后端都以 2 结束，说明与各自后端的 `status` 同一句，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八「以退出码 2 结束的」）/ 运行态在而提交记录不存在，或运行态里已结束的 job 在提交记录的 job 定义里找不到（上「数据来源」段）/ 运行态点名的那一份判定明细读不到（同一段；含读取本身失败，如没有读权限）/ 本机后端下读提交记录时读取本身失败（与本机 `status` 读记录失败同一句）/ 云端取不到这个 run 的 jobs 对象（同一段）/ 这个 run 的 run 记录格式版本与本 CLI 的不同或形态违约（[0037](./0037-distribution-and-packaging.md) 决策 7，先于读运行态检查）/ 云端后端接口版本不同、数据版本读不到或读不懂，或凭证·region·权限不可用。补取被中止 job 的事件之前比 worker 协议版本（决策七），不同不改变退出码。

**归类**：查询类命令，进 [0041](./0041-agent-facing-cli-affordances.md) 决策三的清单；字段进 JSON 契约页（0041 决策五）。所有用户可见文字（`--help`、提示、原因与短路说明、worker 抽取失败那一行日志）同受 [0039](./0039-user-facing-surfaces-no-internal-references.md) 约束，新增的 `evidence.py` / `evidence.mts` / `explain` 落在既有护栏扫描根内。

### 五、与 [0027](./0027-runreport-aggregation-index.md) 的关系：铁律不破，一条消费端规则按层收窄，一个留口子用对的方式填上

- 铁律（`model / wire / schedule` 对 `ReportRef` 永久不透明搬运、永不解析产物内容、永不按 kind 分支）不变。新增的 `StepResult.message` 是搬事件里既有的字符串，不是解析产物。
- 0027「消费端只当 URI 用、不 stat / open」写在皮层只打链接的年代，本 ADR 把它**按层收窄**：`model / wire / schedule / ReportStore` 永不 open / fetch / 改写 ref 不变；皮层侧（`compose.read_resource` 与 `explain`）**只对 gherkai 自有 schema 的 ref（`kind == "evidence"`）解引用**，对引擎原生产物（`report` / `trajectory` / `summary`）与远程访问会话的 scope 诊断文件（`kind == "device_session"`，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8）仍只当链接、永不解析。解引用许可绑在「内容是不是我们自己定义的 schema」上，不是「皮层就能随便打开产物」。
- 0027 留口子「trajectory 内部结构化提取」由本 ADR 落地，位置是 **worker**（引擎知识的唯一住处）。

### 六、SDK 版本钉死 + 格式漂移的防线

两引擎的 SDK 依赖**钉精确版本**（Nova `nova-act==3.4.187.0` 与 worker 直接用来启动、停止浏览器会话的 `bedrock-agentcore==1.22.0`（nova-act 对它只声明版本范围）；Midscene `@midscene/web 1.15.1`（2026-10-12 自 1.12.8 升，见下「历次升级」）、设备模块的显式依赖 `@midscene/core`（与 `@midscene/web` 同一版本，[0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 7）、`webdriverio` 10.0.2 与随它同锁同升的 `@wdio/logger` 10.0.0（[0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 7）、`playwright` / `@playwright/test` 1.63.0），升级是有评估的显式发布动作——与 [0004](./0004-novaact-iam-auth-via-workflow.md)「模型版本选择策略」同一逻辑：用户拿到的就是我们测过的。**曾用范围版本（`>=` / `^`）的教训**：发行版 npm worker 与云端基础镜像都是装包时解析依赖、无 lock，2026-09 实查用户实际跑的是 `@midscene/web` 1.12.8，而仓库锁文件与全部测试停在 1.9.8——测试保护的不是用户跑的版本，本机 worker 与云端镜像还可能各装到不同版本。升级流程：改 pin → 全套测试 + 评测集真跑（`features/` 下两引擎各自适用的全部用例，加两引擎 `spikes/` 目录里的失败探针）→ 随发版并在 Release 正文点明。升级时的回归护栏四道：

1. 映射函数只读表中列出的少数字段、每个字段当可选，读不到就 null、不抛；判别按值不按 SDK 标志（`is_tool` / `is_return` 之训）；Nova 的 `prompt` 被 SDK 改写、同属「不能照抄 SDK 字段」。
2. 每引擎一份**由真产物裁成的 fixture**（Nova：真 `_trajectory.json` 去掉 base64；Midscene：真 execution 的 JSON），测试断言映射结果——格式漂移在升版跑测试时变红。
3. `schema_version` 让消费端可判：`explain` 遇到不认识的版本明说 `unsupported_schema`。这个格式号由证据文件自带、逐个文件核对，不归 worker 协议版本（[0037](./0037-distribution-and-packaging.md) 决策 7）。
4. **Nova 的「json 存在」前提押在一个与 SDK 自身文档相悖的实现细节上**：写盘条件只有「传了 `logs_directory` 且 act 有 step」，与 `replayable` 无关，而 SDK 公开属性却按 `replayable` 判该路径「不可用」。SDK 未来把写盘收进 `replayable` 门 → 所有 Nova evidence 静默变空，fixture 测试**照不出**（它只测映射函数）。故验证清单必有一条**真跑**断言 trajectory json 真落盘且 `frames` 非空。**不靠「顺手打开 replayable」消除该风险**：`simplified_dom` 是必填字段、现恒为空串，一开 `replayable` 每 frame 的简化 DOM 就写进 json，单 act 体量在 300 KB 上再显著上涨。

agent / skill 只依赖 evidence schema 与 `explain` 输出，两者都是我们自己的东西；SDK 耦合被关进每个 worker 的一个函数里且有测试盯着。这是本方案相对「在 skill 里教 agent 读 SDK 产物」的核心优势。

**历次升级**（每次按上面的流程走、结论留此）：

- **Midscene 1.12.8 → 1.15.1（2026-10-12）**。动机是在探索移动设备方向之前先与上游拉平，少背一次跨大版本迁移。差距 8 个版本，逐项对照我们的接缝：模型调用链重构两次并加入 Responses API——新键 `MIDSCENE_MODEL_PROTOCOL`（openai-chat 默认 / openai-responses）与 `MIDSCENE_MODEL_STREAM_MODE`（默认 non-stream），我们的隔离 modelConfig 只传模型名 / 地址 / key / 家族四项、不传新键即落默认，线上请求形态不变；[0008](./0008-midscene-bedrock-auth-sigv4-selfsign.md) 依赖的「给 `modelConfig` 即隔离管理器且采纳 `createOpenAIClient`」分支原样成立，legacy 家族推导仍在。dump 的类型声明只增不删（57 行差异全是 `rawAssistantOutput` 一类新增字段），`persistExecutionDump` 与截图目录 `dirname(reportPath)/screenshots` 逻辑未变，`metrics.totalTokens` 未变；`PlaywrightAgent` 多两个可选构造项（页面 html 就位检查超时默认 5 秒、Puppeteer 专用网络空闲等待）。报告页重设计属使用者可见变化、worker 不解析它。真跑见「验证」节。1.12.9 起上游暴露了设备适配器的 schema 与类型（设备目标上的复用边界见 [0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 7）。

### 七、被中止 job 的 step 记录与证据从事件流补取；本机同步 `run` 也把事件流落盘（2026-11-02）

**问题**。worker 被中止（使用方中断、fail-fast、超时、外部停止）时，没有收到 `scenario_done` 的 scenario 不进判定真值（`jobs/*.json`，[0031](./0031-job-lifecycle-states-and-severity.md) 决定一「在途明细的显式规则」），其已执行 step 的 `step_done`（含 evidence 指针）只留在事件流里；explain 只能打 `aborted_hint`，排障得去产物目录或 S3 翻。

**决策**：

1. **事件流是每个 run 的落点之一，三条执行路径的落点形态相同**。`submit --backend local` 已落 `<report_dir>/<run_id>/events.db`（SQLite，[0034](./0034-detached-batch-reconciler.md)），云端 worker 已写 events 表；本机同步 `run` 补上同一份 `events.db`：组合根给 SubprocessEngine 包一层记录器，`run_scope` 时经既有的 `raw_sink` 扩展形参把每行原始事件 JSON 按到达序写进库（seq 为该 scope 内到达序、emit_ts 为到达时刻，与后台推进进程的 `SubprocessLauncher` 同一写法），并在事件流结束或 worker 被停止后写一条退出记录——同步 run 的 `events.db` 因此与 detached 的形态相同（事件加退出记录，[0034](./0034-detached-batch-reconciler.md) 机制二「两件都要」），任何读端不必分辨来源（同僚复核曾发现：只写事件不写退出记录时，按事件推演一个已结束的前台 run 会在收尾聚合处抛出；`status --wait` 不推进（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策八），处置也不推演事件（同篇决策七），形态相同仍是落点契约）。Engine port 不变、schedule 不知道有记录器（只认得事件流出异常的类型，见下）；`--no-report` 的零落盘运行不写。**事件流出异常即停掉这个 job、记为 error，前台与后台同一条规则**。异常有两种：一条事件写不进事件库；worker 发出的一行解析不出（不是 UTF-8 文本、不是 JSON，或过不了解析这一步对事件形态的核对，`wire.event_from_line`；解析这一步不核的字段取值，如成本里的量不是数，解析得出、到归约时才出错，不在本条之内）。读事件通道的一方对每一行先解析、解析得出才经 `raw_sink` 落库（落的仍是原始文本）、再交给判定：解析不出时抛出 `errors.EventLineUnparseable`，`raw_sink` 抛错时抛出 `errors.EventRecordWriteFailed`，两者有共同的基类 `errors.EventStreamFailed`、带这个 job 的标识与原错误，与 worker 自己以非零退出码结束的异常（`errors.WorkerExitError`）是不同的类型，调用方按类型分辨、不解析文字。事件流到此为止，出异常的那一行与之后的事件都不进库、不交给判定；前台的调度循环与后台推进进程的启动器据这个基类按停止宽限停掉 worker，这个 job 记为 error，按终结函数里退出码未知的那一行归因（[0034](./0034-detached-batch-reconciler.md) 机制二）：没有会话未确认停止时是 `engine_error`；开过会话的 job，出异常的那一行之后的会话关闭事件不在记录里，会话成为未确认停止，归因是 `release_failed`、说明之后接释放提示（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4、7）；停止原因在此之前已定为超时或中止的（含整批中止标志已置、还没有落到这个 job 上的），按那一条判。worker 自己退出（含以非零退出码退出）不在这条规则里，照常按退出码判。解析不出的行不进事件库，是因为事件库里的记录要能被投影与查看读回：坏行进了库，后台推进进程每一轮的投影读到它即出错，推进停在它上面，run 与 job 停在执行中。说明随异常给，由异常类型在一处生成，两种执行方式逐字相同。写不进时说的是：事件记录写不进报告目录（原错误），已停止这个 job，停止之前开过的远程会话可能没有记全、需要时到控制台核对，检查磁盘空间与读写权限之后重新执行；解析不出时是「worker 异常：」加原错误。提醒核对会话，是因为事件流被截断之后 worker 停下之前开的会话不在记录里，明细里的会话清单与设备计量只含记到的那些。后台把这一句作为原因、退出码记为未知写进退出记录，投影经终结函数得出与前台相同的状态、归因与说明；截止时刻与决定停止的那一刻比较（前台在发停止请求之前比较，后台在停止之前落定这一刻），停止的宽限跨过截止时刻也不改成超时。前台决定停止的那一刻就是这个 job 的首次停止决定（[0034](./0034-detached-batch-reconciler.md) 机制二「首次仲裁规则」），当场落定，停止期间到来的全体停止（fail-fast、使用方中断、发现 run 已在别处结束）也不把它改判为中止。依据：后台推进进程的判定每一轮由事件库投影得出（[0034](./0034-detached-batch-reconciler.md)「local」一节），事件写不进去或解析不出就是判定的输入缺了，继续执行只会让判定悄悄与实际执行不符；本机的前台与后台对这两种情形给同一种结果（这个 job 停下、记为 error）；事件写不进这一种，云端也是同一种结果——云端 worker 写 events 表失败时不吞掉，同步抛出、按执行失败进入终结（[0024](./0024-worker-core-protocol.md) 终止契约「诊断流写错误不致命」条末句）；事件库又是查看时的证据（决策四「数据来源」段），缺了的那一条在 explain 里同样缺席。退出记录写不进时不同：前台的判定不读它，不打断执行、只记一行日志；后台的 worker 已经停下，照常结束这一路、记一行日志，这个 job 在记录里停在执行中，由已有的途径结束（处置，[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策六到八），不另加机制。被拒方案：RunPersistence 在 on_event 里重新序列化 Event 写库——wire 只有解析方向，要新增一份序列化且与 worker 的原始行不逐字相同；在 schedule 里加事件 sink——执行编排不碰存储（[0030](./0030-realtime-persistence-seam.md)）。
2. **core 新增只读投影 `project.recover_from_events(job, records, recorded)`**：复用 `reduce_event` 归约该 scope 的全部事件，取出事件流里有 step 记录、却不在 `recorded`（判定真值里已有的 scenario）里的 scenario，每条给 `scenario_id`、`status`（事件流里的 `scenario_done` 给的判定，没有即 None、表示未完成）与 `steps`（`StepResult`，与判定真值里的 step 字段相同：status / votes / error_type / message / duration_ms / report_refs）。判据只能是「判定真值有没有」而不是「事件流里有没有 scenario_done」：同步 `run` 可能在归约前退出（进度输出遇到管道断开、收尾排空超时），事件流完整而判定真值缺整条 scenario（同僚复核用真实子进程复现）。同一次归约得出的会话记录（`sessions`，形状与判定明细里的相同）一并交出（返回 `RecoveredScope`），供没有明细的 job 取会话与设备计量；会话不另写一份归约、也不另读一次事件。它不改判定：不写 ResultStore、不进 RunResult、不触发终结函数，只是事件流的另一个视图。读事件流照用既有适配器（`SqliteEventLog` / `DdbEventLog` 的 `records()`），由组合根装配：本机按 `<report_dir>/<run_id>/events.db`，云端按 events 表加需要补取的 scope_id。
3. **explain 的用法**。对 `status` 为 `aborted` 或 `error`、且骨架里仍有无记录 step 的 job 读事件流补取（不要求已有部分记录：零记录的 job 也可能在事件流里有已执行 step，如 scope 级 error 发生在第一条 scenario 中途）。由结束写记为 `aborted` 的 job（结束写时它在运行态里是 `running`，[0031](./0031-job-lifecycle-states-and-severity.md) 决定三「结束写」小节）没有被点名的明细，同样满足这个条件，它的 step 记录全部来自事件流（骨架、状态与说明的来源见决策四「数据来源」段）。没有被点名的明细、带认领时刻的 job（执行中被结束写结束：处置的两行与云端后端到期记 `aborted`，结束写的 error 变体记 `error`）另从同一次读取、同一份归约取会话记录，这一条不以骨架里还有没有无记录的 step 为条件：判据是没有明细且带认领时刻（获取设备期间被结束的 job 事件流里只有会话事件）。它的会话关闭事件由 worker 被停下之后的收尾发出，晚于结束写、也晚于报告，只有查看时读得到，所以会话与计量在这里补出，不由结束 run 的一方补记（被拒做法见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 7）。读事件流之前，先比这个 run 的运行定义记下的 worker 协议版本（`worker_protocol_version`）与 CLI 的（比对规则见 [0037](./0037-distribution-and-packaging.md) 决策 7「各入口比什么」）：不同即不补取，这些 job 的 `aborted_hint` 给陈述事实的一句（说明见 0037 决策 7「说明的要点」表），判定明细与运行态照常显示（它们归 run 记录格式版本，已经核过）。证据照旧按决策六的防线 3 由证据文件自带的格式号判断，不并进协议版本：证据格式没变而协议版本改变时，旧 run 的证据照样可读。**过了事件保留期不补取**：云端里，现在不早于这个 job 的认领时刻加事件保留期（events 表的 TTL，[0033](./0033-iac-aws-backend-and-composition-wiring.md)「events 表开 TTL」条）时，explain 不从事件流补取这个 job，上面两类都按这一条：没有明细的 job 的 step、会话与计量都不补（step 显示为无记录，两个计量键与来源为 null），有明细的 job 只是 step 不补（会话与计量照旧取自明细、来源为 `verdict`）。依据是这个时刻两边的区别。一个 job 的每条 worker 事件都在认领之后写入、按各自的写入时刻加保留期逐条过期，最早的一条最早在认领时刻加保留期过期。过了这个时刻，删除是常态：这个 job 的事件都会被删，只是删除的时机与先后不定，读到的缺了其中任意一部分都在预期之内，按它补会把被删的 step 显示成没有执行过、把剩下的会话当成全部，所以不读；step 与会话在保留期之后同样不补，是一条一致的边界。保留期之内，缺条只出自执行方非正常结束的几种少见来路（决策四「数据来源」段），所以读到什么报告什么、不声称完整：没有读到会话记录的 job 两个计量键为 null；读到了的，计量只含读到的会话，某个会话的记录不在事件流里时，它不在会话清单里、缺计量里也没有它。两边的残缺一个是常态、一个是少见的例外，所以分别处理。判断先于读事件：过了保留期的 job 不进这次读取的 scope 清单，要补取的 job 全都过了保留期时不读事件。认领时刻缺失或读不出时无从确认事件是否已开始过期，按未知处理、同样不补取：云端的记录里，起过 worker 的 job 恒带认领时刻（认领的条件写随写它，终态写保留它），读不出只出自记录被改动。保留期的数取读事件的 adapter 里那个常量（与写端同一个数），现在取执行 explain 的机器的时钟，判断用读事件之前的那一次读数、读完不再判断。本机事件库只由执行这个 run 的进程写入、不过期，没有这一条。补到的 step 以 `record_missing: false`、新键 `record_source: "events"`（判定真值里的记录为 `"verdict"`）进文档，证据按同一 `report_refs` 读；所属 scenario 的 `status` 取事件流里 `scenario_done` 的判定，没有 `scenario_done` 即 null 并带新键 `unfinished: true`。仍无记录的 step（被中止时还没上报完成记录、只有 `step_started`）保持 `record_missing: true`。`aborted_hint` 只在**补取失败、不补取或没有读到要取的会话记录**时出现并写明原因，按 scope 各自给：这个 run 记下的 worker 协议版本与本机不同（见上）、这个 run 没有事件流记录（不落事件流的旧版本执行、库文件被删）、事件流里没有读到这个 job 的事件（只对没过事件保留期的 job 读事件；退出记录不算事件，起 worker 失败时补写的那一条也不算）、读到的这个 job 的事件里没有会话记录（只对要取会话的 job，即没有明细、带认领时刻的；已读到的 step 照常补上）、本机事件库读取失败（文件损坏或无读权限）、云端 events 表读不到或缺权限、记录解析失败（worker 违约行，含归约时的字段形态错误）、云端这个 job 开始执行已超过事件保留期或认领时刻读不出（见上，两类 job 给同一句原因）；补取成功时为 null（要取会话的 job 还要读到了会话记录）。「没有读到这个 job 的事件」与「读到的事件里没有会话记录」两句只陈述读到了什么，不断言为什么：没有读到证明不了 worker 没有启动，也证明不了没有开过会话（决策四「数据来源」段）；要取会话的设备 job 在这两句之后另给怎么办：无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对（桌面 job 的浏览器会话不在设备控制台，不给这一句）。文档里另给 scope 级 `recovered_steps`（按整个 job 统计、不随筛选变化，口径与 `has_step_records` 相同），文本形态只在两者都为零时才指去看 worker 日志。这一句的前半句只说没有取到的那几项，按会话的来源与这次补取有没有结果给：会话取自明细的 job 只说补不到 step 的记录与证据；需要取会话的 job（没有明细）没有补取结果时（读不到事件、不补取、一条它的事件都没有读到、记录解析失败）连同 step 与会话记录一并说明，读到了它的事件、step 已补上而没有会话记录时只说会话记录；后两种情形设备 job 的两个计量键为 null（决策四「JSON 形态」）。前半句不说状态：要补取的 job 是 `aborted` 或 `error`，状态已在 scope 行与判定行给出；机读的键名 `aborted_hint` 不随之改。补取是附加视图，任何读取失败都只落到这一句，不让 explain 以退出码 2 结束或抛出。读事件是这次查看里的一次读取（云端逐个 scope 查询，本机读整个事件库）：读取这一步失败（查询中途失败，或读取时某条记录解析不出）时，这次要补取的各 job 都按补取失败给同一句原因；归约时的字段形态错误只记在出错的那个 job，其余 job 照常补取。原因句两个后端按同一种分法给：读不到表或库（网络、凭证、权限，本机事件库损坏、打不开或无读权限）的句末带上重新执行 explain；记录解析不出（worker 违约行，读取时与归约时同一类的一句，云端读取时另在句首点名 events 表）的不带，重新执行仍是同一结果。文本形态：补取的 step 行尾标「（记录取自事件流）」；所属 scenario 没有 `scenario_done` 时行标「未完成」，有则显示事件流里的判定；会话与两个计量键取自事件流的 scope 在会话行之后另起一行 `sessions_source: events`（文本 key 即 JSON 字段名），来源为判定明细或 null 时不打这一行：与 step 行尾的标记同理，只标补取来的。
4. **云端权限面**：explain 对需要补取的 job 另需 events 表的 `dynamodb:Query`（按主键查该 run 各 scope）；不需要补取的 run 不发这个请求；缺权限只影响这一项（归到 `aborted_hint` 的原因），不让 explain 以退出码 2 结束。
5. **与「执行中的 job 中途可见」的关系**：同一接缝（EventLog 读加 project 的只读投影）；中途可见要的是对未终态 run 从事件流归约出进行中的 JobResult，`project` / `project_full` 已有、只差 CLI 装配与「非终态快照」的表达，本决策不做、仍另议。

**被拒方案**：①worker 被中止时补发 `scenario_done`——判定只由 `scenario_done` 决定（[0026](./0026-schedule-module.md) 归约语义），补发等于让中止产生判定，且 SIGKILL 或容器被收时 worker 根本来不及发；②core 终结时把未完成 scenario 的 step 记录写进 `jobs/*.json`——判定真值里混入非判定的过程记录，违背 [0031](./0031-job-lifecycle-states-and-severity.md) 决定一「在途明细的显式规则」，`has_step_records` 等语义随之失真；③explain 直接扫产物目录或 S3 前缀找 evidence 文件——绕过指针、与两引擎的产物布局耦合，云端还要 `ListBucket`；④只给 `submit` 与云端做补取、同步 `run` 不落事件流——使用方中断（Ctrl-C）恰恰最常发生在同步 `run` 上，少了它这条决策就落空；⑤云端只对会话与计量判断事件保留期、step 照读到的残缺记录补——同一种残缺两种处理，被删的 step 会显示成没有执行过；⑥过了保留期仍按读到的记录给出——读到的可能缺了已过期的任意一部分，被删的 step 显示成没有执行过、剩下的会话被当成全部；⑦会话事件不带过期时间、像退出记录那样永久保留——为「执行中被结束的设备 job、保留期之后还有人查它的占用时长」这一种少见情形让一类事件永久留在 events 表里，而退出记录不过期是推进的正确性需要它；⑧读取中途失败时保留已读全的 job、只舍弃失败的——补到哪些 job 取决于查询的次序，而读不到是整张表层面的事，窗口极小（断网要恰好落在两次逐 scope 查询之间，并持续到 SDK 的重试用尽）；⑨读完事件再取一次时钟、跨过保留期的 job 丢掉读到的记录——保留期之内读到的本就不声称完整，读取期间跨过这个时刻只是事件流不完整的又一种来路，读到会话记录照它给出、计量只含读到的会话（某个会话的记录不在事件流里时，它不在清单里、缺计量里也没有它），没有读到即为 null；多一次判断换不来完整，只换来丢掉读到的记录；⑩已认领而没有明细的 job，读到了它的事件而其中没有会话事件时给 0、0——事件流不完整时把开过的会话说成没有开过，可能仍在计费的会话失去到控制台核对的提示；⑪保留给 0、另加事件序号缺口检查——丢失的是最后几条事件时（推进进程被强杀时管道里还没读走的那几条，云端会话建成之后、写开启事件之前 task 被结束）没有缺口可查，序号连续证明不了完整；⑫事件写不进事件库时吞掉异常、照常执行——后台推进进程的判定由事件库投影得出，缺的那一条让判定悄悄与实际执行不符；查看时的证据随之不全；同一种情形在前台、后台与云端得到三种结果；⑬只在一种执行方式里停掉这个 job（后台停掉、前台照常执行，或前台停掉、后台吞掉解析异常等 worker 自己退出）——同一种情形在两种执行方式下两种结果，后者还让挂着的 worker 一直不被停下；⑭让 worker 在开会话之前先写一条记录、等到确认落库再开——要改 worker 协议，每开一次会话多一次同步往返，只为执行方被强制结束这一种少见情形；⑮读事件通道时先落库、再解析（解析不出的那一行也进事件库）——坏行进库之后，后台的投影读到它即出错，推进循环随之结束，run 停在执行中。

## 被拒方案

- **CLI 事后解析 SDK 原生产物做 explain**：CLI 得认两套随 SDK 版本漂的内部格式、云端后端先下载兆级文件、引擎知识跑进 CLI（违背 0022 / 0027 的分层）。脆弱只是从 skill 搬进了 code。
- **evidence 内嵌进 `step_done` 事件 / `jobs/*.json`**：改协议；jobs json 从判定记录变成证据仓；截图无论如何要落文件。ref 一条就够。
- **`run --json` / `status --json` 内嵌 evidence**：它们是判定视图，证据按需经 `explain` 取。
- **只给原生 json 加 ref、格式由 skill 说明**：零抽取代码，但把两套 SDK 内部格式写进 skill 散文、无测试盯着，升版即漂。
- **evidence 集中落 `reports/<run_id>/evidence/`**：两引擎上传器的 key 都相对各自 run 目录算，集中落要新增注入 env 与上传根，为目录美观开新路径不值。`explain` 顺 ref 找、落哪对消费者透明。
- **Midscene 走 `outputFormat: "html-and-external-assets"` 目录模式取截图**：report 从单文件变目录，牵动 `kind=report` 的 ref 与中断时的提前上传路径，比 `persistExecutionDump` 代价大得多。
- **截图即时上传**：K × 票数次串行 PutObject 压在判定临界路径上；改为确定性 URI + `step_done` 之后的后台队列上传 + 收尾有界排空，scope 末 flush 只兜漏网（见决策一「上传时机分两类」）。
- **evidence 用 SDK 的 `is_tool` / `is_return` 或 `ActResult.trajectory_file_path` 公开属性**：真产物 / 真会话下前者恒 False、后者恒 None。

## 不做 / 延后

- **断言时向模型要理由**（Nova `BOOL_SCHEMA` → `{result, reason}`、Midscene `aiBoolean` → 带 reason 的 `aiQuery`）：一行就知道为什么判否，但改了断言提问方式、影响判定质量与两引擎对标口径（[0010](./0010-spike-as-apples-to-apples-benchmark.md)、[0014](./0014-ai-first-assertions.md)），需单独 ADR + 真跑对比。先看 thought 文本够不够用。
- **Nova error act 的现场截图**（失败点直接 `nova.page.screenshot()` + `page.url`）：可补上 Nova 侧 error step 的空 frames，但 CDP 断连类失败下该路径自身也不可用，仍是 best-effort；不混进映射表当既有来源，等 explain 用起来看是否真缺。
- **执行中的 job 中途可见**：与决策七共用同一条接缝（事件流读取加 project 的只读投影）；要的是对未终态 run 从事件流归约出进行中的 JobResult 并表达「非终态快照」，另议。
- 桌面确定性 step 的 evidence（当时 URL / 截图）：0027 另一留口子，本 ADR 不动；设备目标上判为 failed / error 的确定性与导航 step 产一份只含界面快照的 evidence，见决策一的设备例外。
- 报告 index.html 内嵌渲染 evidence（截图缩略、thought 折叠）：皮层富渲染，等 explain 用起来再定形态。

## 已知缺口与重议闸门

第一处是仍开放、有意接受的取舍，不是遗漏；第二、三处已关闭、留作记录（含被拒做法）；末条是设备目标的指针。这里把「什么情况下该回来改」写成可对表的信号。

- **截图字节的残余风险**（只在云端后端；本机后端不受影响）。决策一已改为「step_done 后进后台队列上传 + 收尾有界排空 + 重试一次」，取代最初「只靠 scope 末 flush」的形态——那个形态有两面风险：提前退出路径不 flush、正常路径 flush 单次无重试，一次 S3 抖动就是一个永久 404 的 URI。改后残余风险 = 进程被硬杀（SIGKILL / 容器被收）时最后一个 step 尚在途的一两张、以及排空预算内传不完的部分。**触发信号**：agent 顺 evidence 取截图仍撞 404 且不是硬杀场景。**预案**：evidence.json 里的截图 URI 改为上传成功后回写（evidence.json 二次上传覆盖），或 explain 对截图 URI 做存在性标注。
- **已关闭（决策七，2026-11-02）：被中止的 job，explain 找不到它已产的 evidence**。未完成 scenario 不发 `scenario_done`，其 step 记录不进 `jobs/*.json`，evidence 指针只留在事件流里，explain 此前只打 `aborted_hint`；原触发信号是 skill 用起来后 agent 在被中止 job 上排障要靠人去 S3 翻，1.5 真机验收期间在被中断的设备 run 上先撞到了。现在 explain 从事件流补取（含本机同步 `run`，为此它也落 `events.db`），`aborted_hint` 只在补取失败或不补取时出现。
- **已关闭：job 判 error 且有 step 记录时 `explain` 文本不打判定行**（v1.4.3 发版验证观察到，云端 timeout 是首例）：设备目标让全部 scenario 都是合成记录的 job 成为常态，缺口由决策四「带 error_type 的 error 总打判定行」关闭。被拒的另一做法是不把合成记录计入 `has_step_records`：它补不了「执行中途会话丢失、真实记录与合成记录混在一起」的情形，还会让字段语义与 JSON 的 steps 数组对不上。

- **设备目标的证据字段与平台旁证**：设备目标的 evidence 在 schema 1 上加键（`step_kind`、顶层 `url` / `url_missing`、失败步的 `controls` 与 `page_source`，见决策一的设备例外）；机型与系统版本放在 scope 表头（由 `session_opened.device` 派生），不进 evidence；Device Farm 的录像与日志只记会话 ARN、`explain` 给出控制台链接，不下载进 run 产物，见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 8。

## 影响面

**code**

- `core/gherkai_core/model.py`（`StepResult.message`；`ReportRef.kind` docstring 约定值补 `evidence`；`StepDone.report_refs` / `StepResult.report_refs` 注释去掉「只有 Nova 有 step 级产物」的暗示）、`project.py`、`serialize.py`（step dict 双向：to_dict 落键 / from_dict `.get` 容缺）。
- `core/gherkai_core/adapters/report_store/local.py`：step 行补 message；产物导航节标题 / tooltip / 空态 / docstring 措辞改「报告产物（引擎原生产物 + gherkai evidence）」；断言旧文案的 `core/tests/test_report_store.py`、`test_s3_report_store.py` 同改。URI→路径解析提升为公开小工具供 `read_resource` 复用。
- `engines/novaact/gherkai_worker_novaact/run_scope.py`（evidence 钩子、追加 ref、删「SDK 在 finally 已写盘」的错误注释）+ 新模块 `evidence.py`；`lib/artifact_upload.py`（Content-Type 映射、`ref_for`、后台队列 `enqueue` / 有界 `drain`、队列与 flush 共用的「重试一次」）；`run_scope.py` 三条 emit 点之后入队、scope 末与三条退出路径排空；fixture 测试。
- `engines/midscene/src/worker/run-scope.mts`（`persistExecutionDump: true`、`runStep` 拿 uploader 与 page、step 级 reportRefs 首次出现、emit 之后入队、scope 末 / `shutdownSequence` / catch 路径排空）+ 新模块 `evidence.mts`（自写结构类型）；`src/lib/error-text.mts`（失败原因压成一行、按码点封顶，与 Nova `_error_text` 同规则）；`src/lib/artifact-upload.mts`（Content-Type 映射、`refFor`、`enqueue` / `drain`、重试一次）；fixture 测试。
- 一行化规则（决策一「一行化规则」段）：Nova `run_scope.py`（`_one_line`，以及 `_error_text` 对 `.message` 的非空判据）与 `lib/tunnel_warmup.py`、Midscene `lib/error-text.mts`（唯一一份实现，`lib/tunnel-warmup.mts` 与 `device/warmup.mts` 的预热原因也调它、封顶 200）与 `worker/evidence.mts`（errorMessage 的非空判据）：分行只认 CR、LF 与 CRLF，非空判据与空白折叠用同一个显式字符类，不用语言缺省，截断恰在词间空格之后时去掉末尾的 U+0020；新增跨语言夹具 `engines/fixtures/one-line-text-cases.json`，两引擎的一行化测试都读它。
- Midscene 的 grace 下限 25→31 s（收尾多一段 6 s 排空），Nova margin 不动。（当时该下限是 `compose.py` 里的常量、靠本条提醒同步；后按 [0024](./0024-worker-core-protocol.md)「引擎自报下限」改为 worker 经 `--capabilities` 由收尾预算常量算出、组合根不再持常量。）
- `runtime/gherkai_runtime/compose.py`：`read_resource(uri)`；决策七加 `events_db_path` / `build_local_event_log` / `build_cloud_event_log`，`build_engines(event_log=…)` 把子进程引擎包成记录器。
- 决策七另有：`core/gherkai_core/project.py` 的 `RecoveredScenario` / `RecoveredScope` / `recover_from_events`，`append_release_hint`（explain 与终结函数共用）、`claimed_without_detail`（explain 与报告渲染共用）、`device_metering`（空清单得 0.0，与 run 级合计同一类型）；新模块 `core/gherkai_core/adapters/event_log/recording.py`（`make_raw_sink`、`EventRecordingEngine`，`runtime/gherkai_runtime/detached.py` 的 launcher 共用前者）；`core/gherkai_core/adapters/event_log/ddb.py` 的 `EVENTS_TTL_S`（云端 explain 据它判断一个 job 是否过了事件保留期）；`core/gherkai_core/adapters/subprocess_engine.py` 句柄的 `returncode()`；`cli/gherkai_cli/__main__.py` 的 explain 补取（`_explain_skeleton` 只给没有认领时刻的设备 job 填 0、读事件之前按保留期筛的 `_events_withheld`、`_explain_recover`、取会话视图的 `_explain_session_views`，本机与云端两个入口各给出读事件的方式与事件保留期）与 `status --wait` 的终态守卫；`cli/gherkai_cli/render.py` 的 `record_source` / `unfinished` / `recovered_steps` / `sessions_source`（`explain_to_dict` 必传、不设缺省的 `session_sources`）、`_device_keys_for_explain`（设备目标的两个计量键可为 null）、补取提示的两种前半句与文本标记（含 `_explain_session_lines` 里 `sessions_source: events` 一行）；`core/gherkai_core/adapters/report_store/local.py` 的 `DEVICE_METERING_NOT_RECORDED` 与 `render_index_html` 里写出它的那一行（报告里执行中被结束的设备 job，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 7）；反向链 [0016](./0016-execution-architecture-core-lib-run-model.md)（EventLog 的服务对象）、[0034](./0034-detached-batch-reconciler.md)（raw_sink 定位）、[0035](./0035-local-app-testing-via-tunnel.md)（原样落库清单）、[0033](./0033-iac-aws-backend-and-composition-wiring.md)（explain 的 events 表 Query）、`CONTEXT.md`「核心注入接口」。
- `cli/gherkai_cli/__main__.py`：`explain` 子命令（含数据版本比对、结果树匹配器）；`render.py`：文本渲染 + step 行补原因；`cli/tests/test_cli_json_contract.py`：`_sample_keys` 支持在指定键处停止下钻 + explain 样例（内嵌 evidence 夹具）。

**文档（ADR 反向链逐处列出）**

- [0024](./0024-worker-core-protocol.md)：kind 例举补 `evidence`；「Midscene 1 个 report html/worker（scope_done 带）；Nova 每 act 一个 trajectory（下沉 step_done）」改为「两引擎都在 `step_done` 带 `kind=evidence`；Midscene 的 report 仍 scope 级」；协议示例里「只有 Nova 有 step 级 reportRefs」的行内注释同改。
- [0027](./0027-runreport-aggregation-index.md)：kind 例举补 `evidence`；「Midscene 保持 scope 级」句改写；「消费端不 stat / open」条按层收窄并反向链；留口子「trajectory 内部结构化提取」标已落地；index.html 形态 ② 条与空态条措辞同步。
- [0029](./0029-engine-artifacts-to-s3.md)「reportRef 指向的文件」条、[0032](./0032-fargate-execution-environment.md)「上传失败处理」条：各加一行「step 级产物已有一个具名例外：evidence，见 0042」。
- [0037](./0037-distribution-and-packaging.md) 决策 7：各入口的比对含 `explain`（云端开头比接口版本、按 run 比记录格式版本、补取事件之前比 worker 协议版本）。
- [0041](./0041-agent-facing-cli-affordances.md)：决策三查询类命令清单补 `explain --json`；「重议闸门」失败证据机读化一条标已由本 ADR 落地并反向链；Status 头不因本 ADR 改为 Partially-superseded（本 ADR 没有反转 0041 的任何决策），只按 0030 / 0034 的既有写法追加一句反向链；0041 后来因 [0043](./0043-agent-skill-for-driving-gherkai.md) 改为 Partially-superseded，与本 ADR 无关。
- 其余文档面已落地：使用者面在 `docs/user-guide/running-and-results.md`，机读字段在 `docs/internals/cli-json-contract.md`，术语在 `CONTEXT.md`。

**交付链（不改 IaC 资源，但不重部署云端看不到——云端后端跑不出 message / evidence，易误判成 bug）**

- 云端后端的 `jobs/*.json` 由 reconciler Lambda 投影产出，Lambda 里的 `gherkai_core` 是部署时从已安装包复制进 asset 的（[0037](./0037-distribution-and-packaging.md) 决策 6）→ `StepResult.message` 要重跑 `gherkai deploy` 才在云端生效。
- evidence 住 worker 镜像 → 云端要产 evidence 必须推带新 worker 代码的镜像（dev 树 = `gherkai deploy push-worker`；发行版 = 新基础镜像 + `gherkai deploy`）。

## 验证（已完成，结论内联）

**决策七的真跑（2026-11-02，跳板机本机后端，Nova 桌面多步 scope）**：前台 `run` 执行到第二步后向 CLI 发 SIGINT，CLI 2 秒内退出、浏览器会话释放（AgentCore 无 READY 会话），run 记 aborted；`<report_dir>/<run_id>/events.db` 落了 10 行（session_opened、scope_started、scenario_started、三步各自的 step_started 与 step_done、session_closed）。`explain` 文本把这条 scenario 标「未完成」，前三步带「记录取自事件流」——两步 passed 带投票与时长、第三步 error（中断关掉了浏览器连接，act 在截图时失败）并带证据，后三步「无记录」；`--json` 里 `record_source` 为 `events`、`unfinished` 为 true、`aborted_hint` 为 null、`has_step_records` 仍为 false（判定明细确实零记录）。云端的事件表读取路径只有假 events 表的单测（装配经 `build_cloud_event_log`，与 reconciler 读表的同一适配器），没有另起云端中断真跑。

**退出记录与终态守卫的真跑（2026-11-02，同一装置）**：协作停（一次中断）——CLI 在 2 秒内退出，`events.db` 落 10 行事件加一条退出码 0 的退出记录（worker 在 act 边界协作退出）；二次中断（两次中断间隔 0.5 秒，走立即强制结束）——1 秒内退出，7 行事件加退出码 -9 的退出记录（SIGKILL 的负码，由停止后的有界等待取到），AgentCore 无 READY 会话残留。两例的 run 都记 aborted；对它们执行 `status --wait` 直接按判定退出（退出码 1）、不接力推进，`exits` 表前后一致；`explain` 分别补取 3 步与 2 步（协作停那例的第三步是 error——中断关掉了浏览器连接——并带证据）。


**本机后端（跳板机本机 run、两引擎、故意失败的 AI 断言 + 强制 act 超时）**：

- Nova 故意失败断言：trajectory json 真落盘、evidence.json 的 `frames` 非空、末帧 thought 原文「…there is no red banner… I should return false」、`vote=false`、`result={"value":"false"}`、截图 200 KB 有效 JPEG、prompt 不含 SDK 追加的 schema 样板；passed 动作步 2 帧、只末帧有截图；`explain` 三形态（默认 / `--scenario 3 --step 1 --full` / `--json`）正确、stderr 干净、`--json` 严格可解析；manifest kinds 含 `evidence`、index.html 显示 step 原因。
- Nova 强制超时（`NOVA_ACT_TIMEOUT_S=2`）：error act 契约成立——`error` 非空、`frames == []`、`time_worked_s` 与 prompt 仍填，`explain` 退 0 并打 `error:` 行。同时暴露 SDK 异常 str() 是十几行 repr 加反馈链接 → 决策一 act.error 的「压成一行」规则由此而来，复跑确认为一行。
- Midscene 故意失败断言（dev worker）：`Insight/Boolean` 的 thought 完整解释判否、截图为 SDK 落到 `report/screenshots/<id>.jpeg` 的 228 KB 文件、passed 动作步 4 帧只末帧有截图；同时核出 `Planning/Plan` 的推理在 `output.thought` → 映射表回落规则由此而来。

**云端后端（推两引擎 dev worker 镜像为 variant `base` 后，`run --backend cloud` 两引擎各一次故意失败断言）**：`explain --backend cloud` 文本与 `--json` 都能顺 `s3://` ref 读到 evidence（stderr 干净、JSON 严格可解析、`has_step_records` 在）；截图字节确实随 scope 末 flush 到达 S3——evidence.json 里的 `s3://…/act-0-frame-0.jpg`（Nova）与 `…/report/screenshots/<id>.jpeg`（Midscene）HEAD 均为 `image/jpeg`、约 230 KB，evidence.json 为 `application/json`——即「截图 URI 确定性算出、字节延后上传」这条设计在真 S3 上闭合，浏览器直开渲染而非下载。Nova 与 Midscene 的判否 thought、`vote=false`、passed 步只留末帧与本机后端一致。

**submit 路径（reconciler Lambda 投影判定，asset 重传后）**：S3 上 Lambda 写出的 `jobs/*.json` 每个 step 都带 `message` 键（failed 步为断言原因原文）、step 级 `report_refs` 含 `trajectory` + `evidence`；`explain --backend cloud` 读该 run 与本机 CLI 落判定的 run 形态一致——决策三的 message 在两条投影路径上都到位。

**截图后台队列 + 收尾排空（决策一修订）的 cloud 真跑**：用 `--default-job-timeout` 把两引擎的 run 掐断——Nova 掐在 scope 末收尾期（6 步全跑完、job 记 timeout）：5 份 evidence.json 引用的 5 张截图全部在 S3（`image/jpeg`）；Midscene 掐在 scope 中途（跑完 step 0-4、step 5 在途）：4 份 evidence.json 引用的 4 张截图全部在 S3，而此路径**不走 scope 末 flush**——修订前这 4 张必丢、URI 悬空。即「字节在下个 step 期间上传 + 退出路径 6 s 排空」在真 Fargate SIGTERM 上闭合。审查修正（传输落在队列线程内）后再跑一次：Nova 正常完成 2/2 张在 S3；Nova 掐在 scope 中途（step 0-4 跑完、step 5 在途）4/4 张在 S3——两引擎的中途中断路径都已坐实。

**对抗审查真跑核出并已吸收**：Nova 侧 boto3 的 `upload_file` 默认把传输交给 s3transfer 的非 daemon 线程池，解释器退出时被 atexit join——黑洞端点下 `drain(1.0)` 返回后进程 11.2 s 才退（多拖一次 client 超时），「daemon 队列线程 + 有界 drain」的退出账目失真；改为 `TransferConfig(use_threads=False)` 让传输落在队列线程内后 1.15 s 退出，drain 预算即退出成本。同批：drain 超时后队列线程静默（不再上传、不写 stderr，避开 finalization 期写 buffered stderr 的致命错窗口）；Midscene 链尾结构性 `.catch`。

**单测护栏**：两引擎映射函数对真产物 fixture（含 Midscene 的 error task、Nova 的 N 票）；best-effort 路径（抽取 / 上传抛异常 → `step_done` 照发、无 evidence ref、status 不变）；serialize round-trip 带非默认 step message；`explain` 本机 / 云端两个后端读取、`record_missing` 与三种 `evidence_missing`、多命中 `--scenario` + `--step`、退出码；数据版本比对的各分支（接口版本不同、读不到、读不懂，按 run 的记录格式版本不同）与补取事件之前的协议版本比对；契约护栏含 evidence 夹具。

**Midscene 1.12.8 → 1.15.1 升级真跑（2026-10-12，跳板机、dev 树 worker 经 `GHERKAI_WORKER_MIDSCENE_CMD` 接入、本机后端、默认模型 GPT-5.6 Terra）**：wikipedia 三条 feature 全 passed，AI 步 evidence 齐（两个 run 合计 7 步带 evidence、19 帧、7 张截图文件全部存在非空），导航步与确定性步照旧 `no_ref`；产物目录形态不变（`evidence/`、`log/ai-config.log` 仍写模型名、`report/` 下 `<n>.execution.json` + report.html + `screenshots/`）。失败探针（刻意为假的页面断言）判否并带 1 act / 1 帧 / 有 thought 的 evidence；使用方 `.mts` 步经 `page.evaluate` 进页面照常（tsx keepNames 的 `__name` 垫片与新版 agent 共存）。单测与 CLI / core 测试全绿只作前置、不作证据。

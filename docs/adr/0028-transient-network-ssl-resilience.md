# 网络/SSL 瞬时错误的鲁棒性：两层重试 + network_error 分类（务实加固，非 enterprise resilience）

> **Status:** Partially-superseded-by 0051 —— [0051](./0051-device-session-lifecycle-and-app-distribution.md) 在六处作加法扩展并改写了被扩展的原句（多为设备目标；预热失败的传递与会话血缘窗口两处桌面同样适用）：「决定」总纲表（设备 worker 的退避不套用 4 次尝试、设备 job 不进 core 重试）、硬约束（Device Farm 的 Create 不可重放；只读原语的传输层重试例外，出处是 [0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 6）、core 层重试门槛（双条件改三条件）、关键不变量（预热失败与设备 worker 不用退出码 80）、会话血缘窗口（桌面与设备都发 `session_opened`，见 0051 决策 4）、worker 层退避；其余条文不变。这一篇描述的设计有一部分尚未实装，code 跟上之前，实际行为以 code 为准。

实测中 worker 建连（开 AgentCore 会话 / SigV4 握手 / CDP 连接）常遇 `ssl.SSLEOFError`（UNEXPECTED_EOF）
等**网络瞬时故障**——一次抖动就让已产生费用的 job 直接废（worker returncode=1 → core 记 engine_error，零重试）。
本 ADR 加两层重试 + 一个 `network_error` 分类止血。**定位:对齐 [0015](./0015-v1-positioning-smoke-not-regression.md) 本地 smoke
的务实加固,不是 enterprise 级 resilience**——act 级故障恢复、持续性网络故障的指数退避风暴都不在范围。

## 决定:两层重试

| 层 | 谁重试 | 重试什么 | 默认 |
|---|---|---|---|
| **① worker 内** | 两个引擎 worker 自己 | **仅建连/开会话段**（幂等、未产生副作用）；设备 worker 对 Device Farm 控制面与 Appium 建连的重试改在获取预算内手写退避，不套用 4 次尝试（见下「worker 层退避」） | 开（4 次尝试） |
| **② core/schedule** | schedule 对整个 job | 仅 `network_error` 且「会话未起」且目标不是设备的 job 重新 spawn worker | **关**（`network_retry=0`） |

两层职责分离:worker 层扛「单进程内的瞬时抖动」（最近故障点、最省）；core 层扛「worker 进程级失败」
（spawn 后整体没起来）。乘积上界 = worker 4 × core(1+network_retry)，靠**小常量封顶**——
诚实说明:失败域分层只对**单进程瞬时抖动**成立;**持续性网络故障下乘积会真实打满**（连续多次打 AWS），
这是靠小 K/M 封顶的已接受代价,不是「几乎不会发生」。

## 硬约束:只重试建连,**绝不重试 act**

`act`/`act_get` **不幂等**（可能已点击/已部分执行）、**产生费用**、重试会重复副作用。所以:

- 重试域的物理边界 = **`scope_started` 事件 emit 之前**。一旦 emit（会话已起、act 即将跑），
  worker 内 `started=True`（Nova）/ 跳出建连循环（Midscene），core 侧 `saw_step=True`（见过 `step_done`）——
  **任何一方越过此点都永久退出重试域**。这是**结构性保证**,不靠「小心编码」。
  - **`scope_started` 的 emit 自身抛错按已越过边界处理**：worker 在 emit `scope_started` 之前就已退出建连重试域（Nova 先置 `started=True` 再 emit；Midscene 在建连循环返回之后才 emit）。emit 自身抛错时结果不确定（DDB 写入可能已在服务端提交、只是客户端读超时；Nova 侧 fd 写失败是 `BrokenPipeError`，属 `ConnectionError`），一律按已越过重试域边界处理、不进建连重试——否则事件通道的故障会被瞬时网络判据当成建连故障，再建一个计费会话，还可能出现第二条 `scope_started`。两个引擎在这一点上的处理相同。
- 幂等性依据:建连段每个操作都可安全重放——`StartBrowserSession`（新会话）、取 CDP 连接头的 SigV4 握手
  （无状态签名）、`connectOverCDP`（新连接）、`ensure_workflow_definition`（create-if-not-exists 幂等,[0004](./0004-novaact-iam-auth-via-workflow.md)）。
- **执行期只读原语的传输层有界重试不在本节禁令之内**：它既不是建连重试也不是 act 重试；白名单与次数归 [0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 6。
- **Device Farm 的 `CreateRemoteAccessSession` 不在可安全重放之列**：它没有幂等令牌，重放可能多建一个计费会话。设备 worker 对它关闭 SDK 自动重试，重试与孤儿核对归 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 3。

## network_error 分类:白名单具体瞬时类型

`ErrorType` 加 `network_error`（[0024](./0024-worker-core-protocol.md) errorType 既有口子的兑现）。
worker **按白名单匹配具体瞬时异常类型**,不用宽基类兜底:

- **Python（Nova）**:`ssl.SSLError`（含 `SSLEOFError`）、`ConnectionError`、`TimeoutError`、`socket.timeout`、
  botocore `EndpointConnectionError`/`ConnectionClosedError`/**`ConnectTimeoutError`/`ReadTimeoutError`**、urllib3 `ProtocolError`。
  **`socket.gaierror` 按 errno 细分（不整类当永久）**——`EAI_AGAIN`（DNS 临时抖动）判瞬时/可重试
  （对齐 Midscene 的 `EAI_AGAIN` 白名单，保两个引擎对 DNS 临时故障恢复力对称），其余 errno（`EAI_NONAME` 等永久）否决。
  不用宽 `OSError` 兜底（它与 `ssl.SSLError` 同继承 `OSError`、会把永久错也当瞬时），只匹配具体类型 + gaierror 按 errno 判。
- **botocore `ClientError`（服务端瞬时故障，按错误码/HTTP 状态码细分，非整类）**:AgentCore 起会话
  （`start_browser_session`）是 boto3 调用,服务端瞬时不可用/限流时抛 `ClientError`——它**直接继承 `Exception`、
  混着永久错**（`ValidationException`/`AccessDenied`）,**不能整类当瞬时**,须按错误码细分:
  - 读 `e.response["Error"]["Code"]` ∈ **瞬时错误码集**（`RequestTimeout`/`RequestTimeoutException`/`PriorRequestNotComplete`）
    **或节流错误码集**（`Throttling`/`ThrottlingException`/`ThrottledException`/`TooManyRequestsException`/`RequestLimitExceeded`/
    `SlowDown`/`ServiceUnavailable` 等）→ 瞬时;
  - 或读 `e.response["ResponseMetadata"]["HTTPStatusCode"]` ∈ **{500,502,503,504}** → 瞬时;
  - 其余 `ClientError`（4xx 客户端错、`ValidationException`/`AccessDeniedException` 等永久错）→ **不归 network_error**。
  - **错误码集对齐 botocore 权威常量**（`TransientRetryableChecker._TRANSIENT_ERROR_CODES`/`_TRANSIENT_STATUS_CODES`
    + `ThrottledRetryableChecker._THROTTLED_ERROR_CODES`）——**借判据、不借 API**:不硬构造 botocore 内部
    `RetryContext` 去调它的 `is_retryable()`（那要 http_response/parsed_response 等请求栈内部对象、跨版本脆，
    且我们 catch 到的是被 Nova SDK 包了两层的异常、根本没有 RetryContext）,而是把它那张稳定的错误码/状态码表**内联**成
    自己的白名单,判定对齐、无内部 API 依赖。**注意 SIGTERM 穿透仍靠我们的手写退避**（见下「worker 层退避」）——
    只借 botocore 的分类判据,绝不借它的重试执行（`time.sleep` 吞信号）。（**一处有意偏离**：另补 `ServiceUnavailable`/
    `ServiceUnavailableException`——botocore 靠 `_TRANSIENT_STATUS_CODES` 的 503 兜它，服务端只给错误码不给 HTTP
    状态时兜不住，故显式列入；勿按「对齐」删回）
- **穿透 Nova SDK 的包装靠异常链遍历（纠正旧猜测）**：会话由 SDK 的 `cdp_session` 建立时（worker 自持会话之前），AgentCore 会话建立失败的底层 exc 被包成 `BrowserAuthError(...) from exc`、再包成 `StartFailed(...) from e`（`agentcore_session_provider.py`/`nova_act.py`，**每层都带 `from`**）；现 worker 直接 `BrowserClient.start`，Start 的 boto 异常不经包装，NovaAct 进入阶段仍把失败包成 `StartFailed(...) from e`（浏览器鉴权失败先是 `BrowserAuthError`）。
  故**不需要识别 `BrowserAuthError`/`StartFailed` 类本身**——
  `_is_transient_network` 遍历 `__cause__/__context__` 链能穿透到底层 exc 命中白名单。**真正的盲区是底层 exc 的
  类型或错误码没被白名单覆盖**（boto `ClientError` 节流/5xx、`ConnectTimeoutError`/`ReadTimeoutError`）,本 ADR 补齐。
- **建连阶段的「下游症状」异常按阶段判瞬时（真跑暴露的盲点补充）**：上一条"异常链能穿透到底层网络 exc"的假设**对一类真实故障不成立**——当 AgentCore 云端浏览器的 CDP/websocket 连接因网络断掉（如 `keepalive ping timeout`），**Playwright 内部把底层 socket 故障吞掉、只抛出一个"干净"的 `TargetClosedError`**（`CDPSession.send: Target page, context or browser has been closed`），它**不继承 `OSError`/`ConnectionError`、`__cause__`/`__context__` 均为 `None`**——异常链遍历穿透到底命中的就是这个不带任何网络语义的下游症状异常，白名单无从匹配 → 误判 `engine_error`、不重试（真跑复现：会话已 `start_browser_session` 成功，NovaAct 进入阶段 `CDPSession.send` 撞网络断 → `StartFailed`→`BrowserAuthError`（当时会话上下文是嵌套 `with`、SDK 把异常包装了一层），退 1 而非 80）。
  - **判据：`TargetClosedError` 语义模糊**（网络断 / 会话被正常关 / 浏览器真崩，都报同一句），整类当瞬时会违背下面「拿不准→不归 network」铁律。**故按阶段收窄**：只在**建连阶段**（`scope_started` 未 emit、`started=False`、act 无副作用——即已有的重试域物理边界）把 `TargetClosedError` 判瞬时；越过 `scope_started` 后（act 中途分类 `_classify_act_error`）**不认**它。依据：建连阶段 target 被关几乎必是建连期网络/连接故障（正常关闭/SIGTERM 走的是别的路径，且此阶段本就无 act 副作用、重试安全）。实现：`_is_transient_network(e, *, connecting=False)` 加阶段参数，仅建连域调用点传 `connecting=True`。这是**利用已有结构性保证（重试域=scope_started 之前）做精确收窄，不是宽兜底**，不违背「绝不重试 act」红线。**Midscene 对称**：`isTransientNetwork(e, connecting=false)`，建连域按 message 精确匹配 `has been closed`（TS 侧 Playwright 无稳定异常类可 `instanceof`，故按文案而非类型），越过建连域同样不认。
- **Node（Midscene）**:error code `ECONNRESET`/`ECONNREFUSED`/`ETIMEDOUT`/`EPIPE`/`EAI_AGAIN`/`ECONNABORTED`
  + message 文本启发（TLS / 握手类关键词，另含 `socket hang up`、`timeout` 等，词集以 `engines/midscene/src/worker/surface-desktop.mts` 的 `isTransientNetwork` 为准；确定性 handler 抛出的错不走这条启发：其消息常嵌着 step 原文（地址、选择器），其中的 ssl、timeout 字样不是网络故障的证据，与 Nova 只按异常类型分类对齐）;**AWS SDK v3 服务端瞬时**——`error.name` ∈ 节流集（`ThrottlingException`/
  `TooManyRequestsException`/`ServiceUnavailable` 等）或 `error.$metadata?.httpStatusCode` ∈ **{500,502,503,504}**
  或 `error.$retryable?.throttling===true`。**排除 `ENOTFOUND`（DNS 永久）**、4xx 客户端错。
- **拿不准 → 不归 network_error**（归 engine_error、不重试）。明确非 network 的:鉴权失败、4xx、配置错、DNS 永久失败、`ValidationException`。

> **已知欠账：两个引擎对"导航 SSL 失败"的分类不对称**（真跑暴露、defer 不改）。同一瞬时 SSL 故障（如握手被 `UNEXPECTED_EOF` 打断）：**Nova** 引擎 `go_to_url` 抛异常，异常链底层含 `ssl.SSLError`/`SSLEOFError`，`_is_transient_network` 遍历 `__cause__/__context__` 命中 → `network_error`（准）。**Midscene** 引擎 `page.goto` 抛的是 Chromium 的 `net::ERR_CERT_*`（如 `ERR_CERT_AUTHORITY_INVALID`），其 message 文案**不含** `isTransientNetwork` 的 message 正则里的 TLS 类关键词（`ssl/tls/handshake/UNEXPECTED_EOF`）、也无对应 error code → 落 `engine_error`。**不盲改** Midscene 分类：因为 Chromium 把"瞬时握手中断"与"真证书错（过期/自签/域名不符，永久）"**都归成同一个 `net::ERR_CERT_*`、丢了区分**——盲目把 `ERR_CERT_*` 当瞬时会误判真证书错为可重试、无意义重试 N 次。**要真修需先用真 Midscene SSL 样本**（访问自签/过期证书站点真跑）确认 Chromium 到底报什么 code/message、能否区分瞬时 vs 真证书错，再决定分类。**注意**：这条不对称不影响 step 短路（判据见下「scope 内 step 级短路」条），只影响用户看到的 errorType 文案。

## 关键不变量:退出码携带 network 信号

桌面 worker 的建连失败**发生在 `scope_started` 之前、不发 `scope_done`**——事件通道上至多有各次 attempt 的会话事件（`session_opened` / `session_closed`，只承载血缘与释放确认、不承载判定），没有能承载「为何失败」的事件；设备 worker 的执行前失败由 `scope_done{status: error, errorType, message}` 承载原因，不使用退出码（见下）。
故用**专用退出码**作 out-of-band 信号:

- **`EX_WORKER_NETWORK = 80`**（避开 POSIX sysexits 64-78 / shell 保留 126-128+n / 信号区）。
  **两个引擎 worker 必须用同一值**（各自硬编码 80——跨语言边界抄不掉）;core 侧只此一处：`core/gherkai_core/wire.py` 的 `EX_WORKER_NETWORK`（协议常量随协议层走，[0024](./0024-worker-core-protocol.md)），各 Engine adapter import 它、不再各抄一份。
- worker 建连重试耗尽 + `scope_started` 未 emit → 退出 `80`（前提是没有任何一次 attempt 的会话释放失败；有则退出 `1`，见下「会话泄漏防护」）。
- 「退出码 → 异常」的翻译也在 `wire`（`raise_for_worker_exit(rc, code_label=...)`：80→`gherkai_core.errors.WorkerNetworkError`、其余非零（含被信号强杀的负码，SIGKILL 为 -9）→带原码的 `gherkai_core.errors.WorkerExitError`（`RuntimeError` 的子类，`WorkerNetworkError` 也是它的子类）、只有退出码 0 不抛）——**同步路径的 Engine adapter 用这一份**，只负责从自己的传输里取退出码（子进程 `proc.wait()` 的 returncode，`code_label` 只影响诊断措辞）；后台推进（本机与云端）的退出码由观察者写进 `task_exited`、由终结函数判定（[0034](./0034-detached-batch-reconciler.md) 机制二）;这份翻译曾在两个 adapter 里各写一份、靠「与另一文件同值」的注释维持一致。
  `schedule._Worker._run_once` 以 `except WorkerExitError`（含子类 `WorkerNetworkError`）取得退出码，交终结函数 `project.finalize_job` 判定：退出码 80 记 `error_type="network_error"`（[0034](./0034-detached-batch-reconciler.md)「终结函数与真值表」），`_run_once` 据此回报 `is_network`。
- **`WorkerNetworkError` 定义在 `core/gherkai_core/errors.py`,不在 adapter**——否则 schedule 反依赖 adapter（违反核心注入接口「adapter 一律由组合根注入」的约定，见 [0016](./0016-execution-architecture-core-lib-run-model.md)）。
- **会话预热失败不是建连失败**：不用退出码 80，经 `scope_done{status: error, errorType}` 传递（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 13）；设备 worker 不使用 80（worker 自判的执行前失败走 `scope_done` 的 scope 级判定；获取期间收到停止信号的终结不发 `scope_done`，判定由推进器的停止原因给出，见 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4、5）。
- 会话已起后的瞬时网络错（罕见）仍走 `step_done`/`scope_done` 的 `errorType` 字段,不用退出码。**已兑现**：act 中途失败时两个引擎 worker 的桌面路径复用 `_is_transient_network`/`isTransientNetwork` 判定，网络瞬时 → 标 `network_error`（否则 `engine_error`）——**仅诊断分类、不触发重试/恢复**（act 不幂等；且 `saw_step=True` + 走 step_done 非退出码 80，schedule 重试门槛的 AND 条件天然不满足、不重试）。设备路径的执行异常不进这条判定、没有 `network_error` 出口：连接层错误在设备上意味着结果未知或会话丢失，归类由命令守卫与设备接缝挂在异常上（结果未知的命令按会话状态归类，非 RUNNING 为 `session_lost`、RUNNING 为 `engine_error`；其余未带归类的非断言异常归 `engine_error`），见 [0052](./0052-appium-interface-adapter-and-platform-differences.md) 决策 6。"act 中途恢复"仍 defer（见下）。

## worker 层退避

- **手写指数退避**（`[0.5, 1, 2]s`,4 次尝试,总 ~3.5s < schedule 默认 grace 5s）——**不用 botocore/urllib3
  内部 retry**:① 停止信号要能穿透退避;② 重试面可审计、有界。
- **设备 worker 同理**：对 Device Farm 控制面调用关闭 SDK 自动重试（`maxAttempts = 1`）、每次调用显式请求超时，退避同样手写、停止信号可穿透；退避在获取预算内进行，不套用本节的 4 次尝试常量（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 2、3）。
- **停止信号穿透退避的机制**（随 [0024](./0024-worker-core-protocol.md) flag-only 中断模型更新）:退避用 `_stop.wait(backoff)`（`threading.Event.wait` 带超时）而非 `time.sleep(backoff)`——SIGTERM/SIGINT handler `set` 标志后 `wait` **立即返回**（实测 flag-only 下 `time.sleep` 不被打断、`Event.wait` 0.3s 内醒；PEP 475）。**被拒**：旧机制靠「`time.sleep` 被信号 handler 的 raise 打断」——已随 handler 去 raise 废弃（handler 不再 raise，`time.sleep` 会跑满，见 [0024](./0024-worker-core-protocol.md) 被拒方案）。
- 每次 attempt 用**全新**建连对象:Nova 新 `BrowserClient`+`NovaAct`（`_BrowserSession` 退出时关连接并 Stop 本次部分建起的会话）;
  Midscene 每次 attempt 失败先 `cleanup()` 释放本次可能已建的会话 + 重置 `browser`/`sessionId`。

## 会话泄漏防护（退出前清理）

- **Nova**:每次失败的 attempt 都先由 `_BrowserSession` 的退出释放本次已建的会话、再把建连异常抛回建连循环（[0024](./0024-worker-core-protocol.md) 终止契约「Nova worker」条）；循环判定耗尽 → 置局部 `network_exhausted` 标志 + `break` → 退出外层 `with wf` → main `return EX_WORKER_NETWORK`；**某次 attempt 的释放失败（`release_error`）优先于 80、以 1 退出**（对称 Midscene 的 `cleanupFailed`）。Workflow 退出时 SDK 向 Nova Act 服务更新运行状态，这一次 RPC 的失败只记日志、不改变退出码（否则同一次断网里耗尽后的这次 RPC 再失败，80 会被顶成带 traceback 的 1；[0024](./0024-worker-core-protocol.md)「Nova worker」条已知边界）。**被拒**：旧用 `raise _NetworkExhausted(BaseException)` 穿透 `__exit__`——随 [0024](./0024-worker-core-protocol.md) flag-only 改造废弃（异常穿透对释放会话本非 load-bearing，正常退出 `_run_session` 时会话上下文 `_BrowserSession` 的退出即释放会话；BaseException 穿透反引入 greenlet 撞车风险）。禁止在会话存活期调用 `os._exit`（跳过 finally 与 `__exit__`；`sys.exit` 抛 SystemExit、清理仍会执行）不变。
- **Midscene**:退 80 前先 `await cleanup()`（`StartBrowserSession` 成功而 `connectOverCDP` 失败时会话已建）;
  **`cleanupFailed`（会话释放失败、可能泄漏）退 1 优先级高于退 80**——泄漏可观测性压过网络分类。
- **SIGTERM/SIGINT 竞态**:停止信号期间正在退避 → 不重试。**Nova（随 [0024](./0024-worker-core-protocol.md) flag-only 改造）**:handler 只 `set` 标志;重试循环顶 `if _stop.is_set(): break`、退避 `_stop.wait(backoff)` 被唤醒后同样 `break` → 不再重连、协作式退出释放会话。**被拒**：Nova 旧靠 `except _Terminated: raise` 在 transient 检查前抢先冒泡——随 flag-only 改造废弃（不再抢占，改协作式检测）。**Midscene（不改为 flag-only）**:handler 置 `terminated` 后立即 `onTerminate()` 提前结束挂起的建连退避（`clearTimeout` + `resolve`，对称 Nova 的 `_stop.wait` 被唤醒）;建连失败分支与退避唤醒处的 `if (terminated) throw` 使其不再重连;建连成功返回时已进入终结的同样抛出、不交出就绪的被测对象（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 5「进入终结之后主流程让位」）;随后 handler `await` 收尾序列（会话释放先、中断兜底的提前上传后）再 `process.exit`。**为何不改 flag-only**：Node 无 greenlet、handler 作为事件循环回调运行、不注入/不打断运行中代码（不撞 Nova 那种卡死），故能在 handler 内安全 `await` 一次清理+上传，现状已满足契约（见 [0024](./0024-worker-core-protocol.md) 终止契约「Midscene worker（handler 直接释放，不改为 flag-only）」）。

## core 层 job 重试

- `ScheduleOpts` 加 `network_retry: int = 0`（默认关,本地 smoke 不需要；机制留给 CI/抖动环境开启，但现状没有产品入口：组合根构造 `ScheduleOpts` 时不传该参数、CLI 不暴露对应选项，`run` 下恒为 0；后台 `submit` 路径由推进器驱动、不经 `_Worker.run` 的重试循环，没有 job 级重试）+
  `retry_sleep: Callable[[float], None] = time.sleep`（**注入**,单测传 no-op 保 fake-clock 纯净）。
- core 层退避公式：第 N 次重试前 sleep `min(2.0 × attempt, 4.0)` 秒（attempt 1→2s、2→4s、3+→封顶 4s），
  与 worker 层退避（`[0.5,1,2]s`,见上）相互独立、各管各层。退避秒数硬编码在调用点（固定 core 行为,非可配项;
  仅 `retry_sleep` 本身可注入以便单测）。
- 重试门槛**三条件 AND**:`error_type == "network_error"` AND **本次零 `step_done`**（`saw_step=False`,证明会话未起、act 没跑、无副作用）AND **job 目标不是设备**（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 2：设备 worker 在获取预算内手写退避、不使用退出码 80，core 重新拉起 worker 会重付取设备开销）。
- **fail_fast / timeout 优先级高于 network 重试**:它们已主动中止 job,不再重跑。
- **重试之前的检查**（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策二「上一次尝试已经结束、正在等待重试的 job」一条）：过了门槛还要按序查已过停止认领的时刻（运行期限减 60 秒）、已发现 run 被别处记为已结束、run 已因 fail-fast 或使用方中断而中止，最后在重新起 worker 之前读一次 run 级状态（重试不再认领，第一次起 worker 之前的那次认领只做一次）。命中即不再重试：已过停止认领的时刻、或 run 已因 fail-fast 或使用方中断而中止时，保留上一次的判定并在说明后注明没有再重试及最先命中的原因，运行态随这个判定落定；发现 run 已被别处记为已结束（含重新起 worker 之前读到终态）时不写终态、不存明细（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策五）。不读存储的三项在退避之前也查一次，命中就不必再等退避。
- `schedule._Worker.run` 包重试循环,`_run_once` 返回 `(JobResult, is_network, saw_step)`，第一次 attempt 没有启动、或重新起 worker 之前发现 run 已被别处结束（这一次的结果不被采用）时返回 None（退避之前命中「已发现 run 被别处结束」时 `run` 同样返回 None）;对 schedule 主循环透明（先跑完所有 attempt 得终值,再交 fail_fast 判定）。
- job 的截止时刻**跨 attempt 不重置**（覆盖所有 attempt 之和,否则重试绕过超时）：认领时由认领时刻加 `Job.timeout_s` 算出、以运行期限封顶（[0054](./0054-run-deadline-lifetime-lock-and-settling.md) 决策二第 2 条），退避消耗的墙钟计入其中。预算载体在 definition（`@timeout:N` tag 或 `--default-job-timeout` 定值,见 [0034](./0034-detached-batch-reconciler.md)「job timeout」节）。设了预算的 CI 须满足 `Job.timeout_s > (network_retry+1) × (worker 退避预算 + 单次建连时间)`。

## 现在做 / 留口子

- **现在做（v1.0）**:上述两层重试、`network_error` 分类、退出码约定、白名单识别、会话泄漏防护、core job 重试（默认关）、单测。
- **静默 worker 超时根治（真跑暴露）**:worker 卡在**单次操作内**（如 Nova act 内部反复重试 ~10 分钟、fd3 零新事件）时，schedule 的 job 墙钟预算（`Job.timeout_s`）曾**形同虚设**——deadline 检查只在 `for event in events` 循环体内跑，静默 worker 让该循环永久阻塞在读上，超时拖到被外层进程级杀（实测 300s 超时拖到 ~620s）。根治放在 **schedule 层**而非各 adapter：`_heartbeat_wrap` 把 adapter 的纯 `Iterator[Event]` 包成「事件 + 存活心跳」流——内层迭代搬到一个**后台 reader 线程**塞 `queue`，主侧 `queue.get(timeout=heartbeat_interval_s)` 超时没拿到（worker 静默）就 yield 一个 schedule 私有哨兵 `_HEARTBEAT`，让事件循环醒来查 `deadline`/`abort_flag`；拿到事件就转发、拿到内层异常就重抛（保 `WorkerExitError`（含子类 `WorkerNetworkError`）/`EventStreamFailed` 与其余异常的分类不变）。**为何在 schedule 层做一次**：心跳是「持有 deadline 的消费方对任何慢/静默流的通用兜底」，与引擎无关——写一次对子进程 / 内存假实现全适用，`Engine` port **保持纯 `Iterator[Event]`**（不把轮询细节渗进契约、不必每个 adapter 各写一遍）。`_HEARTBEAT` 不是领域事件、不进 model/ports/wire、不归约、不 emit。事件正常流动时 `queue.get` 即时返回、永不注入心跳，reader 线程只搬事件、不读时钟，故这时 fake-clock 单测的 clock 读取序列不变；reader 线程发现事件流截断（一条事件写不进事件库、worker 发出的一条事件不合协议，[0042](./0042-step-evidence-and-explain.md) 决策七第 1 条）时，由它读注入的墙钟，在这个 job 的停止锁里落定首次仲裁，再把异常交给主侧（[0034](./0034-detached-batch-reconciler.md) 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场记下」条），这条路径上多出这一次墙钟读取；心跳不只服务超时：fail-fast 中止与停止后的有界排空也靠它醒来检查（[0034](./0034-detached-batch-reconciler.md)「停止后继续有界消费完整事件流」条）；只有 `heartbeat_interval_s<=0` 时才退化为直接转发、不起线程。
- **会话血缘随首事件回传**:`session_id` 原仅由 `scope_done` 携带——worker 被超时/SIGTERM 中途打断时 `scope_done` 从不 emit，core 侧 `run_state` 该 job 的 `session_id=null`，**会话明明已起却记不到血缘**（诊断/计费断线，正是上面静默超时场景的伴生缺口）。修复：worker 在 **`scope_started`** 即带 `sessionId` 回传（会话一起就报），schedule 的 `_reduce` 在 `ScopeStarted` 分支也捕获它；`scope_done` 仍带（冗余兜底）。`ScopeStarted` 协议加 optional `session_id` 字段。
  - **「会话已起 ⟷ `scope_started` 已 emit」之间的血缘窗口（真跑暴露，1.5 起由 `session_opened` 消除）**——当时 Nova 的 `session_id` 由 `nova.get_session_id()` 取，要 NovaAct 的 `__enter__` 成功后才拿得到，会话却在 SDK 的 `cdp_session.__enter__` 内 Start 时就已建立、开始计费；崩在 NovaAct 进入阶段（如 `CDPSession.send` 撞网络断 → `StartFailed`）时 worker 连 `get_session_id()` 都没执行到、更没 emit `scope_started`，core 侧 `session_id=null`——Nova 日志明写 `AgentCore browser session started: session=…`（会话真起、真计费），`run_state` 该 job 却 `session_id=null`，花了钱的会话血缘丢失。worker 自己 `BrowserClient.start` 之后，会话 id 在 Start 返回时就在手（并写一行 worker 日志），但 core 侧仍只从 `scope_started` / `scope_done` 取血缘，窗口照旧：崩在建连或预热阶段、在 `scope_started` 之前被 SIGTERM 打断、建连重试耗尽（不发判定事件、以退出码 80 结束）这三种情形下 core 侧 `session_id` 为空，被重试丢弃的 attempt 建起的会话只留在 worker 日志里。**1.5 起两个桌面 worker 都在 `StartBrowserSession` 返回后、建连之前即发 `session_opened`**（与设备会话事件同一版本引入，桌面与设备在同一对事件上汇合，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4；`name` 与 `sessionId` 都取 AgentCore 会话 id），每个会话在处置结束时各发一条 `session_closed`：上述三种情形的血缘都随首事件落到 core，被丢弃 attempt 的会话也进入 core 的会话清单、参与释放确认（Stop 未确认即由 core 判 `release_failed`，此时不再按 `network_error` 重试——会话可能仍在计费，重新拉起只会再开一个）。桌面的 `attempted` 只覆盖一种情形（与 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4 一致）：终结时 `StartBrowserSession` 仍在途、等待窗口内没有返回——服务端可能已建会话、id 却不在 worker 手中，worker 按设备的待核尝试同一语义发一对 `origin: attempted` 的会话事件（`sessionId` 为 null，`name` 取这次请求携带的会话名），core 由配对判 `release_failed`、提示按会话名核对。Start 的读超时或连接中断不发 `attempted`：它照常按瞬时网络错进 worker 内的建连重试（「决定」节 ①），耗尽即退出码 80，会话都已确认停止时 core 判 `network_error`。若把它也记成 `attempted`，一次瞬时的 Start 超时就会让 job 判 `release_failed`（即使随后建连成功、判定完整），建连耗尽也不再按 `network_error` 重试，而桌面没有按名列举、这类尝试无从消除。由此留下的已知边界：这样的 Start 若在服务端已建立会话，core 看不到它，由 AgentCore 会话 TTL 兜底。
    - **早于 `scope_started` 的带外血缘信号（1.5 起）**：血缘回传从 `scope_done` 提前到 `scope_started`（见上），再提前到 `session_opened`（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4 加入协议，桌面与设备都发）。**血缘回传越早、未来若做主动 reaper 能兜的窗口越大**——但不做 reaper（泄漏靠 AgentCore session TTL 兜底，见 [0024](./0024-worker-core-protocol.md)「已接受代价」）。
      - **曾被当作 SDK 硬限制的事实已不成立**：当时认为 worker 层拿不到「`__enter__` 内部那一刻」的 id（SDK 私有）、血缘只能提前到 `__enter__` 返回后；改为 worker 自持 Start 后，id 来自 Start 的响应，不再有这个窗口。
    - **远程访问会话与桌面会话走同一载体**：设备由 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4 的 `session_opened` 在 `CreateRemoteAccessSession` 返回后即回传（早于一切长耗时动作），ARN 未知的创建尝试以会话名承载血缘（0051 决策 3）；桌面在 `StartBrowserSession` 返回后回传（见上）。被拒方案：只让设备发会话事件、桌面继续只靠 `scope_started` 回传——上面的窗口留在桌面，core 对会话的配对与释放确认也要按目标分成两套处理逻辑。
- **Midscene SIGTERM 会话泄漏两窗口已根治**:
  - **重试放大的 in-flight 会话窗口**:会话跟踪从「单一 `sessionId` 快照」重构为**待清理会话集**——每次 `StartBrowserSession` 成功即把 id 入集（含被重试丢弃的中间 attempt 会话），cleanup 遍历集逐个 Stop。彻底解决「重试时 sessionId 被后一 attempt 覆盖/置空 → handler 只能 Stop 当前快照、漏掉在途/已弃会话」。剩余仅「Start 已发 RPC 但 id 未返回」一瞬，由一个在途标记 + 短暂兜底等待覆盖。
  - **`StopBrowserSession` 超 `grace_period`**:每个 Stop 套超时预算（挂死即放弃、记 `cleanupFailed` 让泄漏可观测，不被 SIGKILL 打断到一半）；cleanup **并行** Stop（`Promise.all` 而非串行）——否则重试积累的 N 个泄漏会话串行会把 cleanup 拖过 grace 被 SIGKILL 截断（正是本修复要防的泄漏）。并行后最坏 cleanup 墙钟与会话数无关、< cli 默认 grace。常量值与并行释放见 `engines/midscene/src/worker/surface-desktop.mts`，自报 grace 下限的加总见 `engines/midscene/src/worker/run-scope.mts` 的 `minGraceSeconds`（代码为准，ADR 不复制以免漂移）。
  - **Nova 会话由 worker 自己持有（曾依赖 SDK 的 `cdp_session`，已改）**:worker 直接用 bedrock-agentcore 的 `BrowserClient`——`start`（不带 profile 配置、默认浏览器标识）、`generate_ws_headers`；NovaAct 只拿 `cdp_endpoint_url` 与 `cdp_headers`、不传 `browser_auth`，会话从干净状态起步、退出时不存回任何浏览器状态（与 Midscene 对称；桌面冒烟实测：只给 CDP 地址与连接头照常建连、执行 AI 与确定性 step、释放后无 READY 残留，不存回由 SDK 源码核定：`browser_auth` 为空时不走加载与保存分支）；Stop 在 `_BrowserSession` 退出时自己调并套预算 `SESSION_STOP_BUDGET_S`（在线程里调 `stop`，超预算即记为释放失败、线程留给进程退出回收；对称 Midscene 的 `STOP_SESSION_BUDGET_MS`），Stop 由 worker 持有这一点上两个引擎对称；释放次序不同：Nova 先退出 NovaAct（关 CDP 连接）、再 Stop，Midscene 先 Stop、再关浏览器。**已知边界**：NovaAct 的退出没有预算、与 Playwright 同线程不能搬进线程——退化网络下它先于 Stop 挂住，整段释放仍可能撞 SIGKILL、会话靠 TTL 回收；Stop 的预算只保证 Stop 本身不吃掉余量。**被拒方案（护栏）：依赖 SDK 的 `cdp_session` 上下文管理器**——三件事都在真 SDK 上核过：① Stop 藏在它的 finally 里、无法套预算，退化网络下挂住只能等 SIGKILL（曾据此写成「SDK 黑盒、不动」）；② 它的 `__enter__` 内先 Start 再取 CDP 连接头（每次新建 boto3 会话取凭证，云端后端走容器凭证端点、本机后端走 SSO 刷新，都可能撞网络错），取连接头失败时 SDK 自己 Stop、Stop 再失败抛出的异常链带着原网络错，worker 分不出它与建连失败、按瞬时错重试，这一次 Stop 失败不可观测；③ 它是生成器式上下文管理器，收到 body 异常会把它包装成 `BrowserAuthError` 再抛出（哪怕 Stop 已成功），曾迫使 worker 对它按正常退出调用 `__exit__` 来绕。硬加 worker 级看门狗 `os._exit` 仍是被拒的：跳过剩余清理反而更多泄漏；Nova 侧的 grace 仍要给足释放时间（预算在 `NOVA_GRACE_MARGIN_S` 之内）。**被拒方案（护栏）：起会话带 SDK 的 `AgentCoreBrowserSessionProvider` 解析出的 profile 配置、并把 provider 作 NovaAct 的 `browser_auth`**（曾是现行为，对照 SDK 源码核实）——provider 不给 profile 名时用 SDK 缺省的 `default`（首次取用时按名查找、查不到即新建），NovaAct 退出时把 storage_state 存回这个服务端 profile，于是 cookie/localStorage 在同账户同 region 内跨 scope、跨 run 延续，并发 scope 存回时后写者覆盖前者。被拒理由：① 两个引擎的隔离语义不对称（Midscene 起会话不带 profile、每次从干净状态起步），「未登录态」一类用例的判定受历史 run 影响，同一份 feature 在两个引擎上可能判定不同；② 与 [0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 13「测试浏览器一次性」的前提相悖（每 run 一换的隧道 cookie 也会被存进 profile）；③ 释放段多一次没有预算的 `SaveBrowserSessionProfile`；④ task role 要多授 `GetBrowserProfile` / `ListBrowserProfiles` / `CreateBrowserProfile` / `SaveBrowserSessionProfile`（[0033](./0033-iac-aws-backend-and-composition-wiring.md) IAM 表）。登录态复用改由使用方显式指定 profile 的 opt-in 承载（[0007](./0007-programmatic-login-hitl-as-escape-hatch.md)，暂未实现）。
    - **grace 值随 [0024](./0024-worker-core-protocol.md) flag-only + act timeout 改造上调（连带硬约束）**:旧值 cli 默认 10s（当时只需够 SDK maxAttempts=3 的释放）。改 flag-only 软停后，SIGTERM 到达长 act 中途时须**等 in-flight act 到安全点返回**才能协作式退出释放会话（act 有界返回靠 per-act `timeout=ACT_TIMEOUT_S`，见 [0024](./0024-worker-core-protocol.md)）——故 `grace ≥ ACT_TIMEOUT_S + 单 step 最坏耗时 + 会话释放耗时 + 余量`。若 grace < act_timeout，SIGKILL 必先于 `__exit__` 到 → 会话泄漏、软停白做。具体 grace/act_timeout 值**已真容器标定**（见 [0032](./0032-fargate-execution-environment.md)「真容器校准结论」；当前各引擎下限见 [0024](./0024-worker-core-protocol.md)「grace 不对称」条）；此前 10s 远小于任何合理 act_timeout。放大的泄漏窗口由 **AgentCore 原生 session TTL** 兜底（`sessionTimeoutSeconds`，默认 1h、可收紧；不做 core reaper，见 [0024](./0024-worker-core-protocol.md)「已接受代价」）。
- **scope 内 step 级短路（已实现，[0031](./0031-job-lifecycle-states-and-severity.md) 决定六）**：上游 step error 后，下游 step 在损坏环境上跑出误导性假失败（真跑复现）。原现象：scope 内 step 串行执行（Nova `run_scope.py` / Midscene `run-scope.mts`，**两个引擎曾均无短路**），一个 step 因网络/环境故障 error（如导航 SSL 失败）后，**同 scenario 后续 step 仍无条件执行**——在损坏环境（如 SSL 错误页）上跑，AI 断言忠实报告"页面没有预期内容"→ `failed`(`assertion_failed`)。这个 failed 是**上游故障的连锁果、非业务结论**，却与 `error` 并列呈现，读者/agent 易误读成两件独立的事。**这不是 core 的 bug**（core 忠实并列记录、纯 reducer [0026](./0026-schedule-module.md) 物理上看不到跨 step 因果、不该臆断），修复归 **worker**（因果信息只存在于 worker 的串行循环）。
  - **执行修复**：worker 层 scope 内 step 短路——上游 step `status==error` 后，**不再对后续 step 调 AI**（省钱、报告干净），为每个被跳过的 step 发独立 `step_skipped` 事件（[0024](./0024-worker-core-protocol.md) wire 加此事件）；core 据此本地构造 `StepResult(status=SKIPPED, shortcircuited=True)`。**判据锁 `status==error`（不看 error_type）**——无论哪个引擎、network_error 还是 engine_error 都触发短路，两个引擎对称，也回避了上文「已知欠账」条记的"两个引擎 SSL 分类不对称"对短路的影响。承载/不变量（独立事件而非 status 第 4 态、SKIPPED 只在 StepResult 层不进 wire、绝不写 scenario_status）详见 [0031](./0031-job-lifecycle-states-and-severity.md) 决定六。
  - **渲染层旁注同步升级**：cli 文本汇总 + RunReport index.html 的连锁失败旁注**判据从「error 后 failed」迁到读 `shortcircuited`**——被短路的 step 直接显 skipped 态 + 「⚠ 因前置 step error 被跳过（未执行）」旁注，比原「按 status 顺序猜」更精确、判据单一。仍不改判定/severity（守 [0026](./0026-schedule-module.md) 纯 reducer 红线）。
  - **仍留的口子**：若 scenario 内有**无依赖** step，短路会误伤（它本可独立跑）——可给 scenario 级逃生标签（如 `@no-shortcircuit`）豁免，真遇到需求再加。
- **留口子不实现**:
  - **act 中途的瞬时恢复**（长任务执行中 CDP 闪断 → 涉及会话状态恢复,复杂且有副作用风险）——明确 defer。
  - **`ensure_workflow_definition` 自身的 SSL 故障**:它在重试循环外（单次廉价 boto3 调用,SSL 失败面远小于 CDP/websocket 握手——后者才是实测崩的点）。若它 SSL 失败 → 仍归 engine_error。已知小缺陷,可随真实失败样本扩充。
  - **Workflow 进入时 `CreateWorkflowRun` 的 SSL 故障**：Nova worker 的 `main`（`run_scope.py`）以 `with _WorkflowGuard(wf)` 进入时，SDK 的 `Workflow.__enter__` 发这一次请求建立工作流运行，它同样在建连重试循环外：也是单次廉价 boto3 调用，SDK 默认的 boto 配置内部另有一次重试（`total_max_attempts=2`）。它在 SSL 失败时异常冒泡出 `main`、以退出码 1 结束，core 归 engine_error、不按网络错重试。与上条 `ensure_workflow_definition` 是同一已知小缺陷、同一理由不纳入重试域，随真实失败样本再定是否纳入。
  - **`session_opened` 的 emit 位于建连重试域内且未包装（已知边界，不单独分类）**：两引擎都在 Start 返回后、取 CDP 连接头之前发 `session_opened`（[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4），这条 emit 在建连重试域内、异常不另包装。事件通道写失败（fd 读端已关时的 EPIPE、DDB 写入超时）会被瞬时网络判据当成建连瞬时故障，worker 丢弃这个会话、重新 `StartBrowserSession`，至多建 4 个会话（两引擎的建连尝试次数常量 `_CONNECT_ATTEMPTS` / `CONNECT_ATTEMPTS`），每个被丢弃的会话都会被 Stop，代价有界；两个引擎在这一点上的处理相同。不单独分类的理由：DDB 瞬时故障时重试可能成功；fd 读端关闭这类故障不会因重连而恢复，但代价只是几个随即停止的短会话。**被拒方案**：在 Python 与 TypeScript 两侧的瞬时网络判据里各加一条分类分支、把事件通道写失败排除在建连瞬时故障之外——收益只是少建几个随即被 Stop 的短会话。EPIPE 与 DDB 写入超时实际抛出的异常类型与文案尚未经真实执行核实。
  - **成功重试在 RunResult 里没有结构化记录——「本轮抖了多少」只能间接推出（已知边界，真跑暴露）**：worker 层建连重试**成功**后（如实测中曾连撞 3 次、第 4 次成功），最终 `JobResult` 就是干净的 `passed`——**每次失败原因只在 worker 的 stderr 日志里、不进 RunResult/RunReport**（成功重试=不记 error，是本 ADR 开头「务实止血、非 enterprise resilience」定位的有意取舍）。两个衍生的可观测性缺口：
    - **重试次数**：建出了会话的 attempt 各以一条会话记录（`session_opened` / `session_closed`，[0051](./0051-device-session-lifecycle-and-app-distribution.md) 决策 4）进入 job 的会话清单，只能从条数间接推出（Start 之前就失败的 attempt 不留会话记录），没有结构化计数；跨 run 统计「近期建连失败率」仍需另抓 stderr。
    - **重试/建连耗时**：`JobResult.duration_ms` 是 `scope_started→scope_done` 墙钟（[0024](./0024-worker-core-protocol.md)），**建连+重试全发生在 `scope_started` 之前**，故这段耗时既不进任何 scope 墙钟、也不单列——只隐没在 `RunResult.duration_ms`（run 总墙钟）里。实测：一次 3 连重试（光首个 attempt 的 CDP 超时就 30s）+ Nova 会话建立固有延迟（~40s）使总墙钟 249s 远大于两 scope 墙钟之和 67s，读者看「跑了 4 分钟但 scope 才 1 分钟」会困惑，却无处解释这 ~182s 去哪了。
    - **不影响正确性**（判定/成本正确；**血缘在此「成功重试」语境下也对**——会话最终成功建立、`scope_started` 已 emit、id 已回传；被重试丢弃的 attempt 中 Start 已返回的，其会话也随 `session_opened` 进入会话清单，Start 读超时或连接中断的已知边界见上「会话已起 ⟷ `scope_started` 已 emit」之间的血缘窗口条），纯可观测性缺口。**增强方向**（真需要时做）：worker 经 `scope_started` 自报 `connectAttempts`（重试次数，可选字段）+ core 用「首个 worker 事件到达 - worker spawn」测「建连墙钟」落进 `JobResult`（新增 optional 字段，与 scope 墙钟正交）；两者都进 RunResult → RunReport 可展示「本轮 N 次自愈重试、建连耗时 Xs」。重议闸门见下。
  - core job 重试时 trajectory 覆盖（run_id 不换,同一引擎重试可能覆盖上次 trajectory）——M 小、重试罕见,接受为已知小缺陷。
  - **SIGKILL 硬杀中断的 act 的卡死现场 trajectory 不自动归集进 RunReport**（随 [0024](./0024-worker-core-protocol.md) flag-only 改造收窄）：**flag-only 软停下大部分中断 act 的轨迹能归集**——SIGTERM 只置标志，in-flight act 靠 per-act `timeout=ACT_TIMEOUT_S` 有界返回（正常完成，或抛**可 catch 的** `ActTimeoutError`，[0024](./0024-worker-core-protocol.md) act 有界返回），worker 在 act 边界安全点**有机会**跑 `_collect_traj` 提前传该 act 轨迹、经 `step_done.reportRefs` 正常归集（act 边界提前上传经中断实测预演证实有效：最严酷的 SIGKILL 卡死场景下仍零丢失，因每步轨迹在 act 边界即传、不依赖优雅停或 scope 末 flush）。故孤儿收窄到 **grace 超时被 SIGKILL 硬杀**（grace < act_timeout，或 act 卡到 grace 耗尽）：此时 act 从未返回、worker 到不了安全点、`_collect_traj` 没机会跑 → 该 act trajectory 进不了 `report_refs`。它**可能留在** `nova-trajectories/<Nova Act 会话 id>/`（SDK 在中断清理时 flush 的 `.html`）、**且可能不完整**（配套 `_trajectory.json`/`session_summary.json` 往往没来得及写——实测 SIGKILL scope 只剩孤零 `.html`）。唯一能自动捞回它的途径是**扫盘**，但不值当为此破 [0027](./0027-runreport-aggregation-index.md) 的不透明搬运铁律（core / ReportStore 不 stat、不 fetch、不打开 ref，只按 `report_refs` 索引与链接）。靠 worker 日志里「AgentCore session X uses Nova Act session Y」那一行从 core 的 `session_id`（AgentCore 会话 id）找到按 Nova Act 会话 id 命名的目录查看。**若未来「看卡死现场」成高频需求** → 按已论证的通用解法实现：**worker 经 `scope_started` 自报 `artifactsDir`（产物落点契约，可选字段）+ 执行 adapter 的中断收尾扫盘**——孤儿恢复属 **Engine adapter 的收尾职责**（本地扫目录 / 未来 Fargate 查 S3，因执行环境而异），**不放 ReportStore（不破铁律）、不放 worker 的中断路径（不碰会话清理）**。**⚠️ 但 Fargate 侧此路已被 [0032](./0032-fargate-execution-environment.md)「Fargate 特有问题：处置结论」孤儿 reaper 条否决——物理不成立**：Fargate 容器盘停即销毁，没传 S3 的残余随盘没了、「查 S3」只能确认已传的、捞不回没传的。故上述「Fargate 查 S3」的通用解法**仅在** worker 产物落点改为持久卷/实时流式（残余不随盘销毁）时才成立；当前容器盘模型下是伪需求。本条的 subprocess「本地扫目录」路径不受此否决影响（残余真留本地盘），但 subprocess 残余本就「留盘可手动找、不算丢」、同样不值当自动化。

## 重议

- 若持续性网络故障频发、乘积打满成真实痛点 → 引 circuit-breaker / 全局退避。
- 若 act 中途断连成为高频场景 → 另立 ADR 设计会话状态恢复。
- **若「环境抖动率/建连耗时」成为需要跨 run 监控的运维信号**（如 CI 里频繁自愈重试拖慢批次、或需按环境健康度告警）→ 兑现上面「成功重试对 RunResult 透明」条记的增强：`connectAttempts` + 建连墙钟进 RunResult/RunReport。当前只单点真跑暴露、无监控需求，defer。
- 若 CI 中 worker 层建连重试耗尽（`network_error` 且零 `step_done`）仍频繁出现 → 评估经 CLI 开放 `network_retry`，并同时决定后台 `submit` 路径是否由推进器补上同一重试（只给 `run` 开会让两条路径行为不对称）。

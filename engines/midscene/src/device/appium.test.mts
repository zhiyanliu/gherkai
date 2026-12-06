// Appium 建连与上下文切换的单测（ADR 0052 决策 3、5、6；ADR 0051 决策 3、9、11）。运行：npx tsx --test src/device/appium.test.mts。
//
// 两层：
//   - 编排层：WebdriverIO 的 remote / attach 换成记录调用的假入口，核对能力集按目标的字段清单、三个实例各自的超时与重试、执行实例先于
//     探测实例发出第一条会话命令、newSession 的封顶与重试归因、拒装驱动辅助包与非瞬时失败的归类，以及会话能力的唯一读取点；
//   - 生命周期通道的只读原语：存活截图、控件树与为 evidence 读地址，对连接层错误与 502 / 503 / 504 重试一次、超时与 500 不重试
//     （与命令守卫的只读白名单同一条规则）；
//   - 真实运行层：真 webdriverio 对本机的假 WebDriver 服务建会话，核对 SDK 的真实行为——iOS Safari 会话上 remote() 返回前由建连实例
//     发出的那条请求确实会把连接池的超时定成建连实例的值（本模块据此修正）、修正之后执行实例的长命令不被建连实例与探测实例的短超时
//     切断、探测实例的短超时自己生效、截止信号中止在途请求、状态码经 transformResponse 钩子记下并能从错误对象读回、执行期传输层 0 次
//     重试、生命周期通道的只读原语在真实错误形态上重试一次、newSession 失败消息不带端点令牌与签名。Device Farm 端点与真机上的表现
//     （directConnect、服务端是否串行执行）不在这里证明，列入真机验收。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as http from "node:http";
import { attach as wdioAttach, remote as wdioRemote, type Browser } from "webdriverio";
import {
  CLIENT_TIMEOUTS, commandFailureKind, createAppiumConnector, createAppiumSession,
  newSessionCapabilities, newSessionRejectedMessage, readSessionCapabilities, withDeadline, type AppiumConnectorOptions,
  type ClientTimeouts, type WdioEntry,
} from "./appium.mjs";
import { CONNECTION_ERROR_CODES, GATEWAY_STATUS_CODES, TIMEOUT_ERROR_CODES, httpStatusOf } from "./guard.mjs";
import {
  EXEC_REQUEST_TIMEOUT_MS, NEW_COMMAND_TIMEOUT_S, NEW_SESSION_TIMEOUT_FLOOR_MS, PAGE_LOAD_TIMEOUT_MS, PROBE_TIMEOUT_MS,
} from "./limits.mjs";
import {
  SESSION_LOST_BEFORE_START_MESSAGE, SESSION_LOST_MESSAGE, type AcquireBudget, type ConnectOutcome, type ConnectRequest,
} from "./surface.mjs";
import { WDIO_LOG_LEVEL, wdioLogMaskingInstalled } from "./wdio-log.mjs";
import { readClassification } from "../worker/surface.mjs";
import { streamText } from "../../testing/worker-exit.mjs";

const TOKEN = "SECRETTOKEN0123456789abcdef";
const ENDPOINT = `https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/${TOKEN}`;
const PRESIGNED = "https://gherkai-apps.s3.us-west-2.amazonaws.com/apps/9f2c/shop.apk?X-Amz-Algorithm=AWS4-HMAC-SHA256" +
  "&X-Amz-Credential=AKIAEXAMPLE%2F20261030%2Fus-west-2%2Fs3%2Faws4_request&X-Amz-Date=20261030T000000Z&X-Amz-Expires=3600" +
  "&X-Amz-SignedHeaders=host&X-Amz-Signature=0123456789abcdef0123456789abcdef";

function budgetOf(remaining: { ms: number }): AcquireBudget & { controller: AbortController } {
  const controller = new AbortController();
  return { controller, signal: controller.signal, remainingMs: () => remaining.ms };
}

const webReq = (device: "android" | "ios" = "android", endpoint = ENDPOINT): ConnectRequest =>
  ({ endpoint, device, uiKind: "web", appId: null, appUrl: null });
const appReq = (device: "android" | "ios" = "android"): ConnectRequest =>
  ({ endpoint: ENDPOINT, device, uiKind: "app", appId: device === "android" ? "com.example.shop" : "com.example.Shop", appUrl: PRESIGNED });

/** assert.throws / rejects 的校验函数：抛出的恰是 Error（构造函数相同），消息是整句 message，没有自有的可枚举字段，也没有归类标记。 */
function plainError(message: string) {
  return (e: unknown) => {
    assert.deepStrictEqual(
      { type: (e as Error).constructor, message: (e as Error).message, fields: { ...(e as object) }, classification: readClassification(e) },
      { type: Error, message, fields: {}, classification: null });
    return true;
  };
}

/** 真实 WebdriverIO 抛出的错误的要素：构造函数的名字（webdriver 不导出它的错误类）、整句、请求地址、其余自有字段、经状态码钩子记下
 *  的状态码与失败种类。错误上的 opts 是 webdriver 发这次请求的选项（连接池、这次请求的中止信号与请求头），用例控制不了，不比。 */
function webdriverErrorOf(e: unknown) {
  const { opts: _opts, url, ...fields } = e as Record<string, unknown>;
  return {
    type: (e as Error).constructor.name, message: (e as Error).message, url: String(url), fields,
    status: httpStatusOf(e), kind: commandFailureKind(e),
  };
}
/** webdriverErrorOf 的期望：请求本身失败（超时、连接断开）时没有状态码与响应体。 */
const requestFailed = (message: string, url: string, code: string, kind: string) =>
  ({ type: "WebDriverRequestError", message, url, fields: { statusCode: undefined, body: undefined, code }, status: null, kind });
/** webdriverErrorOf 的期望：服务端回了非 2xx。 */
const responseFailed = (message: string, url: string, status: number, kind: string) =>
  ({ type: "_WebDriverResponseError", message, url, fields: { name: "unknown error" }, status, kind });
const TIMED_OUT = 'WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option.';

// 执行前失败交给使用方的整句
const ACQUIRE_TIMEOUT = "在等待时间内没有拿到可用设备，请稍后重试或调大获取设备的等待时间";

// ---- 客户端选项的期望 ----

// 端点拆开的四项：令牌在路径里
const ENDPOINT_PARTS = { protocol: "https", hostname: "devicefarm-interactive-global.us-west-2.api.aws", port: 443, path: `/remote-endpoint/${TOKEN}` };
/** 三个实例共用的客户端选项：日志级别 error、传输层 0 次重试、关掉直连；请求与响应两个钩子是生产代码里的函数，用例写不出它们本身，
 *  按要素比（是函数），响应钩子的行为另由「状态码钩子只有一份」一条核对。 */
const clientOptions = (connectionRetryTimeout: number) => ({
  ...ENDPOINT_PARTS, logLevel: "error", connectionRetryTimeout, connectionRetryCount: 0, enableDirectConnect: false,
  transformRequest: "function", transformResponse: "function",
});
/** 把一份记下的客户端选项里取值为函数的项写成它的类型，其余原样，与 clientOptions 的期望相比。 */
const hooksAsTypes = (o: Record<string, unknown>) =>
  Object.fromEntries(Object.entries(o).map(([k, v]) => [k, typeof v === "function" ? typeof v : v]));
// newSession 的能力集与假会话回报的能力
const WEB_ANDROID_CAPS = { platformName: "Android", "appium:automationName": "UiAutomator2", "appium:newCommandTimeout": 900, browserName: "Chrome" };
const ANDROID_APP_CAPS = {
  platformName: "Android", "appium:automationName": "UiAutomator2", "appium:newCommandTimeout": 900,
  "appium:app": PRESIGNED, "appium:autoLaunch": false, "appium:noReset": true,
};
const SESSION_CAPS = { platformName: "Android", "appium:automationName": "UiAutomator2", platformVersion: "14" };
/** remote() 的一次调用：发 newSession 时的选项，与 newSession 返回之后（修饰函数改过单请求超时）的选项；没有建成时后者为空。 */
const remoteCall = (timeoutMs: number, capabilities: Record<string, unknown>, connected: boolean) => ({
  options: { ...clientOptions(timeoutMs), capabilities },
  afterModifier: connected ? { ...clientOptions(180_000), capabilities } : {},
});
/** 建成会话之后的两个 attach：执行实例与探测实例，附到 sessionId 那个会话上，单请求超时都是 180 秒。 */
const attachesTo = (sessionId: string, capabilities: Record<string, unknown> = SESSION_CAPS) => ["attach1", "attach2"].map((role) => ({
  role, options: { sessionId, capabilities, ...clientOptions(180_000) },
}));

// ---- 能力集与会话能力 ----

test("能力集按目标的字段清单：网页目标带 browserName，应用目标带预签名地址、关自动启动与重置，两个平台都不带应用标识（appPackage 会让端点跳过下载）", () => {
  const common = { "appium:newCommandTimeout": NEW_COMMAND_TIMEOUT_S };
  assert.deepEqual(newSessionCapabilities(webReq("android")),
    { platformName: "Android", "appium:automationName": "UiAutomator2", browserName: "Chrome", ...common });
  assert.deepEqual(newSessionCapabilities(webReq("ios")),
    { platformName: "iOS", "appium:automationName": "XCUITest", browserName: "Safari", ...common });
  assert.deepEqual(newSessionCapabilities(appReq("android")), {
    platformName: "Android", "appium:automationName": "UiAutomator2", ...common,
    "appium:app": PRESIGNED, "appium:autoLaunch": false, "appium:noReset": true,
  });
  assert.deepEqual(newSessionCapabilities(appReq("ios")), {
    platformName: "iOS", "appium:automationName": "XCUITest", ...common,
    "appium:app": PRESIGNED, "appium:autoLaunch": false, "appium:noReset": true,
  });
  assert.equal(NEW_COMMAND_TIMEOUT_S, 900);
  assert.throws(() => newSessionCapabilities({ ...appReq(), appUrl: null }), plainError("应用目标建立 Appium 会话时缺少安装包地址或应用标识"));
});

test("会话能力的唯一读取点：automationName 与系统版本带不带 appium: 前缀都认，缺失时给空串与 null", () => {
  assert.deepEqual(readSessionCapabilities({ "appium:automationName": "XCUITest", platformVersion: "18.6" }),
    { automationName: "XCUITest", platformVersion: "18.6" });
  assert.deepEqual(readSessionCapabilities({ automationName: "UiAutomator2", "appium:platformVersion": 15 }),
    { automationName: "UiAutomator2", platformVersion: "15" });
  assert.deepEqual(readSessionCapabilities(null), { automationName: "", platformVersion: null });
});

// ---- 编排层：假入口 ----

/** 替身记下的一次调用：名字与收到的全部实参，以冒号相接（字符串原样，其余写成 JSON）。 */
const callOf = (name: string, args: unknown[]): string =>
  [name, ...args.map((a) => typeof a === "string" ? a : JSON.stringify(a))].join(":");

interface FakeClient {
  role: string;
  options: Record<string, unknown>;
  /** attach 交回的实例。 */
  client: unknown;
}

interface FakeWdioScript {
  /** 依次的 newSession 结果；"ok" 建好会话。错误可带 status：先经 transformResponse 报给钩子再抛出。 */
  newSession?: Array<"ok" | (Error & { status?: number })>;
  capabilities?: Record<string, unknown>;
  /** 执行实例的第一条会话命令（getContext）抛出的异常。 */
  firstCommandFailure?: Error;
  pageLoadFails?: boolean;
  /** remote 返回前调用（测试在这里中止预算或推进剩余时间）。 */
  onRemote?: (attempt: number) => void;
}

function fakeWdio(script: FakeWdioScript = {}) {
  const calls: string[] = [];
  const remotes: Array<{ options: Record<string, unknown>; afterModifier: Record<string, unknown> }> = [];
  const attaches: FakeClient[] = [];
  const queue = [...(script.newSession ?? ["ok"])];
  const capabilities = script.capabilities ?? { platformName: "Android", "appium:automationName": "UiAutomator2", platformVersion: "14" };
  let n = 0;
  const entry: WdioEntry = {
    remote: (async (options: Record<string, unknown>, modifier?: (c: unknown, o: Record<string, unknown>) => unknown) => {
      n++;
      calls.push("remote");
      const record = { options: { ...options }, afterModifier: {} as Record<string, unknown> };
      remotes.push(record);
      script.onRemote?.(n);
      const next = queue.shift() ?? "ok";
      if (next !== "ok") {
        if (next.status !== undefined) {
          (options.transformResponse as (r: { statusCode: number }, o: object) => unknown)({ statusCode: next.status }, {});
        }
        throw next;
      }
      const client = {
        sessionId: `0f0f-${n}`, capabilities,
        async deleteSession(...args: unknown[]) { calls.push(callOf("connect.deleteSession", args)); },
      };
      modifier?.(client, options);
      record.afterModifier = { ...options };
      return client;
    }) as unknown as WdioEntry["remote"],
    attach: (async (options: Record<string, unknown>) => {
      const role = `attach${attaches.length + 1}`;
      calls.push(role);
      const client = {
        on(...args: unknown[]) { calls.push(callOf(`${role}.on`, args)); },
        async getContext(...args: unknown[]) {
          calls.push(callOf(`${role}.getContext`, args));
          if (script.firstCommandFailure !== undefined) throw script.firstCommandFailure;
          return "NATIVE_APP";
        },
        async setTimeout(...args: unknown[]) {
          calls.push(callOf(`${role}.setTimeout`, args));
          if (script.pageLoadFails) throw new Error("not implemented");
        },
      } as unknown as Browser;
      attaches.push({ role, options: { ...options }, client });
      return client;
    }) as unknown as WdioEntry["attach"],
  };
  return { entry, calls, remotes, attaches };
}

/** 假入口记下的调用，客户端选项里的函数写成类型，与 remoteCall、attachesTo 的期望相比。 */
function recorded(f: ReturnType<typeof fakeWdio>) {
  return {
    remotes: f.remotes.map((r) => ({ options: hooksAsTypes(r.options), afterModifier: hooksAsTypes(r.afterModifier) })),
    attaches: f.attaches.map((a) => ({ role: a.role, options: hooksAsTypes(a.options) })),
  };
}

function connector(f: ReturnType<typeof fakeWdio>, extra: Partial<AppiumConnectorOptions> = {}) {
  const logs: string[] = [];
  const order: string[] = f.calls;
  return {
    logs,
    connector: createAppiumConnector({
      wdio: f.entry, installLogMasking: (...args: unknown[]) => { order.push(callOf("installLogMasking", args)); },
      log: (l) => logs.push(l), ...extra,
    }),
  };
}

/** connect 的结果整份。建成的会话带方法与客户端实例，按要素比：两个客户端实例比同一性（执行实例是第一个 attach 交回的实例、探测
 *  实例是第二个），等待函数是生产的缺省实现、比类型，其余自有字段原样。 */
function outcomeOf(outcome: ConnectOutcome, attaches: FakeClient[]): unknown {
  if (outcome.kind !== "connected") return outcome;
  const { session, ...rest } = outcome;
  const { exec, probe, sleep, ...facts } = session as unknown as Record<string, unknown>;
  return { ...rest, session: { ...facts, exec: exec === attaches[0]?.client, probe: probe === attaches[1]?.client, sleep: typeof sleep } };
}

/** 经假入口执行一次 connect：交回 outcomeOf 给出的结果，与假入口、日志回调记下的全部内容。 */
async function connectRecord(f: ReturnType<typeof fakeWdio>, budget: AcquireBudget, req: ConnectRequest = webReq()) {
  const { connector: c, logs } = connector(f);
  const outcome = outcomeOf(await c.connect(req, budget), f.attaches);
  return { outcome, ...recorded(f), calls: f.calls, logs };
}

/** 按脚本建一个假入口、给定剩余预算执行一次 connect，交回 connectRecord 的整份记录。 */
const connectWith = (script: FakeWdioScript, remaining: { ms: number }, req: ConnectRequest = webReq()) =>
  connectRecord(fakeWdio(script), budgetOf(remaining), req);

/** 建成的会话按 outcomeOf 的要素：目标的平台与会话回报的事实。 */
const connectedAs = (device: "android" | "ios", automationName: string, platformVersion: string) =>
  ({ kind: "connected", session: { device, automationName, platformVersion, exec: true, probe: true, sleep: "function" } });
/** 假会话缺省回报的能力（SESSION_CAPS）在 Android 目标上建成的会话。 */
const CONNECTED = connectedAs("android", "UiAutomator2", "14");

// 建成会话的那一段调用：执行实例、它的第一条会话命令，网页目标另设页面加载超时（取 ADR 0052 超时分层表的 150 秒），最后是探测实例
const SET_PAGE_LOAD = 'attach1.setTimeout:{"pageLoad":150000}';
const ESTABLISH_WEB = ["attach1", "attach1.getContext", SET_PAGE_LOAD, "attach2"];
const ESTABLISH_APP = ["attach1", "attach1.getContext", "attach2"];

const clientTimeoutError = (): Error => new Error(
  `WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option. when running "${ENDPOINT}/session" with method "POST"`,
);

test("三个实例的超时与重试各自显式设定：建连取下限与剩余预算的较小者，执行与探测各自的单请求超时，传输层都不重试", async () => {
  // 建连实例的 newSession 取下限 305 秒（剩余预算 600 秒），返回之后改为执行实例的 180 秒；执行与探测实例都是 180 秒（ADR 0052 分层表 ⑪）；
  // 建第一个实例之前装好日志掩码
  assert.deepStrictEqual(await connectWith({}, { ms: 600_000 }), {
    outcome: CONNECTED, remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, true)], attaches: attachesTo("0f0f-1"),
    calls: ["installLogMasking", "remote", ...ESTABLISH_WEB], logs: [],
  });
  assert.equal(NEW_SESSION_TIMEOUT_FLOOR_MS, 4 * 60_000 + 65_000);
  assert.equal(EXEC_REQUEST_TIMEOUT_MS, 180_000);
  assert.equal(PROBE_TIMEOUT_MS, EXEC_REQUEST_TIMEOUT_MS);
  assert.equal(WDIO_LOG_LEVEL, "error");
});

test("状态码钩子只有一份：三个实例的 transformResponse 都经守卫的 recordHttpStatus 记到请求选项上，错误对象经 httpStatusOf 读回", async () => {
  const f = fakeWdio();
  await connector(f).connector.connect(webReq(), budgetOf({ ms: 600_000 }));
  const hooks = [f.remotes[0]!.options, ...f.attaches.map((a) => a.options)]
    .map((o) => o.transformResponse as (r: { statusCode: number }, o: object) => unknown);
  // 建连实例与两个 attach 各一个，都是函数
  assert.deepStrictEqual(hooks.map((h) => typeof h), ["function", "function", "function"]);
  for (const [i, hook] of hooks.entries()) {
    const requestOptions = { method: "GET" };
    const response = { statusCode: 502 + i, body: {} };
    assert.strictEqual(hook(response, requestOptions), response, "钩子原样返回响应");
    // webdriver 10.0.2 抛出的错误把同一个请求选项对象挂在 opts 上
    assert.equal(httpStatusOf(Object.assign(new Error("Bad Gateway"), { opts: requestOptions })), 502 + i);
    assert.equal(commandFailureKind(Object.assign(new Error("Bad Gateway"), { opts: requestOptions })), "gateway");
  }
});

test("建会话之后、探测实例建立之前，第一条会话命令由执行实例发出；网页目标另由执行实例设页面加载超时", async () => {
  // attach1 是执行实例
  assert.deepStrictEqual(await connectWith({}, { ms: 600_000 }), {
    outcome: CONNECTED, remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, true)], attaches: attachesTo("0f0f-1"),
    calls: ["installLogMasking", "remote", ...ESTABLISH_WEB], logs: [],
  });
  assert.equal(PAGE_LOAD_TIMEOUT_MS, 150_000);
  // 应用目标不设页面加载超时
  assert.deepStrictEqual(await connectWith({}, { ms: 600_000 }, appReq()), {
    outcome: CONNECTED, remotes: [remoteCall(305_000, ANDROID_APP_CAPS, true)], attaches: attachesTo("0f0f-1"),
    calls: ["installLogMasking", "remote", ...ESTABLISH_APP], logs: [],
  });
});

test("newSession 返回后，建连实例此后的单请求超时改为执行实例的值（iOS Safari 上 remote() 返回前它还会再发一条请求）", async () => {
  // newSession 本身被剩余预算封顶到 30 秒，返回之后改为执行实例的 180 秒
  assert.deepStrictEqual(await connectWith({}, { ms: 30_000 }, webReq("ios")), {
    outcome: connectedAs("ios", "UiAutomator2", "14"),
    remotes: [remoteCall(30_000, {
      platformName: "iOS", "appium:automationName": "XCUITest", "appium:newCommandTimeout": 900, browserName: "Safari",
    }, true)],
    attaches: attachesTo("0f0f-1"), calls: ["installLogMasking", "remote", ...ESTABLISH_WEB], logs: [],
  });
});

test("未能设置页面加载超时只记日志、照常建好会话（它本就只是尽力而为）", async () => {
  assert.deepStrictEqual(await connectWith({ pageLoadFails: true }, { ms: 600_000 }), {
    outcome: CONNECTED, remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, true)], attaches: attachesTo("0f0f-1"),
    calls: ["installLogMasking", "remote", ...ESTABLISH_WEB],
    logs: ["worker: 未能设置页面加载超时，导航只受单条命令的请求超时约束（不影响判定）：Error: not implemented"],
  });
});

test("建好的会话交出执行实例、探测实例与会话回报的事实", async () => {
  const ios = { platformName: "iOS", "appium:automationName": "XCUITest", platformVersion: "18.6" };
  // 会话对象带方法，按 outcomeOf 的要素比：会话回报的事实，执行实例是第一个 attach 交回的实例、探测实例是第二个
  assert.deepStrictEqual(await connectWith({ capabilities: ios }, { ms: 600_000 }, webReq("ios")), {
    outcome: connectedAs("ios", "XCUITest", "18.6"),
    remotes: [remoteCall(305_000, {
      platformName: "iOS", "appium:automationName": "XCUITest", "appium:newCommandTimeout": 900, browserName: "Safari",
    }, true)],
    attaches: attachesTo("0f0f-1", ios), calls: ["installLogMasking", "remote", ...ESTABLISH_WEB], logs: [],
  });
});

// ---- newSession 的封顶与重试归因 ----

const ACQUIRE_TIMED_OUT: ConnectOutcome = {
  kind: "terminated", termination: { errorType: "acquire_timeout", message: ACQUIRE_TIMEOUT },
};
/** 没有建成会话的 connect 的整份记录：只发了 remotes 列出的 newSession，没有 attach，也没有日志。 */
const notConnected = (outcome: unknown, remotes: unknown[]) => ({
  outcome, remotes, attaches: [], calls: ["installLogMasking", ...remotes.map(() => "remote")], logs: [],
});
/** 第一次 newSession 失败、重试一次建成的 connect 的整份记录：会话是第二次 newSession 建成的那一个。 */
const RETRIED_AND_CONNECTED = {
  outcome: CONNECTED,
  remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, false), remoteCall(305_000, WEB_ANDROID_CAPS, true)],
  attaches: attachesTo("0f0f-2"), calls: ["installLogMasking", "remote", "remote", ...ESTABLISH_WEB], logs: [],
};

test("被剩余预算封顶的 newSession 客户端超时归 acquire_timeout，不重试", async () => {
  assert.deepStrictEqual(await connectWith({ newSession: [clientTimeoutError()] }, { ms: 60_000 }),
    notConnected(ACQUIRE_TIMED_OUT, [remoteCall(60_000, WEB_ANDROID_CAPS, false)]));
});

test("未封顶的客户端超时是瞬时失败：预算允许时只重试 newSession 一次，第二次的超时取当时的剩余预算", async () => {
  const remaining = { ms: 900_000 };
  // 第二次剩余 595 秒，仍取下限
  assert.deepStrictEqual(await connectWith({
    newSession: [clientTimeoutError(), "ok"],
    onRemote: (attempt) => { if (attempt === 1) remaining.ms = 900_000 - NEW_SESSION_TIMEOUT_FLOOR_MS; },
  }, remaining), RETRIED_AND_CONNECTED);

  // 只重试一次，重试之后仍超时归 acquire_timeout
  assert.deepStrictEqual(await connectWith({ newSession: [clientTimeoutError(), clientTimeoutError()] }, { ms: 900_000 }),
    notConnected(ACQUIRE_TIMED_OUT, [remoteCall(305_000, WEB_ANDROID_CAPS, false), remoteCall(305_000, WEB_ANDROID_CAPS, false)]));

  // 预算不够再重试一次
  const noBudget = { ms: 600_000 };
  assert.deepStrictEqual(await connectWith({ newSession: [clientTimeoutError()], onRemote: () => { noBudget.ms = 0; } }, noBudget),
    notConnected(ACQUIRE_TIMED_OUT, [remoteCall(305_000, WEB_ANDROID_CAPS, false)]));
});

test("传输层失败（连接层错误、连接被拒、HTTP 502 / 503 / 504）同样只重试 newSession 一次", async () => {
  const reset = new Error(`WebDriverError: Request failed with error code ECONNRESET when running "${ENDPOINT}/session" with method "POST"`);
  const refused = new Error('Unable to connect to "https://devicefarm-interactive-global.us-west-2.api.aws:443/remote-endpoint/x", make sure browser driver is running on that address.');
  const unavailable = Object.assign(new Error("WebDriverError: Service Unavailable"), { status: 503 });
  for (const failure of [reset, refused, unavailable]) {
    assert.deepStrictEqual(await connectWith({ newSession: [failure, "ok"] }, { ms: 900_000 }), RETRIED_AND_CONNECTED, failure.message);
  }
});

test("newSession 的瞬时失败按守卫导出的同一份连接层错误码与网关类状态码判定：每个码都只重试一次", async () => {
  const failures: Error[] = [
    ...[...CONNECTION_ERROR_CODES].map((code) => new Error(
      `WebDriverError: Request failed with error code ${code} when running "${ENDPOINT}/session" with method "POST"`,
    )),
    ...[...GATEWAY_STATUS_CODES].map((status) => Object.assign(new Error("WebDriverError: Gateway"), { status })),
  ];
  for (const failure of failures) {
    assert.deepStrictEqual(await connectWith({ newSession: [failure, "ok"] }, { ms: 900_000 }), RETRIED_AND_CONNECTED, failure.message);
  }
});

test("设备单元拒装驱动辅助包：返回 replace_device（换不换台由接缝决定），原因已脱敏、去掉端点与能力集，不重试", async () => {
  const refusal = new Error(
    "WebDriverError: An unknown server-side error occurred while processing the command. Original error: Failure " +
    `[INSTALL_FAILED_USER_RESTRICTED: Install canceled by user] when running "${ENDPOINT}/session" with method "POST" and args "{}"`,
  );
  // 原因只到服务端的报错为止：端点、令牌与请求参数都不在里面
  assert.deepStrictEqual(await connectWith({ newSession: [refusal] }, { ms: 900_000 }), notConnected({
    kind: "replace_device",
    reason: "An unknown server-side error occurred while processing the command. Original error: Failure " +
      "[INSTALL_FAILED_USER_RESTRICTED: Install canceled by user]",
  }, [remoteCall(305_000, WEB_ANDROID_CAPS, false)]));
});

test("newSession 的非瞬时失败（服务端拒绝建会话、安装失败）归 precheck_failed，消息带脱敏后的服务端原因，不重试", async () => {
  const rejected = Object.assign(new Error(
    `WebDriverError: An unknown server-side error occurred while processing the command. Original error: Could not install app from ${PRESIGNED} ` +
    `when running "${ENDPOINT}/session" with method "POST" and args "{\\"capabilities\\":{}}"`,
  ), { status: 500 });
  // 服务端原因去掉 webdriver 追加的「when running …」一段、脱敏、压成一行，再按码点截到 300 个（lib/error-text.mts 的缺省上限，截在
  // 预签名地址中间）：截断点之前的 Credential 换成了 ***。预签名地址的签名与 webdriver 追加的那一段（端点与令牌在里面）在这个输入下
  // 都落在截断点之后，这条用例看不出签名是否盖住、那一段是否切掉：签名的掩码由「真实运行：newSession 被服务端拒绝」一条守住，那一段
  // 的切除由那一条与上面 replace_device 一条守住
  assert.deepStrictEqual(await connectWith({ newSession: [rejected] }, { ms: 900_000 }, appReq()), notConnected({
    kind: "terminated",
    termination: {
      errorType: "precheck_failed",
      message: "设备未能建立执行测试所需的 Appium 会话：An unknown server-side error occurred while processing the command. " +
        "Original error: Could not install app from https://gherkai-apps.s3.us-west-2.amazonaws.com/apps/9f2c/shop.apk" +
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=***&X-Amz-Date=20261030T000000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=h" +
        "；请换一台设备后重试；应用目标请同时确认安装包能在这台设备上安装",
    },
  }, [remoteCall(305_000, ANDROID_APP_CAPS, false)]));
  assert.equal(newSessionRejectedMessage(""), "设备未能建立执行测试所需的 Appium 会话；请换一台设备后重试；应用目标请同时确认安装包能在这台设备上安装");
});

test("获取预算已中止（到期或进入终结）：不发 newSession，归 acquire_timeout；newSession 进行中中止同样归 acquire_timeout", async () => {
  const b = budgetOf({ ms: 600_000 });
  b.controller.abort(new Error("finalizing"));
  assert.deepStrictEqual(await connectRecord(fakeWdio(), b), notConnected(ACQUIRE_TIMED_OUT, []));

  const b2 = budgetOf({ ms: 600_000 });
  const g = fakeWdio({
    newSession: [new Error("WebDriverError: finalizing when running \"x\" with method \"POST\"")],
    onRemote: () => b2.controller.abort(new Error("finalizing")),
  });
  assert.deepStrictEqual(await connectRecord(g, b2), notConnected(ACQUIRE_TIMED_OUT, [remoteCall(305_000, WEB_ANDROID_CAPS, false)]));
});

test("newSession 之后的准备失败：先尽力删掉刚建好的 Appium 会话再抛出；预算已中止时不再发命令", async () => {
  // 抛出的就是第一条会话命令的异常（同一个对象），没有挂归类标记
  const rethrown = (failure: Error) => (e: unknown) => {
    assert.deepStrictEqual({ same: e === failure, message: (e as Error).message, classification: readClassification(e) },
      { same: true, message: "UND_ERR_CLOSED", classification: null });
    return true;
  };
  const closed = new Error("UND_ERR_CLOSED");
  const f = fakeWdio({ firstCommandFailure: closed });
  const { connector: c, logs } = connector(f);
  await assert.rejects(c.connect(webReq(), budgetOf({ ms: 600_000 })), rethrown(closed));
  // 第一条命令失败就不再建探测实例
  assert.deepStrictEqual({ ...recorded(f), calls: f.calls, logs }, {
    remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, true)], attaches: attachesTo("0f0f-1").slice(0, 1),
    calls: ["installLogMasking", "remote", "attach1", "attach1.getContext", "connect.deleteSession"], logs: [],
  });

  const b = budgetOf({ ms: 600_000 });
  const closedLate = new Error("UND_ERR_CLOSED");
  const g = fakeWdio({ firstCommandFailure: closedLate });
  const origAttach = g.entry.attach;
  g.entry.attach = (async (o: never) => { b.controller.abort(new Error("finalizing")); return origAttach(o); }) as never;
  const late = connector(g);
  await assert.rejects(late.connector.connect(webReq(), b), rethrown(closedLate));
  assert.deepStrictEqual({ ...recorded(g), calls: g.calls, logs: late.logs }, {
    remotes: [remoteCall(305_000, WEB_ANDROID_CAPS, true)], attaches: attachesTo("0f0f-1").slice(0, 1),
    calls: ["installLogMasking", "remote", "attach1", "attach1.getContext"], logs: [],
  });
});

// ---- 生命周期通道的只读原语：重试一次（ADR 0052 决策 6 的只读白名单）----

const codeError = (code: string): Error => Object.assign(new Error(`WebDriverError: Request failed with error code ${code}`), { code });
const statusError = (status: number): Error => Object.assign(new Error(`WebDriverError: server answered ${status}`), { statusCode: status });
const execTimeout = (): Error => Object.assign(
  new Error('WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option.'), { code: "ETIMEDOUT" },
);

/** 假的执行实例与探测实例：按命令名排好的失败依次抛出，之后照常返回；calls 记下每条发出的命令与它的全部实参（callOf）。 */
function scriptedSession(failures: Record<string, Error[]> = {}, device: "android" | "ios" = "ios") {
  const calls: string[] = [];
  const queues = new Map(Object.entries(failures).map(([k, v]) => [k, [...v]]));
  const run = <T>(name: string, value: T) => async (...args: unknown[]): Promise<T> => {
    calls.push(callOf(name, args));
    const next = queues.get(name)?.shift();
    if (next !== undefined) throw next;
    return value;
  };
  const exec = {
    getPageSource: run("exec.getPageSource", "<hierarchy/>"),
    getContexts: run("exec.getContexts", ["NATIVE_APP", device === "ios" ? "WEBVIEW_1" : "CHROMIUM"]),
    switchContext: run("exec.switchContext", null),
    getUrl: run("exec.getUrl", "https://shop.example/"),
    getContext: run("exec.getContext", "NATIVE_APP"),
  } as unknown as Browser;
  const probe = { takeScreenshot: run("probe.takeScreenshot", "iVBORw0KGgo=") } as unknown as Browser;
  const session = createAppiumSession({
    clients: { exec, probe }, device, capabilities: { "appium:automationName": "XCUITest" }, sleep: async () => {},
  });
  return { session, calls };
}

test("存活截图：连接层错误与 502 / 503 / 504 经探测实例重试一次；超时、500 与重试后仍失败照原样抛出（由接缝先查会话状态）", async () => {
  for (const fault of [codeError("ECONNRESET"), codeError("ENOTFOUND"), statusError(503)]) {
    const h = scriptedSession({ "probe.takeScreenshot": [fault] });
    await h.session.probeScreenshot();
    assert.deepEqual(h.calls, ["probe.takeScreenshot", "probe.takeScreenshot"], fault.message);
  }
  for (const fault of [execTimeout(), codeError("UND_ERR_HEADERS_TIMEOUT"), statusError(500)]) {
    const h = scriptedSession({ "probe.takeScreenshot": [fault] });
    await assert.rejects(h.session.probeScreenshot(), (e) => e === fault);
    assert.deepEqual(h.calls, ["probe.takeScreenshot"], fault.message);
  }
  const second = statusError(502);
  const twice = scriptedSession({ "probe.takeScreenshot": [codeError("EPIPE"), second] });
  await assert.rejects(twice.session.probeScreenshot(), (e) => e === second);
  assert.deepStrictEqual(twice.calls, ["probe.takeScreenshot", "probe.takeScreenshot"], "只重试一次");
});

test("控件树：连接层错误与网关类状态码重试一次；截止信号已中止时不重试，超时不重试", async () => {
  const ok = scriptedSession({ "exec.getPageSource": [codeError("UND_ERR_SOCKET")] });
  assert.equal(await ok.session.pageSource(AbortSignal.timeout(5_000)), "<hierarchy/>");
  assert.deepEqual(ok.calls, ["exec.getPageSource", "exec.getPageSource"]);

  const slow = execTimeout();
  const timeout = scriptedSession({ "exec.getPageSource": [slow] });
  await assert.rejects(timeout.session.pageSource(AbortSignal.timeout(5_000)), (e) => e === slow);
  assert.deepEqual(timeout.calls, ["exec.getPageSource"]);

  // 第一次失败期间截止信号已中止（evidence 的采集预算到点）：不再发第二次
  const controller = new AbortController();
  const reset = codeError("ECONNRESET");
  const late = scriptedSession({ "exec.getPageSource": [reset] });
  const exec = late.session.exec as unknown as { getPageSource: () => Promise<string> };
  const original = exec.getPageSource;
  exec.getPageSource = async () => { controller.abort(new Error("evidence 预算到点")); return original(); };
  await assert.rejects(late.session.pageSource(controller.signal), (e) => e === reset);
  assert.deepEqual(late.calls, ["exec.getPageSource"]);
});

test("为 evidence 读地址：列上下文与读地址各自对连接层错误与网关类状态码重试一次；切入不重试；超时只记读不到", async () => {
  const ok = scriptedSession({ "exec.getContexts": [codeError("ECONNRESET")], "exec.getUrl": [statusError(504)] });
  assert.deepEqual(await ok.session.readWebAddress(AbortSignal.timeout(5_000)), { url: "https://shop.example/" });
  assert.deepEqual(ok.calls, [
    "exec.getContexts", "exec.getContexts", "exec.switchContext:WEBVIEW_1", "exec.getUrl", "exec.getUrl", "exec.switchContext:NATIVE_APP",
  ]);

  const switchFails = scriptedSession({ "exec.switchContext": [codeError("ECONNRESET")] });
  assert.deepEqual(await switchFails.session.readWebAddress(AbortSignal.timeout(5_000)), { missing: "error" });
  assert.deepStrictEqual(switchFails.calls, ["exec.getContexts", "exec.switchContext:WEBVIEW_1"], "切换上下文不在只读白名单里");

  const timeout = scriptedSession({ "exec.getUrl": [execTimeout()] });
  assert.deepEqual(await timeout.session.readWebAddress(AbortSignal.timeout(5_000)), { missing: "error" });
  // 读地址只发一次，读完尽力切回原生上下文
  assert.deepStrictEqual(timeout.calls, ["exec.getContexts", "exec.switchContext:WEBVIEW_1", "exec.getUrl", "exec.switchContext:NATIVE_APP"]);
});

test("读当前上下文：字符串原样返回，详细形态的对象取 id，认不出的形态为空字符串", async () => {
  for (const [reported, expected] of [
    ["WEBVIEW_1", "WEBVIEW_1"], ["", ""], [{ id: "CHROMIUM", title: "Shop" }, "CHROMIUM"], [null, ""], [{ id: 7 }, ""], [3, ""],
  ] as const) {
    const h = scriptedSession();
    (h.session.exec as unknown as { getContext: () => Promise<unknown> }).getContext = async () => reported;
    assert.strictEqual(await h.session.currentContext(), expected, JSON.stringify(reported));
  }
});

test("执行前的会话丢失消息：说的是准备设备期间会话已结束、step 都没有执行，与执行中途的那句不同", () => {
  assert.deepStrictEqual({ before: SESSION_LOST_BEFORE_START_MESSAGE, during: SESSION_LOST_MESSAGE }, {
    before: "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行",
    during: "远程访问会话在执行中途结束，本 scope 余下的 step 未执行；可缩短 scope 或检查是否有人手动停止了会话",
  });
});

// ---- 失败种类与状态码（纯函数）----

test("失败种类：一切超时（含真实网络的 ETIMEDOUT 与 undici 的三种超时码）归 client_timeout；连接层错误码、网关类状态码与其它服务端错误各自归类", () => {
  const timeout = Object.assign(new Error('WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option.'), { code: "ETIMEDOUT" });
  const netTimeout = Object.assign(new Error("WebDriverError: Request failed with error code ETIMEDOUT"), { code: "ETIMEDOUT" });
  assert.equal(commandFailureKind(timeout), "client_timeout");
  assert.equal(commandFailureKind(netTimeout), "client_timeout");
  for (const code of TIMEOUT_ERROR_CODES) assert.equal(commandFailureKind(Object.assign(new Error(code), { code })), "client_timeout");
  for (const code of CONNECTION_ERROR_CODES) assert.equal(commandFailureKind(Object.assign(new Error(code), { code })), "connection");
  for (const status of [502, 503, 504]) assert.equal(commandFailureKind(Object.assign(new Error("x"), { statusCode: status })), "gateway");
  assert.equal(commandFailureKind(Object.assign(new Error("x"), { statusCode: 500 })), "server");
  assert.equal(commandFailureKind(new Error("aborted")), "other");
  // 判定与守卫是同一份：沿 cause 链取错误码，超时优先于连接层错误
  assert.equal(commandFailureKind(new Error("fetch failed", { cause: Object.assign(new Error("x"), { code: "ECONNRESET" }) })), "connection");
  assert.equal(commandFailureKind(Object.assign(new Error("x"), { code: "UND_ERR_BODY_TIMEOUT", cause: { code: "ECONNRESET" } })),
    "client_timeout");
  assert.equal(httpStatusOf("not an error"), null);
});

// ---- 真实运行层 ----

interface ServerScript {
  sessionCapabilities: Record<string, unknown>;
  /** 按「方法 路径尾」覆盖响应：延时、状态码与响应体，或直接断开连接；带 times 时只覆盖该路由的前 times 次请求，之后照缺省回应。 */
  routes?: Record<string, { delayMs?: number; status?: number; body?: unknown; destroy?: boolean; times?: number }>;
}

let sessionSeq = 0;

async function fakeWebDriver(script: ServerScript) {
  // keys 是按序的路由键（方法与路径尾），只供路由与 times 计数；requests 是收到的请求整份：方法、完整路径与请求体原文
  const keys: string[] = [];
  const requests: string[] = [];
  const sessionId = `5e55${(++sessionSeq).toString(16).padStart(4, "0")}-0000`;
  const server = http.createServer(async (req, res) => {
    // 请求体按字节收齐、严格解码：逐块拼成字符串会把跨两块的多字节字符拆坏
    const body = await streamText(req, `${req.method} ${req.url} 的请求体`);
    {
      const url = req.url ?? "";
      requests.push(body === "" ? `${req.method} ${url}` : `${req.method} ${url} ${body}`);
      const tail = url.includes("/session/") ? url.slice(url.indexOf("/session/") + `/session/${sessionId}`.length) : url.endsWith("/session") ? "/session" : url.slice(url.lastIndexOf("/"));
      const key = `${req.method} ${tail === "" ? "/" : tail}`;
      keys.push(key);
      const planned = script.routes?.[key];
      const route = planned?.times === undefined || keys.filter((k) => k === key).length <= planned.times ? planned : undefined;
      const reply = (status: number, value: unknown) => {
        res.writeHead(status, { "content-type": "application/json" });
        res.end(JSON.stringify({ value }));
      };
      setTimeout(() => {
        if (route?.destroy) return req.socket.destroy();
        if (route?.status !== undefined) return reply(route.status, route.body ?? { error: "unknown error", message: "boom", stacktrace: "" });
        if (key === "POST /session") return reply(200, { sessionId, capabilities: script.sessionCapabilities });
        if (key === "GET /context") return reply(200, "NATIVE_APP");
        if (key === "GET /contexts") return reply(200, ["NATIVE_APP", "WEBVIEW_1"]);
        if (key === "GET /source") return reply(200, "<hierarchy/>");
        if (key === "GET /screenshot") return reply(200, "iVBORw0KGgo=");
        if (key === "GET /url") return reply(200, "https://shop.example/");
        if (key === "GET /status") return reply(200, { ready: true, build: { version: "2.11.5" } });
        return reply(200, null);
      }, route?.delayMs ?? 0);
    }
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const port = (server.address() as { port: number }).port;
  return {
    sessionId, requests,
    endpoint: `http://127.0.0.1:${port}/remote-endpoint/${TOKEN}`,
    close: () => new Promise<void>((r) => { server.closeAllConnections(); server.close(() => r()); }),
  };
}

// 假服务端收到的请求的整份写法：方法、完整路径（端点路径之后是会话路由）与请求体原文
const ENDPOINT_PATH = `/remote-endpoint/${TOKEN}`;
/** 建会话的请求：webdriverio 把传入的能力集放进 alwaysMatch，firstMatch 是一个空对象。 */
const newSessionRequest = (capabilities: Record<string, unknown>) =>
  `POST ${ENDPOINT_PATH}/session ${JSON.stringify({ capabilities: { alwaysMatch: capabilities, firstMatch: [{}] } })}`;
/** 会话之内的一次请求：route 是会话路径之后的部分，body 是请求体（没有请求体时不写）。 */
const sessionRequest = (fake: { sessionId: string }, method: string, route: string, body?: unknown) =>
  `${method} ${ENDPOINT_PATH}/session/${fake.sessionId}${route}${body === undefined ? "" : ` ${JSON.stringify(body)}`}`;
/** 建连期间发出的请求：iOS Safari 会话上 remote() 返回前建连实例读一次当前上下文，执行实例的第一条会话命令也是读当前上下文，网页
 *  目标再设页面加载超时（请求体只有 pageLoad 一项，取值是 ADR 0052 超时分层表的 150 秒），探测实例建好之后读一次当前上下文。 */
const connectRequests = (fake: { sessionId: string }, capabilities: Record<string, unknown>) => [
  newSessionRequest(capabilities),
  ...["GET", "GET", "GET"].map((m) => sessionRequest(fake, m, "/context")),
  sessionRequest(fake, "POST", "/timeouts", { pageLoad: 150_000 }),
  sessionRequest(fake, "GET", "/context"),
];
const IOS_SAFARI_CAPS = { platformName: "iOS", "appium:automationName": "XCUITest", "appium:newCommandTimeout": 900, browserName: "Safari" };

const IOS_SAFARI = { platformName: "iOS", browserName: "Safari", "appium:automationName": "XCUITest", platformVersion: "18.6" };
const ANDROID_APP = { platformName: "Android", "appium:automationName": "UiAutomator2", platformVersion: "14" };
const SHORT: ClientTimeouts = { newSessionFloorMs: 10_000, execRequestMs: 6_000, probeRequestMs: 200 };
// undici 连接池的超时计时器粒度约 0.5 到 1 秒：慢命令取 2.5 秒，才分得清「被池的短超时切断」与「完成」。
const SLOW_MS = 2_500;

test("真实运行：iOS Safari 会话上 remote() 返回前由建连实例再发一条请求，连接池的超时因此取建连实例的值（本模块修正的 SDK 行为）", async () => {
  const fake = await fakeWebDriver({ sessionCapabilities: IOS_SAFARI, routes: { "GET /source": { delayMs: SLOW_MS } } });
  const u = new URL(fake.endpoint);
  const base = { protocol: "http", hostname: u.hostname, port: Number(u.port), path: u.pathname, logLevel: WDIO_LOG_LEVEL, connectionRetryCount: 0 } as const;
  try {
    const connect = await wdioRemote({ ...base, connectionRetryTimeout: 300, capabilities: { platformName: "iOS", browserName: "Safari" } });
    // remote() 返回前建连实例读了一次当前上下文
    assert.deepStrictEqual(fake.requests,
      [newSessionRequest({ platformName: "iOS", browserName: "Safari" }), sessionRequest(fake, "GET", "/context")]);
    const exec = await wdioAttach({ ...base, sessionId: connect.sessionId, capabilities: connect.capabilities, connectionRetryTimeout: 6_000 });
    const started = Date.now();
    // 执行实例 6 秒的超时被连接池里建连实例的 0.3 秒切断；池的超时同属超时，不是连接层错误
    await assert.rejects(exec.getPageSource(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), requestFailed(
        'WebDriverError: Request failed with error code UND_ERR_HEADERS_TIMEOUT when running "source" with method "GET"',
        `${fake.endpoint}/session/${fake.sessionId}/source`, "UND_ERR_HEADERS_TIMEOUT", "client_timeout"));
      return true;
    });
    assert.ok(Date.now() - started < SLOW_MS);
  } finally {
    await fake.close();
  }
});

test("真实运行：修正之后执行实例的长命令不被建连实例与探测实例的短超时切断；探测实例自己的短超时照常生效", async () => {
  const fake = await fakeWebDriver({
    sessionCapabilities: IOS_SAFARI,
    routes: { "GET /source": { delayMs: SLOW_MS }, "GET /screenshot": { delayMs: SLOW_MS } },
  });
  try {
    const c = createAppiumConnector({ timeouts: SHORT, log: () => {} });
    const outcome = await c.connect(webReq("ios", fake.endpoint), budgetOf({ ms: 300 }));
    assert.equal(outcome.kind, "connected");
    if (outcome.kind !== "connected") return;
    assert.equal(wdioLogMaskingInstalled(), true, "建连之前装上了日志掩码");
    // 建连期间发出的请求依次整份比对
    assert.deepStrictEqual([...fake.requests], connectRequests(fake, IOS_SAFARI_CAPS));
    const session = outcome.session;
    assert.equal(await session.pageSource(AbortSignal.timeout(10_000)), "<hierarchy/>", "2.5 秒的命令在 6 秒的执行实例上完成");

    const started = Date.now();
    await assert.rejects(session.probeScreenshot(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), requestFailed(`${TIMED_OUT} when running "screenshot" with method "GET"`,
        `${fake.endpoint}/session/${fake.sessionId}/screenshot`, "ETIMEDOUT", "client_timeout"));
      return true;
    });
    assert.ok(Date.now() - started < SLOW_MS - 1_000, "探测实例在自己的 0.2 秒超时上结束");
    assert.equal(await session.pageSource(AbortSignal.timeout(10_000)), "<hierarchy/>", "探测实例超时之后执行实例照常");
    await session.deleteSession();
    assert.deepStrictEqual(fake.requests, [
      ...connectRequests(fake, IOS_SAFARI_CAPS),
      ...["/source", "/screenshot", "/source"].map((route) => sessionRequest(fake, "GET", route)), sessionRequest(fake, "DELETE", ""),
    ]);
  } finally {
    await fake.close();
  }
});

test("真实运行：截止信号中止在途请求本身（不是放弃等待）", async () => {
  const fake = await fakeWebDriver({ sessionCapabilities: ANDROID_APP, routes: { "GET /source": { delayMs: 2_000 } } });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(
      { ...appReq(), endpoint: fake.endpoint }, budgetOf({ ms: 600_000 }),
    );
    assert.equal(outcome.kind, "connected");
    if (outcome.kind !== "connected") return;
    const started = Date.now();
    // 中止的请求由 webdriver 报成请求超时
    await assert.rejects(outcome.session.pageSource(AbortSignal.timeout(150)), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), requestFailed(`${TIMED_OUT} when running "source" with method "GET"`,
        `${fake.endpoint}/session/${fake.sessionId}/source`, "ETIMEDOUT", "client_timeout"));
      return true;
    });
    assert.ok(Date.now() - started < 1_000);
    // 截止信号只约束 withDeadline 之下的调用链：之后同一实例上的命令不受影响
    const ok = await withDeadline(AbortSignal.timeout(5_000), () => outcome.session.exec.getContext());
    assert.equal(ok, "NATIVE_APP");
  } finally {
    await fake.close();
  }
});

test("真实运行：服务端非 2xx 的状态码经生产钩子记下、能从错误对象读回；连接被断开时没有状态码；执行实例对每条失败命令只发一次请求", async () => {
  const fake = await fakeWebDriver({
    sessionCapabilities: ANDROID_APP,
    routes: {
      "GET /source": { status: 503, body: { error: "unknown error", message: "Service Unavailable", stacktrace: "" } },
      "GET /screenshot": { status: 500, body: { error: "unknown error", message: "boom", stacktrace: "" } },
      "GET /url": { destroy: true },
    },
  });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(
      { ...appReq(), endpoint: fake.endpoint }, budgetOf({ ms: 600_000 }),
    );
    assert.equal(outcome.kind, "connected");
    if (outcome.kind !== "connected") return;
    const { exec } = outcome.session;
    const at = (route: string) => `${fake.endpoint}/session/${fake.sessionId}/${route}`;
    await assert.rejects(exec.getPageSource(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), responseFailed(
        'WebDriverError: Service Unavailable when running "source" with method "GET"', at("source"), 503, "gateway"));
      return true;
    });
    await assert.rejects(exec.takeScreenshot(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e),
        responseFailed('WebDriverError: boom when running "screenshot" with method "GET"', at("screenshot"), 500, "server"));
      return true;
    });
    await assert.rejects(exec.getUrl(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), requestFailed(
        'WebDriverError: Request failed with error code UND_ERR_SOCKET when running "url" with method "GET"', at("url"), "UND_ERR_SOCKET",
        "connection"));
      return true;
    });
    // 每条失败命令只发一次，不重试
    assert.deepStrictEqual(fake.requests, [
      newSessionRequest(ANDROID_APP_CAPS), ...["/context", "/source", "/screenshot", "/url"].map((route) => sessionRequest(fake, "GET", route)),
    ]);
  } finally {
    await fake.close();
  }
});

test("真实运行：生命周期通道的只读原语遇到真实的 503、502 与连接断开各重试一次；探测实例的超时不重试", async () => {
  const fake = await fakeWebDriver({
    sessionCapabilities: IOS_SAFARI,
    routes: {
      "GET /screenshot": { status: 503, body: { error: "unknown error", message: "Service Unavailable", stacktrace: "" }, times: 1 },
      "GET /source": { destroy: true, times: 1 },
      "GET /contexts": { status: 502, body: { error: "unknown error", message: "Bad Gateway", stacktrace: "" }, times: 1 },
      "GET /url": { destroy: true, times: 1 },
    },
  });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(webReq("ios", fake.endpoint), budgetOf({ ms: 600_000 }));
    assert.equal(outcome.kind, "connected");
    if (outcome.kind !== "connected") return;
    const { session } = outcome;
    await session.probeScreenshot();
    assert.equal(await session.pageSource(AbortSignal.timeout(5_000)), "<hierarchy/>");
    assert.deepEqual(await session.readWebAddress(AbortSignal.timeout(5_000)), { url: "https://shop.example/" });
    // 截图、控件树、上下文列表与读地址各重试一次；读地址前后切入网页上下文、切回原生上下文
    assert.deepStrictEqual(fake.requests, [
      ...connectRequests(fake, IOS_SAFARI_CAPS),
      ...["/screenshot", "/screenshot", "/source", "/source", "/contexts", "/contexts"].map((route) => sessionRequest(fake, "GET", route)),
      sessionRequest(fake, "POST", "/context", { name: "WEBVIEW_1" }),
      sessionRequest(fake, "GET", "/url"), sessionRequest(fake, "GET", "/url"),
      sessionRequest(fake, "POST", "/context", { name: "NATIVE_APP" }),
    ]);
  } finally {
    await fake.close();
  }

  const slow = await fakeWebDriver({ sessionCapabilities: IOS_SAFARI, routes: { "GET /screenshot": { delayMs: 1_000 } } });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(webReq("ios", slow.endpoint), budgetOf({ ms: 600_000 }));
    assert.equal(outcome.kind, "connected");
    if (outcome.kind !== "connected") return;
    await assert.rejects(outcome.session.probeScreenshot(), (e) => {
      assert.deepStrictEqual(webdriverErrorOf(e), requestFailed(`${TIMED_OUT} when running "screenshot" with method "GET"`,
        `${slow.endpoint}/session/${slow.sessionId}/screenshot`, "ETIMEDOUT", "client_timeout"));
      return true;
    });
    assert.deepStrictEqual(slow.requests, [...connectRequests(slow, IOS_SAFARI_CAPS), sessionRequest(slow, "GET", "/screenshot")],
      "超时不重试");
  } finally {
    await slow.close();
  }
});

test("真实运行：newSession 被服务端拒绝时，消息里的服务端原因不带端点令牌与预签名签名；503 只重试一次", async () => {
  const rejected = await fakeWebDriver({
    sessionCapabilities: ANDROID_APP,
    routes: { "POST /session": { status: 500, body: { error: "session not created", message: `Could not download app from ${PRESIGNED}`, stacktrace: "" } } },
  });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(
      { ...appReq(), endpoint: rejected.endpoint }, budgetOf({ ms: 600_000 }),
    );
    // 服务端原因里的预签名地址：凭据与签名换成 ***，其余参数照原样；端点与令牌不在消息里
    assert.deepStrictEqual(outcome, {
      kind: "terminated",
      termination: {
        errorType: "precheck_failed",
        message: "设备未能建立执行测试所需的 Appium 会话：Could not download app from " +
          "https://gherkai-apps.s3.us-west-2.amazonaws.com/apps/9f2c/shop.apk?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=***" +
          "&X-Amz-Date=20261030T000000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Signature=***" +
          "；请换一台设备后重试；应用目标请同时确认安装包能在这台设备上安装",
      },
    });
    assert.deepStrictEqual(rejected.requests, [newSessionRequest(ANDROID_APP_CAPS)]);
  } finally {
    await rejected.close();
  }

  const busy = await fakeWebDriver({ sessionCapabilities: ANDROID_APP, routes: { "POST /session": { status: 503, body: { error: "unknown error", message: "Service Unavailable", stacktrace: "" } } } });
  try {
    const outcome = await createAppiumConnector({ timeouts: SHORT, log: () => {} }).connect(
      { ...appReq(), endpoint: busy.endpoint }, budgetOf({ ms: 600_000 }),
    );
    assert.deepEqual(outcome, ACQUIRE_TIMED_OUT);
    assert.deepStrictEqual(busy.requests, [newSessionRequest(ANDROID_APP_CAPS), newSessionRequest(ANDROID_APP_CAPS)]);
  } finally {
    await busy.close();
  }
});

test("缺省的三个超时取自 limits", () => {
  assert.deepEqual(CLIENT_TIMEOUTS, {
    newSessionFloorMs: NEW_SESSION_TIMEOUT_FLOOR_MS, execRequestMs: EXEC_REQUEST_TIMEOUT_MS, probeRequestMs: PROBE_TIMEOUT_MS,
  });
});

// 能力探测的单测（ADR 0052 决策 5；决策 2 的失败归级）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 假客户端按脚本回结果，覆盖：网页上下文三类结论的归类真值表（重试后零候选、切入成功后只读命令持续失败、切入本身失败、列上下文
// 失败、传输层错误、原生只读命令也失败时先查会话状态）、只认属于被测对象的候选、应用目标不探测网页上下文、探测命令只经探测实例发出且不自设放弃式
// 计时、坐标比例的两级来源与都失败时的执行前失败（含回退所用截图与控件树的解析）、经执行实例的两次截图（比例回退与原生核对）按只读
// 原语重试一次且中止后不再补发、/status 的 Appium 版本，以及获取预算中止即停。WebdriverIO 与真机的真实行为
// （客户端超时是否真的生效、iOS 26 的挂起形态）不在这里证明：前者由 appium.test.mts 的真实运行层负责，后者列入真机验收。
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { Browser } from "webdriverio";
import { SCALE_UNKNOWN_MESSAGE, applicationLongEdge, createCapabilityProbe, pngLongEdge, type ProbeDeps } from "./probe.mjs";
import type { AcquireBudget, AppiumSession, ProbeConclusion } from "./surface.mjs";
import { PROBE_TIMEOUT_MS, WEB_CONTEXT_RELIST_DELAY_MS } from "./limits.mjs";
import "../../testing/preload-check.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));

// ---- 失败形态（与 webdriver 10.0.2 抛出的错误形态相同；状态码写成错误自身的 statusCode，httpStatusOf 同样认这种形态）----

const clientTimeout = (): Error => Object.assign(
  new Error('WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option. when running "url" with method "GET"'),
  { code: "ETIMEDOUT" },
);
const runtimeDomainMissing = (): Error => Object.assign(
  new Error("WebDriverError: 'Runtime' domain was not found when running \"url\" with method \"GET\""),
  { name: "unknown error", statusCode: 500 },
);
const connectionReset = (): Error => Object.assign(
  new Error('WebDriverError: Request failed with error code ECONNRESET when running "url" with method "GET"'),
  { code: "ECONNRESET" },
);
const gateway = (): Error => Object.assign(new Error("WebDriverError: Bad Gateway"), { statusCode: 503 });

function pngBase64(width: number, height: number): string {
  const b = Buffer.alloc(33);
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]).copy(b, 0);
  b.writeUInt32BE(13, 8);
  b.write("IHDR", 12, "ascii");
  b.writeUInt32BE(width, 16);
  b.writeUInt32BE(height, 20);
  return b.toString("base64");
}

const IOS_SOURCE = (w: number, h: number): string =>
  `<?xml version="1.0" encoding="UTF-8"?><AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Safari" ` +
  `enabled="true" visible="true" x="0" y="0" width="${w}" height="${h}"><XCUIElementTypeWindow width="${w}" height="${h}"/>` +
  `</XCUIElementTypeApplication></AppiumAUT>`;

// ---- 假会话 ----

// 获取预算的截止信号按同一性认（信号是对象）：budget() 交出的信号在调用记录里写作「获取预算」
const budgetSignals = new WeakSet<object>();
/** 调用记录里的一条：名字与收到的全部实参，以冒号相接（字符串原样，获取预算的信号写「获取预算」，其余写成 JSON）。 */
const callOf = (name: string, args: unknown[]): string => [name, ...args.map((a) =>
  typeof a === "string" ? a
    : a instanceof AbortSignal ? (budgetSignals.has(a) ? "获取预算" : "别的信号")
      : a === undefined ? "undefined" : JSON.stringify(a))].join(":");

type Step = "ok" | Error;

interface Script {
  device: "android" | "ios";
  uiKind: "web" | "app";
  /** 探测实例上 getContexts 依次的结果。 */
  contexts?: Array<unknown[] | Error>;
  /** 探测实例上只读命令（getUrl）依次的结果。 */
  reads?: Step[];
  /** 探测实例上切入网页上下文（switchContext）依次的结果。 */
  switches?: Step[];
  /** 会话建好时的当前上下文。 */
  initialContext?: string;
  currentContextFails?: boolean;
  switchToNativeFails?: boolean;
  /** 执行实例的截图（原生只读命令与比例回退用）。 */
  screenshot?: string | Error;
  /** 执行实例截图依次的结果，用完之后取 screenshot。 */
  screenshots?: Array<string | Error>;
  pageSource?: string | Error;
  screenInfo?: unknown | Error;
  status?: unknown | Error;
  /** probe 实例的只读命令挂起到外部放行（测「不自设放弃式计时」）。 */
  readGate?: Promise<void>;
}

function fakeSession(s: Script) {
  const calls: string[] = [];
  const contexts = [...(s.contexts ?? [])];
  const reads = [...(s.reads ?? [])];
  const switches = [...(s.switches ?? [])];
  const screenshots = [...(s.screenshots ?? [])];
  let current = s.initialContext ?? "NATIVE_APP";
  const exec = {
    async takeScreenshot(...args: unknown[]) {
      calls.push(callOf("exec.takeScreenshot", args));
      const next = screenshots.length > 0 ? screenshots.shift() : s.screenshot;
      if (next instanceof Error) throw next;
      return next ?? pngBase64(1080, 2400);
    },
    async getUrl(...args: unknown[]) { calls.push(callOf("exec.getUrl", args)); return "https://wrong.example/"; },
    async url(...args: unknown[]) { calls.push(callOf("exec.url", args)); },
    async getWindowRect(...args: unknown[]) { calls.push(callOf("exec.getWindowRect", args)); return { width: 1, height: 1 }; },
    async getContexts(...args: unknown[]) { calls.push(callOf("exec.getContexts", args)); return ["NATIVE_APP"]; },
  } as unknown as Browser;
  const probe = {
    async getContexts(...args: unknown[]) {
      calls.push(callOf("probe.getContexts", args));
      const next = contexts.shift() ?? ["NATIVE_APP"];
      if (next instanceof Error) throw next;
      return next;
    },
    async switchContext(...args: unknown[]) {
      calls.push(callOf("probe.switchContext", args));
      const next = switches.shift() ?? "ok";
      if (next instanceof Error) throw next;
      current = args[0] as string;
    },
    async getUrl(...args: unknown[]) {
      calls.push(callOf("probe.getUrl", args));
      if (s.readGate) await s.readGate;
      const next = reads.shift() ?? "ok";
      if (next instanceof Error) throw next;
      return "https://shop.example/";
    },
    async url(...args: unknown[]) { calls.push(callOf("probe.url", args)); },
    async status(...args: unknown[]) {
      calls.push(callOf("probe.status", args));
      if (s.status instanceof Error) throw s.status;
      return s.status ?? { ready: true, build: { version: "2.11.5" } };
    },
    async getWindowRect(...args: unknown[]) { calls.push(callOf("probe.getWindowRect", args)); return { width: 1, height: 1 }; },
  } as unknown as Browser;
  const session = {
    exec, probe,
    automationName: s.device === "ios" ? "XCUITest" : "UiAutomator2",
    platformVersion: "18.6",
    async currentContext(...args: unknown[]) {
      calls.push(callOf("session.currentContext", args));
      if (s.currentContextFails) throw connectionReset();
      return current;
    },
    async switchToNative(...args: unknown[]) {
      calls.push(callOf("session.switchToNative", args));
      if (s.switchToNativeFails) throw connectionReset();
      current = "NATIVE_APP";
    },
    async probeScreenshot(...args: unknown[]) { calls.push(callOf("session.probeScreenshot", args)); },
    async pageSource(signal: AbortSignal, ...rest: unknown[]) {
      calls.push(callOf("session.pageSource", [signal, ...rest]));
      if (signal.aborted) throw new Error("aborted");
      if (s.pageSource instanceof Error) throw s.pageSource;
      return s.pageSource ?? IOS_SOURCE(390, 844);
    },
    async readWebAddress(...args: unknown[]) { calls.push(callOf("session.readWebAddress", args)); return { missing: "error" as const }; },
    async withWebContext<T>(_d: Browser, fn: () => Promise<T> | T) { calls.push("session.withWebContext"); return fn(); },
    async openUrl(...args: unknown[]) { calls.push(callOf("session.openUrl", args)); },
    async deleteSession(...args: unknown[]) { calls.push(callOf("session.deleteSession", args)); },
  };
  return { session: session as unknown as AppiumSession, calls, probe, exec, current: () => current };
}

function budget(): AcquireBudget & { controller: AbortController } {
  const controller = new AbortController();
  budgetSignals.add(controller.signal);
  return { controller, signal: controller.signal, remainingMs: () => 600_000 };
}

function probeWith(s: Script, extra: Partial<ProbeDeps> = {}) {
  const fake = fakeSession(s);
  // 每次等待的毫秒数与收到的全部实参（callOf）
  const sleeps: string[] = [];
  const logs: string[] = [];
  const screenInfoCalls: Browser[] = [];
  const probe = createCapabilityProbe({
    async deviceScreenInfo(driver) {
      screenInfoCalls.push(driver);
      fake.calls.push(driver === fake.probe ? "screenInfo:probe" : "screenInfo:exec");
      if (s.screenInfo instanceof Error) throw s.screenInfo;
      return s.screenInfo ?? { scale: 3, screenSize: { width: 390, height: 844 } };
    },
    sleep: async (...args: unknown[]) => { sleeps.push(callOf("sleep", args)); },
    log: (line) => { logs.push(line); },
    ...extra,
  });
  return { ...fake, capability: probe, sleeps, logs, screenInfoCalls };
}

const target = (s: Script) => ({ device: s.device, uiKind: s.uiKind });

// ---- 期望 ----

// 执行前失败交给使用方的整句
const LOST_BEFORE_START = "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行";
const ACQUIRE_TIMEOUT = "在等待时间内没有拿到可用设备，请稍后重试或调大获取设备的等待时间";
const SCALE_UNKNOWN = "无法确定坐标比例";

/** 探测得出结论时的整份结果；Appium 版本缺省是假会话 /status 给出的 2.11.5。 */
const concluded = (value: Omit<ProbeConclusion, "appiumVersion">, appiumVersion: string | null = "2.11.5") =>
  ({ ok: true, value: { ...value, appiumVersion } });
/** 执行前失败的整份结果。 */
const terminated = (errorType: string, message: string) => ({ ok: false, termination: { errorType, message } });

// 一次探测记下的命令：开头是核对当前上下文与经探测实例读 /status，iOS 接着经探测实例读屏幕信息
const ANDROID_HEAD = ["session.currentContext", "probe.status"];
const IOS_HEAD = ["session.currentContext", "probe.status", "screenInfo:probe"];
const LIST = "probe.getContexts";
const READ = "probe.getUrl";
const SHOT = "exec.takeScreenshot";
// 比例回退读控件树，带着获取预算的信号
const PAGE_SOURCE = "session.pageSource:获取预算";
// 失败之后经生命周期通道回到原生上下文（当前在网页上下文时才切）并在原生上下文截图核对
const BACK_AND_CHECK = ["session.currentContext", "session.switchToNative", SHOT];

// 能力探测写进诊断日志的行；失败原因是假客户端抛出的错误按一行写出
const TIMEOUT_TEXT = 'Error: WebDriverError: Request timed out! Consider increasing the "connectionRetryTimeout" option. when running "url" with method "GET"';
const RUNTIME_TEXT = `unknown error: WebDriverError: 'Runtime' domain was not found when running "url" with method "GET"`;
const RESET_TEXT = 'Error: WebDriverError: Request failed with error code ECONNRESET when running "url" with method "GET"';
const GATEWAY_TEXT = "Error: WebDriverError: Bad Gateway";
const readFailed = (n: number, text: string) => `worker: 能力探测：网页上下文里的只读命令失败（第 ${n} 次）：${text}`;
const switchFailed = (n: number, text: string) => `worker: 能力探测：切入网页上下文失败（第 ${n} 次）：${text}`;
const listFailed = (n: number, text: string) => `worker: 能力探测：列出上下文失败（第 ${n} 次）：${text}`;

// ---- 网页上下文：三类结论 ----

test("Android Chrome：单个 CHROMIUM 候选、经探测实例只读命令成功即「提供」，探测结束切回原生上下文；结论只有数据、不带句柄", async () => {
  const s: Script = { device: "android", uiKind: "web", contexts: [["NATIVE_APP", "CHROMIUM"]], initialContext: "CHROMIUM" };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({ webContext: "available", webContextCandidates: 1, inputContext: null, scale: 1, scaleSource: "fixed" }));
  // 会话建好时在网页上下文：先切回原生，再经探测实例读 /status、列上下文、切入、读一次地址，最后经生命周期通道切回原生
  assert.deepStrictEqual(h.calls, [
    "session.currentContext", "session.switchToNative", "probe.status",
    LIST, "probe.switchContext:CHROMIUM", READ,
    "session.currentContext", "session.switchToNative",
  ]);
  assert.equal(h.current(), "NATIVE_APP");
  assert.deepEqual(h.screenInfoCalls, [], "Android 的坐标比例恒为 1，不读屏幕信息");
});

test("重试后候选仍为零即「不提供」：零候选等 WEB_CONTEXT_RELIST_DELAY_MS 再列一次，不切入、不发只读命令", async () => {
  const s: Script = { device: "ios", uiKind: "web", contexts: [["NATIVE_APP"], ["NATIVE_APP"]] };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  // iOS 网页上下文不可用时在原生上下文取活动元素
  assert.deepStrictEqual(r, concluded({
    webContext: "unavailable", webContextCandidates: 0, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
  }));
  // 定位的等待带着获取预算的信号
  assert.deepEqual(h.sleeps, [`sleep:${WEB_CONTEXT_RELIST_DELAY_MS}:获取预算`]);
  assert.deepStrictEqual(h.calls, [...IOS_HEAD, LIST, LIST]);
});

test("只认属于被测对象的候选：WEBVIEW_chrome 与应用自己的 WEBVIEW_<包名> 不算，iOS 只认 WEBVIEW_<数字>", async () => {
  for (const [device, names, value, calls] of [
    ["android", ["NATIVE_APP", "WEBVIEW_chrome", "WEBVIEW_com.example.shop"],
      { webContext: "unavailable", webContextCandidates: 0, inputContext: null, scale: 1, scaleSource: "fixed" },
      [...ANDROID_HEAD, LIST, LIST]],
    ["ios", ["NATIVE_APP", "WEBVIEW_chrome", "WEBVIEW_com.apple.mobilesafari"],
      { webContext: "unavailable", webContextCandidates: 0, inputContext: "native", scale: 3, scaleSource: "device_screen_info" },
      [...IOS_HEAD, LIST, LIST]],
  ] as const) {
    const s: Script = { device, uiKind: "web", contexts: [[...names], [...names]] };
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded(value), device);
    // 没有切入
    assert.deepStrictEqual(h.calls, calls, device);
  }
});

test("有候选、切得进，只读命令有界重试后仍超时或报错、而原生只读命令正常：「不提供」（iOS 26.3 的两种形态）", async () => {
  for (const failure of [clientTimeout, runtimeDomainMissing]) {
    const s: Script = {
      device: "ios", uiKind: "web",
      contexts: [["NATIVE_APP", "WEBVIEW_8152"], ["NATIVE_APP", "WEBVIEW_8152.1"]],
      reads: [failure(), failure()],
    };
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded({
      webContext: "unavailable", webContextCandidates: 1, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
    }), failure.name);
    // 只读命令只经探测实例、恰两次（有界重试一次）；之后经生命周期通道回到原生上下文、在原生上下文截图核对
    assert.deepStrictEqual(h.calls, [
      ...IOS_HEAD, LIST, "probe.switchContext:WEBVIEW_8152", READ, LIST, "probe.switchContext:WEBVIEW_8152.1", READ, ...BACK_AND_CHECK,
    ], failure.name);
    assert.equal(h.current(), "NATIVE_APP");
  }
});

test("只读命令第一次失败、重试成功：「提供」，重试时重新定位", async () => {
  const s: Script = {
    device: "ios", uiKind: "web",
    contexts: [["NATIVE_APP", "WEBVIEW_8152"], ["NATIVE_APP", "WEBVIEW_9001"]],
    reads: [clientTimeout(), "ok"],
  };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({
    webContext: "available", webContextCandidates: 1, inputContext: "web", scale: 3, scaleSource: "device_screen_info",
  }));
  // 第二次重新列出并采用当时唯一的候选
  assert.deepStrictEqual(h.calls, [
    ...IOS_HEAD, LIST, "probe.switchContext:WEBVIEW_8152", READ, LIST, "probe.switchContext:WEBVIEW_9001", READ,
    "session.currentContext", "session.switchToNative",
  ]);
});

test("列上下文的调用本身失败（有界重试后仍失败）：「探测出错」", async () => {
  const s: Script = { device: "android", uiKind: "web", contexts: [runtimeDomainMissing(), runtimeDomainMissing()] };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  // 没有列出过候选
  assert.deepStrictEqual(r, concluded({ webContext: "probe_error", webContextCandidates: null, inputContext: null, scale: 1, scaleSource: "fixed" }));
  assert.deepStrictEqual(h.calls, [...ANDROID_HEAD, LIST, LIST, "session.currentContext", SHOT]);
});

test("传输层错误（连接层错误码、HTTP 502 / 503 / 504）：「探测出错」，不当作设备不提供", async () => {
  for (const failure of [connectionReset, gateway]) {
    const s: Script = {
      device: "android", uiKind: "web",
      contexts: [["NATIVE_APP", "CHROMIUM"], ["NATIVE_APP", "CHROMIUM"]],
      reads: [failure(), failure()],
    };
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded({ webContext: "probe_error", webContextCandidates: 1, inputContext: null, scale: 1, scaleSource: "fixed" }),
      failure.name);
  }
});

test("真值表：只有两次尝试都切入成功、只读命令都失败、最后一次不是传输层错误、且原生只读命令正常，才确认「不提供」", async () => {
  const one = ["NATIVE_APP", "WEBVIEW_8152"];
  const SWITCH = "probe.switchContext:WEBVIEW_8152";
  // 两次都切不进：当前一直是原生上下文，核对之后不必切回，直接截图
  const NEVER_SWITCHED = [...IOS_HEAD, LIST, SWITCH, LIST, SWITCH, "session.currentContext", SHOT];
  const READ_TWICE = [...IOS_HEAD, LIST, SWITCH, READ, LIST, SWITCH, READ, ...BACK_AND_CHECK];
  // calls 与 logs 是这一行写出的整份命令记录与诊断日志：失败之后都经生命周期通道核对回到原生上下文、在原生上下文截图核对一次，
  // 切入失败单独记日志
  const rows: Array<{
    label: string; contexts: Script["contexts"]; switches?: Step[]; reads?: Step[]; verdict: "available" | "unavailable" | "probe_error";
    calls: string[]; logs: string[];
  }> = [
    { label: "切入两次都被服务端报错，从未读地址", contexts: [one, one], switches: [runtimeDomainMissing(), runtimeDomainMissing()],
      verdict: "probe_error", calls: NEVER_SWITCHED, logs: [switchFailed(1, RUNTIME_TEXT), switchFailed(2, RUNTIME_TEXT)] },
    { label: "切入两次都超时", contexts: [one, one], switches: [clientTimeout(), clientTimeout()], verdict: "probe_error",
      calls: NEVER_SWITCHED, logs: [switchFailed(1, TIMEOUT_TEXT), switchFailed(2, TIMEOUT_TEXT)] },
    { label: "切入两次都遇到连接层错误", contexts: [one, one], switches: [connectionReset(), connectionReset()],
      verdict: "probe_error", calls: NEVER_SWITCHED, logs: [switchFailed(1, RESET_TEXT), switchFailed(2, RESET_TEXT)] },
    { label: "第一次切入失败、重试切入并读成功", contexts: [one, one], switches: [runtimeDomainMissing(), "ok"], reads: ["ok"],
      verdict: "available", calls: [...IOS_HEAD, LIST, SWITCH, LIST, SWITCH, READ, "session.currentContext", "session.switchToNative"],
      logs: [switchFailed(1, RUNTIME_TEXT)] },
    { label: "第一次切入失败、重试切入成功但读失败：只读命令只有一次失败的证据", contexts: [one, one],
      switches: [runtimeDomainMissing(), "ok"], reads: [runtimeDomainMissing()], verdict: "probe_error",
      calls: [...IOS_HEAD, LIST, SWITCH, LIST, SWITCH, READ, ...BACK_AND_CHECK],
      logs: [switchFailed(1, RUNTIME_TEXT), readFailed(2, RUNTIME_TEXT)] },
    { label: "第一次读失败、重试时切入失败", contexts: [one, one], switches: ["ok", runtimeDomainMissing()],
      reads: [runtimeDomainMissing()], verdict: "probe_error", calls: [...IOS_HEAD, LIST, SWITCH, READ, LIST, SWITCH, ...BACK_AND_CHECK],
      logs: [readFailed(1, RUNTIME_TEXT), switchFailed(2, RUNTIME_TEXT)] },
    { label: "第一次列上下文失败、重试时切入成功但读失败", contexts: [connectionReset(), one], reads: [runtimeDomainMissing()],
      verdict: "probe_error", calls: [...IOS_HEAD, LIST, LIST, SWITCH, READ, ...BACK_AND_CHECK],
      logs: [listFailed(1, RESET_TEXT), readFailed(2, RUNTIME_TEXT)] },
    { label: "两次读都被服务端报错", contexts: [one, one], reads: [runtimeDomainMissing(), runtimeDomainMissing()],
      verdict: "unavailable", calls: READ_TWICE, logs: [readFailed(1, RUNTIME_TEXT), readFailed(2, RUNTIME_TEXT)] },
    { label: "两次读都超时", contexts: [one, one], reads: [clientTimeout(), clientTimeout()], verdict: "unavailable",
      calls: READ_TWICE, logs: [readFailed(1, TIMEOUT_TEXT), readFailed(2, TIMEOUT_TEXT)] },
    { label: "第一次读遇到连接层错误、重试读被服务端报错：重试区分出了瞬时故障", contexts: [one, one],
      reads: [connectionReset(), runtimeDomainMissing()], verdict: "unavailable", calls: READ_TWICE,
      logs: [readFailed(1, RESET_TEXT), readFailed(2, RUNTIME_TEXT)] },
    { label: "第一次读被服务端报错、重试读遇到网关错误：最后一次是传输层错误", contexts: [one, one],
      reads: [runtimeDomainMissing(), gateway()], verdict: "probe_error", calls: READ_TWICE,
      logs: [readFailed(1, RUNTIME_TEXT), readFailed(2, GATEWAY_TEXT)] },
  ];
  for (const row of rows) {
    const s: Script = { device: "ios", uiKind: "web", contexts: row.contexts, switches: row.switches, reads: row.reads };
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded({
      webContext: row.verdict, webContextCandidates: 1, inputContext: row.verdict === "available" ? "web" : "native",
      scale: 3, scaleSource: "device_screen_info",
    }), row.label);
    assert.deepStrictEqual({ calls: h.calls, logs: h.logs }, { calls: row.calls, logs: row.logs }, row.label);
    assert.equal(h.current(), "NATIVE_APP", row.label);
  }
});

test("切入网页上下文两次都失败、原生只读命令也失败：先查会话状态，丢失归 session_lost，仍在运行为「探测出错」", async () => {
  const script = (): Script => ({
    device: "ios", uiKind: "web", contexts: [["NATIVE_APP", "WEBVIEW_1"], ["NATIVE_APP", "WEBVIEW_1"]],
    switches: [runtimeDomainMissing(), runtimeDomainMissing()], screenshot: connectionReset(),
  });
  const lost = probeWith(script());
  const r1 = await lost.capability.run(lost.session, { device: "ios", uiKind: "web" }, budget(), async () => "COMPLETED");
  assert.deepStrictEqual(r1, terminated("session_lost", LOST_BEFORE_START));
  const running = probeWith(script());
  const r2 = await running.capability.run(running.session, { device: "ios", uiKind: "web" }, budget(), async () => "RUNNING");
  assert.deepStrictEqual(r2, concluded({
    webContext: "probe_error", webContextCandidates: 1, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
  }));
});

test("原生只读命令也失败：先查会话状态，不是 RUNNING 归 session_lost，仍在运行为「探测出错」", async () => {
  const script = (): Script => ({
    device: "android", uiKind: "web",
    contexts: [["NATIVE_APP", "CHROMIUM"], ["NATIVE_APP", "CHROMIUM"]],
    reads: [clientTimeout(), clientTimeout()],
    screenshot: connectionReset(),
  });
  const lost = probeWith(script());
  const r1 = await lost.capability.run(lost.session, { device: "android", uiKind: "web" }, budget(), async () => "STOPPING");
  assert.deepStrictEqual(r1, terminated("session_lost", LOST_BEFORE_START));

  const probeError = concluded({ webContext: "probe_error", webContextCandidates: 1, inputContext: null, scale: 1, scaleSource: "fixed" });
  const running = probeWith(script());
  const r2 = await running.capability.run(running.session, { device: "android", uiKind: "web" }, budget(), async () => "RUNNING");
  assert.deepStrictEqual(r2, probeError);

  // 状态查询本身失败（返回 null 或抛出）：不据此判会话丢失
  const unknown = probeWith(script());
  const r3 = await unknown.capability.run(unknown.session, { device: "android", uiKind: "web" }, budget(), async () => null);
  assert.deepStrictEqual(r3, probeError);
  const throwing = probeWith(script());
  const r4 = await throwing.capability.run(throwing.session, { device: "android", uiKind: "web" }, budget(), async () => {
    throw new Error("GetRemoteAccessSession 超时");
  });
  assert.deepStrictEqual(r4, probeError);
});

test("会话建好后连原生上下文都切不回：先查会话状态，丢失即 session_lost", async () => {
  const s: Script = { device: "android", uiKind: "web", initialContext: "CHROMIUM", switchToNativeFails: true };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "COMPLETED");
  assert.deepStrictEqual(r, terminated("session_lost", LOST_BEFORE_START));
  assert.deepStrictEqual(h.calls, ["session.currentContext", "session.switchToNative"], "会话已丢失，不再探测网页上下文");
});

test("多个候选：无法确定被测页面，记「探测出错」，不按列出的第一个去猜", async () => {
  const s: Script = { device: "ios", uiKind: "web", contexts: [["NATIVE_APP", "WEBVIEW_1", "WEBVIEW_2"]] };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({
    webContext: "probe_error", webContextCandidates: 2, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
  }));
  // 列出之后没有切入
  assert.deepStrictEqual(h.calls, [...IOS_HEAD, LIST]);
});

test("应用目标固定原生上下文，不探测网页上下文；iOS 应用目标在原生上下文取活动元素", async () => {
  const android: Script = { device: "android", uiKind: "app" };
  const a = probeWith(android);
  const ra = await a.capability.run(a.session, target(android), budget(), async () => "RUNNING");
  assert.deepStrictEqual(ra, concluded({ webContext: null, webContextCandidates: null, inputContext: null, scale: 1, scaleSource: "fixed" }));
  // 不列上下文、不切入、不读地址
  assert.deepStrictEqual(a.calls, ANDROID_HEAD);

  const ios: Script = { device: "ios", uiKind: "app" };
  const i = probeWith(ios);
  const ri = await i.capability.run(i.session, target(ios), budget(), async () => "RUNNING");
  assert.deepStrictEqual(ri, concluded({
    webContext: null, webContextCandidates: null, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
  }));
  assert.deepStrictEqual(i.calls, IOS_HEAD);
});

// ---- 独立的探测实例，不用 Promise.race ----

test("探测的网页命令只由探测实例发出，探测本身不设放弃式计时：只读命令挂得再久也等它由客户端超时结束", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let release!: () => void;
  const gate = new Promise<void>((r) => { release = r; });
  const s: Script = { device: "android", uiKind: "web", contexts: [["NATIVE_APP", "CHROMIUM"]], readGate: gate };
  const h = probeWith(s);
  const pending = h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  for (let i = 0; i < 20 && !h.calls.includes("probe.getUrl"); i++) await new Promise((r) => setImmediate(r));
  // 只读命令已经发出、还挂着
  assert.deepStrictEqual(h.calls, [...ANDROID_HEAD, LIST, "probe.switchContext:CHROMIUM", READ]);
  // 远超探测实例的单请求超时：若探测自己用计时器放弃这条命令，结论此时就已定下（不提供或探测出错）
  t.mock.timers.tick(PROBE_TIMEOUT_MS * 10);
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  release();
  assert.deepStrictEqual(await pending,
    concluded({ webContext: "available", webContextCandidates: 1, inputContext: null, scale: 1, scaleSource: "fixed" }));
});

test("探测、网页上下文与 Appium 块的源码里没有 Promise.race（被拒方案：放弃不解除同一客户端上的阻塞）", () => {
  for (const file of ["probe.mts", "web-context.mts", "appium.mts"]) {
    const src = fs.readFileSync(path.join(HERE, file), "utf-8");
    assert.ok(!/Promise\s*\.\s*race\s*\(/.test(src), `${file} 不应使用 Promise.race`);
  }
});

// ---- 坐标比例 ----

test("坐标比例：iOS 取设备屏幕信息的 scale（经探测实例）；Android 恒为 1", async () => {
  const s: Script = { device: "ios", uiKind: "web", contexts: [["NATIVE_APP", "WEBVIEW_1"]], screenInfo: { scale: 2 } };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({
    webContext: "available", webContextCandidates: 1, inputContext: "web", scale: 2, scaleSource: "device_screen_info",
  }));
  assert.deepEqual(h.screenInfoCalls, [h.probe]);
});

test("坐标比例回退：屏幕信息失败或不带 scale 时，截图长边除以应用窗口的长边、取整；不调 getWindowRect", async () => {
  for (const [info, shot, root, expected] of [
    [new Error("unknown command"), [1170, 2532], [390, 844], 3],
    [{ screenSize: { width: 375 } }, [750, 1334], [375, 667], 2],
    [{ scale: 0 }, [2532, 1170], [844, 390], 3],   // 横屏：长边对长边
    [new Error("timeout"), [1179, 2556], [393, 852], 3], // 比值 3.0 附近取整
  ] as const) {
    const s: Script = {
      device: "ios", uiKind: "app", screenInfo: info, screenshot: pngBase64(shot[0], shot[1]), pageSource: IOS_SOURCE(root[0], root[1]),
    };
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded({
      webContext: null, webContextCandidates: null, inputContext: "native", scale: expected, scaleSource: "page_source",
    }));
    // 读控件树与截图，不取窗口尺寸
    assert.deepStrictEqual(h.calls, [...IOS_HEAD, PAGE_SOURCE, SHOT]);
  }
});

test("坐标比例回退也失败：执行前失败 engine_error「无法确定坐标比例」；会话已丢失时归 session_lost", async () => {
  const script = (): Script => ({
    device: "ios", uiKind: "web", screenInfo: new Error("unknown command"), pageSource: "<AppiumAUT/>",
  });
  const h = probeWith(script());
  const r = await h.capability.run(h.session, { device: "ios", uiKind: "web" }, budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, terminated("engine_error", SCALE_UNKNOWN));
  assert.equal(SCALE_UNKNOWN_MESSAGE, "无法确定坐标比例");
  assert.deepStrictEqual(h.calls, [...IOS_HEAD, PAGE_SOURCE, SHOT], "比例定不下来就不再探测网页上下文");

  const lost = probeWith(script());
  const r2 = await lost.capability.run(lost.session, { device: "ios", uiKind: "web" }, budget(), async () => "STOPPING");
  assert.deepStrictEqual(r2, terminated("session_lost", LOST_BEFORE_START));

  const badShot = probeWith({ ...script(), pageSource: IOS_SOURCE(390, 844), screenshot: "bm90IGEgcG5n" });
  const r3 = await badShot.capability.run(badShot.session, { device: "ios", uiKind: "web" }, budget(), async () => "RUNNING");
  assert.deepStrictEqual(r3, terminated("engine_error", SCALE_UNKNOWN), "截图解不出尺寸同样定不下比例");
});

test("比例回退的解析：尺寸属性在含 `>` 的属性值之后照样读出；只取文档顺序上第一个 Application，非正数与解析不了的输入为 null", () => {
  const quoted = `<?xml version="1.0" encoding="UTF-8"?><AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" ` +
    `label="比较 a > b" value='x > y' name="Shop" width="390" height="844"><XCUIElementTypeWindow width="390" height="844"/>` +
    `</XCUIElementTypeApplication></AppiumAUT>`;
  assert.equal(applicationLongEdge(quoted), 844);
  assert.equal(applicationLongEdge(IOS_SOURCE(874, 402)), 874, "横屏时宽是长边");
  assert.equal(applicationLongEdge(IOS_SOURCE(390.5, 844.25)), 844.25);
  // 两个 Application 节点：只看文档顺序上的第一个，它的尺寸不可用即为 null，不改取后一个
  const two = (first: string): string => `<AppiumAUT><XCUIElementTypeApplication ${first}/>` +
    `<XCUIElementTypeApplication width="1000" height="2000"/></AppiumAUT>`;
  assert.equal(applicationLongEdge(two(`width="390" height="844"`)), 844);
  assert.equal(applicationLongEdge(two(`width="0" height="844"`)), null, "宽为 0");
  assert.equal(applicationLongEdge(two(`width="390"`)), null, "缺高");
  assert.equal(applicationLongEdge(two(`width="-390" height="844"`)), null, "负数");
  assert.equal(applicationLongEdge(two(`width="1e3" height="844"`)), null, "不是十进制数字");
  // 注释里的 Application 标签不算节点
  assert.equal(applicationLongEdge(`<AppiumAUT><!-- <XCUIElementTypeApplication width="1" height="1"> --></AppiumAUT>`), null);
  for (const input of [undefined, null, 844, "", "not xml", "<AppiumAUT/>"]) {
    assert.equal(applicationLongEdge(input), null, JSON.stringify(input));
  }

  assert.equal(pngLongEdge(pngBase64(1170, 2532)), 2532);
  assert.equal(pngLongEdge(pngBase64(2532, 1170)), 2532);
  for (const input of [undefined, null, 42, "", "bm90IGEgcG5n", pngBase64(0, 0)]) {
    assert.equal(pngLongEdge(input), null, JSON.stringify(input));
  }
});

test("坐标比例回退：控件树里尺寸属性位于含 `>` 的属性值之后，照样换算出比例", async () => {
  const source = `<?xml version="1.0" encoding="UTF-8"?><AppiumAUT><XCUIElementTypeApplication type="XCUIElementTypeApplication" ` +
    `label="a > b" width="390" height="844"/></AppiumAUT>`;
  const s: Script = {
    device: "ios", uiKind: "app", screenInfo: new Error("unknown command"), screenshot: pngBase64(1170, 2532), pageSource: source,
  };
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({
    webContext: null, webContextCandidates: null, inputContext: "native", scale: 3, scaleSource: "page_source",
  }));
});

// ---- 经执行实例的截图：只读原语重试一次 ----

/** 第一次截图时中止获取预算（模拟截图失败的同时预算到期或进入终结）。 */
function abortOnFirstScreenshot(exec: Browser, b: ReturnType<typeof budget>): void {
  const client = exec as unknown as { takeScreenshot: () => Promise<string> };
  const original = client.takeScreenshot.bind(client);
  let first = true;
  client.takeScreenshot = async () => {
    if (first) {
      first = false;
      b.controller.abort(new Error("finalizing"));
    }
    return original();
  };
}

test("比例回退的截图：连接层错误与 502 / 503 / 504 重试一次后成功，比例照常换算；超时不重试，比例无法确定", async () => {
  const fallback = (screenshots: Array<string | Error>): Script => ({
    device: "ios", uiKind: "app", screenInfo: new Error("unknown command"), screenshots, pageSource: IOS_SOURCE(390, 844),
  });
  for (const failure of [connectionReset, gateway]) {
    const s = fallback([failure(), pngBase64(1170, 2532)]);
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    assert.deepStrictEqual(r, concluded({
      webContext: null, webContextCandidates: null, inputContext: "native", scale: 3, scaleSource: "page_source",
    }), failure.name);
    assert.deepStrictEqual(h.calls, [...IOS_HEAD, PAGE_SOURCE, SHOT, SHOT], failure.name);
  }
  const s = fallback([clientTimeout(), pngBase64(1170, 2532)]);
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, terminated("engine_error", SCALE_UNKNOWN));
  assert.deepStrictEqual(h.calls, [...IOS_HEAD, PAGE_SOURCE, SHOT], "超时不重试");
});

test("原生核对的截图：连接层错误与 502 / 503 / 504 重试一次后成功，结论仍为「不提供」、不降为「探测出错」；超时不重试", async () => {
  const unavailable = (screenshots: Array<string | Error>): Script => ({
    device: "ios", uiKind: "web", contexts: [["NATIVE_APP", "WEBVIEW_8152"], ["NATIVE_APP", "WEBVIEW_8152"]],
    reads: [runtimeDomainMissing(), runtimeDomainMissing()], screenshots,
  });
  for (const failure of [connectionReset, gateway]) {
    const s = unavailable([failure(), pngBase64(1170, 2532)]);
    const h = probeWith(s);
    const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
    // 比例取自屏幕信息，截图只用于原生核对
    assert.deepStrictEqual(r, concluded({
      webContext: "unavailable", webContextCandidates: 1, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
    }), failure.name);
    assert.deepStrictEqual(h.calls, [...IOS_HEAD, LIST, "probe.switchContext:WEBVIEW_8152", READ, LIST, "probe.switchContext:WEBVIEW_8152", READ,
      ...BACK_AND_CHECK, SHOT], failure.name);
  }
  const s = unavailable([clientTimeout(), pngBase64(1170, 2532)]);
  const h = probeWith(s);
  const r = await h.capability.run(h.session, target(s), budget(), async () => "RUNNING");
  assert.deepStrictEqual(r, concluded({
    webContext: "probe_error", webContextCandidates: 1, inputContext: "native", scale: 3, scaleSource: "device_screen_info",
  }));
  assert.deepStrictEqual(h.calls, [...IOS_HEAD, LIST, "probe.switchContext:WEBVIEW_8152", READ, LIST, "probe.switchContext:WEBVIEW_8152", READ,
    ...BACK_AND_CHECK], "超时不重试");
});

test("截图瞬时失败的同时获取预算中止：比例回退与原生核对都不再补发，归 acquire_timeout", async () => {
  const fallback: Script = {
    device: "ios", uiKind: "app", screenInfo: new Error("unknown command"),
    screenshots: [connectionReset(), pngBase64(1170, 2532)], pageSource: IOS_SOURCE(390, 844),
  };
  const native: Script = {
    device: "ios", uiKind: "web", contexts: [["NATIVE_APP", "WEBVIEW_8152"], ["NATIVE_APP", "WEBVIEW_8152"]],
    reads: [runtimeDomainMissing(), runtimeDomainMissing()], screenshots: [connectionReset(), pngBase64(1170, 2532)],
  };
  for (const [label, s, calls] of [
    ["比例回退", fallback, [...IOS_HEAD, PAGE_SOURCE, SHOT]],
    ["原生核对", native, [...IOS_HEAD, LIST, "probe.switchContext:WEBVIEW_8152", READ, LIST, "probe.switchContext:WEBVIEW_8152", READ, ...BACK_AND_CHECK]],
  ] as const) {
    const h = probeWith(s);
    const b = budget();
    abortOnFirstScreenshot(h.exec, b);
    const r = await h.capability.run(h.session, target(s), b, async () => "RUNNING");
    assert.deepStrictEqual(r, terminated("acquire_timeout", ACQUIRE_TIMEOUT), label);
    // 截图只发了一次
    assert.deepStrictEqual(h.calls, calls, label);
  }
});

// ---- 其余探测项与预算 ----

test("Appium 版本取自探测实例的 /status，只记诊断：读不到为 null、不影响结论", async () => {
  const ok: Script = { device: "android", uiKind: "app", status: { ready: true, build: { version: "2.11.5" } } };
  const a = probeWith(ok);
  const ra = await a.capability.run(a.session, target(ok), budget(), async () => "RUNNING");
  const app = { webContext: null, webContextCandidates: null, inputContext: null, scale: 1, scaleSource: "fixed" } as const;
  assert.deepStrictEqual(ra, concluded(app, "2.11.5"));
  assert.deepStrictEqual(a.calls, ANDROID_HEAD);

  const failing: Script = { device: "android", uiKind: "app", status: connectionReset() };
  const b = probeWith(failing);
  const rb = await b.capability.run(b.session, target(failing), budget(), async () => "RUNNING");
  assert.deepStrictEqual(rb, concluded(app, null));
});

test("获取预算中止（到期或进入终结）即停：归 acquire_timeout，不再发命令", async () => {
  const before = probeWith({ device: "android", uiKind: "web" });
  const b0 = budget();
  b0.controller.abort(new Error("finalizing"));
  const r0 = await before.capability.run(before.session, { device: "android", uiKind: "web" }, b0, async () => "RUNNING");
  assert.deepStrictEqual(r0, terminated("acquire_timeout", ACQUIRE_TIMEOUT));
  assert.deepEqual(before.calls, []);

  // 只读命令失败的同时预算到期：不再做原生核对与重试
  const b1 = budget();
  const mid = probeWith({
    device: "android", uiKind: "web", contexts: [["NATIVE_APP", "CHROMIUM"], ["NATIVE_APP", "CHROMIUM"]],
    reads: [clientTimeout(), "ok"],
  });
  const probeClient = mid.probe as unknown as { getUrl: () => Promise<string> };
  const original = probeClient.getUrl.bind(probeClient);
  probeClient.getUrl = async () => { b1.controller.abort(new Error("finalizing")); return original(); };
  const r1 = await mid.capability.run(mid.session, { device: "android", uiKind: "web" }, b1, async () => "RUNNING");
  assert.deepStrictEqual(r1, terminated("acquire_timeout", ACQUIRE_TIMEOUT));
  // 地址只读了一次，没有原生核对的截图
  assert.deepStrictEqual(mid.calls, [...ANDROID_HEAD, LIST, "probe.switchContext:CHROMIUM", READ]);
});

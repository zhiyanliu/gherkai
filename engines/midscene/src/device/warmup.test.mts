// 设备上的会话预热块的单测（ADR 0051 决策 13；ADR 0052 决策 6）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// Appium 会话与驱动适配器换成记录调用序列的假对象，时钟由测试推进。验证本块自己的判定：标记归因的真值表（标记取自
// engines/fixtures/tunnel-warmup.json）、路线只由传入的探测结论决定且重试不换路线、导航经执行实例发出（生命周期通道）、读标记前
// 切回原生上下文、就绪后的离开规则、有界重试与永不归 network_error、导航不被本块放弃、命令失败先查会话状态、获取预算的中止
// 信号穿进读取且中止后不再向设备发命令、预热地址不进日志与消息。执行实例的单请求超时由 Appium 块设定，这里只验本块不另设导航上限；真实设备上的标记
// 可见性与路线可用性由真机验收负责。
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { Browser } from "webdriverio";
import { createDeviceWarmup, findWarmupMarker } from "./warmup.mjs";
import { DEVICE_WARMUP_ATTEMPTS } from "./limits.mjs";
import { SESSION_LOST_MESSAGE, type AcquireBudget, type AppiumSession, type DeviceWarmup, type DriverAdapter } from "./surface.mjs";
import { WARMUP_ATTEMPTS, WARMUP_MARKER_WAIT_MS, WARMUP_MARKERS, WARMUP_REASON_MAX } from "../lib/tunnel-warmup.mjs";
import { attachClassification } from "../worker/surface.mjs";
import "../../testing/preload-check.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FIXTURE = JSON.parse(fs.readFileSync(path.resolve(HERE, "../../../fixtures/tunnel-warmup.json"), "utf-8")) as {
  markers: Record<"ready" | "denied" | "error" | "auth_required", string>;
  titles: Record<"ready" | "denied" | "error" | "auth_required", string>;
  messages: Record<"auth_required" | "denied" | "error_template", string>;
  token_param: string;
  warmup_path: string;
};
const TOKEN = "T0K3NsecretValue0123456789abcdef";
const WARMUP_URL = `https://tunnel.example${FIXTURE.warmup_path}?${FIXTURE.token_param}=${TOKEN}`;
const ENDPOINT = `https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/${"Ab9".repeat(40)}`;

// ---- 原生控件树样本 ----

/** Android Chrome 的原生控件树：网页正文暴露为可访问性节点，地址栏里是预热地址。 */
function androidTree(text: string): string {
  return `<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">` +
    `<android.widget.EditText resource-id="com.android.chrome:id/url_bar" text="${WARMUP_URL.replace(/&/g, "&amp;")}"/>` +
    `<android.view.View text="" content-desc="${FIXTURE.titles.ready}"/>` +
    `<android.widget.TextView text="${text}"/></hierarchy>`;
}

/** iOS Safari 的原生控件树。 */
function iosTree(text: string): string {
  return `<?xml version="1.0" encoding="UTF-8"?><AppiumAUT><XCUIElementTypeApplication name="Safari">` +
    `<XCUIElementTypeTextField name="URL" value="tunnel.example${FIXTURE.warmup_path}?${FIXTURE.token_param}=${TOKEN}"/>` +
    `<XCUIElementTypeStaticText name="${text}" label="${text}" value="${text}"/></XCUIElementTypeApplication></AppiumAUT>`;
}

const LOADING = androidTree("GHERKAI TUNNEL WARMUP");  // 页面脚本改写标记之前的中间态，不是任何一个标记

// ---- 期望里的消息与调用序列（字面量）----
// 两句拒绝与没能确认就绪的那句与桌面预热逐字相同：下文「标记与消息：与桌面同源」一节核对这里的字面量等于 fixture 的消息，
// 桌面一侧的常量与 fixture 的对拍在 worker/tunnel-warmup.test.mts。

const AUTH_REQUIRED_MESSAGE =
  "隧道会话预热被拒绝：访问令牌或会话 cookie 不被边缘节点接受——后端与命令行工具的隧道配置不一致，或隧道已重建；请核对隧道配置后重新提交这次运行";
const DENIED_MESSAGE =
  "隧道会话预热被拒绝：边缘节点没有收到有效的隧道会话 cookie——浏览器可能没有保存或没有带上它，或隧道在预热期间重建；" +
  "请确认隧道仍在、浏览器允许安全 cookie，必要时换浏览器或设备后重新提交";
const LOST_BEFORE_START_MESSAGE = "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行";
/** 预热没能确认就绪时的消息，尝试次数与原因按用例的输入填入。 */
const exhausted = (attempts: number, reason: string): string =>
  `隧道会话预热未能确认就绪（已尝试 ${attempts} 次）：${reason}——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交`;
const NO_MARKER = "预热页面在 10 秒内没有给出任何标记";
const READY_LOG = {
  url: "worker: 会话预热已确认就绪（在网页上下文中打开，第 1 次尝试）",
  deep_link: "worker: 会话预热已确认就绪（交给系统浏览器打开，第 1 次尝试）",
};
const READY_ON_SECOND_LOG = "worker: 会话预热已确认就绪（在网页上下文中打开，第 2 次尝试）";
const logNavFailed = (n: number, error: string): string => `worker: 会话预热第 ${n} 次导航失败：${error}`;
const logNotReady = (n: number, reason: string): string => `worker: 会话预热第 ${n} 次尝试未能确认就绪：${reason}`;
/** 三次尝试的导航都以同一个错误失败时的日志：每次一行导航失败的错误、一行未能确认就绪的原因。 */
const navFailedThrice = (error: string, reason: string): string[] =>
  [1, 2, 3].flatMap((n) => [logNavFailed(n, error), logNotReady(n, reason)]);
/** 三次尝试都没能确认就绪、每次的原因相同时的日志。 */
const notReadyThrice = (reason: string): string[] => [1, 2, 3].map((n) => logNotReady(n, reason));
const ERROR_MARKED = "预热页面标记为 GHERKAI TUNNEL ERROR";
/** 一次读满标记等待期的尝试：导航、切回原生上下文、读五次控件树（等待期 10 秒，假时钟每读一次推进 2 秒）。 */
const waitedOut = (nav: string): string[] => [nav, "native", "source", "source", "source", "source", "source"];
/** url 路线就绪后的离开：导航到 about:blank、再切回原生上下文。 */
const LEAVE = ["openUrl:exec:about:blank", "native"];

// ---- 假会话 ----

const EXEC = { tag: "exec-instance" } as unknown as Browser;
const POLL_MS = 2_000;  // 假时钟：每读一次控件树推进这么久

type SourceReply = string | Error;

interface HarnessOptions {
  route?: "url" | "deep_link";
  /** 第 n 次（从 0 起）读控件树的结果；超出部分重复最后一个。 */
  sources?: SourceReply[];
  /** 第 n 次（从 0 起）预热导航（不含离开时的 about:blank）：返回 Error 即抛出；返回 Promise 即等它。 */
  nav?: (n: number) => Error | Promise<void> | void;
  /** 离开预热页的导航失败。 */
  leaveFails?: Error;
  /** 离开预热页的导航返回之前调用（测试在这里中止获取预算）。 */
  onLeave?: () => void;
  /** 读控件树一直挂着，直到传入的截止信号中止。 */
  blockSource?: boolean;
  /** 第 n 次（从 0 起）读控件树、给出结果之前调用。 */
  onSource?: (n: number) => void;
  /** 第 n 次（从 0 起）切回原生上下文：返回 Error 即抛出。 */
  nativeFails?: (n: number) => Error | undefined;
  /** 会话状态查询的回答；不给时回答 RUNNING。每次查询都记进 statusCalls。 */
  sessionStatus?: () => Promise<string | null>;
}

function harness(opts: HarnessOptions = {}) {
  const calls: string[] = [];
  const logs: string[] = [];
  const signals: AbortSignal[] = [];
  let clock = 0;
  let navCount = 0;
  let sourceCount = 0;
  let nativeCount = 0;
  const sources = opts.sources ?? [androidTree(FIXTURE.markers.ready)];
  const who = (driver: Browser) => (driver === EXEC ? "exec" : "other");
  const navigate = async (label: string, address: string): Promise<void> => {
    if (address === "about:blank") {
      calls.push(`${label}:about:blank`);
      opts.onLeave?.();
      if (opts.leaveFails) throw opts.leaveFails;
      return;
    }
    calls.push(label);
    const outcome = opts.nav?.(navCount++);
    if (outcome instanceof Error) throw outcome;
    if (outcome) await outcome;
  };
  const session = {
    exec: EXEC,
    automationName: "UiAutomator2",
    platformVersion: "15",
    async currentContext() { calls.push("currentContext"); return "NATIVE_APP"; },
    async switchToNative() {
      calls.push("native");
      const failure = opts.nativeFails?.(nativeCount++);
      if (failure) throw failure;
    },
    async probeScreenshot() { calls.push("probeScreenshot"); },
    async pageSource(signal: AbortSignal) {
      calls.push("source");
      signals.push(signal);
      if (opts.blockSource) {
        return new Promise<string>((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(new Error("page source aborted")), { once: true });
        });
      }
      opts.onSource?.(sourceCount);
      const reply = sources[Math.min(sourceCount++, sources.length - 1)];
      clock += POLL_MS;
      if (reply instanceof Error) throw reply;
      return reply;
    },
    async readWebAddress() { throw new Error("预热不读地址"); },
    async withWebContext() { throw new Error("预热不进网页上下文执行"); },
    async openUrl(driver: Browser, address: string) { await navigate(`openUrl:${who(driver)}`, address); },
    async deleteSession() { calls.push("deleteSession"); },
  } as unknown as AppiumSession;
  const adapter: DriverAdapter = {
    async deepLink(driver: Browser, address: string, appId: string | null) {
      await navigate(`deepLink:${who(driver)}:${appId === null ? "null" : appId}`, address);
    },
    extractControls() { throw new Error("预热不抽控件摘要"); },
  };
  const controller = new AbortController();
  const budget: AcquireBudget = { signal: controller.signal, remainingMs: () => 600_000 };
  const statusCalls: number[] = [];
  const sessionStatus = async (): Promise<string | null> => {
    statusCalls.push(clock);
    return opts.sessionStatus ? opts.sessionStatus() : "RUNNING";
  };
  const block = createDeviceWarmup({ log: (line) => logs.push(line), now: () => clock });
  const args: Parameters<DeviceWarmup["run"]>[0] = { session, adapter, route: opts.route ?? "url", url: WARMUP_URL, budget, sessionStatus };
  return {
    calls, logs, signals, statusCalls, controller,
    run: () => block.run(args),
  };
}

const navLabel = (route: "url" | "deep_link") => (route === "url" ? "openUrl:exec" : "deepLink:exec:null");

// ---- 标记与消息：与桌面同源 ----

test("标记字符串与桌面预热同源：tunnel-warmup.mts 的常量逐项等于 fixture；尝试次数与桌面共用同一常量", () => {
  assert.deepEqual({ ...WARMUP_MARKERS }, FIXTURE.markers);
  assert.equal(DEVICE_WARMUP_ATTEMPTS, WARMUP_ATTEMPTS);
});

test("本文件期望里与桌面预热共用的部分：两句拒绝与没能确认就绪的那句逐字等于 fixture 的消息；尝试次数、标记等待期与原因封顶等于桌面共用的常量", () => {
  assert.deepStrictEqual([AUTH_REQUIRED_MESSAGE, DENIED_MESSAGE, exhausted(2, "原因")], [
    FIXTURE.messages.auth_required, FIXTURE.messages.denied,
    FIXTURE.messages.error_template.replace("{attempts}", "2").replace("{reason}", "原因"),
  ]);
  // 下文的期望按尝试 3 次、等待期 10 秒（假时钟每读一次推进 2 秒，读五次）、原因截到 200 个码点写出
  assert.deepStrictEqual([WARMUP_ATTEMPTS, WARMUP_MARKER_WAIT_MS, WARMUP_REASON_MAX], [3, 10_000, 200]);
});

test("标记查找：按大小写精确匹配 fixture 的四个正文标记；页面标题（小写连字符）、地址栏里的预热路径与中间态都不算标记", () => {
  for (const [key, marker] of Object.entries(FIXTURE.markers)) {
    assert.equal(findWarmupMarker(androidTree(marker)), key, `Android ${marker}`);
    assert.equal(findWarmupMarker(iosTree(marker)), key, `iOS ${marker}`);
  }
  assert.equal(findWarmupMarker(androidTree(`${FIXTURE.markers.error} 503`)), "error", "ERROR 后带状态码仍是 ERROR");
  assert.equal(findWarmupMarker(LOADING), null);
  const titlesOnly = Object.values(FIXTURE.titles).map((t) => `<node text="${t}"/>`).join("");
  assert.equal(findWarmupMarker(titlesOnly), null);
  assert.equal(findWarmupMarker(androidTree(FIXTURE.markers.ready.toLowerCase())), null);
});

// ---- 归因真值表 ----

test("READY：就绪（返回 null），只导航一次", async () => {
  const want = { url: ["openUrl:exec", "native", "source", ...LEAVE], deep_link: ["deepLink:exec:null", "native", "source"] };
  for (const route of ["url", "deep_link"] as const) {
    const h = harness({ route, sources: [iosTree(FIXTURE.markers.ready)] });
    assert.equal(await h.run(), null);
    assert.deepStrictEqual(h.calls, want[route], route);
    assert.deepStrictEqual(h.logs, [READY_LOG[route]], route);
  }
});

test("AUTH REQUIRED：precheck_failed，消息与桌面预热逐字相同，不重试", async () => {
  const h = harness({ sources: [androidTree(FIXTURE.markers.auth_required)] });
  assert.deepStrictEqual(await h.run(), { errorType: "precheck_failed", message: AUTH_REQUIRED_MESSAGE });
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source"]);
  assert.deepStrictEqual(h.logs, []);
});

test("DENIED：precheck_failed，消息与令牌被拒不同，不重试", async () => {
  const h = harness({ route: "deep_link", sources: [iosTree(FIXTURE.markers.denied)] });
  assert.deepStrictEqual(await h.run(), { errorType: "precheck_failed", message: DENIED_MESSAGE });
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "native", "source"]);
  assert.deepStrictEqual(h.logs, []);  // 确定性拒绝只交回终止，不记日志（预热地址也就不会进日志）
});

test("ERROR 一直不变：每次在标记等待期内读到 ERROR 后原地重导航，共 3 次，耗尽归 engine_error", async () => {
  const h = harness({ sources: [androidTree(`${FIXTURE.markers.error} 503`)] });
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, "预热页面标记为 GHERKAI TUNNEL ERROR") });
  assert.deepStrictEqual(h.calls, [...waitedOut("openUrl:exec"), ...waitedOut("openUrl:exec"), ...waitedOut("openUrl:exec")]);
  assert.deepStrictEqual(h.logs, notReadyThrice(ERROR_MARKED));
});

test("等待期内没有任何标记：每次尝试读到等待期结束（与桌面同一常量），再原地重导航，耗尽归 engine_error", async () => {
  const h = harness({ route: "deep_link", sources: [LOADING] });
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, NO_MARKER) });
  assert.deepStrictEqual(h.calls, [...waitedOut("deepLink:exec:null"), ...waitedOut("deepLink:exec:null"), ...waitedOut("deepLink:exec:null")]);
  assert.deepStrictEqual(h.logs, notReadyThrice(NO_MARKER));
});

test("ERROR 之后的重导航读到 READY：就绪，共导航两次", async () => {
  const sources = [...Array(5).fill(androidTree(FIXTURE.markers.error)), androidTree(FIXTURE.markers.ready)];  // 第一次尝试的五次读取都是 ERROR
  const h = harness({ sources });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, [...waitedOut("openUrl:exec"), "openUrl:exec", "native", "source", ...LEAVE]);
  assert.deepStrictEqual(h.logs, [logNotReady(1, ERROR_MARKED), READY_ON_SECOND_LOG]);
});

test("等待期内先读到 ERROR、随后变成 READY（导航返回时界面还是上一页）：同一次尝试内就绪，不重导航", async () => {
  const h = harness({ route: "deep_link", sources: [androidTree(FIXTURE.markers.error), LOADING, androidTree(FIXTURE.markers.ready)] });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "native", "source", "source", "source"]);
  assert.deepStrictEqual(h.logs, [READY_LOG.deep_link]);  // 等待期内读到的 ERROR 不算一次未能确认
});

test("任何失败情形都不归 network_error：连接中断、客户端超时、导航挂到执行实例超时，耗尽后一律 engine_error", async () => {
  const errors = [
    Object.assign(new Error("Request failed with error code ECONNRESET"), { code: "ECONNRESET" }),
    Object.assign(new Error('Request timed out! Consider increasing the "connectionRetryTimeout" option.'), { code: "ETIMEDOUT" }),
    Object.assign(new Error("Request failed with error code UND_ERR_CLOSED"), { code: "UND_ERR_CLOSED" }),
    new Error("net::ERR_NAME_NOT_RESOLVED"),
  ];
  for (const e of errors) {
    const h = harness({ nav: () => e });
    assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, `预热导航失败：${e.message}`) }, e.message);
    assert.deepStrictEqual(h.calls, ["openUrl:exec", "openUrl:exec", "openUrl:exec"], e.message);
    assert.deepStrictEqual(h.logs, navFailedThrice(`Error: ${e.message}`, `预热导航失败：${e.message}`), e.message);
  }
});

// ---- 导航预算与重试上限 ----

test("导航超时计一次尝试：第一次导航报客户端超时，第二次导航后 READY，就绪", async () => {
  const timeout = Object.assign(new Error('Request timed out! Consider increasing the "connectionRetryTimeout" option.'), {
    code: "ETIMEDOUT",
  });
  const h = harness({ nav: (n) => (n === 0 ? timeout : undefined) });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "openUrl:exec", "native", "source", ...LEAVE]);
  // 失败原因进 worker 日志
  assert.deepStrictEqual(h.logs, [
    'worker: 会话预热第 1 次导航失败：Error: Request timed out! Consider increasing the "connectionRetryTimeout" option.',
    'worker: 会话预热第 1 次尝试未能确认就绪：预热导航失败：Request timed out! Consider increasing the "connectionRetryTimeout" option.',
    "worker: 会话预热已确认就绪（在网页上下文中打开，第 2 次尝试）",
  ]);
});

test("重试上限：导航每次都失败时恰好导航 DEVICE_WARMUP_ATTEMPTS 次，消息记已尝试次数与最后一次的原因", async () => {
  const h = harness({ route: "deep_link", nav: (n) => new Error(`第 ${n + 1} 次导航失败`) });
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, "预热导航失败：第 3 次导航失败") });
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "deepLink:exec:null", "deepLink:exec:null"]);
  assert.deepStrictEqual(h.logs, [1, 2, 3].flatMap((n) => [
    logNavFailed(n, `Error: 第 ${n} 次导航失败`), logNotReady(n, `预热导航失败：第 ${n} 次导航失败`),
  ]));
});

test("导航不被本块放弃：导航迟迟不返回时本块一直等它（上界只由执行实例的单请求超时给出），返回后照常读标记", async () => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const h = harness({ nav: (n) => (n === 0 ? pending : undefined) });
  let settled = false;
  const result = h.run().then((v) => { settled = true; return v; });
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
  assert.equal(settled, false);
  assert.deepEqual(h.calls, ["openUrl:exec"], "导航未返回前不读控件树、不重导航");
  assert.deepStrictEqual(h.logs, [], "导航未返回前不记日志");
  release();
  assert.equal(await result, null);
  assert.deepStrictEqual(h.logs, [READY_LOG.url]);
});

test("本块不在导航上另设上限：代码（不含注释）里没有 Promise.race、setTimeout，也不引用桌面预热的 30 秒导航超时（标记等待期的截止信号只交给控件树的读取）", () => {
  const source = fs.readFileSync(path.resolve(HERE, "warmup.mts"), "utf-8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .split("\n").filter((line) => !line.trim().startsWith("//")).map((line) => line.replace(/\s\/\/ .*$/, "")).join("\n");
  assert.ok(!source.includes("Promise.race"));
  assert.ok(!source.includes("WARMUP_NAV_TIMEOUT_MS"));
  assert.ok(!/setTimeout\s*\(/.test(source));
});

// ---- 路线与通道 ----

test("路线只由传入的探测结论决定：url 经 openUrl 在网页上下文打开，deep_link 交给系统浏览器（appId 为 null）", async () => {
  const url = harness({ route: "url" });
  assert.equal(await url.run(), null);
  assert.deepStrictEqual(url.calls, ["openUrl:exec", "native", "source", ...LEAVE]);
  assert.deepStrictEqual(url.logs, [READY_LOG.url]);
  const dl = harness({ route: "deep_link" });
  assert.equal(await dl.run(), null);
  assert.deepStrictEqual(dl.calls, ["deepLink:exec:null", "native", "source"]);
  assert.deepStrictEqual(dl.logs, [READY_LOG.deep_link]);
});

test("重试不换路线：url 路线导航失败三次也不改走 deepLink，deep_link 路线同理", async () => {
  for (const route of ["url", "deep_link"] as const) {
    const h = harness({ route, nav: () => new Error("导航失败") });
    assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, "预热导航失败：导航失败") }, route);
    assert.deepStrictEqual(h.calls, [navLabel(route), navLabel(route), navLabel(route)], route);
    assert.deepStrictEqual(h.logs, navFailedThrice("Error: 导航失败", "预热导航失败：导航失败"), route);
  }
});

test("生命周期通道：导航命令由执行实例发出（不是命令守卫代理），每次读标记之前先切回原生上下文", async () => {
  const h = harness({ route: "url", sources: [LOADING, androidTree(FIXTURE.markers.ready)] });
  assert.equal(await h.run(), null);
  // 所有导航（含离开预热页的那次）都经执行实例
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source", "source", ...LEAVE]);
  assert.deepStrictEqual(h.logs, [READY_LOG.url]);
});

// ---- 就绪后的离开规则 ----

test("url 路线就绪后导航到 about:blank 并切回原生上下文", async () => {
  const h = harness({ route: "url" });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source", "openUrl:exec:about:blank", "native"]);
  assert.deepStrictEqual(h.logs, [READY_LOG.url]);
});

test("离开预热页的导航返回时获取预算已中止：不再切回原生上下文（进入终结即停）", async () => {
  const h: ReturnType<typeof harness> = harness({ route: "url", onLeave: () => h.controller.abort(new Error("进入终结")) });
  assert.equal(await h.run(), null, "就绪的判定不变，归因由设备侧接缝按预算改写");
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source", "openUrl:exec:about:blank"]);
  assert.deepStrictEqual(h.logs, [READY_LOG.url]);  // 不切回原生上下文不算离开失败
});

test("deep_link 路线就绪后不离开预热页：读到 READY 之后不再发任何导航", async () => {
  const h = harness({ route: "deep_link" });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "native", "source"]);
  assert.deepStrictEqual(h.logs, [READY_LOG.deep_link]);
});

test("离开失败只记日志、不影响判定（仍为就绪），日志里没有预热地址的令牌", async () => {
  const h = harness({ route: "url", leaveFails: new Error(`cannot navigate from ${WARMUP_URL}`) });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source", "openUrl:exec:about:blank"]);
  // 离开失败写进 worker 日志；错误文本里的令牌只剩掩码
  assert.deepStrictEqual(h.logs, [
    READY_LOG.url,
    "worker: 未能离开预热页，预热地址可能留在设备浏览器的当前地址（不影响判定）：" +
      "Error: cannot navigate from https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=***",
  ]);
});

test("拒绝与无法确认时不离开：DENIED 与重试耗尽都不导航 about:blank", async () => {
  for (const [sources, want, calls, logs] of [
    [[androidTree(FIXTURE.markers.denied)], { errorType: "precheck_failed", message: DENIED_MESSAGE }, ["openUrl:exec", "native", "source"], []],
    [
      [LOADING], { errorType: "engine_error", message: exhausted(3, NO_MARKER) },
      [...waitedOut("openUrl:exec"), ...waitedOut("openUrl:exec"), ...waitedOut("openUrl:exec")], notReadyThrice(NO_MARKER),
    ],
  ] as const) {
    const h = harness({ route: "url", sources: [...sources] });
    assert.deepStrictEqual(await h.run(), want);
    assert.deepStrictEqual(h.calls, calls);
    assert.deepStrictEqual(h.logs, logs);
  }
});

// ---- 会话状态与获取预算 ----

test("导航失败先查会话状态：非 RUNNING 归 session_lost，不再重导航", async () => {
  for (const status of ["STOPPING", "COMPLETED"]) {
    const h = harness({ nav: () => new Error("connection closed"), sessionStatus: async () => status });
    assert.deepStrictEqual(await h.run(), { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE }, status);
    assert.deepStrictEqual(h.calls, ["openUrl:exec"], status);
    assert.deepStrictEqual(h.statusCalls, [0], status);  // 记的是查询时假时钟的读数：导航失败时还没有读过控件树
    assert.deepStrictEqual(h.logs, [logNavFailed(1, "Error: connection closed")], status);  // 会话丢失不再记「未能确认就绪」
  }
});

test("会话仍在运行或状态查询失败（null 或抛出）时：不据此判会话丢失，照常重试", async () => {
  const cases: Array<Pick<HarnessOptions, "sessionStatus">> = [
    { sessionStatus: async () => "RUNNING" },
    { sessionStatus: async () => null },
    { sessionStatus: async () => { throw new Error("GetRemoteAccessSession 超时"); } },
  ];
  for (const c of cases) {
    const h = harness({ ...c, nav: () => new Error("导航失败") });
    assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, "预热导航失败：导航失败") });
    assert.deepStrictEqual(h.calls, ["openUrl:exec", "openUrl:exec", "openUrl:exec"]);
    assert.deepStrictEqual(h.statusCalls, [0, 0, 0], "每次导航失败都查一次");
    assert.deepStrictEqual(h.logs, navFailedThrice("Error: 导航失败", "预热导航失败：导航失败"));  // 状态查询失败不另记日志
  }
});

test("导航异常带非会话丢失的归类标记：计一次尝试并原地重导航，耗尽后的消息用标记的消息作原因", async () => {
  const marked = attachClassification(new Error("deepLink failed"), {
    errorType: "capability_unavailable", message: "这台设备不支持打开地址",
  });
  const h = harness({ route: "deep_link", nav: () => marked });
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, "预热导航失败：这台设备不支持打开地址") });
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "deepLink:exec:null", "deepLink:exec:null"]);
  // 导航失败那一行记异常本身，未能确认就绪那一行的原因取标记的消息
  assert.deepStrictEqual(h.logs, navFailedThrice("Error: deepLink failed", "预热导航失败：这台设备不支持打开地址"));
});

test("失败消息里的原因与桌面预热同一封顶（WARMUP_REASON_MAX 个码点）：带归类标记与不带标记的导航异常都截到这里", async () => {
  const long = "y".repeat(280);
  const plain = harness({ route: "deep_link", nav: () => new Error(`${long}\n第二行细节`) });
  assert.deepStrictEqual(await plain.run(), { errorType: "engine_error", message: exhausted(3, `预热导航失败：${"y".repeat(200)}`) });
  // 导航失败那一行是错误文本的第一行（不截到 200 个码点），未能确认就绪那一行的原因截到 200 个码点
  assert.deepStrictEqual(plain.logs, navFailedThrice(`Error: ${long}`, `预热导航失败：${"y".repeat(200)}`));
  const marked = harness({
    route: "deep_link",
    nav: () => attachClassification(new Error("deepLink failed"), { errorType: "capability_unavailable", message: long }),
  });
  assert.deepStrictEqual(await marked.run(), { errorType: "engine_error", message: exhausted(3, `预热导航失败：${"y".repeat(200)}`) });
  assert.deepStrictEqual(marked.logs, navFailedThrice("Error: deepLink failed", `预热导航失败：${"y".repeat(200)}`));
});

test("归类标记的消息同样先脱敏再截断：标记消息里带着预热地址时，终止消息只剩掩码", async () => {
  const marked = attachClassification(new Error("deepLink failed"), {
    errorType: "engine_error", message: `无法打开 ${WARMUP_URL}`,
  });
  const h = harness({ route: "deep_link", nav: () => marked });
  const masked = "预热导航失败：无法打开 https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=***";
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, masked) });
  // 日志里同样只剩掩码
  assert.deepStrictEqual(h.logs, navFailedThrice("Error: deepLink failed", masked));
});

test("异常已带 session_lost 归类标记时直接归 session_lost、不查会话状态；消息用执行前的那句（预热时 step 都还没有执行）", async () => {
  const lost = attachClassification(new Error("session ended"), { errorType: "session_lost", message: SESSION_LOST_MESSAGE });
  const h = harness({ sessionStatus: async () => "RUNNING", nav: () => lost });
  assert.deepStrictEqual(await h.run(), { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE });
  assert.deepStrictEqual(h.calls, ["openUrl:exec"]);
  assert.deepStrictEqual(h.statusCalls, [], "归类标记优先，不再查状态（这里的状态查询会回答 RUNNING）");
  assert.deepStrictEqual(h.logs, [logNavFailed(1, "Error: session ended")]);
});

test("读控件树失败：先查会话状态，仍在运行则计一次尝试、原地重导航；非 RUNNING 归 session_lost", async () => {
  const running = harness({ sources: [new Error("getPageSource failed"), androidTree(FIXTURE.markers.ready)] });
  assert.equal(await running.run(), null);
  assert.deepStrictEqual(running.calls, ["openUrl:exec", "native", "source", "openUrl:exec", "native", "source", ...LEAVE]);
  assert.deepStrictEqual(running.statusCalls, [2_000]);  // 失败的那次读取已推进假时钟一次
  const readFailed = "worker: 会话预热第 1 次尝试读取原生控件树失败：Error: getPageSource failed";
  assert.deepStrictEqual(running.logs, [readFailed, logNotReady(1, "读取设备界面失败：getPageSource failed"), READY_ON_SECOND_LOG]);
  const lost = harness({ sources: [new Error("getPageSource failed")], sessionStatus: async () => "COMPLETED" });
  assert.deepStrictEqual(await lost.run(), { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE });
  assert.deepStrictEqual(lost.calls, ["openUrl:exec", "native", "source"]);
  assert.deepStrictEqual(lost.logs, [readFailed]);
});

test("切回原生上下文失败计一次尝试并先查会话状态：仍在运行则原地重导航", async () => {
  const h = harness({ nativeFails: (n) => (n === 0 ? new Error("switchContext failed") : undefined) });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "openUrl:exec", "native", "source", ...LEAVE]);
  assert.deepStrictEqual(h.statusCalls, [0]);
  // 切回失败的日志只带错误文本，不带预热地址
  const switchFailed = "worker: 会话预热第 1 次导航后未能切回原生上下文：Error: switchContext failed";
  assert.deepStrictEqual(h.logs, [switchFailed, logNotReady(1, "预热导航后未能切回原生界面：switchContext failed"), READY_ON_SECOND_LOG]);
  const lost = harness({ nativeFails: () => new Error("switchContext failed"), sessionStatus: async () => "STOPPING" });
  assert.deepStrictEqual(await lost.run(), { errorType: "session_lost", message: LOST_BEFORE_START_MESSAGE });
  assert.deepStrictEqual(lost.calls, ["openUrl:exec", "native"]);
  assert.deepStrictEqual(lost.logs, [switchFailed]);
});

test("获取预算中止后不再发起新的尝试：导航失败的同时预算到期，只导航一次", async () => {
  const h = harness({ nav: () => new Error("导航失败") });
  const pending = h.run();
  h.controller.abort(new Error("获取预算到期"));
  // 归因由设备侧接缝改写：终结中记为被停止信号中断，预算到期改写为 acquire_timeout
  assert.deepStrictEqual(await pending, { errorType: "engine_error", message: exhausted(1, "预热导航失败：导航失败") });
  assert.deepStrictEqual(h.calls, ["openUrl:exec"]);
  assert.deepStrictEqual(h.logs, [logNavFailed(1, "Error: 导航失败"), logNotReady(1, "预热导航失败：导航失败")]);
});

test("获取预算的中止信号穿进控件树的读取：读取挂着时预算中止，读取随之结束，不再重导航", async () => {
  const h = harness({ route: "deep_link", blockSource: true });
  const pending = h.run();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  assert.deepEqual(h.calls, ["deepLink:exec:null", "native", "source"]);
  const reason = new Error("进入终结");
  h.controller.abort(reason);
  // 交给读取的信号是被测代码构造的对象，写不成字面量：在预算中止的同一刻逐个比它的中止原因是不是预算的那一个
  // （读取挂着，信号不随预算中止时结果要等等待期的计时器到点才出来）
  assert.deepStrictEqual(h.signals.map((s) => s.reason === reason), [true]);
  assert.deepStrictEqual(await pending, { errorType: "engine_error", message: exhausted(1, NO_MARKER) });
  assert.deepStrictEqual(h.calls, ["deepLink:exec:null", "native", "source"]);
});

test("导航挂着时获取预算中止：导航返回后不再切回原生上下文、不读控件树、不重导航", async () => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const h = harness({ nav: (n) => (n === 0 ? pending : undefined) });
  const result = h.run();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  h.controller.abort(new Error("进入终结"));
  release();
  assert.deepStrictEqual(await result, { errorType: "engine_error", message: exhausted(1, "获取设备的等待时间已用完") });
  assert.deepStrictEqual(h.calls, ["openUrl:exec"]);
});

test("url 路线读到 READY 的同时获取预算中止：不再离开预热页，读到 READY 之后不向设备发任何命令", async () => {
  const h: ReturnType<typeof harness> = harness({ route: "url", onSource: () => h.controller.abort(new Error("进入终结")) });
  assert.equal(await h.run(), null);
  assert.deepStrictEqual(h.calls, ["openUrl:exec", "native", "source"]);
  assert.deepStrictEqual(h.logs, [READY_LOG.url]);
});

// ---- 脱敏 ----

test("预热地址不进日志与消息：导航错误文本带着预热地址与设备端点时，日志与终止消息里只剩掩码", async () => {
  const leak = new Error(`WebDriverError: Request failed when running "${ENDPOINT}/session/abc/url" with body {"url":"${WARMUP_URL}"}`);
  const h = harness({ nav: () => leak });
  // 两处令牌都换成掩码；日志里的错误文本是完整的一行，消息里的原因截到 200 个码点
  const masked = 'WebDriverError: Request failed when running "https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/***' +
    '/session/abc/url" with body {"url":"https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=***"}';
  const cut = 'WebDriverError: Request failed when running "https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/***' +
    '/session/abc/url" with body {"url":"https://tunnel.example/.well-known/gherkai-t';
  assert.deepStrictEqual(await h.run(), { errorType: "engine_error", message: exhausted(3, `预热导航失败：${cut}`) });
  assert.deepStrictEqual(h.logs, [1, 2, 3].flatMap((n) => [
    `worker: 会话预热第 ${n} 次导航失败：Error: ${masked}`,
    `worker: 会话预热第 ${n} 次尝试未能确认就绪：预热导航失败：${cut}`,
  ]));
});

test("就绪路径的日志同样不带预热地址", async () => {
  for (const route of ["url", "deep_link"] as const) {
    const h = harness({ route, sources: [LOADING, androidTree(FIXTURE.markers.ready)] });
    assert.equal(await h.run(), null);
    assert.deepStrictEqual(h.logs, [READY_LOG[route]], route);
  }
});

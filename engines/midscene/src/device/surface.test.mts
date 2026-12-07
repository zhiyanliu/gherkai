// 设备侧界面接缝的编排单测（ADR 0052 决策 2、3；ADR 0051 决策 4、5、8、9；ADR 0050 决策 2）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 各设备模块换成记录调用序列的假部件（会话、终结、Appium、探测、适配器、守卫、界面实现、预热、安装包存储），只验本模块的编排：
// 获取期的次序（存在性检查先于 Create；404 / 403 时 Create 零调用）、获取预算到期归 acquire_timeout、安装包准备（存在性检查与
// 预签名）挂住时预算到期即停止等待且迟到的结果被丢弃、进入终结后获取停下、换台的条件、获取期与预热抛出的异常先查会话状态再归类、
// 预热返回之后的预算核对、各项义务的失败归类（先查会话状态再分会话丢失与执行出错）、执行窗口出口的归类（未标记的非断言异常挂
// engine_error）、交给探测与预热的会话状态查询、交给界面实现的输入上下文、句柄上下文恰为七个字段、界面快照的读取条件与采集结果、
// 释放的两种模式与正常释放进行中升级为中断（含诊断文件上传在途时升级）、device-session.json 的内容、按 scope 分目录的产物落点与
// reportRefs，以及会话事件的线上形状。部件的真实行为（Device Farm、WebdriverIO、Midscene）不在这里证明，由各块自己的测试与真机
// 验收负责；例外有四处：「等到 RUNNING 期间会话已结束」的释放用例把会话块与终结块换成真实实现（Device Farm 仍是假的 API），核对
// 接缝透传执行前失败之后，释放阶段以会话块在等待时记下的确认收尾、不再查询这个会话；「预签名挂住」的用例同样换上真实的会话块与
// 终结块，核对预签名阶段到期之后已建立的会话经释放停止并确认；安装包准备挂住的用例各有一份安装包存储换成真实实现，用凭据提供者
// 永不返回的真实 S3 客户端构造（SDK 在等凭据时不响应中止信号）；「会话事件没能写出」的主流程用例经 runScope 的四个出口执行，
// 会话块与终结块是真实实现，核对事件写失败时照常释放、退出码为 1、device-session.json 的 release_failed 只记释放本身。文件末尾另验缺省装配（device/parts.mts）接上的是各块的真实实现，
// 以及接缝模块的静态加载闭包带到三项设备依赖。
import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import ts from "typescript";
import type { Browser } from "webdriverio";
import { S3Client } from "@aws-sdk/client-s3";
import {
  SESSION_LOST_BEFORE_START_MESSAGE, SESSION_LOST_MESSAGE, createDeviceSurface, deviceAgentOpts, restoreFailedMessage,
  type AddressAttempt, type AppiumSession, type CommandGuard, type ConnectOutcome, type DeviceParts, type DevicePartsEnv,
  type DriverAdapter, type FinalizeHooks, type ProbeConclusion, type ProcessEvents, type WindowOutcome,
} from "./surface.mjs";
import { defaultDeviceParts } from "./parts.mjs";
import { commandGuardFactory } from "./guard.mjs";
import { createDeviceFarmSessions, type DeviceFarmApi } from "./session.mjs";
import { createDeviceFinalizer } from "./finalize.mjs";
import { RUN_ID_ENV } from "./session-name.mjs";
import {
  DEVICE_SESSION_FILE, DEVICE_SESSION_REPORT_KIND, sessionClosedEvent, sessionEventSink, sessionOpenedEvent,
} from "./device-session.mjs";
import { APP_STATE, s3AppObjectStore, type AppObjectHead, type AppObjectStore } from "./app.mjs";
import {
  DEVICE_REPLANNING_CYCLE_LIMIT, MAX_SESSION_S, REPLACE_DEVICE_MIN_REMAINING_MS, REPLANNING_LIMIT_ENV,
} from "./limits.mjs";
import {
  attachClassification, readClassification, type ScopeTermination, type SurfaceDeps, type TargetSurface,
} from "../worker/surface.mjs";
import { runScope } from "../worker/run-scope.mjs";
import { DeterministicAssertion, match, selectHandler, type SelectedHandler, type WebdriverCtx } from "../worker/deterministic.mjs";
import "../worker/deterministic.steps.mjs";
import type { Job } from "../lib/job-source.mjs";
import { captureStderr, errorShape, plainError, readText, thrown } from "../../testing/worker-exit.mjs";

// ---- 假部件 ----

// 内建导航的私有通道是进程级的：每个用例结束时释放它建的接缝，撤销注入、摘掉进程级兜底。
const opened: TargetSurface[] = [];
afterEach(async () => {
  for (const s of opened.splice(0)) await s.release("normal");
});

const ARN1 = "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/00001";
const ARN2 = "arn:aws:devicefarm:us-west-2:123456789012:session:p/r/00002";
const ENDPOINT = "https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/SECRETTOKEN0123456789";
const SCOPE_ID = "features/shop.feature::Checkout";

// ---- 期望里的字面量 ----
// 期望写成字面量，不取被测模块的常量与函数；几条用例共用的写成下面的常量。

const ACQUIRE_TIMEOUT_TEXT = "在等待时间内没有拿到可用设备，请稍后重试或调大获取设备的等待时间";
const ACQUIRE_INTERRUPTED_TEXT = "获取被停止信号中断";
const APP_PREPARE_TIMEOUT_TEXT = "准备安装包时超过了获取设备的等待时间：检查存储桶里的安装包或生成安装包的下载地址没有在时限内完成，常见原因是网络或"
  + " AWS 凭证来源没有响应；请确认网络连接与 AWS 凭证正常后重新运行，必要时调大获取设备的等待时间";
const SESSION_LOST_TEXT = "远程访问会话在执行中途结束，本 scope 余下的 step 未执行；可缩短 scope 或检查是否有人手动停止了会话";
const SESSION_LOST_BEFORE_START_TEXT = "远程访问会话在准备设备时已结束，本 scope 的 step 都没有执行；请确认是否有人手动停止了会话，然后重新运行";
const RESULT_UNKNOWN_TEXT = "设备在等待时间内没有回应，这一步可能已执行也可能未执行";
const INTERRUPTED: ScopeTermination = { errorType: "engine_error", message: ACQUIRE_INTERRUPTED_TEXT };
/** 网页目标就绪时记的一行（假部件的设备与探测结论）。 */
const READY_WEB_LOG = "worker: 设备已就绪：android Pixel 8 14.0；自动化驱动 UiAutomator2；网页上下文 提供，候选 1 个；坐标比例 1（固定值）；Appium 2.11.5";

// 获取期的整份调用序列（假部件按次序记下），用例的期望由它们拼出。网页目标：解析、Create、等到 RUNNING、newSession、探测、适配器、
// 守卫、Agent（重规划上限缺省 12）；应用目标在解析之前查安装包、newSession 之前预签名、建好之后启动应用
const WEB_ACQUIRE_CALLS: readonly string[] = [
  "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
  "appium.connect:web:-", "probe.run:web", "adapters.select:UiAutomator2", "guards.create:true", "agents.create:true:12",
];
/** 应用目标获取到启动应用为止（启动之后失败的用例由它接上各自的后续）。 */
const APP_UNTIL_LAUNCH_CALLS: readonly string[] = [
  "appStore.head:apps/9f2c/shop.apk", "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
  "appStore.presign:3600:us-west-2", "appium.connect:app:presigned", "exec.activateApp:com.example.shop",
];
const APP_ACQUIRE_CALLS: readonly string[] = [
  ...APP_UNTIL_LAUNCH_CALLS, "probe.run:app", "adapters.select:UiAutomator2", "guards.create:true", "agents.create:true:12",
];

// 设备产物按 scope 分目录：同一 run 的各 scope 共用产物根（MIDSCENE_RUN_DIR），文件名不能撞。目录名是 scope id 里的路径分隔换成
// 下划线、再接 id 的一段哈希，这里写成字面量
const SCOPE_DIRS: Readonly<Record<string, string>> = {
  "features/shop.feature::Checkout": "features_shop.feature_Checkout-1df91c72",
  "features/shop.feature::Refund": "features_shop.feature_Refund-80d8ceef",
};

/** harness 时钟的起点 1_000_000 毫秒：device-session.json 里没有推进时钟的时刻都是它。 */
const AT = "1970-01-01T00:16:40.000Z";
/** 写出的 device-session.json 的整份文本：两个空格缩进、以换行结尾。 */
function sessionFileText(doc: unknown): string {
  return JSON.stringify(doc, null, 2) + "\n";
}
/** 网页目标就绪之后释放写出的 device-session.json（假部件的会话、设备与探测结论，没有预热，时钟没有推进）。 */
const READY_WEB_DOC = {
  target: { device: "android", ui_kind: "web", app_id: null },
  session: {
    arn: ARN1, name: "gherkai:run-1:abcd:1:features%2Fshop",
    device: { platform: "android", model: "Pixel 8", osVersion: "14.0", unit: "arn:aws:devicefarm:us-west-2::deviceinstance:U1" },
  },
  replaced_sessions: [],
  automation_name: "UiAutomator2",
  probe: { web_context: "available", web_context_candidates: 1, input_context: null, scale: 1, scale_source: "fixed", appium_version: "2.11.5" },
  timings: {
    acquire_started_at: AT, session_created_at: AT, session_running_at: AT, appium_connected_at: AT, probe_done_at: AT, ready_at: AT,
    warmup_done_at: null, released_at: AT,
  },
  acquire_failure: null,
  release_failed: false,
};
/** 获取期就失败的 device-session.json：会话、Appium 与探测都没有建成（只有时刻与失败的结论）。 */
function acquireFailedDoc(target: { device: string; ui_kind: string; app_id: string | null }, failure: { error_type: string; message: string }) {
  return {
    target, session: null, replaced_sessions: [], automation_name: null, probe: null,
    timings: {
      acquire_started_at: AT, session_created_at: null, session_running_at: null, appium_connected_at: null, probe_done_at: null, ready_at: null,
      warmup_done_at: null, released_at: AT,
    },
    acquire_failure: failure,
    release_failed: false,
  };
}

/** 抛出物的整份形态，用来与期望整份相比：可比形态（类名、name、整句、自有可枚举属性与 cause）并上挂在它上面的 step 级归类（归类挂在
 *  不可枚举的 symbol 键上、不在可比形态里，单独读出）。 */
const withClassification = (e: unknown) => ({ ...errorShape(e), classification: readClassification(e) });
/** 带 step 级归类、消息与归类同一句的执行异常的整份形态（接缝自己构造的异常都是这个形态）。 */
function classified(errorType: string, message: string) {
  return { ...plainError(message), classification: { errorType, message } };
}

type Target = { device: "android" | "ios"; uiKind: "web" | "app" };

interface HarnessOptions {
  target?: Target;
  acquireTimeoutS?: number;
  headPresence?: "present" | "missing" | "forbidden";
  /** 给出即模拟应用桶在别的区域：存在性检查经重定向解析出这个区域（缺省同区域 us-west-2、未经重定向）。 */
  bucketRegion?: string;
  /** 换掉安装包存储的存在性检查与预签名（调用仍记进调用序列）：可挂住不返回，或换成真实的 s3AppObjectStore。 */
  appHead?: AppObjectStore["head"];
  appPresign?: AppObjectStore["presign"];
  connectOutcomes?: Array<"connected" | "replace_device" | ConnectOutcome>;
  conclusion?: Partial<ProbeConclusion>;
  appStates?: number[];
  status?: string | null;
  artifactRoot?: string | undefined;
  waitRunning?: (signal: AbortSignal) => Promise<void>;
  /** 会话块的 waitRunning 给出的执行前失败（缺省为到达 RUNNING）。 */
  waitRunningFailure?: ScopeTermination;
  /** 换成真实实现的会话块与终结块（缺省为记录调用序列的假部件）。 */
  sessionParts?: (e: DevicePartsEnv) => Pick<DeviceParts, "sessions" | "finalizer">;
  /** newSession 发出时调用（测试在这里推进时钟，模拟建连期间预算用尽）。 */
  beforeConnect?: () => void;
  automationName?: string;
  env?: NodeJS.ProcessEnv;
  scopeId?: string;
  /** 能力探测执行时调用（可抛出、可挂起到预算信号中止）。 */
  probeRun?: (signal: AbortSignal) => Promise<void>;
  /** 会话预热执行时调用，返回值即预热的结论（测试在这里推进时钟，模拟预热期间预算用尽）。 */
  warmupRun?: () => Promise<ScopeTermination | null>;
  /** 获取期经执行实例发出的 activateApp 与启动采样抛出的异常。 */
  launchError?: Error;
  /** activateApp 在途时调用（可挂起，模拟启动命令在途时进入终结或预算到期）。 */
  onActivate?: () => Promise<void>;
  sampleError?: Error;
  /** 假终结块在调用 deleteSession 钩子之前等它落定（模拟正常释放进行到一半）。 */
  finalizeGate?: Promise<void>;
  /** Appium 会话的 deleteSession 与上传器的 toReportRef 的替身（可挂住）。 */
  deleteSession?: () => Promise<void>;
  toReportRef?: (p: string) => Promise<string>;
}

function makeJob(target: Target, acquireTimeoutS: number, scopeId: string = SCOPE_ID): Omit<Job, "scenarios"> {
  return {
    schemaVersion: 2,
    scope: { id: scopeId, name: "Checkout" },
    engine: "midscene",
    assertionVotes: 1,
    timeoutS: 1500,
    target: target.uiKind === "app"
      ? { ...target, app: { alias: "shop", bucket: "gherkai-apps", key: "apps/9f2c/shop.apk", sha256: "9f2c", appId: "com.example.shop" } }
      : { ...target },
    deviceRequest: {
      provider: "aws-device-farm", osVersion: "14", billingMethod: "METERED",
      projectArn: "arn:aws:devicefarm:us-west-2:123456789012:project:p", acquireTimeoutS,
    },
  };
}

function harness(opts: HarnessOptions = {}) {
  const target: Target = opts.target ?? { device: "android", uiKind: "web" };
  const calls: string[] = [];
  const emitted: Record<string, unknown>[] = [];
  const logs: string[] = [];
  const clock = { t: 1_000_000 };
  let status: string | null = opts.status ?? "RUNNING";
  let createSeq = 0;
  const connectQueue = [...(opts.connectOutcomes ?? ["connected"])];
  const appStates = [...(opts.appStates ?? [])];
  const processListeners = new Map<string, (r: unknown) => void>();
  const finalizations: { mode: string; hooks: FinalizeHooks }[] = [];
  let finalizeResult = { releaseFailed: false, sessionEventLost: false };
  let guardOutcome: WindowOutcome | null = null;
  const guardDriver = { guarded: true } as unknown as Browser;
  const execDriver = {
    activateApp: async (id: string) => {
      calls.push(`exec.activateApp:${id}`);
      if (opts.onActivate) await opts.onActivate();
      if (opts.launchError) throw opts.launchError;
    },
    terminateApp: async (id: string) => { calls.push(`exec.terminateApp:${id}`); },
    queryAppState: async () => {
      if (opts.sampleError) throw opts.sampleError;
      return appStates.shift() ?? APP_STATE.FOREGROUND;
    },
  } as unknown as Browser;
  const appiumSession = {
    exec: execDriver,
    automationName: opts.automationName ?? "UiAutomator2",
    // 与 Device Farm 设备描述的 "14.0" 故意不同：句柄上下文的系统版本只认会话回报的值。
    platformVersion: "14" as string | null,
    context: "NATIVE_APP",
    switchFails: false,
    screenshotFails: false,
    pageSourceText: "<hierarchy><node text=\"ok\"/></hierarchy>",
    pageSourceFails: false,
    // 读地址与读控件树的耗时：按 harness 的时钟推进。真实实现到截止线由中止信号切断请求、调用随之抛出，这里以推进时钟后
    // 抛出（pageSourceFails / addressFails）模拟。
    pageSourceDelayMs: 0,
    addressDelayMs: 0,
    addressFails: false,
    address: { url: "https://shop.example/cart" } as AddressAttempt,
    async currentContext() { calls.push("appium.currentContext"); return this.context; },
    async switchToNative() {
      calls.push("appium.switchToNative");
      if (this.switchFails) throw new Error("UND_ERR_CLOSED");
      this.context = "NATIVE_APP";
    },
    async probeScreenshot() { calls.push("appium.probeScreenshot"); if (this.screenshotFails) throw new Error("timeout"); },
    async pageSource(signal: AbortSignal) {
      calls.push("appium.pageSource");
      if (signal.aborted) throw new Error("aborted");
      clock.t += this.pageSourceDelayMs;
      if (this.pageSourceFails) throw new Error("socket hang up");
      return this.pageSourceText;
    },
    async readWebAddress() {
      calls.push("appium.readWebAddress");
      clock.t += this.addressDelayMs;
      if (this.addressFails) throw new Error("socket hang up");
      return this.address;
    },
    async withWebContext<T>(driver: Browser, fn: () => Promise<T> | T) {
      calls.push(`appium.withWebContext:${driver === guardDriver}`);
      return fn();
    },
    async openUrl(driver: Browser, address: string) { calls.push(`appium.openUrl:${driver === guardDriver}:${address}`); },
    async deleteSession() { calls.push("appium.deleteSession"); if (opts.deleteSession) await opts.deleteSession(); },
  };
  const adapter: DriverAdapter & { deepLinkError: Error | null; controlsItems: number | null } = {
    deepLinkError: null,
    controlsItems: null,
    async deepLink(driver, address, appId) {
      calls.push(`adapter.deepLink:${driver === guardDriver}:${address}:${appId}`);
      if (this.deepLinkError) throw this.deepLinkError;
    },
    extractControls(source) {
      calls.push("adapter.extractControls");
      if (this.controlsItems !== null) {
        const items = Array.from({ length: this.controlsItems }, (_, i) => ({ type: "node", id: `n${i}`, text: null, a11y_id: null }));
        return { items, total: this.controlsItems, truncated: false };
      }
      return { items: [{ type: "node", id: null, text: source.startsWith("<") ? "ok" : "?", a11y_id: null }], total: 1, truncated: false };
    },
  };
  const guard: CommandGuard & { opened: number; closed: number; shut: number; act: AbortController | null } = {
    driver: guardDriver, opened: 0, closed: 0, shut: 0, act: null,
    openWindow(act) { this.opened++; this.act = act; calls.push("guard.openWindow"); },
    closeWindow() { this.closed++; calls.push("guard.closeWindow"); const o = guardOutcome; guardOutcome = null; return o; },
    shutdown() { this.shut++; calls.push("guard.shutdown"); },
  };
  const conclusion: ProbeConclusion = {
    webContext: target.uiKind === "app" ? null : "available",
    webContextCandidates: target.uiKind === "app" ? null : 1,
    inputContext: null, scale: 1, scaleSource: "fixed", appiumVersion: "2.11.5",
    ...opts.conclusion,
  };
  let env: DevicePartsEnv | null = null;
  const created: { arn: string; name: string }[] = [];
  const statusQueries: { probe: (() => Promise<string | null>) | null; warmup: (() => Promise<string | null>) | null } = {
    probe: null, warmup: null,
  };
  const agentArgs: { inputContext: "web" | "native" | null; scale: number }[] = [];
  const parts = (e: DevicePartsEnv): DeviceParts => {
    env = e;
    const fakeParts: DeviceParts = {
      sessions: {
        async resolve(_budget) {
          calls.push("sessions.resolve");
          return { ok: true, value: { deviceArn: "arn:aws:devicefarm:us-west-2::device:PIXEL", model: "Pixel 8", osVersion: "14.0" } };
        },
        async create(choice, _budget) {
          createSeq++;
          const arn = createSeq === 1 ? ARN1 : ARN2;
          const name = `gherkai:run-1:abcd:${createSeq}:features%2Fshop`;
          calls.push(`sessions.create:${choice.deviceArn}`);
          const device = { platform: target.device, model: choice.model, osVersion: choice.osVersion, unit: null };
          await e.events.opened({ sessionId: arn, name, origin: "created", device });
          created.push({ arn, name });
          return { ok: true, value: { arn, name, createRequestedAt: clock.t, device } };
        },
        async waitRunning(session, budget) {
          calls.push(`sessions.waitRunning:${session.arn}`);
          if (opts.waitRunning) await opts.waitRunning(budget.signal);
          if (opts.waitRunningFailure) return { ok: false, termination: opts.waitRunningFailure };
          return { ok: true, value: { endpoint: ENDPOINT, unit: "arn:aws:devicefarm:us-west-2::deviceinstance:U1" } };
        },
        async status(arn) { calls.push(`sessions.status:${arn}`); return status; },
        async retire(arn) { calls.push(`sessions.retire:${arn}`); },
      },
      finalizer: {
        async finalize(mode, hooks) {
          calls.push(`finalizer.finalize:${mode}`);
          finalizations.push({ mode, hooks });
          if (opts.finalizeGate) await opts.finalizeGate;
          if (hooks.deleteAppiumSession) await hooks.deleteAppiumSession();
          for (const c of created) {
            await e.events.closed({ sessionId: c.arn, name: c.name, release: "confirmed", observedS: 12.5 });
          }
          return finalizeResult;
        },
      },
      appium: {
        async connect(req, _budget) {
          calls.push(`appium.connect:${req.uiKind}:${req.appUrl === null ? "-" : "presigned"}`);
          opts.beforeConnect?.();
          assert.equal(req.endpoint, ENDPOINT);
          const next = connectQueue.shift() ?? "connected";
          if (next === "connected") return { kind: "connected", session: appiumSession as unknown as AppiumSession };
          if (next === "replace_device") return { kind: "replace_device", reason: "INSTALL_FAILED_USER_RESTRICTED" };
          return next;
        },
      },
      probe: {
        async run(_s, t, budget, sessionStatus) {
          calls.push(`probe.run:${t.uiKind}`);
          statusQueries.probe = sessionStatus;
          if (opts.probeRun) await opts.probeRun(budget.signal);
          return { ok: true, value: conclusion };
        },
      },
      adapters: { select(name) { calls.push(`adapters.select:${name}`); return name === "UiAutomator2" || name === "XCUITest" ? adapter : null; } },
      guards: { create(args) { calls.push(`guards.create:${args.exec === execDriver}`); return guard; } },
      agents: {
        create(args) {
          calls.push(`agents.create:${args.driver === guardDriver}:${args.opts.replanningCycleLimit}`);
          agentArgs.push({ inputContext: args.inputContext, scale: args.scale });
          return { fakeAgent: true } as never;
        },
      },
      warmup: {
        async run(args) {
          calls.push(`warmup.run:${args.route}`);
          statusQueries.warmup = args.sessionStatus;
          return opts.warmupRun ? opts.warmupRun() : null;
        },
      },
      appStore: {
        async head(loc, abortSignal) {
          calls.push(`appStore.head:${loc.key}`);
          if (opts.appHead) return opts.appHead(loc, abortSignal);
          return { presence: opts.headPresence ?? "present", region: opts.bucketRegion ?? "us-west-2", redirected: opts.bucketRegion !== undefined };
        },
        async presign(loc, expiresS, region) {
          calls.push(`appStore.presign:${expiresS}:${region}`);
          if (opts.appPresign) return opts.appPresign(loc, expiresS, region);
          return `https://s3.example/${loc.key}?X-Amz-Signature=abc`;
        },
      },
    };
    return opts.sessionParts ? { ...fakeParts, ...opts.sessionParts(e) } : fakeParts;
  };
  const processEvents: ProcessEvents = {
    on(event, listener) { processListeners.set(event, listener); },
    off(event) { processListeners.delete(event); },
  };
  let finalizationRequests = 0;
  const reportRefCalls: string[] = [];
  const enqueueCalls: string[][] = [];
  const artifactRoot = "artifactRoot" in opts ? opts.artifactRoot : fs.mkdtempSync(path.join(os.tmpdir(), "device-surface-"));
  const deps: SurfaceDeps = {
    job: makeJob(target, opts.acquireTimeoutS ?? 600, opts.scopeId),
    emit: async (event) => { emitted.push(event); },
    log: (line) => { logs.push(line); },
    agentOpts: { generateReport: false, persistExecutionDump: false } as never,
    uploader: {
      refFor: (p: string) => `s3://bucket/${path.basename(p)}`,
      toReportRef: async (p: string) => {
        reportRefCalls.push(p);
        return opts.toReportRef ? opts.toReportRef(p) : `s3://bucket/${path.basename(p)}`;
      },
      enqueue: (paths: string[]) => { enqueueCalls.push([...paths]); },
    } as never,
    artifactRoot,
    requestFinalization: () => { finalizationRequests++; },
  };
  const surface = createDeviceSurface(deps, {
    parts, now: () => clock.t, env: opts.env ?? {}, processEvents, appTiming: { sleep: async () => {} },
  });
  opened.push(surface);
  const deviceDir = artifactRoot === undefined ? undefined : path.join(artifactRoot, "device", SCOPE_DIRS[opts.scopeId ?? SCOPE_ID]);
  return {
    surface, calls, emitted, logs, clock, guard, adapter, appiumSession, finalizations, reportRefCalls, enqueueCalls, artifactRoot, deviceDir,
    processListeners, guardDriver, execDriver, statusQueries, agentArgs,
    get env() { return env!; },
    get finalizationRequests() { return finalizationRequests; },
    setStatus(s: string | null) { status = s; },
    setGuardOutcome(o: WindowOutcome | null) { guardOutcome = o; },
    setFinalizeResult(r: { releaseFailed: boolean; sessionEventLost: boolean }) { finalizeResult = r; },
  };
}

async function ready(h: ReturnType<typeof harness>): Promise<void> {
  const r = await h.surface.acquire();
  assert.equal(r.ready, true, JSON.stringify(r));
}

/** 假终结块收到的整份记录：每次终结的模式与钩子。钩子是函数时记成 "function"：函数本身写不成字面量，它有没有被调用看调用序列里的
 *  appium.deleteSession。 */
function finalizationsSeen(h: ReturnType<typeof harness>) {
  return h.finalizations.map(({ mode, hooks }) => ({
    mode, hooks: Object.fromEntries(Object.entries(hooks).map(([k, v]) => [k, typeof v === "function" ? "function" : v])),
  }));
}

function webdriverSelected(fn: (ctx: WebdriverCtx, groups: Record<string, string>) => void | Promise<void>,
                           requires: readonly "web_context"[] = []): SelectedHandler {
  return { kind: "webdriver", fn, requires };
}

/** p 在 ms 毫秒（真实时间）内落定，否则以 what 为消息拒绝：用来把「挂住」变成可断言的失败，而不是让用例一直等下去。 */
function within<T>(p: Promise<T>, ms: number, what: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${what}：${ms} 毫秒内没有落定`)), ms);
    p.then((v) => { clearTimeout(timer); resolve(v); }, (e) => { clearTimeout(timer); reject(e); });
  });
}

/** 一个让出事件循环若干轮的等待：让已发起的异步调用走到它的下一个等待点。 */
async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
}

/** 带 code 的连接层错误：桌面路径的瞬时网络判定会把它归 network_error。 */
function connectionReset(): Error {
  return Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET" });
}

// ---- 获取期的编排 ----

test("网页目标的获取次序：解析、Create、等到 RUNNING、newSession、探测、适配器、守卫、Agent；sessionId 是会话 ARN", async () => {
  const h = harness();
  const r = await h.surface.acquire();
  // 返回值整份比对：Agent 是假部件工厂交回的对象
  assert.deepEqual(r, { ready: true, agent: { fakeAgent: true }, sessionId: ARN1 });
  assert.equal(h.surface.sessionId(), ARN1);
  assert.deepEqual(h.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appium.connect:web:-", "probe.run:web", "adapters.select:UiAutomator2", "guards.create:true",
    `agents.create:true:${DEVICE_REPLANNING_CYCLE_LIMIT}`,
  ]);
});

// 假会话块经会话事件出口发出的 session_opened 与假终结块发出的 session_closed（取值都是假部件给定的）
const OPENED_ARN1 = {
  type: "session_opened", scopeId: "features/shop.feature::Checkout", sessionId: ARN1,
  name: "gherkai:run-1:abcd:1:features%2Fshop", origin: "created",
  device: { platform: "android", model: "Pixel 8", osVersion: "14.0", unit: null },
};
const CLOSED_ARN1 = {
  type: "session_closed", scopeId: "features/shop.feature::Checkout", sessionId: ARN1,
  name: "gherkai:run-1:abcd:1:features%2Fshop", release: "confirmed", observedS: 12.5,
};

test("scope_started 之前接缝只经会话事件出口发出 session_opened，自己不发任何其它事件", async () => {
  const h = harness();
  await ready(h);
  assert.equal(await h.surface.warmup("https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=T"), null);
  assert.deepEqual(h.emitted, [OPENED_ARN1]);
});

test("应用目标：存在性检查先于 Create，预签名在 newSession 之前，建好后经执行实例显式启动并采样", async () => {
  const h = harness({ target: { device: "android", uiKind: "app" } });
  await ready(h);
  // 调用序列整份比对：存在性检查在解析之前，预签名在等到 RUNNING 之后、newSession 之前，启动在 newSession 之后、探测之前；
  // 同区域时预签名按存在性检查给出的区域签
  assert.deepEqual(h.calls, APP_ACQUIRE_CALLS);
  // 同区域不记区域提示：日志只有就绪的一行
  assert.deepEqual(h.logs,
    ["worker: 设备已就绪：android Pixel 8 14.0；自动化驱动 UiAutomator2；网页上下文 不适用（应用目标）；坐标比例 1（固定值）；Appium 2.11.5"]);
});

test("应用目标：应用桶在别的区域时按存在性检查解析出的区域预签名，并恰记一行区域不同的提示（ADR 0051 决策 9）", async () => {
  const h = harness({ target: { device: "android", uiKind: "app" }, bucketRegion: "eu-west-1" });
  await ready(h);
  assert.deepEqual(h.calls, [
    "appStore.head:apps/9f2c/shop.apk", "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appStore.presign:3600:eu-west-1", "appium.connect:app:presigned", "exec.activateApp:com.example.shop",
    "probe.run:app", "adapters.select:UiAutomator2", "guards.create:true", "agents.create:true:12",
  ]);
  assert.deepEqual(h.logs, [
    "worker: 应用桶 gherkai-apps 在 eu-west-1，与运行区域不同；安装包地址按桶所在区域签发",
    "worker: 设备已就绪：android Pixel 8 14.0；自动化驱动 UiAutomator2；网页上下文 不适用（应用目标）；坐标比例 1（固定值）；Appium 2.11.5",
  ]);
});

for (const [presence, message] of [
  ["missing", "安装包已不在存储桶里，请重新提交"],
  ["forbidden", "没有读取安装包的权限，存储桶拒绝了读取请求：使用云端后端时，读取安装包的是部署建立的 worker 任务角色，请部署方确认它能读取"
    + "产物桶里的这个安装包；使用本机后端时请确认当前凭证以及应用桶的访问策略和加密密钥允许读取这个安装包。核对后重新提交"],
] as const) {
  test(`安装包 HeadObject 为 ${presence} 时记 precheck_failed，Device Farm 零调用、不发任何事件`, async () => {
    const h = harness({ target: { device: "ios", uiKind: "app" }, headPresence: presence });
    const r = await h.surface.acquire();
    assert.deepEqual(r, { ready: false, termination: { errorType: "precheck_failed", message } });
    assert.deepEqual(h.calls, ["appStore.head:apps/9f2c/shop.apk"]);
    assert.deepEqual(h.emitted, []);
    assert.equal(h.surface.sessionId(), null);
  });
}

// ---- 安装包准备的上界（ADR 0051 决策 2「安装包准备的上界」、决策 9）----

/** 凭据提供者永不返回的真实 S3 客户端（ADR 0051 实测依据「凭据等待与中止信号」的构造）：SDK 在发出请求之前一直等凭据，传给
 *  HeadObject 的截止信号对这一段不起作用，预签名同样一直不返回。网络层只作防线：凭据没有给出就不应发出请求。 */
function credentialsHangingStore(): AppObjectStore {
  return s3AppObjectStore({
    client: new S3Client({
      region: "us-west-2", maxAttempts: 1, credentials: () => new Promise(() => {}),
      requestHandler: { handle: async () => { throw new Error("凭据没有给出，不应发出请求"); } } as never,
    }),
  });
}

/** 不看信号、由用例决定何时给出结果（或一直不给）的挂起调用。 */
function pending<T>(): { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void } {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const APP_PREPARE_TIMEOUT: ScopeTermination = { errorType: "acquire_timeout", message: APP_PREPARE_TIMEOUT_TEXT };
const HANGING_VARIANTS = ["不看信号的挂起调用", "凭据提供者永不返回的真实 S3 客户端"] as const;
const APP_TARGET_ANDROID = { device: "android", ui_kind: "app", app_id: "com.example.shop" };
const APP_TARGET_IOS = { device: "ios", ui_kind: "app", app_id: "com.example.shop" };
// 换成真实会话块的用例发出的会话事件：会话名按本次运行编号与 scope id 编码，设备取自假 API 列出的设备，确认时刻与 Create 同在
// 时钟起点（observedS 为 0）
const REAL_SESSION_NAME = "gherkai:run-1:9ebc89216c61a5ae:1:features%2Fshop.feature%3A%3ACheckout";
const REAL_SESSION_DEVICE = { platform: "android", model: "Pixel 8", osVersion: "14.0", unit: null };
const REAL_OPENED = {
  type: "session_opened", scopeId: SCOPE_ID, sessionId: ARN1, name: REAL_SESSION_NAME, origin: "created", device: REAL_SESSION_DEVICE,
};
const REAL_CLOSED = { type: "session_closed", scopeId: SCOPE_ID, sessionId: ARN1, name: REAL_SESSION_NAME, release: "confirmed", observedS: 0 };

for (const variant of HANGING_VARIANTS) {
  test(`存在性检查挂住（${variant}）：预算到期即停止等待，归 acquire_timeout 并点明在准备安装包；Device Farm 零调用、不发事件`, async () => {
    const real = credentialsHangingStore();
    const h = harness({
      target: { device: "android", uiKind: "app" }, acquireTimeoutS: 0.05,
      appHead: variant === "不看信号的挂起调用" ? () => pending<AppObjectHead>().promise : real.head,
    });
    const r = await within(h.surface.acquire(), 2_000, `${variant} 时的获取`);
    assert.deepEqual(r, { ready: false, termination: APP_PREPARE_TIMEOUT });
    assert.deepEqual(h.calls, ["appStore.head:apps/9f2c/shop.apk"]);
    assert.deepEqual(h.emitted, []);
    assert.equal(h.surface.sessionId(), null);
    await h.surface.release("normal");
    assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)),
      sessionFileText(acquireFailedDoc(APP_TARGET_ANDROID, { error_type: "acquire_timeout", message: APP_PREPARE_TIMEOUT_TEXT })));
  });
}

test("存在性检查停止等待之后迟到的结果一律丢弃：晚到的 404 不改判为 precheck_failed、不发 Create，晚到的拒绝不成为未处理的拒绝", async () => {
  const unhandled: unknown[] = [];
  const onUnhandled = (reason: unknown): void => { unhandled.push(reason); };
  process.on("unhandledRejection", onUnhandled);
  try {
    for (const late of ["missing", "rejected"] as const) {
      const head = pending<AppObjectHead>();
      const h = harness({ target: { device: "ios", uiKind: "app" }, acquireTimeoutS: 0.05, appHead: () => head.promise });
      assert.deepEqual(await within(h.surface.acquire(), 2_000, late), { ready: false, termination: APP_PREPARE_TIMEOUT }, late);
      if (late === "missing") head.resolve({ presence: "missing", region: "us-west-2", redirected: false });
      else head.reject(new Error("socket hang up"));
      await settle();
      assert.deepEqual(h.calls, ["appStore.head:apps/9f2c/shop.apk"], late);
      await h.surface.release("normal");
      assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)),
        sessionFileText(acquireFailedDoc(APP_TARGET_IOS, { error_type: "acquire_timeout", message: APP_PREPARE_TIMEOUT_TEXT })), late);
    }
    await settle();
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
  assert.deepEqual(unhandled, []);
});

for (const variant of HANGING_VARIANTS) {
  test(`预签名挂住（${variant}）：预算到期即停止等待、归 acquire_timeout，晚到的地址不交给 newSession；已建立的会话经失败收尾停止并确认`, async () => {
    // 会话块与终结块是真实实现（Device Farm 是假的 API）：核对预签名阶段到期之后，已建立的会话由既有的释放路径发 Stop 并确认。
    const farm: string[] = [];
    let stopRequested = false;
    const api: DeviceFarmApi = {
      async listDevices() {
        farm.push("listDevices");
        return { devices: [{
          arn: "arn:aws:devicefarm:us-west-2::device:PIXEL", os: "14.0", platform: "ANDROID", formFactor: "PHONE",
          remoteAccessEnabled: true, fleetType: "PUBLIC", availability: "HIGHLY_AVAILABLE", model: "Pixel 8",
        }] };
      },
      async createRemoteAccessSession(input) { farm.push("create"); return { arn: ARN1, name: input.name, status: "PENDING" }; },
      async getRemoteAccessSession(arn) {
        farm.push(`get:${arn}`);
        return { arn, status: stopRequested ? "STOPPING" : "RUNNING", endpoints: { remoteDriverEndpoint: ENDPOINT } };
      },
      async stopRemoteAccessSession(arn) { farm.push(`stop:${arn}`); stopRequested = true; return { arn, status: "STOPPING" }; },
      async listRemoteAccessSessions() { farm.push("listSessions"); return { remoteAccessSessions: [] }; },
    };
    const presign = pending<string>();
    const real = credentialsHangingStore();
    const h = harness({
      target: { device: "android", uiKind: "app" }, acquireTimeoutS: 0.2,
      appPresign: variant === "不看信号的挂起调用" ? () => presign.promise : real.presign,
      sessionParts: (e) => {
        const sessions = createDeviceFarmSessions(e, { api, runId: "run-1" });
        return { sessions, finalizer: createDeviceFinalizer(sessions) };
      },
    });
    const r = await within(h.surface.acquire(), 2_000, `${variant} 时的获取`);
    assert.deepEqual(r, { ready: false, termination: APP_PREPARE_TIMEOUT });
    // 会话块与终结块是真实实现，不记进调用序列：这里只有安装包存储的两次调用
    const calls = ["appStore.head:apps/9f2c/shop.apk", "appStore.presign:3600:us-west-2"];
    assert.deepEqual(h.calls, calls);
    assert.deepEqual(farm, ["listDevices", "create", `get:${ARN1}`]);
    assert.equal(h.surface.sessionId(), ARN1);
    presign.resolve("https://s3.example/late?X-Amz-Signature=late");
    await settle();
    assert.deepEqual(h.calls, calls, "晚到的地址不交给 newSession");
    const out = await within(h.surface.release("normal"), 2_000, `${variant} 时的正常释放`);
    assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] });
    // 释放先 Get 一次（仍为 RUNNING）、再发 Stop，Stop 回报 STOPPING 即确认
    assert.deepEqual(farm, ["listDevices", "create", `get:${ARN1}`, `get:${ARN1}`, `stop:${ARN1}`]);
    assert.deepEqual(h.emitted, [REAL_OPENED, REAL_CLOSED]);
    assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText({
      target: APP_TARGET_ANDROID, session: { arn: ARN1, name: REAL_SESSION_NAME, device: REAL_SESSION_DEVICE },
      replaced_sessions: [], automation_name: null, probe: null,
      timings: {
        acquire_started_at: AT, session_created_at: AT, session_running_at: AT, appium_connected_at: null, probe_done_at: null, ready_at: null,
        warmup_done_at: null, released_at: AT,
      },
      acquire_failure: { error_type: "acquire_timeout", message: APP_PREPARE_TIMEOUT_TEXT },
      release_failed: false,
    }));
  });
}

test("安装包准备期间进入终结：停止等待，结论记被停止信号中断（不记 acquire_timeout），之后不再推进", async () => {
  for (const stage of ["head", "presign"] as const) {
    let entered!: () => void;
    const inStage = new Promise<void>((resolve) => { entered = resolve; });
    const hang = <T,>(): Promise<T> => { entered(); return pending<T>().promise; };
    const h = harness({
      target: { device: "android", uiKind: "app" },
      ...(stage === "head" ? { appHead: () => hang<AppObjectHead>() } : { appPresign: () => hang<string>() }),
    });
    const acquiring = h.surface.acquire();
    await inStage;
    const releasing = h.surface.release("interrupt");
    const r = await within(acquiring, 2_000, stage);
    await releasing;
    assert.deepEqual(r, { ready: false, termination: INTERRUPTED }, stage);
    // 停在挂住的那一次调用上：存在性检查挂住时 Device Farm 零调用，两种都不建连；之后只有中断模式的终结
    assert.deepEqual(h.calls, stage === "head"
      ? ["appStore.head:apps/9f2c/shop.apk", "finalizer.finalize:interrupt"]
      : [
        "appStore.head:apps/9f2c/shop.apk", "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL",
        `sessions.waitRunning:${ARN1}`, "appStore.presign:3600:us-west-2", "finalizer.finalize:interrupt",
      ], stage);
  }
});

test("获取预算到期：在途的等待被预算信号中止，归 acquire_timeout 并用原文消息", async () => {
  const h = harness({
    acquireTimeoutS: 0.05,
    waitRunning: (signal) => new Promise((_resolve, reject) => {
      signal.addEventListener("abort", () => { h.clock.t += 60_000; reject(new Error("aborted")); }, { once: true });
    }),
  });
  const r = await h.surface.acquire();
  assert.deepEqual(r, { ready: false, termination: { errorType: "acquire_timeout", message: ACQUIRE_TIMEOUT_TEXT } });
  assert.equal(h.surface.sessionId(), ARN1);  // 已建的会话照常由释放收尾
});

test("会话丢失与预算到期同时成立：会话丢失优先——部件给出或异常已归类的 session_lost 不被改写成 acquire_timeout", async () => {
  // 等到 RUNNING 期间预算用尽，会话块给出的是准备阶段的 session_lost：保持 session_lost（ADR 0051 决策 2）
  const lostRef: { h?: ReturnType<typeof harness> } = {};
  const lost = harness({
    waitRunning: async () => { lostRef.h!.clock.t += 601_000; },
    waitRunningFailure: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_MESSAGE },
  });
  lostRef.h = lost;
  assert.deepEqual(await lost.surface.acquire(),
    { ready: false, termination: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT } });
  // 能力探测抛出的异常已带会话丢失归类、此时预算也已用尽：仍记 session_lost
  const ref: { h?: ReturnType<typeof harness> } = {};
  const classified = harness({
    probeRun: async () => {
      ref.h!.clock.t += 601_000;
      throw attachClassification(new Error("x"), { errorType: "session_lost", message: SESSION_LOST_MESSAGE });
    },
  });
  ref.h = classified;
  assert.deepEqual(await classified.surface.acquire(),
    { ready: false, termination: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT } });
});

test("预算到期后部件给出的非判据型失败也归 acquire_timeout，precheck_failed 保持原归因", async () => {
  const clockRef: { h?: ReturnType<typeof harness> } = {};
  const h = harness({
    connectOutcomes: [{ kind: "terminated", termination: { errorType: "engine_error", message: "newSession 失败" } }],
    beforeConnect: () => { clockRef.h!.clock.t += 601_000; },  // newSession 期间预算用尽
  });
  clockRef.h = h;
  const r = await h.surface.acquire();
  assert.deepEqual(r, { ready: false, termination: { errorType: "acquire_timeout", message: ACQUIRE_TIMEOUT_TEXT } });

  const h2 = harness({ target: { device: "android", uiKind: "app" }, headPresence: "missing" });
  const p2 = h2.surface.acquire();
  h2.clock.t += 601_000;
  assert.deepEqual(await p2, { ready: false, termination: { errorType: "precheck_failed", message: "安装包已不在存储桶里，请重新提交" } });
});

test("进入终结后获取停下：等到 RUNNING 期间中断，之后不再建连、不建守卫", async () => {
  let entered!: () => void;
  const inWait = new Promise<void>((resolve) => { entered = resolve; });
  // 部件没有先看已中止的信号、照常返回成功：接缝自己也要停下。
  const h = harness({
    waitRunning: (signal) => { entered(); return new Promise((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })); },
  });
  const acquiring = h.surface.acquire();
  await inWait;
  const releasing = h.surface.release("interrupt");
  const r = await acquiring;
  await releasing;
  // 结论只进日志：写明被停止信号中断，不借预算到期那句（中止信号会让预算的 expired() 为真）
  assert.deepEqual(r, { ready: false, termination: INTERRUPTED });
  // 等到 RUNNING 之后不建连、不建守卫，只有中断模式的终结
  assert.deepEqual(h.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`, "finalizer.finalize:interrupt",
  ]);
});

test("进入终结后获取停下：部件因中止信号把等到 RUNNING 的失败报成会话丢失，结论仍记被停止信号中断（返回值路径与抛出路径同一次序）", async () => {
  let entered!: () => void;
  const inWait = new Promise<void>((resolve) => { entered = resolve; });
  const h = harness({
    waitRunning: (signal) => { entered(); return new Promise((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })); },
    waitRunningFailure: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_MESSAGE },
  });
  const acquiring = h.surface.acquire();
  await inWait;
  const releasing = h.surface.release("interrupt");
  const r = await acquiring;
  await releasing;
  assert.deepEqual(r, { ready: false, termination: INTERRUPTED });
});

test("进入终结后获取停下：探测在终结开始时成功返回，之后不建守卫与 Agent、不注入导航", async () => {
  let entered!: () => void;
  const inProbe = new Promise<void>((resolve) => { entered = resolve; });
  const h = harness({
    probeRun: (signal) => { entered(); return new Promise((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })); },
  });
  const acquiring = h.surface.acquire();
  await inProbe;
  const releasing = h.surface.release("interrupt");
  const r = await acquiring;
  await releasing;
  assert.deepEqual(r, { ready: false, termination: INTERRUPTED });
  // 探测之后不选适配器、不建守卫与 Agent，直接是中断模式的终结
  assert.deepEqual(h.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appium.connect:web:-", "probe.run:web", "finalizer.finalize:interrupt",
  ]);
  const next = harness();
  await ready(next);  // 导航注入留下时这里会抛出
});

test("设备单元拒装驱动辅助包：剩余预算足够时停掉被替换的会话、换一台重建一次", async () => {
  const h = harness({ connectOutcomes: ["replace_device", "connected"] });
  await ready(h);
  assert.deepEqual(h.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appium.connect:web:-", `sessions.retire:${ARN1}`, "sessions.resolve",
    "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN2}`, "appium.connect:web:-",
    "probe.run:web", "adapters.select:UiAutomator2", "guards.create:true", "agents.create:true:12",
  ]);
  assert.equal(h.surface.sessionId(), ARN2);
  assert.deepEqual(h.emitted, [
    OPENED_ARN1,
    { ...OPENED_ARN1, sessionId: ARN2, name: "gherkai:run-1:abcd:2:features%2Fshop" },
  ]);
  const out = await h.surface.release("normal");
  assert.deepStrictEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] });
  // 换台记一行（带拒装原因），就绪记一行；诊断文件里执行所用的是新建的会话，被替换的会话连同会话名与拒装原因记在 replaced_sessions
  assert.deepStrictEqual(h.logs, [
    "worker: 设备拒绝安装驱动辅助程序，换一台设备重新建立会话：INSTALL_FAILED_USER_RESTRICTED", READY_WEB_LOG,
  ]);
  assert.strictEqual(readText(path.join(h.deviceDir!, "device-session.json")), sessionFileText({
    ...READY_WEB_DOC,
    session: { ...READY_WEB_DOC.session, arn: ARN2, name: "gherkai:run-1:abcd:2:features%2Fshop" },
    replaced_sessions: [{ arn: ARN1, name: "gherkai:run-1:abcd:1:features%2Fshop", reason: "INSTALL_FAILED_USER_RESTRICTED" }],
  }));
});

test("换过一次仍拒装，或剩余预算不足 150 秒，记 precheck_failed、不再换台", async () => {
  const again = harness({ connectOutcomes: ["replace_device", "replace_device"] });
  assert.deepEqual(await again.surface.acquire(), {
    ready: false,
    termination: { errorType: "precheck_failed", message: "设备拒绝安装执行测试所需的驱动辅助程序，换了一台设备后仍被拒绝；请换一个机型后重试" },
  });
  // 换台恰一次：两次 Create，第二次拒装之后不再停会话、不再换
  assert.deepEqual(again.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appium.connect:web:-", `sessions.retire:${ARN1}`, "sessions.resolve",
    "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN2}`, "appium.connect:web:-",
  ]);

  const short = harness({ connectOutcomes: ["replace_device"], acquireTimeoutS: (REPLACE_DEVICE_MIN_REMAINING_MS - 1000) / 1000 });
  assert.deepEqual(await short.surface.acquire(), {
    ready: false,
    termination: {
      errorType: "precheck_failed",
      message: "设备拒绝安装执行测试所需的驱动辅助程序，剩余的等待时间不够再换一台设备；请调大获取设备的等待时间后重试，或换一个机型",
    },
  });
  // 剩余预算不足：不停被拒的会话、不换台
  assert.deepEqual(short.calls, [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`, "appium.connect:web:-",
  ]);
});

test("启动即自退记 precheck_failed；Appium 会话已建成，正常收尾先 deleteSession 再释放", async () => {
  const h = harness({ target: { device: "android", uiKind: "app" }, appStates: [APP_STATE.FOREGROUND, APP_STATE.NOT_RUNNING] });
  assert.deepEqual(await h.surface.acquire(), {
    ready: false,
    termination: { errorType: "precheck_failed", message: "应用启动后立即自行退出，通常是应用带有运行环境检测；请提供关闭检测的测试包" },
  });
  assert.deepEqual(h.calls, APP_UNTIL_LAUNCH_CALLS, "不再探测");
  const out = await h.surface.release("normal");
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] });
  assert.deepEqual(finalizationsSeen(h), [{ mode: "normal", hooks: { deleteAppiumSession: "function" } }]);
  assert.deepEqual(h.calls, [...APP_UNTIL_LAUNCH_CALLS, "finalizer.finalize:normal", "appium.deleteSession"]);
});

test("获取期的启动与启动采样经执行实例失败：先查会话状态，不是 RUNNING 归 session_lost（准备阶段的消息），正常收尾仍先 deleteSession", async () => {
  for (const which of ["launchError", "sampleError"] as const) {
    const failing = which === "launchError" ? { launchError: new Error("UND_ERR_CLOSED") } : { sampleError: new Error("UND_ERR_CLOSED") };
    const h = harness({ target: { device: "android", uiKind: "app" }, ...failing, status: "STOPPING" });
    assert.deepEqual(await h.surface.acquire(),
      { ready: false, termination: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT } }, which);
    // 启动之后先查一次会话状态，不再探测
    const acquired = [...APP_UNTIL_LAUNCH_CALLS, `sessions.status:${ARN1}`];
    assert.deepEqual(h.calls, acquired, which);
    await h.surface.release("normal");
    assert.deepEqual(finalizationsSeen(h), [{ mode: "normal", hooks: { deleteAppiumSession: "function" } }], which);
    assert.deepEqual(h.calls, [...acquired, "finalizer.finalize:normal", "appium.deleteSession"], which);
  }
});

test("获取期抛出的异常已带会话丢失归类：同样归 session_lost，消息换成准备阶段的口径", async () => {
  const h = harness({
    probeRun: async () => { throw attachClassification(new Error("x"), { errorType: "session_lost", message: SESSION_LOST_MESSAGE }); },
  });
  assert.deepEqual(await h.surface.acquire(),
    { ready: false, termination: { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT } });
});

const LOST_BEFORE_START: ScopeTermination = { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT };

test("等到 RUNNING 期间会话已结束（会话块给出准备阶段的 session_lost）：原样作为 scope 级终止，不再查状态、不建连，正常释放从终结核对开始", async () => {
  for (const target of [{ device: "android", uiKind: "web" }, { device: "ios", uiKind: "app" }] as const) {
    const what = `${target.device}/${target.uiKind}`;
    const h = harness({ target, waitRunningFailure: LOST_BEFORE_START });
    assert.deepEqual(await h.surface.acquire(), { ready: false, termination: LOST_BEFORE_START }, what);
    // 获取停在等到 RUNNING：之后不查状态、不预签名、不建连、不探测
    const acquired = [
      ...(target.uiKind === "app" ? ["appStore.head:apps/9f2c/shop.apk"] : []),
      "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    ];
    assert.deepEqual(h.calls, acquired, what);
    assert.equal(h.surface.sessionId(), ARN1, what);  // 已建的会话照常由释放收尾
    await h.surface.release("normal");
    // Appium 会话没有建成，不给 deleteSession 钩子
    assert.deepEqual(finalizationsSeen(h), [{ mode: "normal", hooks: { deleteAppiumSession: null } }], what);
    assert.deepEqual(h.calls, [...acquired, "finalizer.finalize:normal"], what);
    // 会话已建（设备信息取自假部件解析出的设备），没有等到 RUNNING
    assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText({
      target: target.uiKind === "app" ? APP_TARGET_IOS : { device: "android", ui_kind: "web", app_id: null },
      session: {
        arn: ARN1, name: "gherkai:run-1:abcd:1:features%2Fshop", device: { platform: target.device, model: "Pixel 8", osVersion: "14.0", unit: null },
      },
      replaced_sessions: [], automation_name: null, probe: null,
      timings: {
        acquire_started_at: AT, session_created_at: AT, session_running_at: null, appium_connected_at: null, probe_done_at: null, ready_at: null,
        warmup_done_at: null, released_at: AT,
      },
      acquire_failure: { error_type: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT },
      release_failed: false,
    }), what);
  }
});

test("等到 RUNNING 期间会话已结束：会话仍在待清理集里、恰一条 session_closed(confirmed)，不发 Stop——真实会话块在等待时读到 STOPPING / COMPLETED 即记确认，释放阶段不再查询；只换掉等待的结论时释放阶段先 Get、读到停止状态即确认", async () => {
  // waiting 为 stubbed 时只把等到 RUNNING 换成给出准备阶段 session_lost 的结论（只验接缝与终结块），为 real 时整条会话块都是真实实现。
  for (const [stopped, waiting] of [["STOPPING", "stubbed"], ["COMPLETED", "stubbed"], ["STOPPING", "real"], ["COMPLETED", "real"]] as const) {
    const what = `${stopped}/${waiting}`;
    const farm: string[] = [];
    const api: DeviceFarmApi = {
      async listDevices() {
        farm.push("listDevices");
        return { devices: [{
          arn: "arn:aws:devicefarm:us-west-2::device:PIXEL", os: "14.0", platform: "ANDROID", formFactor: "PHONE",
          remoteAccessEnabled: true, fleetType: "PUBLIC", availability: "HIGHLY_AVAILABLE", model: "Pixel 8",
        }] };
      },
      async createRemoteAccessSession(input) { farm.push("create"); return { arn: ARN1, name: input.name, status: "PENDING" }; },
      async getRemoteAccessSession(arn) { farm.push(`get:${arn}`); return { arn, status: stopped }; },
      async stopRemoteAccessSession(arn) { farm.push(`stop:${arn}`); return { arn, status: "STOPPING" }; },
      async listRemoteAccessSessions() { farm.push("listSessions"); return { remoteAccessSessions: [] }; },
    };
    const h = harness({
      sessionParts: (e) => {
        const sessions = createDeviceFarmSessions(e, { api, runId: "run-1" });
        if (waiting === "stubbed") {
          sessions.waitRunning = async () => { farm.push("waitRunning"); return { ok: false, termination: LOST_BEFORE_START }; };
        }
        return { sessions, finalizer: createDeviceFinalizer(sessions) };
      },
    });
    assert.deepEqual(await h.surface.acquire(), { ready: false, termination: LOST_BEFORE_START }, what);
    // 接缝在等待给出结论之后不再查状态：获取期的 Device Farm 调用到等待为止
    const acquired = ["listDevices", "create", waiting === "stubbed" ? "waitRunning" : `get:${ARN1}`];
    assert.deepEqual(farm, acquired, what);
    assert.deepEqual(h.calls, [], `${what}：不建连（会话块与终结块是真实实现，不记进调用序列）`);
    const out = await within(h.surface.release("normal"), 2000, `${what} 的正常释放`);
    // 真实会话块已在等待时记下确认：释放阶段零次 Get、零次 Stop；只换掉等待的结论时释放阶段 Get 一次即确认
    assert.deepEqual(farm, [...acquired, ...(waiting === "stubbed" ? [`get:${ARN1}`] : [])], what);
    assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] }, what);
    assert.deepEqual(h.emitted, [REAL_OPENED, REAL_CLOSED], what);
  }
});

test("获取期的启动失败而会话仍在运行或查不到状态：保留 engine_error，消息带失败原因", async () => {
  for (const status of ["RUNNING", null] as const) {
    const h = harness({ target: { device: "ios", uiKind: "app" }, launchError: new Error("activate failed"), status });
    assert.deepEqual(await h.surface.acquire(),
      { ready: false, termination: { errorType: "engine_error", message: "准备设备时出错：activate failed" } }, String(status));
    assert.deepEqual(h.calls, [...APP_UNTIL_LAUNCH_CALLS, `sessions.status:${ARN1}`], String(status));
    await h.surface.release("normal");
  }
});

test("获取期的启动命令在途时进入终结或预算到期：命令返回后启动原语因信号中止而抛出，不再查会话状态", async () => {
  let entered!: () => void;
  const inLaunch = new Promise<void>((resolve) => { entered = resolve; });
  let finish!: () => void;
  const interrupted = harness({
    target: { device: "android", uiKind: "app" },
    onActivate: () => { entered(); return new Promise<void>((resolve) => { finish = resolve; }); },
  });
  const acquiring = interrupted.surface.acquire();
  await inLaunch;
  const releasing = interrupted.surface.release("interrupt");
  finish();
  const r = await acquiring;
  await releasing;
  // 启动原语因中止信号抛出：进入终结的结论记为被停止信号中断，不记 acquire_timeout（真机演练里曾把 SIGTERM 记成没拿到可用设备）
  assert.deepEqual(r, { ready: false, termination: INTERRUPTED });
  // 启动之后不查会话状态、不探测，直接是中断模式的终结
  assert.deepEqual(interrupted.calls, [...APP_UNTIL_LAUNCH_CALLS, "finalizer.finalize:interrupt"]);

  const ref: { h?: ReturnType<typeof harness> } = {};
  let budgetSignal: AbortSignal | null = null;
  const expired = harness({
    target: { device: "android", uiKind: "app" },
    acquireTimeoutS: 0.2,
    // 预算的计时器触发时同步推进时钟（与真实时钟下「中止即到期」一致）；启动命令等到中止之后才返回。
    waitRunning: async (signal) => {
      budgetSignal = signal;
      signal.addEventListener("abort", () => { ref.h!.clock.t += 60_000; }, { once: true });
    },
    onActivate: () => new Promise<void>((resolve) => {
      if (budgetSignal!.aborted) resolve();
      else budgetSignal!.addEventListener("abort", () => resolve(), { once: true });
    }),
  });
  ref.h = expired;
  assert.deepEqual(await expired.surface.acquire(),
    { ready: false, termination: { errorType: "acquire_timeout", message: ACQUIRE_TIMEOUT_TEXT } });
  // 启动命令发出过，返回之后不查会话状态
  assert.deepEqual(expired.calls, APP_UNTIL_LAUNCH_CALLS);
  await expired.surface.release("normal");
});

test("Appium 会话建成后探测抛出未归类异常：记 engine_error，正常收尾仍先 deleteSession", async () => {
  const h = harness({ probeRun: async () => { throw new Error("x"); } });
  const r = await h.surface.acquire();
  assert.deepEqual(r, { ready: false, termination: { errorType: "engine_error", message: "准备设备时出错：x" } });
  // 探测失败之后先查会话状态（仍在运行），不建守卫
  const acquired = [
    "sessions.resolve", "sessions.create:arn:aws:devicefarm:us-west-2::device:PIXEL", `sessions.waitRunning:${ARN1}`,
    "appium.connect:web:-", "probe.run:web", `sessions.status:${ARN1}`,
  ];
  assert.deepEqual(h.calls, acquired);
  await h.surface.release("normal");
  assert.deepEqual(finalizationsSeen(h), [{ mode: "normal", hooks: { deleteAppiumSession: "function" } }]);
  assert.deepEqual(h.calls, [...acquired, "finalizer.finalize:normal", "appium.deleteSession"]);
});

test("没有对应驱动适配器的 automationName 记 engine_error 的执行前失败", async () => {
  const h = harness({ automationName: "Espresso" });
  const r = await h.surface.acquire();
  assert.deepEqual(r, {
    ready: false,
    termination: { errorType: "engine_error", message: '设备回报的自动化驱动 "Espresso" 不受支持，无法在这台设备上执行测试；请换一台设备后重试' },
  });
});

test("预热：网页目标按探测结论选路线（提供走 url，不提供与探测出错走 deep_link）；应用目标不预热", async () => {
  for (const [webContext, route] of [["available", "url"], ["unavailable", "deep_link"], ["probe_error", "deep_link"]] as const) {
    const h = harness({ conclusion: { webContext } });
    await ready(h);
    assert.equal(await h.surface.warmup("https://tunnel.example/w"), null);
    assert.deepEqual(h.calls, [...WEB_ACQUIRE_CALLS, `warmup.run:${route}`], `${webContext} 应走 ${route}`);
    await h.surface.release("normal");
  }
  const app = harness({ target: { device: "ios", uiKind: "app" } });
  await ready(app);
  assert.equal(await app.surface.warmup("https://tunnel.example/w"), null);
  assert.deepEqual(app.calls, APP_ACQUIRE_CALLS, "应用目标不预热");
});

test("预热返回之后统一核获取预算：预热成功但预算已用尽归 acquire_timeout，判据型的 precheck_failed 保持原归因", async () => {
  const ref: { h?: ReturnType<typeof harness> } = {};
  const h = harness({ warmupRun: async () => { ref.h!.clock.t += 601_000; return null; } });
  ref.h = h;
  await ready(h);
  assert.deepEqual(await h.surface.warmup("https://tunnel.example/w"),
    { errorType: "acquire_timeout", message: ACQUIRE_TIMEOUT_TEXT });
  await h.surface.release("normal");
  // 预热完成与释放的时刻是推进 601 秒之后的时钟
  const later = "1970-01-01T00:26:41.000Z";
  assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText({
    ...READY_WEB_DOC,
    timings: { ...READY_WEB_DOC.timings, warmup_done_at: later, released_at: later },
    acquire_failure: { error_type: "acquire_timeout", message: ACQUIRE_TIMEOUT_TEXT },
  }));

  const denied = { errorType: "precheck_failed" as const, message: "预热被拒绝" };
  const ref2: { h?: ReturnType<typeof harness> } = {};
  const h2 = harness({ warmupRun: async () => { ref2.h!.clock.t += 601_000; return denied; } });
  ref2.h = h2;
  await ready(h2);
  assert.deepEqual(await h2.surface.warmup("https://tunnel.example/w"), denied);
  await h2.surface.release("normal");  // 内建导航的私有通道同一时刻只属于一个接缝

  const ok = harness({ warmupRun: async () => null });
  await ready(ok);
  assert.equal(await ok.surface.warmup("https://tunnel.example/w"), null);
});

test("预热抛出未归类的异常：会话已不在运行归 session_lost（准备阶段的消息），仍在运行归 engine_error", async () => {
  for (const [status, expected] of [
    ["STOPPING", { errorType: "session_lost", message: SESSION_LOST_BEFORE_START_TEXT }],
    ["RUNNING", { errorType: "engine_error", message: "会话预热时出错：socket hang up" }],
  ] as const) {
    const h = harness({ warmupRun: async () => { throw new Error("socket hang up"); } });
    await ready(h);
    h.setStatus(status);
    assert.deepEqual(await h.surface.warmup("https://tunnel.example/w"), expected, status);
    await h.surface.release("normal");
  }
});

test("能力探测与预热拿到的会话状态查询绑定当前会话 ARN：两处的命令失败据此先查会话状态再归类（ADR 0051 决策 4、ADR 0052 决策 5）", async () => {
  const h = harness();
  await ready(h);
  assert.equal(await h.surface.warmup("https://tunnel.example/w"), null);
  for (const which of ["probe", "warmup"] as const) {
    const query = h.statusQueries[which];
    assert.ok(query, `${which} 应收到会话状态查询`);
    h.calls.length = 0;
    h.setStatus("STOPPING");
    assert.equal(await query(), "STOPPING");
    assert.deepEqual(h.calls, [`sessions.status:${ARN1}`]);
  }
});

test("界面实现拿到能力探测给出的输入上下文与坐标比例：iOS 按探测结论，Android 为 null（ADR 0052 决策 5、7）", async () => {
  for (const [device, inputContext] of [["ios", "web"], ["ios", "native"], ["android", null]] as const) {
    const h = harness({ target: { device, uiKind: "web" }, conclusion: { inputContext, scale: device === "ios" ? 3 : 1 } });
    await ready(h);
    assert.deepEqual(h.agentArgs, [{ inputContext, scale: device === "ios" ? 3 : 1 }]);
    await h.surface.release("normal");
  }
});

test("部件工厂收到的环境带构造项里的 env：缺省装配从这里读本次运行编号，不另读进程 env", async () => {
  const h = harness({ env: { [RUN_ID_ENV]: "run-from-options" } });
  assert.equal(h.env.processEnv[RUN_ID_ENV], "run-from-options");
});

// ---- 确定性句柄 ----

/** 句柄上下文的整份形态，用来与字面量整份相比：driver 记成它是哪一个执行实例（"守卫代理" 或 "执行实例"），函数记成 "function"
 *  （函数本身写不成字面量，与 finalizationsSeen 同一种投影），其余逐层按值投影。函数的行为由用例另行调用核对。 */
function ctxSeen(h: ReturnType<typeof harness>, ctx: WebdriverCtx): unknown {
  const project = (v: unknown): unknown => {
    if (v === h.guardDriver) return "守卫代理";
    if (v === h.execDriver) return "执行实例";
    if (typeof v === "function") return "function";
    if (v !== null && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, project(x)]));
    return v;
  };
  return project(ctx);
}

test("句柄上下文恰为七个字段：driver 是守卫代理；应用目标带 appId 与 app.restart，网页目标两者为 null", async () => {
  const web = harness();
  await ready(web);
  let seen: WebdriverCtx | null = null;
  await web.surface.bindHandler(webdriverSelected((ctx) => { seen = ctx; }))({});
  assert.deepStrictEqual(ctxSeen(web, seen!), {
    driver: "守卫代理", device: { platform: "android", osVersion: "14", scale: 1 }, uiKind: "web", appId: null, app: null,
    log: "function", withWebContext: "function",
  });
  // ctx.log 写的一行原样进 worker 的诊断日志，排在就绪那一行之后
  seen!.log("句柄写的诊断");
  assert.deepEqual(web.logs, [READY_WEB_LOG, "句柄写的诊断"]);
  await web.surface.release("normal");

  const app = harness({ target: { device: "ios", uiKind: "app" }, conclusion: { scale: 3, scaleSource: "device_screen_info" } });
  app.appiumSession.platformVersion = null;  // 会话没有回报系统版本时为空串，不回落到 Device Farm 的设备描述
  await ready(app);
  let appCtx: WebdriverCtx | null = null;
  await app.surface.bindHandler(webdriverSelected((ctx) => { appCtx = ctx; }))({});
  assert.deepStrictEqual(ctxSeen(app, appCtx!), {
    driver: "守卫代理", device: { platform: "ios", osVersion: "", scale: 3 }, uiKind: "app", appId: "com.example.shop",
    app: { restart: "function" }, log: "function", withWebContext: "function",
  });
  appCtx!.log("句柄写的诊断");
  assert.deepEqual(app.logs, [
    "worker: 设备已就绪：ios Pixel 8 14.0；自动化驱动 UiAutomator2；网页上下文 不适用（应用目标）；坐标比例 3（取自设备屏幕信息）；Appium 2.11.5",
    "句柄写的诊断",
  ]);
  await assert.rejects(appCtx!.withWebContext(() => 1), (e) => {
    assert.deepEqual(withClassification(e),
      classified("capability_unavailable", "应用目标在原生界面上执行，没有网页上下文；请改用原生界面上的操作，或改写为 AI 步"));
    return true;
  });
});

test("requires web_context：不提供记 capability_unavailable、探测出错记 engine_error，都同步抛出、不调 handler", async () => {
  for (const [webContext, errorType, message] of [
    ["unavailable", "capability_unavailable", "这台设备不提供网页上下文，这一步需要网页上下文才能执行；请改写为 AI 断言，或换一台设备"],
    ["probe_error", "engine_error", "未能确认设备是否提供网页上下文"],
  ] as const) {
    const h = harness({ conclusion: { webContext } });
    await ready(h);
    let called = false;
    assert.throws(() => h.surface.bindHandler(webdriverSelected(() => { called = true; }, ["web_context"])),
      (e) => { assert.deepEqual(withClassification(e), classified(errorType, message)); return true; });
    assert.equal(called, false);
    await h.surface.release("normal");
  }
  const ok = harness();
  await ready(ok);
  let ran = false;
  await ok.surface.bindHandler(webdriverSelected(async (ctx) => { await ctx.withWebContext(() => { ran = true; }); }, ["web_context"]))({});
  assert.equal(ran, true);
  // 经守卫代理切入网页上下文一次
  assert.deepEqual(ok.calls, [...WEB_ACQUIRE_CALLS, "appium.withWebContext:true"]);
});

test("playwright 句柄落到设备上同步抛出 engine_error", async () => {
  const h = harness();
  await ready(h);
  assert.throws(() => h.surface.bindHandler({ kind: "playwright", fn: () => {} }), (e) => {
    assert.deepEqual(withClassification(e), classified("engine_error", "这一步的确定性实现只能在桌面浏览器上执行，不能在设备上执行"));
    return true;
  });
});

// ---- 导航 ----

test("内建导航经模块私有通道取到接缝的导航原语：应用目标经 DeepLink 带应用标识，网页目标按探测结论择路", async () => {
  const cases = [
    [{ device: "android", uiKind: "app" }, "available", "myshop://cart", "adapter.deepLink:true:myshop://cart:com.example.shop"],
    [{ device: "android", uiKind: "web" }, "available", "https://shop.example/", "appium.openUrl:true:https://shop.example/"],
    [{ device: "ios", uiKind: "web" }, "unavailable", "https://shop.example/", "adapter.deepLink:true:https://shop.example/:null"],
  ] as const;
  for (const [target, webContext, address, expected] of cases) {
    const h = harness({ target, conclusion: { webContext: target.uiKind === "app" ? null : webContext } });
    await ready(h);
    const hit = match(`"${address}"`, "Given")!;
    assert.equal(hit.builtin, "navigation");
    const selected = selectHandler(hit, target)!;
    await h.surface.execute(() => h.surface.bindHandler(selected)(hit.groups));
    // 获取之后：执行窗口里恰一次导航原语
    const acquired = target.uiKind === "app" ? APP_ACQUIRE_CALLS : WEB_ACQUIRE_CALLS;
    assert.deepEqual(h.calls, [...acquired, "guard.openWindow", expected, "guard.closeWindow"], JSON.stringify(target));
    await h.surface.release("normal");
  }
});

test("导航失败没有归类时挂 engine_error；已带归类的原样传出", async () => {
  const h = harness({ target: { device: "android", uiKind: "app" } });
  await ready(h);
  const unmarked = new Error("boom");
  h.adapter.deepLinkError = unmarked;
  // 归类挂在适配器抛出的那个异常上
  await assert.rejects(h.surface.navigate("myshop://x"), (e) => {
    assert.strictEqual(e, unmarked);
    assert.deepEqual(withClassification(e), { ...plainError("boom"), classification: { errorType: "engine_error", message: "未能打开地址：boom" } });
    return true;
  });
  const { attachClassification } = await import("../worker/surface.mjs");
  const marked = attachClassification(new Error("unable to resolve Intent"),
    { errorType: "capability_unavailable", message: "应用没有处理这个地址" });
  h.adapter.deepLinkError = marked;
  await assert.rejects(h.surface.navigate("myshop://x"), (e) => {
    assert.equal(e, marked);
    assert.deepEqual(readClassification(e), { errorType: "capability_unavailable", message: "应用没有处理这个地址" });
    return true;
  });
});

// ---- 四项边界义务 ----

test("step 前核对：在原生上下文只读一次；不在则切回；切回失败且会话仍在运行记 engine_error", async () => {
  const h = harness();
  await ready(h);
  h.calls.length = 0;
  assert.equal(await h.surface.preStep(), null);
  assert.deepEqual(h.calls, ["appium.currentContext"]);
  h.appiumSession.context = "CHROMIUM";
  assert.equal(await h.surface.preStep(), null);
  assert.deepEqual(h.calls, ["appium.currentContext", "appium.currentContext", "appium.switchToNative"]);
  h.appiumSession.context = "CHROMIUM";
  h.appiumSession.switchFails = true;
  assert.deepEqual(await h.surface.preStep(), { errorType: "engine_error", message: "这一步开始前未能切回原生界面，没有执行这一步" });
  // 切回失败之后查一次会话状态（仍在运行）
  assert.deepEqual(h.calls, [
    "appium.currentContext", "appium.currentContext", "appium.switchToNative", "appium.currentContext", "appium.switchToNative",
    `sessions.status:${ARN1}`,
  ]);
});

test("命令失败先查会话状态：不是 RUNNING 即会话丢失并锁存，之后的义务与快照不再向设备发命令", async () => {
  const h = harness();
  await ready(h);
  h.appiumSession.context = "CHROMIUM";
  h.appiumSession.switchFails = true;
  h.setStatus("STOPPING");
  assert.deepEqual(await h.surface.preStep(), { errorType: "session_lost", message: SESSION_LOST_TEXT });
  h.calls.length = 0;
  assert.equal(await h.surface.restore({ status: "error", message: SESSION_LOST_MESSAGE }), null);
  // 快照返回值整份比对：会话丢失已锁存，不再采集，也不另报失败
  assert.deepStrictEqual(await h.surface.snapshot({ kind: "ai", status: "error" }, null), {
    snapshot: {
      url: null, url_missing: "error", step_kind: "ai",
      controls: null, controls_missing: "error", page_source_path: null, page_source_truncated: false,
    },
    failure: null,
  });
  assert.deepEqual(await h.surface.preScenarioCheck(), { errorType: "session_lost", message: SESSION_LOST_TEXT });
  assert.deepEqual(h.calls, []);
});

test("step 后复原失败：原判定写进消息；原判定已是 error 时以它的消息开头", async () => {
  const h = harness();
  await ready(h);
  h.appiumSession.context = "WEBVIEW_1234";
  h.appiumSession.switchFails = true;
  assert.deepEqual(await h.surface.restore({ status: "passed", message: null }), {
    errorType: "engine_error", message: "原判定为 passed；之后未能切回原生界面，后续 step 的截图坐标会错位",
  });
  const unknown = "设备在等待时间内没有回应，这一步可能已执行也可能未执行";
  assert.equal(restoreFailedMessage({ status: "error", message: unknown }),
    `${unknown}；之后未能切回原生界面，后续 step 的截图坐标会错位`);
  assert.equal(restoreFailedMessage({ status: "failed", message: "断言不成立" }),
    "原判定为 failed；之后未能切回原生界面，后续 step 的截图坐标会错位");
});

test("执行窗口：进入时发令牌、结束时撤销；守卫判过结果未知时以带标记的异常拒绝，下一条 scenario 前做一次存活探测", async () => {
  const h = harness();
  await ready(h);
  assert.equal(await h.surface.execute(async (signal) => { assert.ok(signal instanceof AbortSignal); return 7; }), 7);
  assert.deepEqual([h.guard.opened, h.guard.closed], [1, 1]);
  assert.equal(await h.surface.preScenarioCheck(), null);
  const window = ["guard.openWindow", "guard.closeWindow"];
  assert.deepEqual(h.calls, [...WEB_ACQUIRE_CALLS, ...window], "没有结果未知的记录时不做存活探测");

  const unknown = { errorType: "engine_error" as const, message: "设备在等待时间内没有回应，这一步可能已执行也可能未执行" };
  h.setGuardOutcome({ failure: unknown, resultUnknown: true });
  await assert.rejects(h.surface.execute(async () => "handler 吞掉了守卫的异常"), (e) => {
    assert.deepEqual(withClassification(e), classified("engine_error", RESULT_UNKNOWN_TEXT));
    return true;
  });
  assert.equal(await h.surface.preScenarioCheck(), null);
  const probed = [...WEB_ACQUIRE_CALLS, ...window, ...window, "appium.probeScreenshot"];
  assert.deepEqual(h.calls, probed, "存活探测恰一次");
  assert.equal(await h.surface.preScenarioCheck(), null);  // 记录在核对后清掉
  assert.deepEqual(h.calls, probed);
});

test("存活探测失败按会话状态分流：仍在运行记 engine_error，否则记 session_lost", async () => {
  const unknown = { errorType: "engine_error" as const, message: "设备在等待时间内没有回应，这一步可能已执行也可能未执行" };
  for (const [status, expected] of [
    ["RUNNING", { errorType: "engine_error", message: "上一个 scenario 里有设备命令没有回应，之后设备也没有响应截图请求，本 scope 余下的 scenario 未执行；请稍后重试" }],
    ["COMPLETED", { errorType: "session_lost", message: SESSION_LOST_TEXT }],
  ] as const) {
    const h = harness();
    await ready(h);
    h.setGuardOutcome({ failure: unknown, resultUnknown: true });
    await assert.rejects(h.surface.execute(async () => {}), (e) => {
      assert.deepEqual(withClassification(e), classified("engine_error", RESULT_UNKNOWN_TEXT), status);
      return true;
    });
    h.appiumSession.screenshotFails = true;
    h.setStatus(status);
    assert.deepEqual(await h.surface.preScenarioCheck(), expected);
    await h.surface.release("normal");
  }
});

test("守卫判会话丢失时锁存：后续执行直接拒绝、不再发令牌", async () => {
  const h = harness();
  await ready(h);
  h.setGuardOutcome({ failure: { errorType: "session_lost", message: "x" }, resultUnknown: false });
  // 守卫记下的消息换成会话中途丢失的那一句
  await assert.rejects(h.surface.execute(async () => {}), (e) => {
    assert.deepEqual(withClassification(e), classified("session_lost", SESSION_LOST_TEXT));
    return true;
  });
  const opened = h.guard.opened;
  await assert.rejects(h.surface.execute(async () => {}), (e) => {
    assert.deepEqual(withClassification(e), classified("session_lost", SESSION_LOST_TEXT));
    return true;
  });
  assert.equal(h.guard.opened, opened);
});

test("执行出口：handler 与 AI 自己抛出的未标记异常挂 engine_error（连接层错误也不留给瞬时网络判定），消息与异常文本一致", async () => {
  const h = harness();
  await ready(h);
  // handler 路径：bindHandler 绑好的调用在执行窗口内抛出
  const handlerError = connectionReset();
  await assert.rejects(
    h.surface.execute(() => h.surface.bindHandler(webdriverSelected(() => { throw handlerError; }))({})),
    (e) => {
      assert.strictEqual(e, handlerError);
      assert.deepEqual(readClassification(e), { errorType: "engine_error", message: "Error: read ECONNRESET" });
      return true;
    },
  );
  // AI 路径：act 自己抛出（Midscene 的规划或模型调用失败），没有经过守卫；归类同样挂在 act 抛出的那个异常上
  const actError = connectionReset();
  await assert.rejects(
    h.surface.execute(async (signal) => { assert.ok(signal instanceof AbortSignal); throw actError; }),
    (e) => {
      assert.strictEqual(e, actError);
      assert.deepEqual(withClassification(e), {
        type: "Error", name: "Error", message: "read ECONNRESET", fields: { code: "ECONNRESET" },
        classification: { errorType: "engine_error", message: "Error: read ECONNRESET" },
      });
      return true;
    },
  );
  // 不是 Error 的抛出物也带上标记：包成以它为消息、以它为原因的 Error
  await assert.rejects(h.surface.execute(async () => { throw "socket hang up"; }), (e) => {
    assert.deepEqual(withClassification(e), { ...classified("engine_error", "socket hang up"), cause: { value: "socket hang up" } });
    return true;
  });
});

test("执行出口：断言异常保持不带标记（由 run-scope 判 failed），已带归类的保持原归类", async () => {
  const h = harness();
  await ready(h);
  for (const assertion of [new DeterministicAssertion("购物车里应有 2 件商品"), new assert.AssertionError({ message: "数量不符" })]) {
    await assert.rejects(
      h.surface.execute(() => h.surface.bindHandler(webdriverSelected(() => { throw assertion; }))({})),
      (e) => { assert.strictEqual(e, assertion); assert.equal(readClassification(e), null); return true; },
    );
  }
  const marked = attachClassification(new Error("x"), { errorType: "capability_unavailable", message: "设备不支持打开地址" });
  await assert.rejects(h.surface.execute(async () => { throw marked; }), (e) => {
    assert.strictEqual(e, marked);
    assert.deepEqual(readClassification(e), { errorType: "capability_unavailable", message: "设备不支持打开地址" });
    return true;
  });
  // 守卫在窗口内判过结果未知：即便 handler 抛的是断言，也按守卫的归类
  const unknown = { errorType: "engine_error" as const, message: "设备在等待时间内没有回应，这一步可能已执行也可能未执行" };
  h.setGuardOutcome({ failure: unknown, resultUnknown: true });
  // 归类挂在 handler 抛出的那个异常上
  const notHeld = new DeterministicAssertion("不成立");
  await assert.rejects(h.surface.execute(async () => { throw notHeld; }), (e) => {
    assert.strictEqual(e, notHeld);
    assert.deepEqual(withClassification(e), {
      type: "DeterministicAssertion", name: "Error", message: "不成立", fields: {}, classification: { errorType: "engine_error", message: RESULT_UNKNOWN_TEXT },
    });
    return true;
  });
});

test("会话年龄到 max_session_s：scenario 前核对与 step 前核对都归 session_lost，执行窗口不再打开", async () => {
  const h = harness();
  await ready(h);
  h.clock.t += MAX_SESSION_S * 1000;
  h.calls.length = 0;
  assert.deepEqual(await h.surface.preScenarioCheck(), { errorType: "session_lost", message: SESSION_LOST_TEXT });
  assert.deepEqual(await h.surface.preStep(), { errorType: "session_lost", message: SESSION_LOST_TEXT });
  await assert.rejects(h.surface.execute(async () => {}), (e) => {
    assert.deepEqual(withClassification(e), classified("session_lost", SESSION_LOST_TEXT));
    return true;
  });
  assert.equal(h.guard.opened, 0);
  assert.deepEqual(h.calls, []);
});

test("会话年龄在执行中途到点：中止当前 act、撤销令牌，这一步归 session_lost 并锁存", async () => {
  const h = harness();
  await ready(h);
  h.clock.t = 1_000_000 + MAX_SESSION_S * 1000 - 30;
  const aborted = new Error("aborted");
  await assert.rejects(
    h.surface.execute((signal) => new Promise((_, rej) => signal!.addEventListener("abort", () => rej(aborted)))),
    // 归类挂在 act 因中止而抛出的那个异常上
    (e) => {
      assert.strictEqual(e, aborted);
      assert.deepEqual(withClassification(e), { ...plainError("aborted"), classification: { errorType: "session_lost", message: SESSION_LOST_TEXT } });
      return true;
    },
  );
  assert.equal(h.guard.closed, 1);
  assert.equal(h.guard.act?.signal.aborted, true);
  assert.deepEqual(await h.surface.preStep(), { errorType: "session_lost", message: SESSION_LOST_TEXT });
});

// ---- 界面快照 ----

test("读地址的条件：AI step 一律读，确定性与导航 step 只在暂定判定为 failed / error 时读", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  assert.equal(await h.surface.readAddress({ kind: "deterministic", status: "passed" }), null);
  assert.equal(await h.surface.readAddress({ kind: "navigation", status: "passed" }), null);
  assert.deepEqual(h.calls, [...WEB_ACQUIRE_CALLS, "appium.currentContext"], "passed 的确定性与导航 step 不读地址");
  assert.deepEqual(await h.surface.readAddress({ kind: "ai", status: "passed" }), { url: "https://shop.example/cart", url_missing: null });
  h.appiumSession.address = { missing: "error" };
  assert.deepEqual(await h.surface.readAddress({ kind: "deterministic", status: "failed" }), { url: null, url_missing: "error" });
});

test("不发命令即可确定的地址：应用目标 not_applicable，不提供网页上下文 no_web_context，探测出错 error", async () => {
  for (const [target, webContext, missing] of [
    [{ device: "android", uiKind: "app" }, null, "not_applicable"],
    [{ device: "ios", uiKind: "web" }, "unavailable", "no_web_context"],
    [{ device: "ios", uiKind: "web" }, "probe_error", "error"],
  ] as const) {
    const h = harness({ target, conclusion: { webContext } });
    await ready(h);
    await h.surface.preStep();
    assert.deepEqual(await h.surface.readAddress({ kind: "ai", status: "passed" }), { url: null, url_missing: missing });
    // 不读地址：获取与 step 前核对之后没有别的调用
    assert.deepEqual(h.calls, [...(target.uiKind === "app" ? APP_ACQUIRE_CALLS : WEB_ACQUIRE_CALLS), "appium.currentContext"], missing);
    await h.surface.release("normal");
  }
});

test("快照：passed 只有地址与 step_kind；failed / error 采控件摘要与原始控件树，原始树写盘前脱敏", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  const passed = await h.surface.snapshot({ kind: "ai", status: "passed" }, { url: "https://a/", url_missing: null });
  assert.deepEqual(passed, { snapshot: { url: "https://a/", url_missing: null, step_kind: "ai" }, failure: null });

  h.appiumSession.pageSourceText = `<node text="${ENDPOINT}" href="https://s3.example/a?X-Amz-Signature=deadbeef"/>`;
  const failed = await h.surface.snapshot({ kind: "deterministic", status: "failed" }, null);
  // 地址记 error：第 4 步没读、而本 step 要产 evidence，不补读；原始控件树写在本 scope 目录的 page-source 下，第一个 step 编号 0001
  const pageSource = path.join(h.deviceDir!, "page-source", "step-0001.xml");
  assert.deepStrictEqual(failed, {
    snapshot: {
      url: null, url_missing: "error", step_kind: "deterministic",
      controls: { items: [{ type: "node", id: null, text: "ok", a11y_id: null }], total: 1, truncated: false }, controls_missing: null,
      page_source_path: pageSource, page_source_truncated: false,
    },
    failure: null,
  });
  // 写出的原始控件树整份比对：端点里的令牌段与签名参数的值换成 ***，其余逐字保留
  assert.strictEqual(readText(pageSource),
    '<node text="https://devicefarm-interactive-global.us-west-2.api.aws/remote-endpoint/***" href="https://s3.example/a?X-Amz-Signature=***"/>');
});

test("原始控件树超过 1 MiB 时按字节截断、不切断多字节字符，并标记截断", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  // 截断上限是 1 MiB（1048576 个字节）：开头的 <a> 占 3 个字节，余下的 1048573 个字节放得下 349524 个三字节字符，输入比它多 11 个
  h.appiumSession.pageSourceText = "<a>" + "控".repeat(349_535) + "</a>";
  const r = await h.surface.snapshot({ kind: "ai", status: "error" }, { url: null, url_missing: "timeout" });
  const pageSource = path.join(h.deviceDir!, "page-source", "step-0001.xml");
  // 返回值整份比对：截断只标在快照上，不算一次采集失败
  assert.deepStrictEqual(r, {
    snapshot: {
      url: null, url_missing: "timeout", step_kind: "ai",
      controls: { items: [{ type: "node", id: null, text: "ok", a11y_id: null }], total: 1, truncated: false }, controls_missing: null,
      page_source_path: pageSource, page_source_truncated: true,
    },
    failure: null,
  });
  // 写出的文件整份比对：开头的 <a> 加放得进 1 MiB 的整字符（每个三字节），切在字符边界上、不带半个字符（写出半个字符时 readText 的
  // 严格解码抛出）
  assert.strictEqual(readText(pageSource), "<a>" + "控".repeat(349_524));
});

test("控件摘要超过 200 条时截断到 200 条，total 记原有条数并标记截断", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  h.adapter.controlsItems = 250;
  const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, { url: "https://a/", url_missing: null });
  // 假适配器给出 n0 到 n249：留下前 200 条；返回值整份比对，截断不算一次采集失败
  assert.deepStrictEqual(r, {
    snapshot: {
      url: "https://a/", url_missing: null, step_kind: "ai",
      controls: {
        items: Array.from({ length: 200 }, (_, i) => ({ type: "node", id: `n${i}`, text: null, a11y_id: null })), total: 250, truncated: true,
      },
      controls_missing: null, page_source_path: path.join(h.deviceDir!, "page-source", "step-0001.xml"), page_source_truncated: false,
    },
    failure: null,
  });
});

test("快照采集失败只标原因、不改判定；采集中发现会话丢失时改判 session_lost", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  h.appiumSession.pageSourceFails = true;
  const notCollected = {
    url: "https://a/", url_missing: null, step_kind: "ai", controls: null, controls_missing: "error", page_source_path: null, page_source_truncated: false,
  };
  const r1 = await h.surface.snapshot({ kind: "ai", status: "failed" }, { url: "https://a/", url_missing: null });
  assert.deepStrictEqual(r1, { snapshot: notCollected, failure: null });
  h.setStatus("STOPPING");
  const r2 = await h.surface.snapshot({ kind: "ai", status: "failed" }, { url: "https://a/", url_missing: null });
  assert.deepStrictEqual(r2, { snapshot: notCollected, failure: { errorType: "session_lost", message: SESSION_LOST_TEXT } });
});

test("读地址与控件树各有独立的采集预算：读地址用尽它的 15 秒之后，控件树照常采集、不记 timeout（ADR 0051 决策 8）", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  h.appiumSession.addressDelayMs = 15_001;
  h.appiumSession.address = { missing: "timeout" };
  const address = await h.surface.readAddress({ kind: "ai", status: "failed" });
  assert.deepEqual(address, { url: null, url_missing: "timeout" });
  h.calls.length = 0;
  const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, address);
  assert.deepEqual(h.calls, ["appium.pageSource", "adapter.extractControls"]);
  // 返回值整份比对：读地址超时不影响控件摘要与原始控件树的采集，也不算一次采集失败
  assert.deepStrictEqual(r, {
    snapshot: {
      step_kind: "ai", url: null, url_missing: "timeout",
      controls: { items: [{ type: "node", id: null, text: "ok", a11y_id: null }], total: 1, truncated: false }, controls_missing: null,
      page_source_path: path.join(h.deviceDir!, "page-source", "step-0001.xml"), page_source_truncated: false,
    },
    failure: null,
  });
});

test("读地址的预算是 15 秒：超过即记 timeout，15 秒内失败记 error", async () => {
  const h = harness();
  await ready(h);
  h.appiumSession.addressFails = true;
  for (const [delayMs, missing] of [[14_999, "error"], [15_001, "timeout"]] as const) {
    await h.surface.preStep();
    h.appiumSession.addressDelayMs = delayMs;
    assert.deepEqual(
      await h.surface.readAddress({ kind: "ai", status: "failed" }), { url: null, url_missing: missing }, `读地址耗时 ${delayMs} 毫秒`,
    );
  }
});

test("控件树的预算是 30 秒：超过即记 timeout，30 秒内失败记 error，读地址的结果都不受影响", async () => {
  const h = harness();
  await ready(h);
  h.appiumSession.pageSourceFails = true;
  for (const [delayMs, missing] of [[29_999, "error"], [30_001, "timeout"]] as const) {
    await h.surface.preStep();
    h.appiumSession.pageSourceDelayMs = 0;
    const address = await h.surface.readAddress({ kind: "ai", status: "failed" });
    h.appiumSession.pageSourceDelayMs = delayMs;
    const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, address);
    assert.deepStrictEqual(r, {
      snapshot: {
        url: "https://shop.example/cart", url_missing: null, step_kind: "ai",
        controls: null, controls_missing: missing, page_source_path: null, page_source_truncated: false,
      },
      failure: null,
    }, `控件树耗时 ${delayMs} 毫秒`);
  }
});

test("控件树的 30 秒从读控件树时起算，不从读地址时起算：读地址耗时 14 秒之后，控件树在 29 999 毫秒时失败仍记 error", async () => {
  const h = harness();
  await ready(h);
  await h.surface.preStep();
  h.appiumSession.addressDelayMs = 14_000;
  const address = await h.surface.readAddress({ kind: "ai", status: "failed" });
  assert.deepEqual(address, { url: "https://shop.example/cart", url_missing: null });
  h.appiumSession.pageSourceFails = true;
  h.appiumSession.pageSourceDelayMs = 29_999;
  const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, address);
  // 两段合计 43 999 毫秒：若控件树的预算从读地址时起算，这里会记成 timeout。
  assert.deepStrictEqual(r, {
    snapshot: {
      url: "https://shop.example/cart", url_missing: null, step_kind: "ai",
      controls: null, controls_missing: "error", page_source_path: null, page_source_truncated: false,
    },
    failure: null,
  });
});

test("没有产物落点时不写原始控件树，也不写 device-session.json", async () => {
  const h = harness({ artifactRoot: undefined });
  await ready(h);
  await h.surface.preStep();
  const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, { url: "https://a/", url_missing: null });
  // 返回值整份比对：控件摘要照常采集，原始控件树没有写盘，没有落点不算一次采集失败
  assert.deepStrictEqual(r, {
    snapshot: {
      step_kind: "ai", url: "https://a/", url_missing: null,
      controls: { items: [{ type: "node", id: null, text: "ok", a11y_id: null }], total: 1, truncated: false }, controls_missing: null,
      page_source_path: null, page_source_truncated: false,
    },
    failure: null,
  });
  // 释放的返回值整份比对：没有诊断文件可上传，释放本身照常成功
  assert.deepEqual(await h.surface.release("normal"), { releaseFailed: false, reportRefs: [] });
});

test("同一产物根下不同 scope 的原始控件树与 device-session.json 各写各的目录", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "device-surface-shared-"));
  for (const scopeId of ["features/shop.feature::Checkout", "features/shop.feature::Refund"]) {
    const h = harness({ artifactRoot: root, scopeId });
    await ready(h);
    await h.surface.preStep();
    const r = await h.surface.snapshot({ kind: "ai", status: "failed" }, { url: "https://a/", url_missing: null });
    const out = await h.surface.release("normal");
    // 两个 scope 各在自己的目录下：快照与释放的返回值整份比对（控件树的路径按 scope 的目录拼出），读回的内容整份比对
    const dir = path.join(root, "device", SCOPE_DIRS[scopeId]);
    const pageSource = path.join(dir, "page-source", "step-0001.xml");
    assert.deepStrictEqual(r, {
      snapshot: {
        url: "https://a/", url_missing: null, step_kind: "ai",
        controls: { items: [{ type: "node", id: null, text: "ok", a11y_id: null }], total: 1, truncated: false }, controls_missing: null,
        page_source_path: pageSource, page_source_truncated: false,
      },
      failure: null,
    }, scopeId);
    assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] }, scopeId);
    assert.deepEqual(h.reportRefCalls, [path.join(dir, "device-session.json")], scopeId);
    assert.equal(readText(pageSource), '<hierarchy><node text="ok"/></hierarchy>', scopeId);
    assert.equal(readText(path.join(dir, "device-session.json")), sessionFileText(READY_WEB_DOC), scopeId);
  }
});

// ---- 释放 ----

test("正常释放：交终结块处理（带 deleteSession 钩子），写 device-session.json 并作为 device_session 链接返回", async () => {
  const h = harness();
  await ready(h);
  await h.surface.warmup("https://tunnel.example/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=T0K3N");
  const out = await h.surface.release("normal");
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] });
  // 先关守卫、再交终结块；终结块调了 deleteSession 钩子
  assert.deepEqual(h.calls, [...WEB_ACQUIRE_CALLS, "warmup.run:url", "guard.shutdown", "finalizer.finalize:normal", "appium.deleteSession"]);
  assert.deepEqual(h.emitted, [OPENED_ARN1, CLOSED_ARN1]);
  // 写出的 device-session.json 整份比对（两个空格缩进、以换行结尾）：各时刻取自替换掉的时钟，设备端点与预热地址里的令牌都不在其中。
  // 文件名按 ADR 0051 写成字面量，不取模块的常量
  const at = new Date(1_000_000).toISOString();
  assert.strictEqual(readText(path.join(h.deviceDir!, "device-session.json")), JSON.stringify({
    target: { device: "android", ui_kind: "web", app_id: null },
    session: {
      arn: ARN1, name: "gherkai:run-1:abcd:1:features%2Fshop",
      device: { platform: "android", model: "Pixel 8", osVersion: "14.0", unit: "arn:aws:devicefarm:us-west-2::deviceinstance:U1" },
    },
    replaced_sessions: [],
    automation_name: "UiAutomator2",
    probe: { web_context: "available", web_context_candidates: 1, input_context: null, scale: 1, scale_source: "fixed", appium_version: "2.11.5" },
    timings: {
      acquire_started_at: at, session_created_at: at, session_running_at: at, appium_connected_at: at, probe_done_at: at, ready_at: at,
      warmup_done_at: at, released_at: at,
    },
    acquire_failure: null,
    release_failed: false,
  }, null, 2) + "\n");
});

test("中断释放：撤销令牌并中止当前 act，不给 deleteSession 钩子，不返回链接；重复调用只进入一次", async () => {
  const h = harness();
  await ready(h);
  let actSignal: AbortSignal | undefined;
  const running = h.surface.execute((signal) => { actSignal = signal; return new Promise(() => {}); });
  void running;
  const a = h.surface.release("interrupt");
  const b = h.surface.release("normal");
  assert.strictEqual(a, b);
  const out = await a;
  assert.equal(actSignal?.aborted, true);
  assert.equal(h.guard.shut, 1);
  assert.deepEqual(h.finalizations, [{ mode: "interrupt", hooks: { deleteAppiumSession: null } }]);
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [] });
  // 诊断文件照常写盘，只是不实时上传
  assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText(READY_WEB_DOC));
  assert.deepEqual(h.reportRefCalls, []);
});

test("正常释放进行中收到停止信号：同一次终结升级为中断，尚未开始的 deleteSession 不发、正常诊断上传不做，两者挂住也按时返回", async () => {
  let open!: () => void;
  const gate = new Promise<void>((resolve) => { open = resolve; });
  const hang = () => new Promise<never>(() => {});
  const h = harness({ finalizeGate: gate, deleteSession: hang, toReportRef: hang });
  await ready(h);
  const normal = h.surface.release("normal");
  await settle();
  // 终结已在途、还没走到 deleteSession
  const entered = [{ mode: "normal", hooks: { deleteAppiumSession: "function" } }];
  assert.deepEqual(finalizationsSeen(h), entered);
  const interrupt = h.surface.release("interrupt");
  assert.strictEqual(interrupt, normal);  // 同一个终结任务，不重新进入
  open();
  const out = await within(interrupt, 2000, "升级为中断后的释放");
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [] });
  assert.deepEqual(finalizationsSeen(h), entered);
  // 钩子在升级之后不再发 deleteSession
  assert.deepEqual(h.calls, [...WEB_ACQUIRE_CALLS, "guard.shutdown", "finalizer.finalize:normal"]);
  assert.deepEqual(h.reportRefCalls, []);
  assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText(READY_WEB_DOC));  // 诊断文件照常写盘
});

test("中断释放与升级为中断的释放：device-session.json 交后台队列恰一次，由停止路径的排空带上，不实时上传", async () => {
  const direct = harness();
  await ready(direct);
  await direct.surface.release("interrupt");
  assert.deepEqual(direct.enqueueCalls, [[path.join(direct.deviceDir!, "device-session.json")]]);
  assert.deepEqual(direct.reportRefCalls, []);

  let open!: () => void;
  const gate = new Promise<void>((resolve) => { open = resolve; });
  const upgraded = harness({ finalizeGate: gate });
  await ready(upgraded);
  const normal = upgraded.surface.release("normal");
  await settle();
  void upgraded.surface.release("interrupt");
  open();
  await within(normal, 2000, "升级为中断后的释放");
  assert.deepEqual(upgraded.enqueueCalls, [[path.join(upgraded.deviceDir!, "device-session.json")]]);
  assert.deepEqual(upgraded.reportRefCalls, []);

  const plain = harness();
  await ready(plain);
  await plain.surface.release("normal");
  assert.deepEqual(plain.enqueueCalls, []);  // 正常模式实时上传、得到链接，不进队列
  assert.deepEqual(plain.reportRefCalls, [path.join(plain.deviceDir!, "device-session.json")]);
});

test("deleteSession 已在途时收到停止信号：不打断它（由终结块的 5 秒上限封顶），仍跳过正常诊断上传", async () => {
  let finishDelete!: () => void;
  const deleting = new Promise<void>((resolve) => { finishDelete = resolve; });
  const h = harness({ deleteSession: () => deleting });
  await ready(h);
  const normal = h.surface.release("normal");
  await settle();
  const released = [...WEB_ACQUIRE_CALLS, "guard.shutdown", "finalizer.finalize:normal", "appium.deleteSession"];
  assert.deepEqual(h.calls, released, "deleteSession 已在途");
  void h.surface.release("interrupt");
  let settled = false;
  void normal.then(() => { settled = true; });
  await settle();
  assert.equal(settled, false, "在途的 deleteSession 落定之前释放不应返回");
  finishDelete();
  const out = await within(normal, 2000, "deleteSession 在途时升级的释放");
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [] });
  assert.deepEqual(h.reportRefCalls, []);
  assert.deepEqual(h.calls, released, "deleteSession 恰一次");
});

test("正常诊断上传在途时收到停止信号：不打断上传；上传失败即把 device-session.json 交后台队列恰一次、不返回链接，上传成功则不入队", async () => {
  for (const upload of ["fails", "succeeds"] as const) {
    let entered!: () => void;
    const inUpload = new Promise<void>((resolve) => { entered = resolve; });
    let finish!: (outcome: { ref: string } | { error: Error }) => void;
    const h = harness({
      toReportRef: () => {
        entered();
        return new Promise<string>((resolve, reject) => {
          finish = (o) => ("ref" in o ? resolve(o.ref) : reject(o.error));
        });
      },
    });
    await ready(h);
    const file = path.join(h.deviceDir!, "device-session.json");
    const normal = h.surface.release("normal");
    await inUpload;
    assert.strictEqual(h.surface.release("interrupt"), normal, upload);  // 同一个终结任务
    await settle();
    assert.deepEqual(h.enqueueCalls, [], `${upload}：上传落定之前不入队`);
    const ref = "s3://bucket/device-session.json";
    finish(upload === "fails" ? { error: new Error("socket hang up") } : { ref });
    const out = await within(normal, 2000, `诊断上传在途时升级的释放（${upload}）`);
    assert.deepEqual(h.reportRefCalls, [file], upload);
    if (upload === "fails") {
      assert.deepEqual(out, { releaseFailed: false, reportRefs: [] }, upload);
      assert.deepEqual(h.enqueueCalls, [[file]], upload);
      assert.deepEqual(h.logs, [READY_WEB_LOG, "worker: 设备诊断文件没能上传（不影响判定）：Error: socket hang up"], upload);
    } else {
      assert.deepEqual(h.enqueueCalls, [], upload);
      assert.deepEqual(out, { releaseFailed: false, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] }, upload);
      assert.deepEqual(h.logs, [READY_WEB_LOG], upload);
    }
    await h.surface.release("interrupt");  // 重复调用返回同一结果，不再入队
    assert.deepEqual(h.enqueueCalls, upload === "fails" ? [[file]] : [], upload);
  }
});

test("正常诊断上传失败而没有收到停止信号：只记一行日志、不入队，不返回链接", async () => {
  const h = harness({ toReportRef: async () => { throw new Error("socket hang up"); } });
  await ready(h);
  const out = await h.surface.release("normal");
  assert.deepEqual(out, { releaseFailed: false, reportRefs: [] });
  assert.deepEqual(h.enqueueCalls, []);
  assert.deepEqual(h.logs, [READY_WEB_LOG, "worker: 设备诊断文件没能上传（不影响判定）：Error: socket hang up"]);
});

test("执行前失败在 Appium 会话建成之前：正常释放不给 deleteSession 钩子；释放未确认如实返回", async () => {
  const h = harness({ connectOutcomes: [{ kind: "terminated", termination: { errorType: "precheck_failed", message: "x" } }] });
  const r = await h.surface.acquire();
  assert.deepEqual(r, { ready: false, termination: { errorType: "precheck_failed", message: "x" } });
  h.setFinalizeResult({ releaseFailed: true, sessionEventLost: false });
  const out = await h.surface.release("normal");
  assert.deepEqual(out, { releaseFailed: true, reportRefs: [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] });
  assert.deepEqual(h.finalizations, [{ mode: "normal", hooks: { deleteAppiumSession: null } }]);
  // 会话已到 RUNNING，Appium 没有建成
  assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)), sessionFileText({
    ...READY_WEB_DOC,
    automation_name: null, probe: null,
    timings: { ...READY_WEB_DOC.timings, appium_connected_at: null, probe_done_at: null, ready_at: null },
    acquire_failure: { error_type: "precheck_failed", message: "x" },
    release_failed: true,
  }));
});

test("有会话事件没能写出：release 给出 releaseFailed（退出码 1），device-session.json 的 release_failed 只记释放本身", async () => {
  const cases: [{ releaseFailed: boolean; sessionEventLost: boolean }, boolean][] = [
    [{ releaseFailed: false, sessionEventLost: true }, true],
    [{ releaseFailed: true, sessionEventLost: true }, true],
    [{ releaseFailed: false, sessionEventLost: false }, false],
  ];
  for (const [result, exitFailed] of cases) {
    const what = JSON.stringify(result);
    for (const mode of ["normal", "interrupt"] as const) {
      const h = harness();
      await ready(h);
      h.setFinalizeResult(result);
      const out = await h.surface.release(mode);
      // 正常模式实时上传得到链接，中断模式不返回链接
      assert.deepEqual(out, {
        releaseFailed: exitFailed, reportRefs: mode === "normal" ? [{ kind: "device_session", ref: "s3://bucket/device-session.json" }] : [],
      }, `${what} ${mode}`);
      assert.equal(readText(path.join(h.deviceDir!, DEVICE_SESSION_FILE)),
        sessionFileText({ ...READY_WEB_DOC, release_failed: result.releaseFailed }), `${what} ${mode}`);
    }
  }
});

// ---- 主流程：会话事件没能写出（runScope 的四个出口，真实的会话块与终结块）----

type ScopeExit = "normal" | "termination" | "warmup" | "signal";

/** 经 runScope 与设备接缝执行一个 scope：会话块与终结块是真实实现（Device Farm 是假的 API），其余部件是假的。failTypes 里的事件类型
 *  写出时抛出（模拟事件库写入失败），其余事件照常写出。exit 选 runScope 的出口：正常收尾、scope 终止（Appium 建连给出执行前
 *  失败）、会话预热失败、停止信号（第一个 AI 动作执行时到达）。接缝的时钟固定在 harness 的起点，device-session.json 里的时刻与
 *  observedS 因此是确定的。交回各条出口的整份：退出码、进程退出码、写成的事件、写失败的事件类型、接缝的日志、runScope 写到标准
 *  错误的全文、Device Farm 调用与 device-session.json 的全文。 */
async function runScopeWithRealSessions(failTypes: readonly string[], exit: ScopeExit) {
  const stored: Record<string, unknown>[] = [];
  const failed: string[] = [];
  const logs: string[] = [];
  const farm: string[] = [];
  let stopped = false;
  const api: DeviceFarmApi = {
    async listDevices() {
      return { devices: [{
        arn: "arn:aws:devicefarm:us-west-2::device:PIXEL", os: "14.0", platform: "ANDROID", formFactor: "PHONE",
        remoteAccessEnabled: true, fleetType: "PUBLIC", availability: "HIGHLY_AVAILABLE", model: "Pixel 8",
      }] };
    },
    async createRemoteAccessSession(input) { farm.push("create"); return { arn: ARN1, name: input.name, status: "PENDING" }; },
    async getRemoteAccessSession(arn) {
      farm.push("get");
      return { arn, status: stopped ? "STOPPING" : "RUNNING", endpoints: { remoteDriverEndpoint: ENDPOINT } };
    },
    async stopRemoteAccessSession(arn) { farm.push("stop"); stopped = true; return { arn, status: "STOPPING" }; },
    async listRemoteAccessSessions() { farm.push("listSessions"); return { remoteAccessSessions: [] }; },
  };
  let onSignal: (() => void) | undefined;
  const appiumSession = {
    exec: { activateApp: async () => {}, terminateApp: async () => {}, queryAppState: async () => APP_STATE.FOREGROUND },
    automationName: "UiAutomator2", platformVersion: "14", context: "NATIVE_APP",
    async currentContext() { return this.context; },
    async switchToNative() { this.context = "NATIVE_APP"; },
    async probeScreenshot() {},
    async pageSource() { return "<hierarchy/>"; },
    async readWebAddress() { return { url: "https://shop.example/" }; },
    async withWebContext<T>(_d: Browser, fn: () => Promise<T> | T) { return fn(); },
    async openUrl() {},
    async deleteSession() {},
  };
  const parts = (e: DevicePartsEnv): DeviceParts => {
    const sessions = createDeviceFarmSessions(e, { api, runId: "run-1" });
    return {
      sessions,
      finalizer: createDeviceFinalizer(sessions),
      appium: {
        async connect() {
          return exit === "termination"
            ? { kind: "terminated", termination: { errorType: "precheck_failed", message: "应用启动即退出" } }
            : { kind: "connected", session: appiumSession as unknown as AppiumSession };
        },
      },
      probe: {
        async run() {
          return { ok: true, value: {
            webContext: "available", webContextCandidates: 1, inputContext: null, scale: 1, scaleSource: "fixed", appiumVersion: "2.11.5",
          } };
        },
      },
      adapters: { select() { return { async deepLink() {}, extractControls() { return { items: [], total: 0, truncated: false }; } }; } },
      guards: { create() { return { driver: { guarded: true } as unknown as Browser, openWindow() {}, closeWindow() { return null; }, shutdown() {} }; } },
      agents: {
        create() {
          return {
            aiAct: async () => { if (exit === "signal") onSignal!(); },
            aiBoolean: async () => true,
            destroy: async () => {},
          } as never;
        },
      },
      warmup: { async run() { return exit === "warmup" ? { errorType: "precheck_failed", message: "预热地址打不开" } : null; } },
      appStore: {
        async head() { return { presence: "present", region: "us-west-2", redirected: false }; },
        async presign() { return "https://s3.example/x"; },
      },
    };
  };
  const artifactRoot = fs.mkdtempSync(path.join(os.tmpdir(), "device-scope-"));
  let exitCode: number | undefined;
  let rc: number | undefined;
  // runScope 自己的诊断行经模块级的日志函数写到本进程的标准错误，接缝的日志经上面注入的出口写出：两处都取回整份
  const stderr = await captureStderr(async () => { rc = await runScope({
    ...makeJob({ device: "android", uiKind: "web" }, 600),
    scenarios: [{ id: `${SCOPE_ID}:1`, name: "s", steps: [{ index: 0, keyword: "When", text: "点击登录" }] }],
  } as never, {
    emit: async (ev) => {
      if (failTypes.includes(String(ev.type))) {
        failed.push(String(ev.type));
        throw Object.assign(new Error("socket hang up"), { code: "ECONNRESET" });
      }
      stored.push(ev);
    },
    uploader: {
      snapshotReport: async () => {}, drain: async () => true, pendingNoun: () => "证据截图", flushAndCleanup: async () => {},
      toReportRef: async (p: string) => `s3://bucket/${path.basename(p)}`, refFor: (p: string) => `s3://bucket/${path.basename(p)}`,
      enqueue: () => {}, snapshotLogs: async () => {},
    } as never,
    warmupUrl: exit === "warmup" ? "https://tunnel.example/.well-known/gherkai-tunnel-auth" : null,
    createSurface: async (deps) => createDeviceSurface(
      { ...deps, artifactRoot, log: (line: string) => { logs.push(line); }, agentOpts: { generateReport: false, persistExecutionDump: false } as never },
      { parts, now: () => 1_000_000, env: {}, processEvents: { on() {}, off() {} }, appTiming: { sleep: async () => {} } },
    ),
    installSignalHandler: (h) => { onSignal = h; },
    exit: (code) => { exitCode = code; },
  }); });
  const sessionFile = readText(path.join(artifactRoot, "device", SCOPE_DIRS[SCOPE_ID], DEVICE_SESSION_FILE));
  return { rc: rc!, exitCode, stored, failed, logs, stderr, farm, sessionFile };
}

test("主流程：会话事件没能写出时四个出口都照常释放（Stop 恰一次）并以 1 退出，device-session.json 的 release_failed 只记释放本身；事件都写出时以 0 退出", async () => {
  // 第三项是两条会话事件各自写成与否（期望由它拼出）
  const cases: [string, string[], { opened: boolean; closed: boolean }][] = [
    ["none", [], { opened: true, closed: true }],
    ["opened", ["session_opened"], { opened: false, closed: true }],
    ["closed", ["session_closed"], { opened: true, closed: false }],
    ["both", ["session_opened", "session_closed"], { opened: false, closed: false }],
  ];
  const scenarioId = `${SCOPE_ID}:1`;
  const started = [
    { type: "scope_started", scopeId: SCOPE_ID, sessionId: ARN1 },
    { type: "scenario_started", scenarioId },
    { type: "step_started", scenarioId, stepIndex: 0 },
  ];
  const reportRefs = [{ kind: "device_session", ref: "s3://bucket/device-session.json" }];
  const errorDone = (message: string) => (
    { type: "scope_done", scopeId: SCOPE_ID, sessionId: ARN1, status: "error", errorType: "precheck_failed", message, reportRefs });
  // 各出口写成的整份事件序列，opened / closed 是写成的那两条会话事件（写失败的不在其中）：停止信号路径进入终结之后不发 scope_done
  // （ADR 0051 决策 5 阶段 1），其余出口照发
  const events = (exit: ScopeExit, opened: unknown[], closed: unknown[]): unknown[] => ({
    normal: [
      ...opened, ...started,
      { type: "step_done", scenarioId, stepIndex: 0, status: "passed" }, { type: "scenario_done", scenarioId, status: "passed" },
      ...closed, { type: "scope_done", scopeId: SCOPE_ID, sessionId: ARN1, reportRefs },
    ],
    termination: [...opened, ...closed, errorDone("应用启动即退出")],
    warmup: [...opened, ...closed, errorDone("预热地址打不开")],
    signal: [...opened, ...started, ...closed],
  })[exit];
  // Device Farm 调用：等到 RUNNING 的 Get；正常模式释放时 Appium 会话建成过就先 Get 一次再决定 deleteSession；释放阶段的 Get 与 Stop
  const farm: Record<ScopeExit, string[]> = {
    normal: ["create", "get", "get", "get", "stop"],
    termination: ["create", "get", "get", "stop"],
    warmup: ["create", "get", "get", "get", "stop"],
    signal: ["create", "get", "get", "stop"],
  };
  const session = { arn: ARN1, name: REAL_SESSION_NAME, device: REAL_SESSION_DEVICE };
  const docs: Record<ScopeExit, unknown> = {
    normal: { ...READY_WEB_DOC, session },
    termination: {
      ...READY_WEB_DOC, session, automation_name: null, probe: null,
      timings: { ...READY_WEB_DOC.timings, appium_connected_at: null, probe_done_at: null, ready_at: null },
      acquire_failure: { error_type: "precheck_failed", message: "应用启动即退出" },
    },
    warmup: {
      ...READY_WEB_DOC, session, timings: { ...READY_WEB_DOC.timings, warmup_done_at: AT },
      acquire_failure: { error_type: "precheck_failed", message: "预热地址打不开" },
    },
    signal: { ...READY_WEB_DOC, session },
  };
  const lostLog = (type: string) =>
    `worker: 会话事件 ${type} 未能发出（退出码将为 1），需要时请在设备控制台按会话名 ${REAL_SESSION_NAME} 核对：Error: socket hang up`;
  // runScope 自己写到标准错误的整份：正常收尾不写；scope 终止与预热失败各一行结论；停止信号写开始释放与收尾完成两行，有会话事件
  // 没能写出时收尾那一行带 (WITH FAILURE)
  const stderr = (exit: ScopeExit, lost: boolean): string => ({
    normal: "",
    termination: "worker: target not ready — precheck_failed: 应用启动即退出\n",
    warmup: "worker: tunnel warmup failed — precheck_failed: 预热地址打不开\n",
    signal: "worker: signal received, releasing session(s)\n"
      + `worker: session shutdown complete after signal${lost ? " (WITH FAILURE)" : ""}\n`,
  })[exit];
  for (const exit of ["normal", "termination", "warmup", "signal"] as const) {
    for (const [what, failTypes, written] of cases) {
      const label = `${exit}/${what}`;
      const r = await runScopeWithRealSessions(failTypes, exit);
      const lost = failTypes.length > 0;
      assert.deepEqual(r.failed, failTypes, label);
      assert.deepEqual(r.stored, events(exit, written.opened ? [REAL_OPENED] : [], written.closed ? [REAL_CLOSED] : []), label);
      // 日志：写失败的事件各一行（session_opened 在就绪之前、session_closed 在之后）；建连就给出执行前失败时没有就绪那一行
      assert.deepEqual(r.logs, [
        ...(written.opened ? [] : [lostLog("session_opened")]),
        ...(exit === "termination" ? [] : [READY_WEB_LOG]),
        ...(written.closed ? [] : [lostLog("session_closed")]),
      ], label);
      assert.equal(r.stderr, stderr(exit, lost), label);
      assert.deepEqual(r.farm, farm[exit], label);
      assert.equal(r.rc, lost ? 1 : 0, label);
      // 停止信号的收尾序列以同一个退出码结束进程，其余出口不经它
      assert.equal(r.exitCode, exit === "signal" ? (lost ? 1 : 0) : undefined, label);
      assert.equal(r.sessionFile, sessionFileText(docs[exit]), label);
    }
  }
});

test("进程级兜底只在 acquire 开始后注册，触发时请求进入终结，释放后摘除", async () => {
  const h = harness();
  assert.equal(h.processListeners.size, 0);
  await ready(h);
  assert.deepEqual([...h.processListeners.keys()].sort(), ["uncaughtException", "unhandledRejection"]);
  h.processListeners.get("unhandledRejection")!(new Error(`newSession 超时 ${ENDPOINT}`));
  assert.equal(h.finalizationRequests, 1);
  await h.surface.release("interrupt");
  assert.equal(h.processListeners.size, 0);
});

test("进程级兜底只触发一次：第二个未处理异常不再记日志、不再请求终结（父进程死亡后日志写失败会再抛未捕获异常）", async () => {
  const h = harness();
  await ready(h);
  h.processListeners.get("uncaughtException")!(new Error("write EPIPE"));
  h.processListeners.get("uncaughtException")!(new Error("write EPIPE"));
  h.processListeners.get("unhandledRejection")!(new Error("newSession 超时"));
  assert.equal(h.finalizationRequests, 1);
  // 只为第一个未处理的异常记一行
  assert.deepEqual(h.logs, [READY_WEB_LOG, "worker: 出现未处理的异常，开始释放远程访问会话：Error: write EPIPE"]);
  await h.surface.release("interrupt");
});

test("释放后内建导航的私有通道被撤销，下一个接缝可以重新注入", async () => {
  const first = harness();
  await ready(first);
  await first.surface.release("normal");
  const second = harness();
  await ready(second);  // 注入未撤销时这里会抛出
  await second.surface.release("normal");
});

// ---- 构造期 ----

/** 缺本次运行编号时构造即抛出的错误（接缝与缺省装配同一句）。 */
const MISSING_RUN_ID = plainError(
  "缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话或远程访问会话命名。worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。");

test("构造期：重规划上限缺省 12，env 覆盖为正整数，非法值即抛出并点名该键", () => {
  const base = { generateReport: true, persistExecutionDump: true } as never;
  // 返回值整份比对：构造项原样保留，只补上重规划上限
  const withLimit = (replanningCycleLimit: number) => ({ generateReport: true, persistExecutionDump: true, replanningCycleLimit });
  assert.deepEqual(deviceAgentOpts(base, {}), withLimit(DEVICE_REPLANNING_CYCLE_LIMIT));
  assert.deepEqual(deviceAgentOpts(base, { [REPLANNING_LIMIT_ENV]: "20" }), withLimit(20));
  // 与 worker 启动期的校验同一读法（limits 的 replanningCycleLimit）：前导零与首尾空白按 SDK 的读法忽略，启动时放行的值这里不另拒
  assert.deepEqual(deviceAgentOpts(base, { [REPLANNING_LIMIT_ENV]: " 012 " }), withLimit(12));
  // 非法值抛出的恰是 Error、说明是整句、没有自有属性，也不带归类标记
  const throwsInvalid = (fn: () => unknown, value: string) => assert.throws(fn, (e) => {
    assert.deepEqual(withClassification(e), {
      ...plainError(`环境变量 MIDSCENE_REPLANNING_CYCLE_LIMIT 的值 ${JSON.stringify(value)} 不是正整数；请改为正整数（设备目标上缺省为 12），或删除这个环境变量`),
      classification: null,
    }, JSON.stringify(value));
    return true;
  });
  for (const bad of ["0", "-1", "1.5", "abc", "", "1e3"]) throwsInvalid(() => deviceAgentOpts(base, { [REPLANNING_LIMIT_ENV]: bad }), bad);
  throwsInvalid(() => harness({ env: { [REPLANNING_LIMIT_ENV]: "x" } }), "x");
});

test("构造期：不注入部件时用缺省装配，只组装、不发事件；缺本次运行编号时同步抛出并点名该键；桌面目标不能构造设备接缝", () => {
  const emitted: Record<string, unknown>[] = [];
  const logs: string[] = [];
  const deps = {
    job: makeJob({ device: "android", uiKind: "web" }, 600), emit: async (e) => { emitted.push(e); }, log: (l) => { logs.push(l); },
    agentOpts: {} as never, uploader: {} as never, artifactRoot: undefined, requestFinalization: () => {},
  } satisfies SurfaceDeps;
  const surface = createDeviceSurface(deps, { env: { [RUN_ID_ENV]: "run-1" } });
  assert.equal(surface.sessionId(), null);
  assert.deepEqual([emitted, logs], [[], []]);
  // 本次运行编号只从构造项的 env 读：进程 env 里有值也不顶替
  const saved = process.env[RUN_ID_ENV];
  process.env[RUN_ID_ENV] = "run-from-process";
  try {
    assert.deepStrictEqual(thrown(() => createDeviceSurface(deps, { env: {} })), MISSING_RUN_ID);
  } finally {
    if (saved === undefined) delete process.env[RUN_ID_ENV]; else process.env[RUN_ID_ENV] = saved;
  }
  const desktop = { ...deps, job: { ...deps.job, target: { device: "desktop", uiKind: "web" }, deviceRequest: null } };
  assert.deepStrictEqual(thrown(() => createDeviceSurface(desktop, { env: { [RUN_ID_ENV]: "run-1" } })),
    plainError('这个 job 的测试目标不是移动设备（设备 "desktop"，界面类型 "web"）'));
});

// ---- 会话事件的线上形状（与 core 的协议解码逐条对照） ----

test("session_opened：三种来源的形状；attempted 只带会话名，空名与 attempted 带 sessionId 或 device 都拒绝", () => {
  const device = { platform: "ios" as const, model: "iPhone 15", osVersion: "18.6", unit: null };
  assert.deepEqual(sessionOpenedEvent("s", { sessionId: ARN1, name: "n", origin: "created", device }),
    { type: "session_opened", scopeId: "s", sessionId: ARN1, name: "n", origin: "created", device });
  assert.deepEqual(sessionOpenedEvent("s", { sessionId: ARN1, name: "n", origin: "discovered" }),
    { type: "session_opened", scopeId: "s", sessionId: ARN1, name: "n", origin: "discovered" });
  // 结果未知的尝试不带设备信息：core 不核这一项（ADR 0024「事件的读法」条「不核」一段），由 sessionOpenedEvent 拒绝、本例核这一分支。
  // 省掉 device 与写成 null 同样接受，写出的事件都不带 device 键
  for (const fact of [{ sessionId: null, name: "n", origin: "attempted" as const },
                      { sessionId: null, name: "n", origin: "attempted" as const, device: null }]) {
    assert.deepEqual(sessionOpenedEvent("s", fact), { type: "session_opened", scopeId: "s", sessionId: null, name: "n", origin: "attempted" });
  }
  assert.deepStrictEqual(thrown(() => sessionOpenedEvent("s", { sessionId: null, name: "", origin: "attempted" })),
    plainError("session_opened 缺会话名：会话名是配对键的回退，必须非空"));
  const attemptedOnlyName = plainError("session_opened 的 attempted 只带会话名：sessionId 须为 null、不带 device");
  assert.deepStrictEqual(thrown(() => sessionOpenedEvent("s", { sessionId: ARN1, name: "n", origin: "attempted" })), attemptedOnlyName);
  assert.deepStrictEqual(thrown(() => sessionOpenedEvent("s", { sessionId: null, name: "n", origin: "attempted", device })), attemptedOnlyName);
});

test("session_closed：observedS 为数值或 null（null 不改成 0），providerMinutes 可缺；同一会话只发一条", async () => {
  assert.deepEqual(sessionClosedEvent("s", { sessionId: ARN1, name: "n", release: "confirmed", observedS: null }),
    { type: "session_closed", scopeId: "s", sessionId: ARN1, name: "n", release: "confirmed", observedS: null });
  assert.deepEqual(
    sessionClosedEvent("s", { sessionId: null, name: "n", release: "unconfirmed", observedS: 3.5, providerMinutes: { total: 2, metered: 2, unmetered: 0 } }),
    { type: "session_closed", scopeId: "s", sessionId: null, name: "n", release: "unconfirmed", observedS: 3.5, providerMinutes: { total: 2, metered: 2, unmetered: 0 } });
  assert.deepStrictEqual(thrown(() => sessionClosedEvent("s", { sessionId: ARN1, name: "n", release: "confirmed", observedS: Number.NaN })),
    plainError("session_closed 的 observedS 须为有限数值或 null，收到 NaN"));
  const out: Record<string, unknown>[] = [];
  const sink = sessionEventSink("s", async (e) => { out.push(e); });
  await sink.closed({ sessionId: ARN1, name: "n", release: "unconfirmed", observedS: null });
  await sink.closed({ sessionId: ARN1, name: "n", release: "confirmed", observedS: 1 });
  await sink.closed({ sessionId: null, name: "attempt", release: "unconfirmed", observedS: null });
  await sink.closed({ sessionId: null, name: "attempt", release: "unconfirmed", observedS: null });
  // 每个会话（有 ARN 的按 ARN、结果未知的按会话名）只写第一条
  assert.deepEqual(out, [
    { type: "session_closed", scopeId: "s", sessionId: ARN1, name: "n", release: "unconfirmed", observedS: null },
    { type: "session_closed", scopeId: "s", sessionId: null, name: "attempt", release: "unconfirmed", observedS: null },
  ]);
});

test("device-session.json 的文件名与它作为报告链接的类别（契约值，别处的用例经这两个常量读写）", () => {
  assert.equal(DEVICE_SESSION_FILE, "device-session.json");
  assert.equal(DEVICE_SESSION_REPORT_KIND, "device_session");
});

// ---- 缺省装配（device/parts.mts）----

function partsEnv(processEnv: NodeJS.ProcessEnv): DevicePartsEnv {
  return {
    job: makeJob({ device: "android", uiKind: "app" }, 600), log: () => {}, now: Date.now, processEnv,
    events: sessionEventSink(SCOPE_ID, async () => {}),
  };
}

test("缺省装配：适配器按会话回报的 automationName 选出两种驱动（不分大小写、每次一个新实例），没有对应的为 null", () => {
  const parts = defaultDeviceParts(partsEnv({ [RUN_ID_ENV]: "run-1" }));
  const android = parts.adapters.select("UiAutomator2");
  assert.equal(android?.automationName, "UiAutomator2");
  assert.equal(android?.device, "android");
  assert.equal(parts.adapters.select("xcuitest")?.device, "ios");
  assert.equal(parts.adapters.select("Espresso"), null);
  // 适配器里按会话缓存的结论（如设备不支持打开地址）只属于一个会话
  assert.notEqual(parts.adapters.select("XCUITest"), parts.adapters.select("XCUITest"));
});

test("缺省装配：守卫是命令守卫的构造处；缺本次运行编号时构造即抛出", () => {
  const parts = defaultDeviceParts(partsEnv({ [RUN_ID_ENV]: "run-1" }));
  assert.equal(parts.guards, commandGuardFactory);
  assert.deepStrictEqual(thrown(() => defaultDeviceParts(partsEnv({}))), MISSING_RUN_ID);
});

// 收起键盘的命令报错而键盘已不在时只记一行日志：缺省装配的 Agent 工厂没接上部件环境的日志出口时，生产环境里这类失败既不传出异常、
// 也不留下任何记录。这里按行为核对，不按工厂对象的身份核对。
test("缺省装配：Agent 工厂把部件环境的日志出口交给界面实现，输入后收起键盘的命令报错时恰记一行", async () => {
  const lines: string[] = [];
  const parts = defaultDeviceParts({ ...partsEnv({ [RUN_ID_ENV]: "run-1" }), log: (line) => lines.push(line) });
  const adapter = parts.adapters.select("UiAutomator2");
  assert.ok(adapter);
  const driver = {
    execute: async () => null,
    hideKeyboard: async () => { throw new Error("The software keyboard cannot be hidden"); },
    isKeyboardShown: async () => false,  // 命令报错但键盘已不在：只记日志、动作照常完成
  } as unknown as Browser;
  const agent = parts.agents.create({
    driver, adapter, device: "android", scale: 1, inputContext: null,
    session: { withWebContext: async (_d: Browser, fn: () => unknown) => fn() } as unknown as AppiumSession,
    opts: deviceAgentOpts({} as never, {}),
  });
  const input = agent.interface.actionSpace().find((a) => a.name === "Input");
  assert.ok(input, "动作集里应有 Input");
  await input.call({ value: "x", autoDismissKeyboard: true }, {} as never);
  assert.deepEqual(lines, ["worker: 输入后收起键盘的收起命令报错：Error: The software keyboard cannot be hidden"]);
});

// 镜像里的设备依赖冒烟（engines/midscene/Dockerfile）只 import dist/device/surface.mjs、不调用任何导出：它能拦住依赖没装进镜像，
// 前提是接缝模块的静态 import 闭包带到这三个包（ADR 0052 决策 3、7）。presigner 只由应用启停块（device/app.mts）import，经缺省
// 装配进入闭包。缺省装配一旦改成动态加载，冒烟就会在缺依赖时照样通过。
test("接缝模块的静态加载闭包带到 WebdriverIO、Device Farm SDK 与 S3 预签名包（镜像冒烟只 import 这个模块）", () => {
  const visited = new Set<string>();
  const packages = new Set<string>();
  const walk = (file: string): void => {
    if (visited.has(file)) return;
    visited.add(file);
    const sf = ts.createSourceFile(file, fs.readFileSync(file, "utf-8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
    for (const stmt of sf.statements) {
      if (!ts.isImportDeclaration(stmt) || !ts.isStringLiteral(stmt.moduleSpecifier)) continue;
      const clause = stmt.importClause;
      // 类型导入在编译期擦除，不算加载
      if (clause?.isTypeOnly) continue;
      const bindings = clause?.namedBindings;
      if (clause && !clause.name && bindings && ts.isNamedImports(bindings) && bindings.elements.length > 0
        && bindings.elements.every((e) => e.isTypeOnly)) continue;
      const spec = stmt.moduleSpecifier.text;
      if (spec.startsWith(".")) walk(path.resolve(path.dirname(file), spec.replace(/\.mjs$/, ".mts")));
      else packages.add(spec);
    }
  };
  walk(path.join(import.meta.dirname, "surface.mts"));
  assert.ok(visited.has(path.join(import.meta.dirname, "parts.mts")), "接缝模块应静态 import 缺省装配");
  for (const pkg of ["webdriverio", "@aws-sdk/client-device-farm", "@aws-sdk/s3-request-presigner"]) {
    assert.ok(packages.has(pkg), `静态闭包里应有 ${pkg}，实际 ${[...packages].sort().join(", ")}`);
  }
});

// 应用启停的单测（ADR 0051 决策 9、14；ADR 0052 决策 3「应用启停」块）。运行：npx tsx --test src/device/app.test.mts。
//
// 两层：存在性检查与预签名用真的 S3Client，只把网络层换成本地的请求处理器（离线、不连 AWS），这样 HeadObject 的错误形态（含
// 跨区域的 301 与响应头）与预签名地址的形态都是 SDK 的真实行为，不是 fake 自己说了算。预签名由官方 presigner 生成：用例固定签名
// 时刻，把整个地址与字面量相比（按区域的主机名与签名范围、有效期、只签 host、查询串里没有记账类参数）；期望里的签名值写下之前
// 按 SigV4 的规则另行算过，测试里不复算，签名与请求形态的一致性由维护 SDK 的一方负责（ADR 0051 决策 9）。启动与重启用记录调用
// 序列的假 driver。
import { after, test } from "node:test";
import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import * as os from "node:os";
import { Readable } from "node:stream";
import { S3Client, S3ServiceException } from "@aws-sdk/client-s3";
import {
  APP_LAUNCH_SELF_EXIT_MESSAGE, APP_OBJECT_FORBIDDEN_MESSAGE, APP_OBJECT_MISSING_MESSAGE, APP_STATE,
  appHandle, checkAppObject, launchApp, presignAppObject, s3AppObjectStore,
  type AppControl, type AppObjectStore,
} from "./app.mjs";
import { APP_PRESIGN_EXPIRES_S, LAUNCH_SAMPLE_COUNT, LAUNCH_SAMPLE_INTERVAL_MS } from "./limits.mjs";
import { attachClassification, readClassification, type StepClassification } from "../worker/surface.mjs";
import { redactSecrets } from "../lib/redact.mjs";

// 本文件里的 S3 客户端不读宿主的 AWS 配置：SDK 从 AWS_ 开头的环境变量与共享配置文件补全没有显式给出的客户端选项（双栈与 FIPS 端点、
// 自定义端点、响应校验和等），它们改变请求的主机名与预签名地址的查询串，整份比对的结果因此会随执行测试的机器而变。载入时移除宿主的
// AWS_ 环境变量，把共享的配置文件与凭证文件指向空设备（区域与凭证由用例构造客户端时显式给出），结束时恢复宿主的值。
const hostAwsEnv = Object.fromEntries(Object.entries(process.env).filter(([name]) => name.startsWith("AWS_")));
for (const name of Object.keys(hostAwsEnv)) delete process.env[name];
Object.assign(process.env, { AWS_CONFIG_FILE: os.devnull, AWS_SHARED_CREDENTIALS_FILE: os.devnull });
after(() => {
  for (const name of Object.keys(process.env)) if (name.startsWith("AWS_")) delete process.env[name];
  Object.assign(process.env, hostAwsEnv);
});

const LOC = { bucket: "gherkai-artifacts-123456789012-us-west-2", key: "apps/9f2c/shop-debug (1).apk" };
const FAKE_CREDS = { accessKeyId: "AKIDEXAMPLE", secretAccessKey: "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY" };

/** 网络层收到的一次请求：方法、协议、主机名、路径、查询参数与截止信号的名字。请求头由 SDK 生成（签名与 x-amz-date 随签名时刻、
 *  amz-sdk-invocation-id 随机、user-agent 随运行环境），不出自本模块交给 SDK 的输入，不记。 */
interface SeenRequest { method: string; protocol: string; hostname: string; path: string; query: unknown; abortSignal: string | undefined }

// 用例交给被测函数的截止信号按同一性记名：信号是对象，深比较认不出两个状态相同的不同信号
const signalNames = new WeakMap<object, string>();
function named<T extends AbortSignal>(name: string, signal: T): T {
  signalNames.set(signal, name);
  return signal;
}
const signalName = (signal: unknown): string | undefined =>
  signal === undefined ? undefined : signalNames.get(signal as object) ?? "用例没有交出的信号";

// 给使用方看的消息整句
const MISSING = "安装包已不在存储桶里，请重新提交";
const FORBIDDEN =
  "没有读取安装包的权限，存储桶拒绝了读取请求：使用云端后端时，读取安装包的是部署建立的 worker 任务角色，" +
  "请部署方确认它能读取产物桶里的这个安装包；" +
  "使用本机后端时请确认当前凭证以及应用桶的访问策略和加密密钥允许读取这个安装包。核对后重新提交";
const REGION_UNKNOWN = "应用桶所在的区域无法确定：存储服务返回了重定向却没有给出可用的区域；请确认应用桶名正确、桶仍然存在后重试";
const LAUNCH_SELF_EXIT = "应用启动后立即自行退出，通常是应用带有运行环境检测；请提供关闭检测的测试包";
const RESTART_SELF_EXIT = "应用重新启动后立即自行退出，未能回到刚启动时的界面；请检查应用是否在启动时崩溃，或带有运行环境检测";

// HeadObject 发往的两个区域的主机名与应用键编码后的路径
const WEST_HOST = `${LOC.bucket}.s3.us-west-2.amazonaws.com`;
const EAST_HOST = `${LOC.bucket}.s3.us-east-1.amazonaws.com`;
const KEY_PATH = "/apps/9f2c/shop-debug%20%281%29.apk";
/** 对应用键的一次 HEAD：没有查询参数，带着用例记名为 signal 的截止信号。 */
const head = (hostname: string, signal: string): SeenRequest =>
  ({ method: "HEAD", protocol: "https:", hostname, path: KEY_PATH, query: {}, abortSignal: signal });

/** 本模块自己构造的错误整份：确切类型、整句，没有归类标记（区域无法确定的错误不带）。 */
function plainError(type: ErrorConstructor, message: string) {
  return (e: unknown) => {
    assert.deepStrictEqual({ type: (e as Error).constructor, message: (e as Error).message, classification: readClassification(e) },
      { type, message, classification: null });
    return true;
  };
}

// 预签名的签名时刻固定在 2026-12-07T01:02:03Z：地址里的日期与签名随签名时刻而变，固定之后整个地址可以写成字面量
const SIGNED_AT = Date.UTC(2026, 11, 7, 1, 2, 3);
/** 预签名地址的整句：区域、查询串里会话令牌那一项与签名之外的部分各次相同。 */
const presignedUrl = (region: string, signature: string, securityToken?: string): string =>
  `https://${LOC.bucket}.s3.${region}.amazonaws.com${KEY_PATH}?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Content-Sha256=UNSIGNED-PAYLOAD` +
  `&X-Amz-Credential=AKIDEXAMPLE%2F20261207%2F${region}%2Fs3%2Faws4_request&X-Amz-Date=20261207T010203Z&X-Amz-Expires=3600` +
  (securityToken === undefined ? "" : `&X-Amz-Security-Token=${securityToken}`) +
  `&X-Amz-Signature=${signature}&X-Amz-SignedHeaders=host&x-amz-checksum-mode=ENABLED&x-id=GetObject`;

/** 真的 S3Client，网络层换成本地处理器：返回给定状态码的空响应，并记下发出的请求。 */
function offlineClient(statusCode: number, seen: SeenRequest[] = []): S3Client {
  return regionalClient("us-west-2", () => ({ statusCode, headers: {} }), seen);
}

/** 按区域构造的离线客户端：响应由主机名决定（跨区域的 301 带 x-amz-bucket-region 头，与 S3 的真实行为一致）。 */
function regionalClient(
  region: string, respond: (hostname: string) => { statusCode: number; headers: Record<string, string> }, seen: SeenRequest[] = [],
): S3Client {
  return new S3Client({
    region,
    maxAttempts: 1,
    credentials: FAKE_CREDS,
    requestHandler: {
      handle: async (req: { method: string; protocol: string; hostname: string; path: string; query: unknown }, opts?: { abortSignal?: unknown }) => {
        seen.push({
          method: req.method, protocol: req.protocol, hostname: req.hostname, path: req.path, query: req.query,
          abortSignal: signalName(opts?.abortSignal),
        });
        const { statusCode, headers } = respond(req.hostname);
        return { response: { statusCode, headers, body: Readable.from([]) } };
      },
    } as never,
  });
}

/** 桶在 us-east-1、worker 运行在 us-west-2 的 S3 行为：按 us-west-2 主机名发的请求回 301 并给出区域头，按 us-east-1 发的回给定状态码。 */
function crossRegionStore(seen: SeenRequest[], eastStatus = 200, eastHeaders: Record<string, string> = {}) {
  return s3AppObjectStore({
    clientFactory: (region) => regionalClient(region ?? "us-west-2", (hostname) =>
      hostname.includes(".s3.us-west-2.") ? { statusCode: 301, headers: { "x-amz-bucket-region": "us-east-1" } } : { statusCode: eastStatus, headers: eastHeaders },
    seen),
  });
}

// ---- 存在性检查（建会话前，ADR 0051 决策 9）----

test("存在性检查：对象存在时放行并给出桶所在区域（同区域：客户端自己的区域、未经重定向），发出的是对应用键的 HEAD", async () => {
  const seen: SeenRequest[] = [];
  const store = s3AppObjectStore({ client: offlineClient(200, seen) });
  const deadline = named("deadline", AbortSignal.timeout(5_000));
  assert.deepEqual(await checkAppObject(store, LOC, deadline), { ok: true, region: "us-west-2", redirected: false });
  assert.deepStrictEqual(seen, [head(WEST_HOST, "deadline")]);
});

test("存在性检查：404 记 precheck_failed，消息是 ADR 原文「安装包已不在存储桶里，请重新提交」", async () => {
  const store = s3AppObjectStore({ client: offlineClient(404) });
  assert.deepEqual(await checkAppObject(store, LOC, AbortSignal.timeout(5_000)), {
    ok: false, termination: { errorType: "precheck_failed", message: MISSING },
  });
  assert.equal(APP_OBJECT_MISSING_MESSAGE, "安装包已不在存储桶里，请重新提交");
});

test("存在性检查：403 同样记 precheck_failed，消息与 404 不同、说明是权限问题，不引使用者去对齐版本", async () => {
  const store = s3AppObjectStore({ client: offlineClient(403) });
  // 整句说明是权限问题、与 404 的那句不同，不引使用者去对齐版本
  assert.deepEqual(await checkAppObject(store, LOC, AbortSignal.timeout(5_000)),
    { ok: false, termination: { errorType: "precheck_failed", message: FORBIDDEN } });
  // 这一句是固定的常量句：整句的现文另钉一处
  assert.equal(APP_OBJECT_FORBIDDEN_MESSAGE,
    "没有读取安装包的权限，存储桶拒绝了读取请求：使用云端后端时，读取安装包的是部署建立的 worker 任务角色，" +
    "请部署方确认它能读取产物桶里的这个安装包；" +
    "使用本机后端时请确认当前凭证以及应用桶的访问策略和加密密钥允许读取这个安装包。核对后重新提交");
});

test("存在性检查：桶在别的区域时 S3 回 301，按响应头给出的区域重做一次 HEAD，判定照常、放行结果带该区域并标记经过重定向", async () => {
  const seen: SeenRequest[] = [];
  const store = crossRegionStore(seen);
  const deadline = named("deadline", AbortSignal.timeout(5_000));
  assert.deepEqual(await checkAppObject(store, LOC, deadline), { ok: true, region: "us-east-1", redirected: true });
  assert.deepStrictEqual(seen, [
    head(WEST_HOST, "deadline"),
    head(EAST_HOST, "deadline"),
  ]);
  // 重定向之后的 404 / 403 照常判定
  assert.deepEqual(await checkAppObject(crossRegionStore([], 404), LOC, AbortSignal.timeout(5_000)), {
    ok: false, termination: { errorType: "precheck_failed", message: MISSING },
  });
  assert.deepEqual(await checkAppObject(crossRegionStore([], 403), LOC, AbortSignal.timeout(5_000)), {
    ok: false, termination: { errorType: "precheck_failed", message: FORBIDDEN },
  });
});

test("存在性检查：301 却没有区域头，或跟随一次之后仍被重定向，抛出区域无法确定的错误、不再跟随（接缝按未归类的准备失败处置）", async () => {
  const noHeader = s3AppObjectStore({ client: offlineClient(301) });
  await assert.rejects(checkAppObject(noHeader, LOC, AbortSignal.timeout(5_000)), plainError(Error, REGION_UNKNOWN));
  const twiceSeen: SeenRequest[] = [];
  const twice = crossRegionStore(twiceSeen, 301, { "x-amz-bucket-region": "eu-west-1" });
  const deadline = named("deadline", AbortSignal.timeout(5_000));
  await assert.rejects(checkAppObject(twice, LOC, deadline), plainError(Error, REGION_UNKNOWN));
  // 至多两次 HEAD：首次与跟随一次重定向之后的那次
  assert.deepStrictEqual(twiceSeen, [
    head(WEST_HOST, "deadline"),
    head(EAST_HOST, "deadline"),
  ]);
});

test("存在性检查：404 与 403 之外的失败不归类，原样抛给调用方（不当作缺失或无权）", async () => {
  const store = s3AppObjectStore({ client: offlineClient(500) });
  // 抛出的是 SDK 对 500 空响应给出的异常本身：类型、自有字段都是 SDK 的，没有被改写成别的错误，也没有挂归类标记
  await assert.rejects(checkAppObject(store, LOC, AbortSignal.timeout(5_000)), (e: unknown) => {
    assert.deepStrictEqual({ type: (e as Error).constructor, fields: { ...(e as object) }, classification: readClassification(e) }, {
      type: S3ServiceException,
      fields: {
        $fault: "server",
        $retryable: undefined,
        $metadata: {
          httpStatusCode: 500, requestId: undefined, extendedRequestId: undefined, cfId: undefined, attempts: 1, totalRetryDelay: 0,
        },
        name: "Unknown",
        message: "UnknownError",
      },
      classification: null,
    });
    return true;
  });
});

test("存在性检查：调用方的截止信号原样交到 SDK 的网络层，在途的请求可被中止（只作尽力取消；上界是调用方对同一信号的等待，见设备侧接缝）", async () => {
  const seen: SeenRequest[] = [];
  const store = s3AppObjectStore({ client: offlineClient(200, seen) });
  const deadline = named("deadline", AbortSignal.timeout(5_000));
  await checkAppObject(store, LOC, deadline);
  assert.deepStrictEqual(seen, [head(WEST_HOST, "deadline")]);
});

test("存在性检查：截止信号已中止时网络层没有响应，原样抛出（不当作缺失或无权）", async () => {
  const abortError = Object.assign(new Error("Request aborted"), { name: "AbortError" });
  const client = new S3Client({
    region: "us-west-2", maxAttempts: 1, credentials: FAKE_CREDS,
    requestHandler: {
      handle: async (_req: unknown, opts?: { abortSignal?: AbortSignal }) => {
        if (opts?.abortSignal?.aborted) throw abortError;
        return { response: { statusCode: 200, headers: {}, body: Readable.from([]) } };
      },
    } as never,
  });
  const aborted = new AbortController();
  aborted.abort();
  // 抛出的就是网络层抛出的那个异常（SDK 在它上面记下尝试次数），没有挂归类标记
  await assert.rejects(checkAppObject(s3AppObjectStore({ client }), LOC, aborted.signal), (e: unknown) => {
    assert.equal(e, abortError);
    assert.deepStrictEqual({ fields: { ...(e as object) }, classification: readClassification(e) },
      { fields: { name: "AbortError", $metadata: { attempts: 1, totalRetryDelay: 0 } }, classification: null });
    return true;
  });
});

// ---- 预签名（newSession 前，ADR 0051 决策 9）----

test("预签名：GET 应用键，有效期取 limits 的 3600 秒，只签 host，不发任何请求", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: SIGNED_AT });
  const seen: SeenRequest[] = [];
  const store = s3AppObjectStore({ client: offlineClient(200, seen) });
  assert.equal(await presignAppObject(store, LOC, "us-west-2"),
    presignedUrl("us-west-2", "691bcd007b62d3c3e158b3d0b48e75cb9d91ca6854949a13f12d5fbb701e12da"));
  assert.deepStrictEqual(seen, [], "预签名是本地计算，不发请求");
  assert.equal(APP_PRESIGN_EXPIRES_S, 3600);
});

test("预签名：SDK 的记账类请求头不进签名也不进查询串，载荷记 UNSIGNED-PAYLOAD，下载方不必带任何额外请求头", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: SIGNED_AT });
  const store = s3AppObjectStore({ client: offlineClient(200) });
  // 整个地址：只签 host，查询串里没有 amz-sdk-invocation-id、amz-sdk-request、x-amz-user-agent、user-agent
  assert.equal(await presignAppObject(store, LOC, "us-west-2"),
    presignedUrl("us-west-2", "691bcd007b62d3c3e158b3d0b48e75cb9d91ca6854949a13f12d5fbb701e12da"));
});

test("预签名：按存在性检查给出的桶区域签——桶在 us-east-1 时主机名与签名范围都是 us-east-1，不发请求", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: SIGNED_AT });
  const seen: SeenRequest[] = [];
  const store = crossRegionStore(seen);
  const deadline = named("deadline", AbortSignal.timeout(5_000));
  const checked = await checkAppObject(store, LOC, deadline);
  assert.deepStrictEqual(checked, { ok: true, region: "us-east-1", redirected: true });
  assert.equal(await presignAppObject(store, LOC, (checked as { region: string }).region),
    presignedUrl("us-east-1", "14475010e9c98f86182db19c8e056d9d3048479a449039adb6f857a91632cd2c"));
  // 预签名是本地计算，不发请求：记下的只有存在性检查的两次 HEAD
  assert.deepStrictEqual(seen, [
    head(WEST_HOST, "deadline"),
    head(EAST_HOST, "deadline"),
  ]);
});

test("预签名：带会话令牌的凭证把令牌放进查询串", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: SIGNED_AT });
  const client = new S3Client({
    region: "us-west-2", maxAttempts: 1, credentials: { ...FAKE_CREDS, sessionToken: "IQoJb3JpZ2luX2VjEXAMPLE" },
    requestHandler: { handle: async () => { throw new Error("预签名不应发请求"); } } as never,
  });
  assert.equal(await presignAppObject(s3AppObjectStore({ client }), LOC, "us-west-2"),
    presignedUrl("us-west-2", "9ac52ea6d5c0899ce1f356378535e6edfd7996b8d050e73f3ea6fdf73df217a2", "IQoJb3JpZ2luX2VjEXAMPLE"));
});

test("预签名地址是凭证：经脱敏出口后不剩签名、访问密钥与会话令牌（ADR 0051 决策 11）", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: SIGNED_AT });
  const client = new S3Client({
    region: "us-west-2", maxAttempts: 1, credentials: { ...FAKE_CREDS, sessionToken: "IQoJb3JpZ2luX2VjEXAMPLE" },
    requestHandler: { handle: async () => { throw new Error("预签名不应发请求"); } } as never,
  });
  const presigned = await presignAppObject(s3AppObjectStore({ client }), LOC, "us-west-2");
  // 样本里有签名、访问密钥（在 Credential 里）与会话令牌
  assert.equal(presigned,
    presignedUrl("us-west-2", "9ac52ea6d5c0899ce1f356378535e6edfd7996b8d050e73f3ea6fdf73df217a2", "IQoJb3JpZ2luX2VjEXAMPLE"));
  // 脱敏之后三者的值都换成 ***，参数名与其余参数照原样
  assert.equal(redactSecrets(`Request failed: unable to download "${presigned}"`),
    `Request failed: unable to download "https://${WEST_HOST}${KEY_PATH}?X-Amz-Algorithm=AWS4-HMAC-SHA256` +
    "&X-Amz-Content-Sha256=UNSIGNED-PAYLOAD&X-Amz-Credential=***&X-Amz-Date=20261207T010203Z&X-Amz-Expires=3600" +
    "&X-Amz-Security-Token=***&X-Amz-Signature=***&X-Amz-SignedHeaders=host&x-amz-checksum-mode=ENABLED&x-id=GetObject\"");
});

test("预签名：有效期由 presignAppObject 统一取 limits 常量，交给存储面的就是 3600 与调用方给的区域", async () => {
  const calls: unknown[][] = [];
  const store: AppObjectStore = {
    head: async () => ({ presence: "present", region: "us-west-2", redirected: false }),
    presign: async (...args) => { calls.push(args); return "https://example.invalid/app"; },
  };
  assert.equal(await presignAppObject(store, LOC, "eu-west-1"), "https://example.invalid/app");
  assert.deepStrictEqual(calls, [[{ bucket: "gherkai-artifacts-123456789012-us-west-2", key: "apps/9f2c/shop-debug (1).apk" }, 3600, "eu-west-1"]]);
});

// ---- 启动与启动采样（ADR 0051 决策 9、14）----

/** 假 driver 记下的一次调用：命令名与收到的全部实参，以冒号相接。字符串原样，截止信号写它的名字，其余写成 JSON（没有给出的写 undefined）。 */
function callOf(name: string, args: unknown[]): string {
  const text = (a: unknown) =>
    typeof a === "string" ? a : a instanceof AbortSignal ? signalName(a)! : a === undefined ? "undefined" : JSON.stringify(a);
  return [name, ...args.map(text)].join(":");
}

/** 记录调用序列的假 driver：queryAppState 依次返回 states 里的值（用完后保持最后一个），sleep 记进同一序列。failures 给出某条命令要
 *  抛出的异常对象，抛出的就是它，用例据此比同一性。 */
function fakeControl(states: number[], failures: { activate?: Error; terminate?: Error; state?: Error } = {}) {
  const calls: string[] = [];
  let i = 0;
  const record = (name: string, args: unknown[], failure: Error | undefined) => {
    calls.push(callOf(name, args));
    if (failure !== undefined) throw failure;
  };
  const control: AppControl = {
    activateApp: async (...args: unknown[]) => { record("activate", args, failures.activate); },
    terminateApp: async (...args: unknown[]) => { record("terminate", args, failures.terminate); return true; },
    queryAppState: async (...args: unknown[]) => {
      record("state", args, failures.state);
      const s = states[Math.min(i, states.length - 1)];
      i++;
      return s;
    },
  };
  const sleep = async (...args: unknown[]) => { record("sleep", args, undefined); };
  return { control, calls, sleep };
}

/** 原样传出的异常整份：就是注入的那个对象，消息与自有字段与注入时相同，归类标记是 classification。 */
function passedThrough(injected: Error, message: string, classification: StepClassification | null) {
  return (e: unknown) => {
    assert.deepStrictEqual(
      { same: e === injected, message: (e as Error).message, fields: { ...(e as object) }, classification: readClassification(e) },
      { same: true, message, fields: {}, classification });
    return true;
  };
}

const APP_ID = "com.example.shop";
/** 启动采样的整串：每次先等一个采样间隔（等待收到的截止信号写它的名字，没有信号写 undefined），再查一次应用状态。 */
const sampled = (signal = "undefined") =>
  Array.from({ length: LAUNCH_SAMPLE_COUNT }, () => [`sleep:${LAUNCH_SAMPLE_INTERVAL_MS}:${signal}`, `state:${APP_ID}`]).flat();
const SAMPLED = sampled();

test("启动：activateApp 后按 limits 采样 3 次、间隔 1 秒，一直在运行即就绪（返回 null）", async () => {
  assert.equal(LAUNCH_SAMPLE_COUNT, 3);
  assert.equal(LAUNCH_SAMPLE_INTERVAL_MS, 1_000);
  const { control, calls, sleep } = fakeControl([APP_STATE.FOREGROUND]);
  assert.equal(await launchApp(control, APP_ID, { sleep }), null);
  assert.deepEqual(calls, [`activate:${APP_ID}`, ...SAMPLED]);
});

test("启动：任一次采样回到「未运行」即 precheck_failed，消息是 ADR 原文，之后不再采样", async () => {
  const { control, calls, sleep } = fakeControl([APP_STATE.FOREGROUND, APP_STATE.NOT_RUNNING, APP_STATE.FOREGROUND]);
  assert.deepEqual(await launchApp(control, APP_ID, { sleep }), { errorType: "precheck_failed", message: LAUNCH_SELF_EXIT });
  assert.equal(APP_LAUNCH_SELF_EXIT_MESSAGE, "应用启动后立即自行退出，通常是应用带有运行环境检测；请提供关闭检测的测试包");
  assert.deepEqual(calls, [`activate:${APP_ID}`, ...SAMPLED.slice(0, 4)]);
});

test("启动：采样读到「未安装」同样算不在运行；后台运行不算自退", async () => {
  const exited = fakeControl([APP_STATE.NOT_INSTALLED]);
  assert.deepStrictEqual(await launchApp(exited.control, APP_ID, { sleep: exited.sleep }),
    { errorType: "precheck_failed", message: LAUNCH_SELF_EXIT });
  for (const state of [APP_STATE.BACKGROUND_SUSPENDED, APP_STATE.BACKGROUND]) {
    const bg = fakeControl([state]);
    assert.equal(await launchApp(bg.control, APP_ID, { sleep: bg.sleep }), null, `状态 ${state}`);
  }
});

test("启动：activateApp 或采样命令本身失败不归类，原样抛给调用方（由它先查会话状态）", async () => {
  for (const failing of ["activate", "state"] as const) {
    const failure = new Error(`${failing} 命令失败`);
    const { control, sleep } = fakeControl([APP_STATE.FOREGROUND], { [failing]: failure });
    await assert.rejects(launchApp(control, APP_ID, { sleep }), passedThrough(failure, `${failing} 命令失败`, null));
  }
});

// 获取预算的中止信号（获取期到期或进入终结时中止）：每次等待之后、发命令之前核对，中止即以信号的原因拒绝、不再发命令。
// 在途的那条命令不被打断（WebDriver 命令不接收中止信号），它返回之后的命令不再发出。

test("启动：信号已中止时连 activateApp 也不发，以信号的原因拒绝", async () => {
  const { control, calls, sleep } = fakeControl([APP_STATE.FOREGROUND]);
  const reason = new Error("finalizing");
  await assert.rejects(launchApp(control, APP_ID, { sleep }, AbortSignal.abort(reason)), (e) => e === reason);
  assert.deepEqual(calls, []);
});

test("启动：activateApp 在途时中止 → 它返回之后不再等待、不发采样命令，以信号的原因拒绝", async () => {
  const { control, calls, sleep } = fakeControl([APP_STATE.FOREGROUND]);
  const ac = new AbortController();
  let finishActivate!: () => void;
  const inFlight: AppControl = {
    ...control,
    activateApp: async (...args: unknown[]) => {
      calls.push(callOf("activate", args));
      await new Promise<void>((r) => { finishActivate = r; });
    },
  };
  const launching = launchApp(inFlight, APP_ID, { sleep }, ac.signal);
  await new Promise((r) => setImmediate(r));
  const reason = new Error("finalizing");
  ac.abort(reason);
  finishActivate();
  await assert.rejects(launching, (e) => e === reason);
  assert.deepEqual(calls, [`activate:${APP_ID}`]);
});

test("启动：采样间隔中中止 → 这次等待之后不再发采样命令，以信号的原因拒绝", async () => {
  const { control, calls } = fakeControl([APP_STATE.FOREGROUND]);
  const ac = new AbortController();
  named("acquire", ac.signal);
  const reason = new Error("获取预算已用尽");
  let waits = 0;
  const sleep = async (...args: unknown[]) => {
    calls.push(callOf("sleep", args));
    waits += 1;
    if (waits === 2) ac.abort(reason);  // 第二次等待期间到期
  };
  await assert.rejects(launchApp(control, APP_ID, { sleep }, ac.signal), (e) => e === reason);
  // 每次等待都带着获取预算的信号
  assert.deepEqual(calls, [`activate:${APP_ID}`, ...sampled("acquire").slice(0, 3)], "第一次采样照发，第二次等待之后停");
});

test("启动：缺省等待在中止时立即结束，不等满采样间隔；正常结束后不在信号上留下监听", async () => {
  const { control, calls } = fakeControl([APP_STATE.FOREGROUND]);
  const ac = new AbortController();
  const startedAt = Date.now();
  const launching = launchApp(control, APP_ID, {}, ac.signal);
  const reason = new Error("finalizing");
  setTimeout(() => ac.abort(reason), 20);
  await assert.rejects(launching, (e) => e === reason);
  assert.ok(Date.now() - startedAt < LAUNCH_SAMPLE_INTERVAL_MS / 2, "中止唤醒等待");
  assert.deepEqual(calls, [`activate:${APP_ID}`]);

  const exited = fakeControl([APP_STATE.NOT_RUNNING]);
  const live = new AbortController();
  assert.deepStrictEqual(await launchApp(exited.control, APP_ID, {}, live.signal), { errorType: "precheck_failed", message: LAUNCH_SELF_EXIT });
  assert.deepStrictEqual(getEventListeners(live.signal, "abort"), [], "等待结束即摘掉信号上的监听");
});

// ---- ctx.app.restart()（ADR 0052 决策 3；ADR 0050 决策 2）----

test("重启：terminate → activate → 采样，顺序固定，作用于同一个应用标识", async () => {
  const { control, calls, sleep } = fakeControl([APP_STATE.FOREGROUND]);
  await appHandle(control, APP_ID, { sleep }).restart();
  assert.deepEqual(calls, [`terminate:${APP_ID}`, `activate:${APP_ID}`, ...SAMPLED]);
});

test("重启：采样到自退即抛错，异常带 engine_error 的归类标记（不是 precheck_failed）", async () => {
  const { control, sleep } = fakeControl([APP_STATE.NOT_RUNNING]);
  // 整句与首次启动自退的那句不同
  await assert.rejects(appHandle(control, APP_ID, { sleep }).restart(), (e: unknown) => {
    assert.deepStrictEqual({ type: (e as Error).constructor, message: (e as Error).message, classification: readClassification(e) },
      { type: Error, message: RESTART_SELF_EXIT, classification: { errorType: "engine_error", message: RESTART_SELF_EXIT } });
    return true;
  });
});

test("重启：terminate 或 activate 失败原样传出（守卫挂的归类随异常保留），不补发、不继续后面的原语", async () => {
  // 注入的异常不带归类：传出的是同一个对象，本模块也不给它挂归类；挂了归类的异常见下一条
  const terminateFailure = new Error("terminate 命令失败");
  const t = fakeControl([APP_STATE.FOREGROUND], { terminate: terminateFailure });
  await assert.rejects(appHandle(t.control, APP_ID, { sleep: t.sleep }).restart(), passedThrough(terminateFailure, "terminate 命令失败", null));
  assert.deepEqual(t.calls, [`terminate:${APP_ID}`]);
  const activateFailure = new Error("activate 命令失败");
  const a = fakeControl([APP_STATE.FOREGROUND], { activate: activateFailure });
  await assert.rejects(appHandle(a.control, APP_ID, { sleep: a.sleep }).restart(), passedThrough(activateFailure, "activate 命令失败", null));
  assert.deepEqual(a.calls, [`terminate:${APP_ID}`, `activate:${APP_ID}`]);
});

test("重启：命令守卫挂在异常上的归类原样传出（同一个异常对象，不改写为自退或别的类别）", async () => {
  for (const failure of [
    { errorType: "session_lost" as const, message: "远程访问会话在执行中途结束" },
    { errorType: "engine_error" as const, message: "设备在等待时间内没有回应，这一步可能已执行也可能未执行" },
  ]) {
    // terminate 与 activate 两条命令各自失败
    for (const [failing, sent] of [["terminate", [`terminate:${APP_ID}`]], ["activate", [`terminate:${APP_ID}`, `activate:${APP_ID}`]]] as const) {
      const marked = attachClassification(new Error("guarded command failed"), failure);
      const h = fakeControl([APP_STATE.FOREGROUND], { [failing]: marked });
      await assert.rejects(appHandle(h.control, APP_ID, { sleep: h.sleep }).restart(), passedThrough(marked, "guarded command failed", failure));
      assert.deepStrictEqual(h.calls, sent, `${failing}：${failure.errorType}`);
    }
  }
});

test("重启句柄只有 restart 一个方法（ADR 0050 决策 2 的 app 字段）", () => {
  const { control, sleep } = fakeControl([APP_STATE.FOREGROUND]);
  assert.deepEqual(Object.keys(appHandle(control, APP_ID, { sleep })), ["restart"]);
});

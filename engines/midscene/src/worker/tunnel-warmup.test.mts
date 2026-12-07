// 隧道会话预热（ADR 0051 决策 13；ADR 0035「边界与不变量」）——Midscene worker 侧。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
// 纯逻辑部分（三种可见结果的归因、有界重试）用假 page 覆盖；主入口的完整性判据用真子进程验（建会话之前即拒、零 AWS）。
// 真边界（AgentCore 浏览器上 Set-Cookie 真写进 cookie 库、业务请求真带上）在跳板机上真实执行核对。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as http from "node:http";
import type { AddressInfo } from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { midsceneWorkerExit, workerEnv } from "../../testing/worker-exit.mjs";
import * as W from "../lib/tunnel-warmup.mjs";

const FIXTURE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/tunnel-warmup.json");
const WARMUP_URL = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a".repeat(32);
// 期望里的产品语言消息写成字面量：令牌被拒、会话 cookie 未通过校验两句，与重试耗尽那一句按原因拼出
const AUTH_REJECTED = "隧道会话预热被拒绝：访问令牌或会话 cookie 不被边缘节点接受——后端与命令行工具的隧道配置不一致，或隧道已重建；请核对隧道配置后重新提交这次运行";
const COOKIE_DENIED = "隧道会话预热被拒绝：边缘节点没有收到有效的隧道会话 cookie——浏览器可能没有保存或没有带上它，或隧道在预热期间重建；请确认隧道仍在、浏览器允许安全 cookie，必要时换浏览器或设备后重新提交";
const notReady = (reason: string) =>
  `隧道会话预热未能确认就绪（已尝试 3 次）：${reason}——隧道可能已拆除，或浏览器到隧道入口的网络不通；请确认隧道仍在后重新提交`;

test("worker 持有的预热常量与跨语言 fixture 一致（标题、正文标记、env 名、能力键与四句消息）", () => {
  const fx = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
  assert.deepStrictEqual({ ...W.WARMUP_TITLES }, fx.titles);
  assert.deepStrictEqual({ ...W.WARMUP_MARKERS }, fx.markers);
  assert.deepStrictEqual([W.SESSION_WARMUP_URL_ENV, W.EXTRA_HTTP_HEADERS_ENV, W.SESSION_WARMUP_KEY], [fx.env.warmup_url, fx.env.extra_http_headers, fx.capability_key]);
  // 四条产品语言的消息也同源：两个 worker 对同一种失败给同一句话（排障文档只写一遍）
  assert.strictEqual(Object.keys(fx.messages).length, 4);  // fixture 多出一句而 worker 没跟上时这条断言失败
  assert.strictEqual(W.INCOMPLETE_DEFINITION_MESSAGE, fx.messages.incomplete_definition);
  assert.strictEqual(W.WARMUP_AUTH_REQUIRED_MESSAGE, fx.messages.auth_required);
  assert.strictEqual(W.WARMUP_DENIED_MESSAGE, fx.messages.denied);
  assert.strictEqual(W.warmupErrorMessage(3, "原因"), fx.messages.error_template.replace("{attempts}", "3").replace("{reason}", "原因"));
});

test("预热失败消息里的原因：Error 只取 message、不带类型前缀，其余抛出物按 String() 取值，再压成一行、封顶 WARMUP_REASON_MAX 个码点", async () => {
  // 一行化规则本身由 error-text.test.mts 对跨语言夹具锁住（ADR 0042 决策一「一行化规则」）；这里锁的是预热这一处的取值与封顶
  assert.equal(W.WARMUP_REASON_MAX, 200);  // 与 Nova worker 预热原因的封顶同值
  const cases: Array<[unknown, string]> = [
    [new Error(`${"x".repeat(250)}\nCall log:\n  - navigating to "${WARMUP_URL}"`), "x".repeat(200)],
    [Object.assign(new Error("net::ERR_CONNECTION_RESET\n  at goto"), { name: "TimeoutError" }), "net::ERR_CONNECTION_RESET"],
    ["boom\n第二行细节", "boom"],
    [null, "null"],
    [undefined, "undefined"],
  ];
  for (const [thrown, reason] of cases) {
    const page: W.WarmupPage = { async goto() { throw thrown; }, async title() { return ""; } };
    const d = deps();
    const f = await W.warmupSession(page, WARMUP_URL, d);
    // 返回值与三次尝试各一行的日志整份比对：消息与日志里的原因是同一个取值
    assert.deepStrictEqual({ f, lines: d.lines }, {
      f: { errorType: "engine_error", message: notReady(`预热导航失败：${reason}`) },
      lines: [1, 2, 3].map((n) => `worker: tunnel warmup navigation failed (attempt ${n}): 预热导航失败：${reason}`),
    }, String(thrown));
  }
});

/** 每次 goto 按序给出一个结果（数字状态码 / null / Error 实例）；title 按序给出，最后一个值一直保持。 */
function fakePage(statuses: Array<number | null | Error>, titles: string[]) {
  const gotos: string[] = [];
  const page: W.WarmupPage = {
    async goto(url) {
      gotos.push(url);
      const s = statuses.shift();
      if (s instanceof Error) throw s;
      return s === null || s === undefined ? null : { status: () => s };
    },
    async title() {
      return titles.length > 1 ? titles.shift()! : (titles[0] ?? "");
    },
  };
  return { page, gotos };
}

/** warmupSession 的替身依赖：日志回调收到的每一行按先后记进 lines，供整份比对；假时钟每读一次前进 5 秒，等标记的 10 秒预算两次就到。 */
function deps() {
  let t = 0;
  const lines: string[] = [];
  return { lines, log: (l: string) => { lines.push(l); }, sleep: async () => {}, now: () => (t += 5000) };
}

test("READY 标记即就绪：预热恰一次导航，随即离开预热页（令牌不留在当前地址）", async () => {
  const { page, gotos } = fakePage([200], ["gherkai-tunnel-warmup", W.WARMUP_TITLES.ready]);
  const d = deps();
  const f = await W.warmupSession(page, WARMUP_URL, d);
  assert.deepStrictEqual({ f, gotos, lines: d.lines }, { f: null, gotos: [WARMUP_URL, "about:blank"], lines: [] });
});

test("离开预热页失败只记日志：会话已换到 cookie，判定不受影响", async () => {
  const { page, gotos } = fakePage([200, new Error("reset")], ["gherkai-tunnel-warmup", W.WARMUP_TITLES.ready]);
  const d = deps();
  const f = await W.warmupSession(page, WARMUP_URL, d);
  assert.deepStrictEqual({ f, gotos, lines: d.lines }, {
    f: null, gotos: [WARMUP_URL, "about:blank"], lines: ["worker: tunnel warmup page could not be left: reset"],
  });
});

test("401（令牌错）、AUTH REQUIRED、DENIED 都是确定性拒绝：precheck_failed、不重试，令牌被拒与 cookie 未通过校验各给自己的一句", async () => {
  const cases = [
    [[401], ["gherkai-tunnel-auth-required"], AUTH_REJECTED],  // 令牌错：预热路径直接 401 页
    [[200], [W.WARMUP_TITLES.auth_required], AUTH_REJECTED],
    [[200], [W.WARMUP_TITLES.denied], COOKIE_DENIED],  // 会话 cookie 未通过校验：脚本对校验路径得到 401
  ] as const;
  for (const [statuses, titles, message] of cases) {
    const { page, gotos } = fakePage([...statuses], [...titles]);
    const d = deps();
    const f = await W.warmupSession(page, WARMUP_URL, d);
    // 确定性拒绝不记未就绪的那一行：拒绝的原因只在返回的消息里
    assert.deepStrictEqual({ f, gotos, lines: d.lines }, {
      f: { errorType: "precheck_failed", message }, gotos: [WARMUP_URL], lines: [],
    }, `${statuses} ${titles}`);
  }
});

test("ERROR 标记原地重导航，之后 READY 即就绪", async () => {
  const { page, gotos } = fakePage([200, 200], [W.WARMUP_TITLES.error, W.WARMUP_TITLES.ready]);
  const d = deps();
  const f = await W.warmupSession(page, WARMUP_URL, d);
  // 第一次尝试看到 ERROR 标记，记一行未就绪；第二次就绪之后离开预热页
  assert.deepStrictEqual({ f, gotos, lines: d.lines }, {
    f: null, gotos: [WARMUP_URL, WARMUP_URL, "about:blank"],
    lines: ["worker: tunnel warmup not ready (attempt 1): 预热页面标记为 gherkai-tunnel-error"],
  });
});

test("导航抛网络类异常：吞在有界重试里、不向上抛，耗尽后 engine_error（不进建连重试域、不退 80）", async () => {
  const { page, gotos } = fakePage([Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET" }), new Error("Timeout"), new Error("x")], [""]);
  const d = deps();
  const f = await W.warmupSession(page, WARMUP_URL, d);
  // 消息里的原因是最后一次导航抛出的那一个；每次导航失败各记一行，带尝试次数与这一次的原因
  assert.deepStrictEqual({ f, gotos, lines: d.lines }, {
    f: { errorType: "engine_error", message: notReady("预热导航失败：x") }, gotos: [WARMUP_URL, WARMUP_URL, WARMUP_URL],
    lines: [
      "worker: tunnel warmup navigation failed (attempt 1): 预热导航失败：read ECONNRESET",
      "worker: tunnel warmup navigation failed (attempt 2): 预热导航失败：Timeout",
      "worker: tunnel warmup navigation failed (attempt 3): 预热导航失败：x",
    ],
  });
});

test("预算内没有任何标记 → engine_error，消息说明", async () => {
  const noMarker = (detail: string) => `预热页面在 10 秒内没有给出任何标记（${detail}）`;
  const { page, gotos } = fakePage([200, 200, 200], ["gherkai-tunnel-warmup"]);
  const d = deps();
  const f = await W.warmupSession(page, WARMUP_URL, d);
  // 每次尝试都等满预算，各记一行未就绪，带尝试次数与同一个原因
  assert.deepStrictEqual({ f, gotos, lines: d.lines }, {
    f: { errorType: "engine_error", message: notReady(noMarker("响应状态 200，页面标题 gherkai-tunnel-warmup")) },
    gotos: [WARMUP_URL, WARMUP_URL, WARMUP_URL],
    lines: [1, 2, 3].map((n) => `worker: tunnel warmup not ready (attempt ${n}): ${noMarker("响应状态 200，页面标题 gherkai-tunnel-warmup")}`),
  });
  // 没有响应对象、空标题：消息与日志都说「未知」「空」，不写出 null、undefined 或一对空引号
  const second = fakePage([null, null, null], [""]);
  const d2 = deps();
  const f2 = await W.warmupSession(second.page, WARMUP_URL, d2);
  assert.deepStrictEqual({ f: f2, gotos: second.gotos, lines: d2.lines }, {
    f: { errorType: "engine_error", message: notReady(noMarker("响应状态 未知，页面标题 空")) },
    gotos: [WARMUP_URL, WARMUP_URL, WARMUP_URL],
    lines: [1, 2, 3].map((n) => `worker: tunnel warmup not ready (attempt ${n}): ${noMarker("响应状态 未知，页面标题 空")}`),
  });
});

test("主入口的完整性判据：夹具里的桌面 job 有额外请求头、没有预热地址 → 以 0 退出，标准输出恰是那一条 scope_done{precheck_failed}，标准错误恰是一行说明；建会话的请求一次也没有发出（真子进程，AWS 端点是本机回环上记下全部请求的假端点，不联网）", async () => {
  // 建会话这一步的边界是发往 AgentCore 的 StartBrowserSession 请求：凭证、区域与 RUN_ID 都给齐、AWS 端点指向假端点，worker 一旦去建
  // 会话，请求就落到这里（同一个 job 带上预热地址时，假端点收到的正是 StartBrowserSession）
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url}`);
    req.resume();
    req.on("end", () => { res.writeHead(500, { "Content-Type": "application/json" }); res.end("{}"); });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-warmup-incomplete-"));
  try {
    const env = workerEnv({
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
      AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
      GHERKAI_EXTRA_HTTP_HEADERS: '{"ngrok-skip-browser-warning": "1"}',
    });
    const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
    const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.desktop, engine: "midscene" };
    // 不设 EVENTS_FD，事件回落到标准输出：多出的任何一行（诊断文字、空行）交给 core 都是协议违约
    assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: JSON.stringify(job) + "\n", env, cwd: dir }), {
      code: 0, signal: null,
      stdout: '{"type":"scope_done","scopeId":"web","status":"error","errorType":"precheck_failed","message":"后端没有传来会话预热地址，没有执行这个 job。"}\n',
      stderr: "worker: precheck failed — 后端没有传来会话预热地址，没有执行这个 job。\n",
    });
    assert.deepStrictEqual(requests, []);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

/** 在 dir 里写好加载钩子：真实入口加载桌面实现（worker/surface-desktop.mts）时，它导入的 playwright 与 @midscene/web/playwright 换成
 *  假的浏览器与假的 Agent——这两个 SDK 是建连之后的外部边界，与 Nova 侧用例把 NovaAct 换成替身同一层。假页面导航预热地址时给出
 *  status 状态码，标题一直是 title。返回交给 node 的 --import 参数。 */
function fakeBrowserHook(dir: string, status: number, title: string): string[] {
  fs.writeFileSync(path.join(dir, "fake-playwright.mjs"), [
    "export const chromium = { connectOverCDP: async () => {",
    `  const page = { goto: async (url) => (url === "about:blank" ? null : { status: () => ${status} }), title: async () => ${JSON.stringify(title)},`,
    '    evaluate: async () => undefined, url: () => "about:blank", on: () => {}, close: async () => {} };',
    "  const ctx = { setExtraHTTPHeaders: async () => {}, pages: () => [page], newPage: async () => page, addInitScript: async () => {} };",
    "  return { contexts: () => [ctx], newContext: async () => ctx, close: async () => {} };",
    "} };",
  ].join("\n"));
  fs.writeFileSync(path.join(dir, "fake-agent.mjs"), "export class PlaywrightAgent { constructor(page) { this.page = page; } async destroy() {} }\n");
  // 子进程按真实路径加载模块（/tmp 这类经符号链接的目录在 URL 里是解析之后的路径），钩子按同一写法比对
  const desktop = pathToFileURL(fs.realpathSync(fileURLToPath(new URL("./surface-desktop.mts", import.meta.url)))).href;
  const substitutes = { "playwright": pathToFileURL(path.join(dir, "fake-playwright.mjs")).href,
    "@midscene/web/playwright": pathToFileURL(path.join(dir, "fake-agent.mjs")).href };
  fs.writeFileSync(path.join(dir, "hook.mjs"), [
    `const substitutes = ${JSON.stringify(substitutes)};`,
    "export async function resolve(specifier, context, next) {",
    `  if (context.parentURL === ${JSON.stringify(desktop)} && substitutes[specifier]) return { url: substitutes[specifier], shortCircuit: true };`,
    "  return next(specifier, context);",
    "}",
  ].join("\n"));
  fs.writeFileSync(path.join(dir, "register.mjs"),
    `import { register } from "node:module";\nregister(${JSON.stringify(pathToFileURL(path.join(dir, "hook.mjs")).href)});\n`);
  return ["--import", pathToFileURL(path.join(dir, "register.mjs")).href];
}

test("预热的令牌被拒（预热导航得到 401，或预热页标题是 AUTH REQUIRED 标记）：真实入口以 0 退出，标准输出依次是 session_opened、session_closed、scope_done 三行，scope_done 带 precheck_failed 与令牌被拒那一句（与 Nova worker 同一句、不提版本），标准错误恰是一行；AgentCore 控制面上整份请求是一次 Start、一次 Stop（真子进程，AgentCore 端点是本机回环上的假端点，浏览器与 Agent 由加载钩子换成假的，不联网）", async () => {
  const requests: string[] = [];
  const server = http.createServer((req, res) => {
    requests.push(`${req.method} ${req.url}`);
    req.resume();
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(req.url === "/browsers/aws.browser.v1/sessions/start"
        ? { browserIdentifier: "aws.browser.v1", sessionId: "sess-1", streams: { automationStream: { streamEndpoint: "wss://agentcore.test/sess-1" } } }
        : { browserIdentifier: "aws.browser.v1", sessionId: "sess-1" }));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const fixture = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "job-lines.json");
  const job = { ...JSON.parse(fs.readFileSync(fixture, "utf-8")).jobs.desktop, engine: "midscene" };
  try {
    for (const [status, title] of [[401, ""], [200, "gherkai-tunnel-auth-required"]] as const) {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-warmup-rejected-"));
      requests.length = 0;
      try {
        const env = workerEnv({
          HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
          AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key", AWS_SECRET_ACCESS_KEY: "test-secret-key",
          AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
          GHERKAI_EXTRA_HTTP_HEADERS: '{"ngrok-skip-browser-warning": "1"}', GHERKAI_SESSION_WARMUP_URL: WARMUP_URL,
        });
        const got = await midsceneWorkerExit([], { stdin: JSON.stringify(job) + "\n", env, cwd: dir, nodeArgs: fakeBrowserHook(dir, status, title) });
        assert.deepStrictEqual(got, {
          code: 0, signal: null,
          stdout: '{"type":"session_opened","scopeId":"web","sessionId":"sess-1","name":"sess-1","origin":"created"}\n'
            + '{"type":"session_closed","scopeId":"web","sessionId":"sess-1","name":"sess-1","release":"confirmed"}\n'
            + `{"type":"scope_done","scopeId":"web","sessionId":"sess-1","status":"error","errorType":"precheck_failed","message":"${AUTH_REJECTED}"}\n`,
          stderr: `worker: tunnel warmup failed — precheck_failed: ${AUTH_REJECTED}\n`,
        }, `${status} ${title}`);
        assert.deepStrictEqual(requests, ["PUT /browsers/aws.browser.v1/sessions/start", "PUT /browsers/aws.browser.v1/sessions/stop?sessionId=sess-1"]);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

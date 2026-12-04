// 隧道会话预热（ADR 0051 决策 13；ADR 0035「边界与不变量」）——Midscene worker 侧。运行：npm test。
// 纯逻辑部分（三种可见结果的归因、有界重试）用假 page 覆盖；主入口的完整性判据用真子进程验（建会话之前即拒、零 AWS）。
// 真边界（AgentCore 浏览器上 Set-Cookie 真写进 cookie 库、业务请求真带上）在跳板机上真实执行核对。
import { test } from "node:test";
import assert from "node:assert";
import * as fs from "node:fs";
import * as http from "node:http";
import type { AddressInfo } from "node:net";
import * as os from "node:os";
import * as path from "node:path";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import * as W from "../lib/tunnel-warmup.mjs";

const FIXTURE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/tunnel-warmup.json");
const WARMUP_URL = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a".repeat(32);

test("worker 持有的预热常量与跨语言 fixture 一致（标题、正文标记、env 名、能力键与四句消息）", () => {
  const fx = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
  assert.deepEqual({ ...W.WARMUP_TITLES }, fx.titles);
  assert.deepEqual({ ...W.WARMUP_MARKERS }, fx.markers);
  assert.deepEqual([W.SESSION_WARMUP_URL_ENV, W.EXTRA_HTTP_HEADERS_ENV, W.SESSION_WARMUP_KEY], [fx.env.warmup_url, fx.env.extra_http_headers, fx.capability_key]);
  // 四条产品语言的消息也同源：两个 worker 对同一种失败给同一句话（排障文档只写一遍）
  assert.equal(Object.keys(fx.messages).length, 4);  // fixture 多出一句而 worker 没跟上时这条断言失败
  assert.equal(W.INCOMPLETE_DEFINITION_MESSAGE, fx.messages.incomplete_definition);
  assert.equal(W.WARMUP_AUTH_REQUIRED_MESSAGE, fx.messages.auth_required);
  assert.equal(W.WARMUP_DENIED_MESSAGE, fx.messages.denied);
  assert.equal(W.warmupErrorMessage(3, "原因"), fx.messages.error_template.replace("{attempts}", "3").replace("{reason}", "原因"));
});

test("预热失败消息里的原因：Error 只取 message、不带类型前缀，其余抛出物按 String() 取值，再压成一行、封顶 WARMUP_REASON_MAX 个码点", async () => {
  // 一行化规则本身由 error-text.test.mts 对跨语言夹具锁住（ADR 0042 决策一「一行化规则」）；这里锁的是预热这一处的取值与封顶
  assert.equal(W.WARMUP_REASON_MAX, 200);  // 与 Nova worker 预热原因的封顶同值
  const cases: Array<[unknown, string]> = [
    [new Error(`${"x".repeat(250)}\nCall log:\n  - navigating to "${WARMUP_URL}"`), "x".repeat(W.WARMUP_REASON_MAX)],
    [Object.assign(new Error("net::ERR_CONNECTION_RESET\n  at goto"), { name: "TimeoutError" }), "net::ERR_CONNECTION_RESET"],
    ["boom\n第二行细节", "boom"],
    [null, "null"],
    [undefined, "undefined"],
  ];
  for (const [thrown, reason] of cases) {
    const lines: string[] = [];
    const page: W.WarmupPage = { async goto() { throw thrown; }, async title() { return ""; } };
    const f = await W.warmupSession(page, WARMUP_URL, { ...deps(), log: (l) => lines.push(l) });
    assert.deepEqual(f, { errorType: "engine_error", message: W.warmupErrorMessage(W.WARMUP_ATTEMPTS, `预热导航失败：${reason}`) }, String(thrown));
    assert.equal(lines.length, W.WARMUP_ATTEMPTS);
    assert.ok(lines.every((l) => l.endsWith(`预热导航失败：${reason}`)), lines.join("\n"));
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

function deps() {
  let t = 0;
  return { log: () => {}, sleep: async () => {}, now: () => (t += 5000) };  // 假时钟每读一次前进 5 秒：等标记的 10 秒预算两次就到
}

test("READY 标记即就绪：预热恰一次导航，随即离开预热页（令牌不留在当前地址）", async () => {
  const { page, gotos } = fakePage([200], ["gherkai-tunnel-warmup", W.WARMUP_TITLES.ready]);
  assert.equal(await W.warmupSession(page, WARMUP_URL, deps()), null);
  assert.deepEqual(gotos, [WARMUP_URL, "about:blank"]);
});

test("离开预热页失败只记日志：会话已换到 cookie，判定不受影响", async () => {
  const { page, gotos } = fakePage([200, new Error("reset")], ["gherkai-tunnel-warmup", W.WARMUP_TITLES.ready]);
  const lines: string[] = [];
  assert.equal(await W.warmupSession(page, WARMUP_URL, { ...deps(), log: (l) => lines.push(l) }), null);
  assert.deepEqual(gotos, [WARMUP_URL, "about:blank"]);
  assert.ok(lines.some((l) => l.includes("could not be left")));
});

test("401（令牌错）、AUTH REQUIRED、DENIED 都是确定性拒绝：precheck_failed、不重试，令牌被拒与 cookie 未通过校验各给自己的一句", async () => {
  const cases = [
    [[401], ["gherkai-tunnel-auth-required"], W.WARMUP_AUTH_REQUIRED_MESSAGE],  // 令牌错：预热路径直接 401 页
    [[200], [W.WARMUP_TITLES.auth_required], W.WARMUP_AUTH_REQUIRED_MESSAGE],
    [[200], [W.WARMUP_TITLES.denied], W.WARMUP_DENIED_MESSAGE],  // 会话 cookie 未通过校验：脚本对校验路径得到 401
  ] as const;
  for (const [statuses, titles, message] of cases) {
    const { page, gotos } = fakePage([...statuses], [...titles]);
    const f = await W.warmupSession(page, WARMUP_URL, deps());
    assert.deepEqual(f, { errorType: "precheck_failed", message });
    assert.equal(gotos.length, 1);
  }
});

test("ERROR 标记原地重导航，之后 READY 即就绪", async () => {
  const { page, gotos } = fakePage([200, 200], [W.WARMUP_TITLES.error, W.WARMUP_TITLES.ready]);
  assert.equal(await W.warmupSession(page, WARMUP_URL, deps()), null);
  assert.deepEqual(gotos, [WARMUP_URL, WARMUP_URL, "about:blank"]);
});

test("导航抛网络类异常：吞在有界重试里、不向上抛，耗尽后 engine_error（不进建连重试域、不退 80）", async () => {
  const { page, gotos } = fakePage([Object.assign(new Error("read ECONNRESET"), { code: "ECONNRESET" }), new Error("Timeout"), new Error("x")], [""]);
  const f = await W.warmupSession(page, WARMUP_URL, deps());
  assert.equal(f?.errorType, "engine_error");
  assert.match(f!.message, /已尝试 3 次/);
  assert.equal(gotos.length, 3);
});

test("预算内没有任何标记 → engine_error，消息说明", async () => {
  const { page } = fakePage([200, 200, 200], ["gherkai-tunnel-warmup"]);
  const f = await W.warmupSession(page, WARMUP_URL, deps());
  assert.equal(f?.errorType, "engine_error");
  assert.match(f!.message, /没有给出任何标记/);
  assert.match(f!.message, /响应状态 200，页面标题 gherkai-tunnel-warmup/);
  const f2 = await W.warmupSession(fakePage([null, null, null], [""]).page, WARMUP_URL, deps());  // 没有响应对象、空标题：说「未知」「空」
  assert.match(f2!.message, /响应状态 未知，页面标题 空/);
  assert.doesNotMatch(f2!.message, /null|undefined|""/);
});

test("主入口的完整性判据：有额外请求头、没有预热地址 → 标准输出恰是一行、读成唯一事件 scope_done{precheck_failed}，退出码 0；建会话的请求一次也没有发出（真子进程，AWS 端点是本机回环上记下全部请求的假端点，不联网）", async () => {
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
    const env: Record<string, string> = {};
    for (const k of ["PATH", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS"]) if (process.env[k] !== undefined) env[k] = process.env[k]!;
    Object.assign(env, {
      HOME: dir, AWS_CONFIG_FILE: path.join(dir, "absent"), AWS_SHARED_CREDENTIALS_FILE: path.join(dir, "absent"),
      AWS_EC2_METADATA_DISABLED: "true", AWS_REGION: "us-east-1", AWS_ACCESS_KEY_ID: "test-access-key",
      AWS_SECRET_ACCESS_KEY: "test-secret-key", AWS_ENDPOINT_URL: `http://127.0.0.1:${port}`, RUN_ID: "20260629T141207Z-a3f9c1",
      [W.EXTRA_HTTP_HEADERS_ENV]: '{"ngrok-skip-browser-warning": "1"}',
    });
    const job = { schemaVersion: 2, scope: { id: "s", name: "s" }, engine: "midscene", assertionVotes: 1, timeoutS: null,
      target: { device: "desktop", uiKind: "web" }, deviceRequest: null,
      scenarios: [{ id: "f:3", name: "s", steps: [{ index: 0, keyword: "Given", text: "https://x/" }] }] };
    const result = await new Promise<{ code: number | null; out: string; err: string }>((resolve) => {
      const proc = spawn(process.execPath, ["--import", import.meta.resolve("tsx"), path.join(import.meta.dirname, "..", "bin.mts")],
        { env, cwd: dir, stdio: ["pipe", "pipe", "pipe"], timeout: 60_000 });
      let out = ""; let err = "";
      proc.stdout.on("data", (d) => { out += d.toString(); });
      proc.stderr.on("data", (d) => { err += d.toString(); });
      proc.on("close", (code) => resolve({ code, out, err }));
      proc.stdin.end(JSON.stringify(job) + "\n");
    });
    assert.deepEqual(requests, [], result.err.slice(-800));
    assert.equal(result.code, 0, result.err.slice(-800));
    // 不设 EVENTS_FD，事件回落到标准输出：原始标准输出恰是这一行事件，多出的任何一行（诊断文字、空行）交给 core 都是协议违约
    assert.ok(result.out.endsWith("\n") && result.out.indexOf("\n") === result.out.length - 1,
      `标准输出应恰是一行：${JSON.stringify(result.out.slice(0, 800))}`);
    assert.deepEqual(JSON.parse(result.out), { type: "scope_done", scopeId: "s", status: "error", errorType: "precheck_failed",
      message: W.INCOMPLETE_DEFINITION_MESSAGE });
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

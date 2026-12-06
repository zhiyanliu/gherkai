// WebdriverIO 日志凭据掩码的单测（ADR 0051 决策 11）。运行：npm test。
//
// 分三层：
//   - 日志模块同一性：在临时目录里建的最小依赖树上，核对本模块与 webdriver 解析到的 @wdio/logger 分成两份的情况能被识别。
//   - 用例表层：用 engines/fixtures/redaction-cases.json 逐条核对 webdriver logger 写出的文字与 redactSecrets 盖住的范围相同
//     （两边的掩码字面量不同：@wdio/logger 固定写 **MASKED**，且整段换掉「参数名=值」或「/remote-endpoint/令牌」）。
//   - 真实运行层：真 webdriverio 对本机的假 WebDriver 服务建会话，制造 newSession 失败与请求最终失败两种 error 行，
//     核对行里的设备端点令牌与预签名地址的签名都已盖住。这两种行由 @wdio/logger 直接写到 stderr、不经 worker 的日志出口；
//     掩码是否装进了 webdriver 实际使用的那个 logger 实例，这一层直接看输出结果。
import { test } from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { ENDPOINT_TOKEN, QUERY_SECRET, redactSecrets } from "../lib/redact.mjs";
import { captureStderr } from "../../testing/worker-exit.mjs";

// @wdio/logger 写不写颜色码由它所用的 chalk 在载入时按执行环境定下（FORCE_COLOR、CI 服务设的环境变量、命令行的 --color），整份比对的
// 结果因此会随执行测试的环境而变。本文件在载入 logger 之前把颜色固定为关闭（FORCE_COLOR 为 0 时 chalk 不看别的设置）：logger 与
// 引用它的本模块在这一句之后才载入，真实运行层的 webdriverio 也在用例里才载入
process.env.FORCE_COLOR = "0";
const { default: getLogger, SENSITIVE_DATA_REPLACER } = await import("@wdio/logger");
const {
  WDIO_LOG_LEVEL, WDIO_MASKING_PATTERNS, installWdioLogMasking, sameLoggerAsWebdriver, wdioLogMaskingInstalled,
} = await import("./wdio-log.mjs");

// webdriver 包取 logger 时用的名字（它的 build 里是 logger("webdriver")），也是它写出的每一行里级别之后的那个名字。用例按这个外部事实
// 取 logger、写期望，不取本模块的常量：常量写错时掩码装到别的 logger 上，用例因此失败
const WEBDRIVER_LOGGER = "webdriver";

const FIXTURE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/redaction-cases.json");
const CASES = (JSON.parse(fs.readFileSync(FIXTURE, "utf8")) as { cases: Array<[string, string]> }).cases;

// webdriver logger 的一行是「时间 级别 名字: 正文」，时间是写出时刻的 ISO 8601 UTC 写法（如 2026-01-01T00:00:00.000Z）。取回的标准错误
// 整份比对，比对之前按下面两条规则换下随执行与随机器而变的部分，其余逐字相等：
//   - 行首的时间落在写出前后两个时刻（毫秒）之间时换成 <TIME>；
//   - 连续的栈帧行（以四个空格加「at 」开头，帧里是本机的依赖路径与行号）整段换成一行「    at <STACK>」。
// 不合规则的照原样留下（时间不在范围之内、行首不是这种写法），整份比对因此失败并显出它。颜色码已在上面关掉，写出的颜色码同样留在文本里。
function stamped(out: string, before: number, after: number): string {
  return out
    .replace(/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z)(?= )/gm, (t) => {
      const at = Date.parse(t);
      return before <= at && at <= after ? "<TIME>" : t;
    })
    .replace(/^ {4}at .*\n(?: {4}at .*\n)*/gm, "    at <STACK>\n");
}

/** 执行 fn，取回它执行期间写到标准错误的全文，按 stamped 的规则换下时间与栈帧。 */
async function stampedStderr(fn: () => unknown): Promise<string> {
  const before = Date.now();
  const out = await captureStderr(fn);
  return stamped(out, before, Date.now());
}

test("日志级别固定为 error（不关到 silent）", () => {
  assert.equal(WDIO_LOG_LEVEL, "error");
});

test("掩码串：两条规则，取自 redact 的同一正则对象，只把开头的捕获组改成非捕获组，标志不变", () => {
  // @wdio/logger 按逗号切分掩码串：切出的条数必须恰好是两条，正则源里有逗号会被静默切碎
  const parts = WDIO_MASKING_PATTERNS.split(/,\s*/);
  assert.deepEqual(parts, [QUERY_SECRET, ENDPOINT_TOKEN].map((re) => `/(?:${re.source.slice(1)}/${re.flags}`));
  for (const re of [QUERY_SECRET, ENDPOINT_TOKEN]) {
    assert.ok(re.source.startsWith("(") && !re.source.startsWith("(?"), `规则开头应是保住前缀的捕获组：${re}`);
    assert.ok(re.flags.includes("g"), `规则要带全局标志，否则一行里只盖第一处：${re}`);
  }
});

test("安装前 webdriver logger 没有这组掩码；安装后有，重复安装不叠加", () => {
  assert.equal(wdioLogMaskingInstalled(), false);
  installWdioLogMasking();
  assert.equal(wdioLogMaskingInstalled(), true);
  installWdioLogMasking();
  const installed = getLogger(WEBDRIVER_LOGGER).maskingPatterns ?? [];
  assert.deepEqual(installed.map(String), WDIO_MASKING_PATTERNS.split(/,\s*/));
});

// 在临时目录里按 node_modules 布局建一棵最小依赖树：每个包只有 package.json 与入口文件，解析走 Node 的真实查找规则。
// nested 为真时 webdriver 嵌套在 webdriverio 下、自带一份 @wdio/logger，顶层另有一份别的版本（使用方项目自己装了 9.x 的形态）。
function fakeDependencyTree(nested: boolean): string {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "wdio-log-tree-"));
  const pkg = (dir: string, name: string, version: string) => {
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "package.json"), JSON.stringify({ name, version, main: "index.cjs" }));
    fs.writeFileSync(path.join(dir, "index.cjs"), "");
  };
  const top = path.join(root, "node_modules");
  pkg(path.join(top, "@wdio", "logger"), "@wdio/logger", nested ? "9.29.1" : "10.0.0");
  pkg(path.join(top, "webdriverio"), "webdriverio", "10.0.2");
  const webdriverDir = nested ? path.join(top, "webdriverio", "node_modules", "webdriver") : path.join(top, "webdriver");
  pkg(webdriverDir, "webdriver", "10.0.2");
  if (nested) pkg(path.join(webdriverDir, "node_modules", "@wdio", "logger"), "@wdio/logger", "10.0.0");
  fs.writeFileSync(path.join(root, "entry.mjs"), "");
  return root;
}

test("日志模块同一性：本仓库的依赖树上，本模块与 webdriver 解析到同一份 @wdio/logger", () => {
  assert.equal(sameLoggerAsWebdriver(), true);
});

test("日志模块同一性：两边分成两份时判为不同，安装掩码前即可发现", () => {
  for (const nested of [false, true]) {
    const root = fakeDependencyTree(nested);
    try {
      assert.equal(sameLoggerAsWebdriver(pathToFileURL(path.join(root, "entry.mjs"))), !nested, `nested=${nested}`);
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  }
});

test("用例表逐条：webdriver logger 写出的文字与 redactSecrets 盖住的范围相同", async () => {
  installWdioLogMasking();
  const logger = getLogger(WEBDRIVER_LOGGER);
  // 期望侧：用例表的期望输出里，规则二、三盖过的整段（参数名=*** 与 /remote-endpoint/***）换成 @wdio/logger 的掩码字面量。
  // 实际侧：logger 不收 userinfo 规则，故对它写出的文字再经一次 redactSecrets 补上 userinfo；若 logger 漏盖了签名或令牌，
  // 这一步会把它写成「参数名=***」，与期望侧的整段掩码不等，用例失败。期望侧借用的两条规则另由 redact.test.mts 的用例表逐条钉住，
  // 掩码字面量另由下面真实运行层期望里写出的 **MASKED** 钉住，所以它们写错时总有用例失败。
  // 每条输入写出的标准错误整份比对：恰是一行，行首是时间、级别与 logger 名，以换行结尾。
  const toWdioForm = (s: string) => s.replace(QUERY_SECRET, SENSITIVE_DATA_REPLACER).replace(ENDPOINT_TOKEN, SENSITIVE_DATA_REPLACER);
  const expected = CASES.map(([input, redacted]) => [input, `<TIME> ERROR ${WEBDRIVER_LOGGER}: ${toWdioForm(redacted)}\n`]);
  const masked = expected.filter(([, line]) => line.includes(SENSITIVE_DATA_REPLACER)).length;
  assert.ok(masked >= 10, `用例表里该有足够多的条目被盖住，实际 ${masked} 条`);
  const got: string[][] = [];
  for (const [input] of CASES) got.push([input, redactSecrets(await stampedStderr(() => logger.error(input)))]);
  assert.deepStrictEqual(got, expected);
});

// ---- 真实运行层 ----

// 假 WebDriver 服务：sessionOk 时 POST /session 建会话成功、其余请求直接断开连接（客户端得到 UND_ERR_SOCKET，相当于会话被外部
// 停止后的请求失败）；否则 POST /session 回 500，错误消息里带着预签名的应用地址（应用下载失败时服务端的报错形态）。
async function fakeWebDriver(opts: { sessionOk: boolean; failureMessage?: string }): Promise<{ port: number; close: () => Promise<void> }> {
  const server = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      const isCreate = req.method === "POST" && (req.url ?? "").endsWith("/session");
      if (isCreate && opts.sessionOk) {
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ value: { sessionId: "s1", capabilities: { platformName: "Android" } } }));
      } else if (isCreate) {
        res.writeHead(500, { "content-type": "application/json" });
        res.end(JSON.stringify({ value: { error: "session not created", message: opts.failureMessage ?? "", stacktrace: "" } }));
      } else {
        req.socket.destroy();
      }
    });
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const port = (server.address() as { port: number }).port;
  return { port, close: () => new Promise<void>((r) => server.close(() => r())) };
}

// 样本取用例表：设备端点那条的路径给 hub 路径，预签名地址那条（带 Credential 与 Signature）放进服务端的报错消息
const [ENDPOINT_SAMPLE] = CASES.find(([i]) => i.includes("/remote-endpoint/") && i.endsWith("/wd/hub/session"))!;
const ENDPOINT_PATH = new URL(ENDPOINT_SAMPLE).pathname.replace(/\/session$/, "");
const [PRESIGNED_SAMPLE] = CASES.find(([i]) => i.includes("X-Amz-Credential=") && i.includes("X-Amz-Signature="))!;
// 预签名样本经掩码之后的写法：Credential 与 Signature 两个参数连同参数名整段换成掩码（Signature 的值一直延续到后面的冒号），其余参数
// 保留明文，便于诊断过期一类问题
const MASKED_PRESIGNED = "https://b.s3.amazonaws.com/k?X-Amz-Algorithm=AWS4-HMAC-SHA256**MASKED**&X-Amz-Date=20260101T000000Z"
  + "&X-Amz-Expires=900&X-Amz-SignedHeaders=host**MASKED**";

test("真实运行：newSession 失败与请求最终失败的 error 行里，端点令牌与预签名签名都被盖住", async () => {
  installWdioLogMasking();
  const { remote } = await import("webdriverio");
  const base = { protocol: "http", hostname: "127.0.0.1", path: ENDPOINT_PATH, logLevel: WDIO_LOG_LEVEL,
                 connectionRetryCount: 0, connectionRetryTimeout: 5000 } as const;

  // ① newSession 失败：服务端报错消息带预签名地址，webdriver 在抛出前记下错误
  const refused = await fakeWebDriver({ sessionOk: false, failureMessage: `Problem downloading app from url ${PRESIGNED_SAMPLE}: 403` });
  const createOut = await stampedStderr(async () => {
    await assert.rejects(remote({ ...base, port: refused.port, capabilities: { platformName: "Android", "appium:app": PRESIGNED_SAMPLE } }));
  });
  await refused.close();

  // ② 请求最终失败：会话已建、之后的请求被断开，webdriver 先记一条带整条端点地址的 error 再抛出
  const dropping = await fakeWebDriver({ sessionOk: true });
  const requestOut = await stampedStderr(async () => {
    const browser = await remote({ ...base, port: dropping.port, capabilities: { platformName: "Android" } });
    await assert.rejects(browser.deleteSession());
  });
  await dropping.close();

  // 两次写出的标准错误整份比对：newSession 失败记两条（错误消息，与带栈帧的错误对象），请求最终失败记一条；端点地址里的令牌段与预签名
  // 地址的两个凭据参数都换成掩码
  const createdAt = `http://127.0.0.1:${refused.port}**MASKED**/wd/hub/session`;
  const downloading = `Problem downloading app from url ${MASKED_PRESIGNED} 403 when running "${createdAt}" with method "POST"`;
  assert.deepStrictEqual({ createOut, requestOut }, {
    createOut: `<TIME> ERROR ${WEBDRIVER_LOGGER}: WebDriverError: ${downloading}\n`
      + `<TIME> ERROR ${WEBDRIVER_LOGGER}: session not created: WebDriverError: ${downloading}\n`
      + "    at <STACK>\n",
    requestOut: `<TIME> ERROR ${WEBDRIVER_LOGGER}: WebDriverError: Request failed with error code UND_ERR_SOCKET when running `
      + `"http://127.0.0.1:${dropping.port}**MASKED**/wd/hub/session/s1" with method "DELETE"\n`,
  });
});

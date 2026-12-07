// WebdriverIO 日志凭据掩码的单测（ADR 0051 决策 11）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 分三层：
//   - 日志模块同一性：在临时目录里建的最小依赖树上，核对本模块与 webdriver 解析到的 @wdio/logger 分成两份的情况能被识别。
//   - 用例表层：engines/fixtures/redaction-cases.json 的每条输入经 webdriver logger 写出的标准错误与写定的正文整份比对，正文盖住的
//     范围另与用例表给 redactSecrets 写的期望相比（两边的掩码字面量不同：@wdio/logger 固定写 **MASKED**，且整段换掉「参数名=值」或
//     「/remote-endpoint/令牌」）。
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
import { captureStderr, plainError, rejected, webdriverErrorOf, type ThrownShape } from "../../testing/worker-exit.mjs";

// @wdio/logger 写不写颜色码由它所用的 chalk 在载入时按执行环境定下（FORCE_COLOR、CI 服务设的环境变量、命令行的 --color），整份比对的
// 结果因此会随执行测试的环境而变。本文件在载入 logger 之前把颜色固定为关闭（FORCE_COLOR 为 0 时 chalk 不看别的设置）：logger 与
// 引用它的本模块在这一句之后才载入，真实运行层的 webdriverio 也在用例里才载入
process.env.FORCE_COLOR = "0";
const { default: getLogger } = await import("@wdio/logger");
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

// redact 的两条规则：开头是保住前缀的捕获组，带全局标志（否则一行里只盖第一处）
const REDACT_RULES = [
  /((?:[?&]|&amp;)(?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential|gherkai_tunnel_token)=)[^&\t\n\r\f\v "#\\<]*/gi,
  /(\/remote-endpoint\/)[^/?#@\t\n\r\f\v "\\]+/g,
];
// 换算成的两条掩码：只把开头的捕获组改成非捕获组，标志不变
const MASKING_RULES = [
  /(?:(?:[?&]|&amp;)(?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential|gherkai_tunnel_token)=)[^&\t\n\r\f\v "#\\<]*/gi,
  /(?:\/remote-endpoint\/)[^/?#@\t\n\r\f\v "\\]+/g,
];

test("掩码串：两条规则，取自 redact 的同一正则对象，只把开头的捕获组改成非捕获组，标志不变", () => {
  assert.deepStrictEqual([QUERY_SECRET, ENDPOINT_TOKEN], REDACT_RULES);
  // @wdio/logger 按逗号切分掩码串：整串恰是两条规则以一个逗号相接，正则源里没有逗号（有的话会被静默切碎）
  assert.equal(WDIO_MASKING_PATTERNS, String.raw`/(?:(?:[?&]|&amp;)(?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential|gherkai_tunnel_token)=)[^&\t\n\r\f\v "#\\<]*/gi`
    + "," + String.raw`/(?:\/remote-endpoint\/)[^/?#@\t\n\r\f\v "\\]+/g`);
});

test("安装前 webdriver logger 没有这组掩码；安装后有，重复安装不叠加", () => {
  assert.equal(wdioLogMaskingInstalled(), false);
  installWdioLogMasking();
  assert.equal(wdioLogMaskingInstalled(), true);
  installWdioLogMasking();
  assert.deepStrictEqual(getLogger(WEBDRIVER_LOGGER).maskingPatterns, MASKING_RULES);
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

// 用例表每条输入（按用例表的顺序）经 webdriver logger 写出的正文。签名类参数、隧道令牌参数与端点路径令牌连同参数名或前缀整段换成
// **MASKED**，范围与用例表给 redactSecrets 写的期望相同（下面「用例表的期望列」一条核对）；userinfo 照原样写出：掩码不收 userinfo
// 规则（设备端点与预签名地址都不带 userinfo，规则的字符集又含逗号），这几条输入不是 webdriver 会写出的形态。
const MASKED_TEXTS = [
  "https://u1:p1@h.example/login",
  "https://token@h.example/",
  "https://h.example/login",
  "https://h.example/users/@alice",
  "https://h.example/?email=a@b.example",
  "先开 https://u1:p1@a.example/ 再开 http://u2:p2@b.example:8080/x",
  "u1:p1@h.example/login",
  "联系 alice@example.com",
  "打开https://example.com，用admin@corp.com登录",
  "https://a.example,x@b.example",
  "",
  "https://h.example/.well-known/gherkai-tunnel-auth**MASKED**",
  "https://h.example/x?a=1**MASKED**&b=2",
  "https://b.s3.amazonaws.com/k?X-Amz-Algorithm=AWS4-HMAC-SHA256**MASKED**&X-Amz-Date=20260101T000000Z&X-Amz-Expires=900" +
    "&X-Amz-SignedHeaders=host**MASKED**",
  "https://b.s3.amazonaws.com/k**MASKED**&X-Amz-Date=1",
  "**MASKED**",
  "<node url=\"https://b/k?X-Amz-Date=1**MASKED**&amp;X-Amz-Expires=9\"/>",
  "{\"url\":\"https://h/.well-known/gherkai-tunnel-auth**MASKED**\",\"k\":\"v\"}",
  "令牌 https://h/a**MASKED** 之后",
  "https://h/a?token=abc&signature=def",
  "https://devicefarm-remote.us-west-2.amazonaws.com**MASKED**/wd/hub/session",
  "端点 https://x.amazonaws.com**MASKED**",
  "https://u:p@h/x**MASKED**",
  "https://h/a**MASKED**#frag",
  "https://h/a**MASKED**\\def",
  "<a>https://h/a**MASKED**<br>",
  "https://x.amazonaws.com**MASKED**#frag",
  "https://x.amazonaws.com**MASKED**?a=1",
  "https://u:密钥@h/",
  "{\"ep\":\"https://x.amazonaws.com**MASKED**\"}",
  "端点 https://x.amazonaws.com**MASKED** 之后",
  "https://h/a?gherkai_tunnel_to\u212Aen=abc",                       // 参数名里是开尔文符号 U+212A，不算隧道令牌参数
  "https://x.amazonaws.com**MASKED**",
  "https://x.amazonaws.com**MASKED**",
  "https://h/**MASKED**&X-Amz-Date=20260101",
  "https://h/**MASKED**&X-Amz-Date=20260101",
];

test("用例表逐条：webdriver logger 写出的文字与写定的正文相同（正文与 redactSecrets 盖住的范围相同，见下一条）", async () => {
  installWdioLogMasking();
  const logger = getLogger(WEBDRIVER_LOGGER);
  // 每条输入写出的标准错误整份比对：恰是一行，行首是时间、级别与 logger 名，以换行结尾
  const got: string[][] = [];
  for (const [input] of CASES) got.push([input, await stampedStderr(() => logger.error(input))]);
  assert.deepStrictEqual(got, CASES.map(([input], i) => [input, `<TIME> ERROR webdriver: ${MASKED_TEXTS[i]}\n`]));
});

// 上面写定的正文与用例表给 redactSecrets 写的期望盖住同样的范围（ADR 0051 决策 11：两边用同一份用例校验）。期望那一列里规则二、三
// 写成的「参数名=***」与「/remote-endpoint/***」连同前缀整段换成 **MASKED**，应当恰是正文补上 userinfo 规则之后的文字。补 userinfo
// 用 redactSecrets，它只作用于写定的正文，不作用于 logger 的输出：正文漏盖一处签名或令牌时，redactSecrets 把它写成「参数名=***」，
// 与期望列换算出的 **MASKED** 不等；正文多盖一段时，期望列里那一段是明文，同样不等。
test("用例表的期望列：上面写定的正文与 redactSecrets 盖住的范围相同", () => {
  const wdioForm = (expected: string): string => expected
    .replace(/(?:[?&]|&amp;)[^=&?#\s]+=\*\*\*/g, "**MASKED**")
    .replace(/\/remote-endpoint\/\*\*\*/g, "**MASKED**");
  assert.deepStrictEqual(MASKED_TEXTS.map(redactSecrets), CASES.map(([, expected]) => wdioForm(expected)));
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
  let createError: ThrownShape | undefined;
  const createOut = await stampedStderr(async () => {
    createError = await rejected(remote({ ...base, port: refused.port, capabilities: { platformName: "Android", "appium:app": PRESIGNED_SAMPLE } }));
  });
  await refused.close();

  // ② 请求最终失败：会话已建、之后的请求被断开，webdriver 先记一条带整条端点地址的 error 再抛出
  const dropping = await fakeWebDriver({ sessionOk: true });
  let requestError: unknown;
  const requestOut = await stampedStderr(async () => {
    const browser = await remote({ ...base, port: dropping.port, capabilities: { platformName: "Android" } });
    await assert.rejects(browser.deleteSession(), (e) => { requestError = e; return true; });
  });
  await dropping.close();

  // 两次写出的标准错误整份比对：newSession 失败记两条（错误消息，与带栈帧的错误对象），请求最终失败记一条；端点地址里的令牌段与预签名
  // 地址的两个凭据参数都换成掩码。抛出物不经 logger，带的是明文：建会话失败抛出的恰是 Error、整份比；请求最终失败抛出的错误上带着
  // webdriver 发这次请求的选项（连接池、中止信号与请求头），用例控制不了，按要素比（类名、整句、请求地址与其余自有属性）
  const createdAt = `http://127.0.0.1:${refused.port}**MASKED**/wd/hub/session`;
  const downloading = `Problem downloading app from url ${MASKED_PRESIGNED} 403 when running "${createdAt}" with method "POST"`;
  const requestUrl = `http://127.0.0.1:${dropping.port}${ENDPOINT_PATH}/session/s1`;
  assert.deepStrictEqual({ createOut, requestOut, createError, requestError: webdriverErrorOf(requestError) }, {
    createOut: `<TIME> ERROR ${WEBDRIVER_LOGGER}: WebDriverError: ${downloading}\n`
      + `<TIME> ERROR ${WEBDRIVER_LOGGER}: session not created: WebDriverError: ${downloading}\n`
      + "    at <STACK>\n",
    requestOut: `<TIME> ERROR ${WEBDRIVER_LOGGER}: WebDriverError: Request failed with error code UND_ERR_SOCKET when running `
      + `"http://127.0.0.1:${dropping.port}**MASKED**/wd/hub/session/s1" with method "DELETE"\n`,
    createError: plainError(`WebDriverError: Problem downloading app from url ${PRESIGNED_SAMPLE}: 403 when running `
      + `"http://127.0.0.1:${refused.port}${ENDPOINT_PATH}/session" with method "POST"`),
    requestError: {
      type: "WebDriverRequestError",
      message: `WebDriverError: Request failed with error code UND_ERR_SOCKET when running "${requestUrl}" with method "DELETE"`,
      url: requestUrl, fields: { statusCode: undefined, body: undefined, code: "UND_ERR_SOCKET" },
    },
  });
});

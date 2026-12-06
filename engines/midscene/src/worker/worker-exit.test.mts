// testing/worker-exit.mts 里各个辅助自身的用例，每条一个输入、与写出的期望整份相比：取回的是整份出口，少取一个输出流、不交 stdin、
// 按块解码把多字节字符拆坏、漏掉信号、去掉开头的 U+FEFF、把坏字节换成 U+FFFD、统一换行或去掉空行、把超时当成正常结束、写 stdin 时的
// EPIPE 冒成未处理的错误或别的写入错误被吞掉、关不掉标准错误的读端、读请求体时逐块解码或接受已经解码过的块、一段 JSON 首尾的空白
// 或重复的键被放过，这里的用例都会失败。
// 运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert/strict";
import childProcess, { type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as http from "node:http";
import { syncBuiltinESMExports } from "node:module";
import * as os from "node:os";
import * as path from "node:path";
import { Readable } from "node:stream";
import {
  captureStderr, decodeText, jsonLines, jsonValue, midsceneWorkerExit, processExit, readText, streamText, workerEnv,
} from "../../testing/worker-exit.mjs";

const ECHO = [
  "let data = [];",
  "process.stdin.on('data', (c) => data.push(c));",
  "process.stdin.on('end', () => {",
  "  process.stdout.write(Buffer.concat(data));",
  "  process.stderr.write(`${process.env.RUN_ID}|${process.env.AWS_REGION}\\n`);",
  "  process.exitCode = 3;",
  "});",
].join("\n");

/** 在一个临时目录里写下 bytes，交回 readText 读到的文本或它抛出的错误的名字与说明，连同那个临时目录：临时目录每次执行都不同，说明
 *  里的路径由用例以它拼出。 */
function readWritten(name: string, bytes: number[]): { dir: string; read: { text: string } | { error: { name: string; message: string } } } {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-read-"));
  try {
    const file = path.join(dir, name);
    fs.writeFileSync(file, Buffer.from(bytes));
    try {
      return { dir, read: { text: readText(file) } };
    } catch (e) {
      return { dir, read: { error: { name: (e as Error).name, message: (e as Error).message } } };
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** read(text) 抛出的错误的名字与说明；没有抛出时为 undefined。read 缺省为 jsonLines。 */
function refused(text: string, read: (t: string) => unknown = jsonLines): { name: string; message: string } | undefined {
  try {
    read(text);
  } catch (e) {
    return { name: (e as Error).name, message: (e as Error).message };
  }
  return undefined;
}

/** streamText 读 stream 的结果：读到的文本，或它拒绝时的错误的名字与说明。 */
async function streamed(stream: AsyncIterable<unknown>): Promise<{ text: string } | { error: { name: string; message: string } }> {
  try {
    return { text: await streamText(stream, "请求体") };
  } catch (e) {
    return { error: { name: (e as Error).name, message: (e as Error).message } };
  }
}

// ---- processExit ----

test("processExit 把字符串形式的 stdin 与环境变量交给子进程，取回退出码与两个输出流的全文", async () => {
  assert.deepStrictEqual(await processExit([process.execPath, "-e", ECHO], { stdin: "第一行\n第二行", env: workerEnv({ RUN_ID: "run-1" }) }),
    { code: 3, signal: null, stdout: "第一行\n第二行", stderr: "run-1|undefined\n" });
});

test("processExit 把字节形式的 stdin 原样交给子进程", async () => {
  assert.deepStrictEqual(
    await processExit([process.execPath, "-e", ECHO], { stdin: Buffer.from([0xe4, 0xb8, 0x80, 0x0a]), env: workerEnv({ RUN_ID: "run-1" }) }),
    { code: 3, signal: null, stdout: "一\n", stderr: "run-1|undefined\n" });
});

test("processExit 不给 stdin 时子进程读到的是空输入；不给 env 时用 workerEnv()，测试进程里设着的 RUN_ID 与 AWS_REGION 不传下去", async () => {
  const saved = { RUN_ID: process.env.RUN_ID, AWS_REGION: process.env.AWS_REGION };
  process.env.RUN_ID = "from-the-test-process";
  process.env.AWS_REGION = "eu-west-1";
  try {
    assert.deepStrictEqual(await processExit([process.execPath, "-e", ECHO]),
      { code: 3, signal: null, stdout: "", stderr: "undefined|undefined\n" });
  } finally {
    for (const [k, v] of Object.entries(saved)) if (v === undefined) delete process.env[k]; else process.env[k] = v;
  }
});

test("processExit 收齐字节之后再解码：一个汉字的三个字节分两次写出也不被拆坏", async () => {
  const split = "process.stdout.write(Buffer.from([0xe4])); setTimeout(() => process.stdout.write(Buffer.from([0xb8, 0x80, 0x0a])), 100);";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", split]), { code: 0, signal: null, stdout: "一\n", stderr: "" });
});

test("processExit 把两条流开头的 U+FEFF 留在取回的文本里，中间的同样保留", async () => {
  const bom = "process.stdout.write(Buffer.from([0xef, 0xbb, 0xbf, 0x7b, 0x7d, 0x0a, 0xef, 0xbb, 0xbf, 0x0a]));"
    + " process.stderr.write(Buffer.from([0xef, 0xbb, 0xbf, 0x78, 0x0a]));";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", bom]),
    { code: 0, signal: null, stdout: "\ufeff{}\n\ufeff\n", stderr: "\ufeffx\n" });
});

test("processExit 把两条流里的回车与连续的换行原样取回", async () => {
  const crlf = "process.stdout.write('a\\r\\n\\n'); process.stderr.write('b\\r\\n\\n');";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", crlf]), { code: 0, signal: null, stdout: "a\r\n\n", stderr: "b\r\n\n" });
});

test("processExit 对含非法字节的标准输出拒绝，说明里点名是标准输出", async () => {
  await assert.rejects(processExit([process.execPath, "-e", "process.stdout.write(Buffer.from([0x61, 0xff, 0x0a]));"]),
    { name: "Error", message: '标准输出不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："a\ufffd\\n"' });
});

test("processExit 对以截断的多字节序列结尾的标准错误拒绝，说明里点名是标准错误", async () => {
  await assert.rejects(processExit([process.execPath, "-e", "process.stderr.write(Buffer.from([0x61, 0xe4, 0xb8]));"]),
    { name: "Error", message: '标准错误不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："a\ufffd"' });
});

test("processExit 取回结束子进程的信号", async () => {
  assert.deepStrictEqual(await processExit([process.execPath, "-e", "process.kill(process.pid, 'SIGTERM'); setTimeout(() => {}, 5000);"]),
    { code: null, signal: "SIGTERM", stdout: "", stderr: "" });
});

test("processExit 超时：接住 SIGTERM、以 0 退出的子进程不算正常结束，以超时拒绝，说明里带已收到的两条流", async () => {
  const graceful = "process.on('SIGTERM', () => { process.stdout.write('bye\\n'); process.exit(0); });"
    + " process.stdout.write('started\\n'); process.stderr.write('waiting\\n'); setInterval(() => {}, 1000);";
  await assert.rejects(processExit([process.execPath, "-e", graceful], { timeoutMs: 1000 }), {
    name: "Error",
    message: '子进程超过 1000 毫秒没有结束，已向它发出 SIGTERM（退出码 0，信号 null）。已收到的标准输出："started\\nbye\\n"；标准错误："waiting\\n"',
  });
});

test("processExit 超时：不理会 SIGTERM 的子进程在 SIGTERM 之后 5 秒收到 SIGKILL，同样以超时拒绝", { timeout: 30_000 }, async () => {
  // 子进程收到 SIGTERM 时写一行 term，说明里的标准输出因此照得出 SIGTERM 先到；从起子进程到拒绝至少隔着 SIGTERM 到 SIGKILL 的 5 秒
  // （另有 500 毫秒的超时，留作计时的误差）
  const stubborn = "process.on('SIGTERM', () => { process.stdout.write('term\\n'); }); process.stdout.write('started\\n'); setInterval(() => {}, 1000);";
  const started = performance.now();
  const error = await processExit([process.execPath, "-e", stubborn], { timeoutMs: 500 }).then(() => undefined, (e: Error) => e);
  const waited = performance.now() - started;
  assert.deepStrictEqual({ name: error?.name, message: error?.message, killedAfterFiveSeconds: waited >= 5_000 }, {
    name: "Error",
    message: '子进程超过 500 毫秒没有结束，已向它发出 SIGTERM 与 SIGKILL（退出码 null，信号 SIGKILL）。已收到的标准输出："started\\nterm\\n"；标准错误：""',
    killedAfterFiveSeconds: true,
  });
});

test("processExit 给了 stdin、子进程不读就退出：写入遇到的 EPIPE 不让辅助失败，照常取回出口", async () => {
  // 8 MiB 远超管道的缓冲：子进程退出时这份输入还没有写完
  assert.deepStrictEqual(
    await processExit([process.execPath, "-e", "process.stdout.write('done\\n');"], { stdin: Buffer.alloc(8 * 1024 * 1024, 0x61) }),
    { code: 0, signal: null, stdout: "done\n", stderr: "" });
});

test("processExit 写 stdin 遇到 EPIPE 以外的错误时以那个错误拒绝，并以 SIGKILL 结束子进程", async () => {
  // 真实的子进程造不出 EPIPE 以外的管道写入错误：替换 child_process.spawn（经 syncBuiltinESMExports 同步到辅助导入的那个绑定），
  // 起真实的子进程之后让它的 stdin 以 EIO 出错
  const realSpawn = childProcess.spawn;
  let child: ChildProcess | undefined;
  let closed: Promise<{ code: number | null; signal: NodeJS.Signals | null } | string> | undefined;
  childProcess.spawn = ((...args: Parameters<typeof realSpawn>) => {
    const started: ChildProcess = realSpawn(...args);
    child = started;
    closed = new Promise((resolve) => {
      // 辅助结束了子进程时它很快关闭；10 秒之内没有关闭即记为没有结束，子进程由 finally 结束
      const deadline = setTimeout(() => resolve("10 秒之内没有结束"), 10_000);
      started.on("close", (code, signal) => { clearTimeout(deadline); resolve({ code, signal }); });
    });
    process.nextTick(() => started.stdin!.destroy(Object.assign(new Error("写入失败"), { code: "EIO" })));
    return started;
  }) as typeof realSpawn;
  syncBuiltinESMExports();
  try {
    const error = await processExit([process.execPath, "-e", "process.stdin.resume(); setInterval(() => {}, 1000);"], { stdin: "x" })
      .then(() => undefined, (e: NodeJS.ErrnoException) => e);
    assert.deepStrictEqual({ name: error?.name, message: error?.message, code: error?.code, child: await closed },
      { name: "Error", message: "写入失败", code: "EIO", child: { code: null, signal: "SIGKILL" } });
  } finally {
    childProcess.spawn = realSpawn;
    syncBuiltinESMExports();
    if (child && child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
  }
});

test("processExit 的附加描述符：第一项成为子进程的 3 号描述符", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-fds-"));
  const file = path.join(dir, "events.jsonl");
  const fd = fs.openSync(file, "w");
  try {
    const exit = await processExit([process.execPath, "-e", "require('node:fs').writeSync(3, '{\"type\":\"x\"}\\n');"], { fds: [fd] });
    assert.deepStrictEqual({ exit, written: readText(file) },
      { exit: { code: 0, signal: null, stdout: "", stderr: "" }, written: '{"type":"x"}\n' });
  } finally {
    fs.closeSync(fd);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("processExit 的 closeStderr：子进程起来时标准错误的读端已经关掉，它写标准错误遇到 EPIPE，取回的标准错误是空串", async () => {
  // 子进程把标准错误上的写入错误记到标准输出：读端没有关掉（接 /dev/null 或只排空）时写入成功，标准输出为空
  const writer = "process.stderr.on('error', (e) => require('node:fs').writeSync(1, `error:${e.code}\\n`));"
    + " setTimeout(() => process.stderr.write('x\\n'), 100);";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", writer], { closeStderr: true }),
    { code: 0, signal: null, stdout: "error:EPIPE\n", stderr: "" });
});

// ---- workerEnv 与 midsceneWorkerExit ----

test("workerEnv 只继承列出的变量，关掉实例元数据的凭证查询，再加上给出的；值为 undefined 的去掉", () => {
  const set: Record<string, string> = {
    PATH: "/p", HOME: "/h", TMPDIR: "/t", LANG: "C.UTF-8", LC_ALL: "C", NODE_OPTIONS: "--no-warnings", AWS_REGION: "eu-west-1",
    MIDSCENE_MODEL_ID: "m",
  };
  const saved = Object.fromEntries(Object.keys(set).map((k) => [k, process.env[k]]));
  Object.assign(process.env, set);
  try {
    assert.deepStrictEqual(workerEnv({ RUN_ID: "run-1", PATH: undefined }), {
      HOME: "/h", TMPDIR: "/t", LANG: "C.UTF-8", LC_ALL: "C", NODE_OPTIONS: "--no-warnings", AWS_EC2_METADATA_DISABLED: "true", RUN_ID: "run-1",
    });
  } finally {
    for (const [k, v] of Object.entries(saved)) if (v === undefined) delete process.env[k]; else process.env[k] = v;
  }
});

test("midsceneWorkerExit 执行真实的 bin.mts：匹配查询的输入不合形态时以 2 退出、标准输出为空、标准错误恰是那一句", async () => {
  assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}" }), {
    code: 2, signal: null, stdout: "", stderr: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n",
  });
});

// ---- readText ----

test("readText 读出文件的全部字节：开头的 U+FEFF 保留", () => {
  assert.deepStrictEqual(readWritten("bom.json", [0xef, 0xbb, 0xbf, 0x7b, 0x7d, 0x0a]).read, { text: "\ufeff{}\n" });
});

test("readText 把回车与连续的换行原样读出", () => {
  assert.deepStrictEqual(readWritten("crlf.jsonl", [0x7b, 0x7d, 0x0d, 0x0a, 0x0a]).read, { text: "{}\r\n\n" });
});

test("readText 对不是 UTF-8 的文件拒绝并点名文件", () => {
  const { dir, read } = readWritten("bad.json", [0x7b, 0xff, 0x7d]);
  assert.deepStrictEqual(read, {
    error: { name: "Error", message: `${path.join(dir, "bad.json")} 的内容不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："{\ufffd}"` },
  });
});

// ---- decodeText ----

test("decodeText 把字节解成文本：开头的 U+FEFF、回车与连续的换行原样保留", () => {
  assert.strictEqual(decodeText(new Uint8Array([0xef, 0xbb, 0xbf, 0xe4, 0xb8, 0x80, 0x0d, 0x0a, 0x0a]), "请求体"), "\ufeff一\r\n\n");
});

test("decodeText 对不是 UTF-8 的字节拒绝，说明里点名读的是什么", () => {
  assert.deepStrictEqual(refused("", () => decodeText(new Uint8Array([0x7b, 0xe4, 0xb8]), "请求体")),
    { name: "Error", message: '请求体不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："{\ufffd"' });
});

// ---- streamText ----

test("streamText 收齐全部字节之后再解码：一个汉字的三个字节分在两块里也不被拆坏，开头的 U+FEFF 保留", async () => {
  const chunks = [Buffer.from([0xef, 0xbb, 0xbf, 0x7b, 0xe4]), Buffer.from([0xb8, 0x80, 0x7d])];
  assert.deepStrictEqual(await streamed(Readable.from(chunks)), { text: "\ufeff{一}" });
});

test("streamText 对不是 UTF-8 的字节拒绝，说明里点名读的是什么", async () => {
  assert.deepStrictEqual(await streamed(Readable.from([Buffer.from([0x61, 0xff])])),
    { error: { name: "Error", message: '请求体不是 UTF-8 文本（2 个字节，坏字节显示成 U+FFFD）："a\ufffd"' } });
});

test("streamText 对设了编码、交出字符串的流拒绝", async () => {
  const decoded = Readable.from([Buffer.from("{}")]).setEncoding("utf-8");
  assert.deepStrictEqual(await streamed(decoded),
    { error: { name: "Error", message: "请求体交来的一块不是字节（string）：流设了编码，块已经逐块解码过" } });
});

test("streamText 读假端点收到的真实请求：客户端分两次写出、一个汉字跨两次写入的请求体原样读出", async () => {
  const bodies: string[] = [];
  const server = http.createServer(async (req, res) => {
    bodies.push(await streamText(req, "请求体"));
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const { port } = server.address() as import("node:net").AddressInfo;
    await new Promise<void>((resolve, reject) => {
      const req = http.request({ host: "127.0.0.1", port, method: "POST" }, (res) => { res.resume(); res.on("end", resolve); });
      req.on("error", reject);
      req.write(Buffer.from([0x7b, 0x22, 0xe4]));
      setTimeout(() => req.end(Buffer.from([0xb8, 0x80, 0x22, 0x3a, 0x31, 0x7d])), 50);
    });
    assert.deepStrictEqual(bodies, ['{"一":1}']);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

// ---- jsonLines ----

test("jsonLines 把空的输出读成空列表", () => {
  assert.deepStrictEqual(jsonLines(""), []);
});

test("jsonLines 逐行读出每一个 JSON 值", () => {
  assert.deepStrictEqual(jsonLines('{"a":1}\n[2]\n'), [{ a: 1 }, [2]]);
});

test("jsonLines 不把字符串里的冒号、引号与括号当作键；不同层的对象各有自己的键", () => {
  assert.deepStrictEqual(jsonLines('{"k":"a\\":{b","a":{"k":1},"c":[{"x":1},{"x":2}]}\n'),
    [{ k: 'a":{b', a: { k: 1 }, c: [{ x: 1 }, { x: 2 }] }]);
});

test("jsonLines 对空行抛出", () => {
  assert.deepStrictEqual(refused('{"a":1}\n\n[2]\n'),
    { name: "Error", message: '第 2 行不是一个完整的 JSON 值（SyntaxError: Unexpected end of JSON input）：""' });
});

test("jsonLines 对不是 JSON 的行抛出", () => {
  assert.deepStrictEqual(refused('{"a":1}\nhello\n'),
    { name: "Error", message: '第 2 行不是一个完整的 JSON 值（SyntaxError: Unexpected token \'h\', "hello" is not valid JSON）："hello"' });
});

test("jsonLines 对 JSON 里没有的字面量 NaN 抛出", () => {
  assert.deepStrictEqual(refused('{"a":NaN}\n'), {
    name: "Error",
    message: '第 1 行不是一个完整的 JSON 值（SyntaxError: Unexpected token \'N\', "{"a":NaN}" is not valid JSON）："{\\"a\\":NaN}"',
  });
});

test("jsonLines 对没有以换行结尾的末行抛出", () => {
  assert.deepStrictEqual(refused('{"a":1}'), { name: "Error", message: '输出的末行没有以换行结尾："{\\"a\\":1}"' });
});

// 每行恰是一个 JSON 值，不带 JSON 允许的首尾空白（空格、制表符、回车）：行首与行尾各三种，每种一条
for (const [where, text, line] of [
  ["行尾的回车", '{"a":1}\r\n', '"{\\"a\\":1}\\r"'],
  ["行尾的空格", '{"a":1} \n', '"{\\"a\\":1} "'],
  ["行尾的制表符", '{"a":1}\t\n', '"{\\"a\\":1}\\t"'],
  ["行首的回车", '\r{"a":1}\n', '"\\r{\\"a\\":1}"'],
  ["行首的空格", ' {"a":1}\n', '" {\\"a\\":1}"'],
  ["行首的制表符", '\t{"a":1}\n', '"\\t{\\"a\\":1}"'],
] as const) test(`jsonLines 对${where}抛出`, () => {
  assert.deepStrictEqual(refused(text), { name: "Error", message: `第 1 行不是一个完整的 JSON 值（行首或行尾有空白）：${line}` });
});

test("jsonLines 拒绝同一个对象里重复的键", () => {
  assert.deepStrictEqual(refused('{"a":1,"a":2}\n'),
    { name: "Error", message: '第 1 行不是一个完整的 JSON 值（同一个对象里的键重复出现：["a"]）："{\\"a\\":1,\\"a\\":2}"' });
});

test("jsonLines 把转义写法不同的同一个键算作重复，嵌套对象里的同样算", () => {
  assert.deepStrictEqual(refused('{"x":{"b":1,"\\u0062":2}}\n'),
    { name: "Error", message: '第 1 行不是一个完整的 JSON 值（同一个对象里的键重复出现：["b"]）："{\\"x\\":{\\"b\\":1,\\"\\\\u0062\\":2}}"' });
});

// ---- jsonValue ----

test("jsonValue 读出一个 JSON 值：值内部的空白与换行照 JSON 的规则接受", () => {
  assert.deepStrictEqual(jsonValue('{"a": [1, {"b":"x"}],\n"c":null}'), { a: [1, { b: "x" }], c: null });
});

test("jsonValue 对空串抛出", () => {
  assert.deepStrictEqual(refused("", jsonValue),
    { name: "Error", message: '不是一个完整的 JSON 值（SyntaxError: Unexpected end of JSON input）：""' });
});

test("jsonValue 对两个前后相接的 JSON 值抛出", () => {
  assert.deepStrictEqual(refused("1 2", jsonValue), {
    name: "Error",
    message: '不是一个完整的 JSON 值（SyntaxError: Unexpected non-whitespace character after JSON at position 2 (line 1 column 3)）："1 2"',
  });
});

// 开头与末尾不许有 JSON 允许的空白（空格、制表符、回车、换行）：两端各四种，每种一条
for (const [where, text, shown] of [
  ["末尾的换行", '{"a":1}\n', '"{\\"a\\":1}\\n"'],
  ["末尾的回车", '{"a":1}\r', '"{\\"a\\":1}\\r"'],
  ["末尾的空格", '{"a":1} ', '"{\\"a\\":1} "'],
  ["末尾的制表符", '{"a":1}\t', '"{\\"a\\":1}\\t"'],
  ["开头的换行", '\n{"a":1}', '"\\n{\\"a\\":1}"'],
  ["开头的回车", '\r{"a":1}', '"\\r{\\"a\\":1}"'],
  ["开头的空格", ' {"a":1}', '" {\\"a\\":1}"'],
  ["开头的制表符", '\t{"a":1}', '"\\t{\\"a\\":1}"'],
] as const) test(`jsonValue 对${where}抛出`, () => {
  assert.deepStrictEqual(refused(text, jsonValue), { name: "Error", message: `不是一个完整的 JSON 值（开头或末尾有空白）：${shown}` });
});

test("jsonValue 拒绝同一个对象里重复的键，嵌套对象里的同样拒绝", () => {
  assert.deepStrictEqual(refused('{"x":{"b":1,"b":2}}', jsonValue),
    { name: "Error", message: '不是一个完整的 JSON 值（同一个对象里的键重复出现：["b"]）："{\\"x\\":{\\"b\\":1,\\"b\\":2}}"' });
});

// ---- captureStderr ----

test("captureStderr 按字节收集、最后一次解码：跨两次写入的汉字不被拆坏，Uint8Array 与字符串都按字节收，开头的 U+FEFF 保留；写入的回调照常调用", async () => {
  const called: string[] = [];
  const got = await captureStderr(async () => {
    process.stderr.write(new Uint8Array([0xef, 0xbb, 0xbf, 0xe4]));
    process.stderr.write(new Uint8Array([0xb8, 0x80]), () => { called.push("bytes"); });
    process.stderr.write("二\n");
    process.stderr.write("e4b889", "hex", () => { called.push("hex"); });
    await new Promise((resolve) => setImmediate(resolve));
  });
  assert.deepStrictEqual({ got, called }, { got: "\ufeff一二\n三", called: ["bytes", "hex"] });
});

test("captureStderr 把回车与连续的换行原样取回", async () => {
  const got = await captureStderr(() => {
    process.stderr.write("a\r\n\n");
    process.stderr.write(new Uint8Array([0x62, 0x0d, 0x0a, 0x0a]));
  });
  assert.strictEqual(got, "a\r\n\nb\r\n\n");
});

test("captureStderr 对不是 UTF-8 的写入拒绝", async () => {
  await assert.rejects(captureStderr(() => { process.stderr.write(new Uint8Array([0x61, 0xff])); }),
    { name: "Error", message: '标准错误不是 UTF-8 文本（2 个字节，坏字节显示成 U+FFFD）："a\ufffd"' });
});

test("captureStderr 在 fn 抛出时照样还原 process.stderr.write，并抛出原来的错误", async () => {
  const original = process.stderr.write;
  const error = await captureStderr(() => { throw new Error("boom"); }).then(() => undefined, (e: Error) => e);
  assert.deepStrictEqual({ name: error?.name, message: error?.message, restored: process.stderr.write === original },
    { name: "Error", message: "boom", restored: true });
});

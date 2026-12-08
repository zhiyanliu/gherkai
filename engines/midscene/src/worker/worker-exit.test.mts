// testing/worker-exit.mts 里各个辅助自身的用例，每条一个输入、从导出的函数进入、与写出的期望整份相比：取回的是整份出口，少取一个输出流、
// 不交 stdin、按块解码把多字节字符拆坏、漏掉信号、去掉开头的 U+FEFF、把坏字节换成 U+FFFD、统一换行或去掉空行、把超时当成正常结束、
// 命令起不来时不拒绝、后代进程持有输出管道时一直不落定、迟于时限落定或替用例结束了后代进程、向已经结束的子进程报超时、写 stdin 时的 EPIPE
// 冒成未处理的错误或别的写入错误被吞掉、不给 stdin 时子进程继承了测试进程不会结束的标准输入、关不掉标准错误的读端、给了 env 仍与
// workerEnv 合并、继承来的 HOME 下的 ~/.aws 进了子进程、附加描述符只交出第一个、读请求体时逐块解码或接受已经解码过的块、一段 JSON 首尾
// 的空白或重复的键被放过、逐行读 JSON 的规则与 Python 一侧的 json_lines 不再相同、取标准错误解码失败或 fn 抛出之后没有还原
// process.stderr.write、fn 的错误换成了别的对象、抛出物的类名、自有字段或 cause 漏比、自有的 name、message、stack 或 cause 混进 fields、
// 没有抛出却交回形态、假 AWS 客户端漏记实参或单次超时、不要用例上下文的那一种替换了 AbortSignal.timeout、用例结束后 AbortSignal.timeout
// 没有还原，这里的用例都会失败。在测试进程里隔离宿主环境的 isolateHostEnv 由 host-env.test.mts 核。
// 运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import childProcess, { type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as http from "node:http";
import { syncBuiltinESMExports } from "node:module";
import * as os from "node:os";
import * as path from "node:path";
import { Readable } from "node:stream";
import { pathToFileURL } from "node:url";
import {
  captureStderr, decodeText, errorShape, fakeAwsClient, jsonLines, jsonValue, midsceneWorkerExit, plainError, processExit, readText,
  recordingAwsClient, rejected, streamText, thrown, webdriverErrorOf, workerEnv, type ThrownShape,
} from "../../testing/worker-exit.mjs";

const PKG = path.resolve(import.meta.dirname, "..", "..");

const ECHO = [
  "let data = [];",
  "process.stdin.on('data', (c) => data.push(c));",
  "process.stdin.on('end', () => {",
  "  process.stdout.write(Buffer.concat(data));",
  "  process.stderr.write(`${process.env.RUN_ID}|${process.env.AWS_REGION}\\n`);",
  "  process.exitCode = 3;",
  "});",
].join("\n");

/** 在一个临时目录里写下 bytes，交回 read(文件路径) 的结果，连同那个临时目录（之后删掉）：临时目录每次执行都不同，说明里的路径由用例
 *  以它拼出。 */
function readWritten<T>(name: string, bytes: number[], read: (file: string) => T): { dir: string; read: T } {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-read-"));
  try {
    const file = path.join(dir, name);
    fs.writeFileSync(file, Buffer.from(bytes));
    return { dir, read: read(file) };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** 子进程脚本的开头：起一个执行 code 的后代进程，它继承子进程的标准输出与标准错误，进程号写进 argv[1] 指定的文件；子进程不等它。 */
const spawnDescendant = (code: string): string =>
  `const d = require('node:child_process').spawn(process.execPath, ['-e', ${JSON.stringify(code)}], { stdio: ['ignore', 'inherit', 'inherit'] });`
  + " require('node:fs').writeFileSync(process.argv[1], String(d.pid)); d.unref();";

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

/** 执行 run(进程号文件)，之后以 SIGKILL 结束子进程留下的后代进程（进程号在那个文件里）并等它消失，用例之后不留下进程。用例超过
 *  node:test 的 timeout、被它中止时立即结束后代进程：管道随之关闭，一直不落定的辅助因此落定，run 不挂住，进程也不留下。 */
async function reapingDescendant<T>(t: TestContext, run: (pidFile: string) => Promise<T>): Promise<T> {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-descendant-"));
  const pidFile = path.join(dir, "descendant.pid");
  // 进程号文件还没有写完时读出的不是正整数：不发信号（进程号 0 与负数会把信号发给整个进程组）
  const descendantPid = (): number | null => {
    const pid = fs.existsSync(pidFile) ? Number(readText(pidFile)) : NaN;
    return Number.isInteger(pid) && pid > 0 ? pid : null;
  };
  const kill = () => {
    const pid = descendantPid();
    if (pid !== null && alive(pid)) process.kill(pid, "SIGKILL");
  };
  t.signal.addEventListener("abort", kill);
  try {
    return await run(pidFile);
  } finally {
    t.signal.removeEventListener("abort", kill);
    const pid = descendantPid();
    if (pid !== null) {
      kill();
      for (let i = 0; i < 250 && alive(pid); i++) await new Promise((resolve) => setTimeout(resolve, 20));
      assert.ok(!alive(pid), `后代进程 ${pid} 在 SIGKILL 之后 5 秒仍在`);
    }
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// 一直持有输出管道的后代进程：存活 600 秒、远长于辅助与用例的任何时限，由 reapingDescendant 结束。辅助只有自己销毁两条流才落定
const HOLDING_DESCENDANT = "setTimeout(() => {}, 600_000);";

// 匹配查询的输入不合形态时 worker 的整份出口（midsceneWorkerExit 的几条用例在它上面换一项）
const MATCH_REFUSED = {
  code: 2, signal: null, stdout: "", stderr: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n",
};
// 标准输入为空时 worker 的自检说明：事件与标准错误里各有一次
const NOT_A_JOB = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。";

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

test("processExit 的 stdin 为 null 时子进程同样读到空输入", async () => {
  assert.deepStrictEqual(await processExit([process.execPath, "-e", ECHO], { stdin: null, env: workerEnv({ RUN_ID: "run-1" }) }),
    { code: 3, signal: null, stdout: "", stderr: "run-1|undefined\n" });
});

test("processExit 不给 stdin 时，测试进程的标准输入是一条不会结束的管道也不影响：子进程读到空输入，在超时之前交回", async () => {
  // 执行本文件的测试进程的标准输入由 node --test 给出，用例控制不了：用例起的子进程再起一个扮作测试进程的进程（同样带预先载入的
  // 模块），后者的标准输入接一条前者一直不写、也不关的管道。后者调用 processExit、不给 stdin，把结果写到标准输出。processExit 让它起的
  // 子进程继承了那条管道时，读标准输入的子进程一直读不到结尾，以 3 秒的超时拒绝
  const reader = "let n = 0; process.stdin.on('data', (c) => { n += c.length; });"
    + " process.stdin.on('end', () => process.stdout.write(`读到 ${n} 个字节\\n`));";
  const helper = pathToFileURL(path.join(PKG, "testing", "worker-exit.mts")).href;
  const testProcess = `const { processExit } = await import(${JSON.stringify(helper)});`
    + ` const settled = await processExit([process.execPath, "-e", ${JSON.stringify(reader)}], { timeoutMs: 3000 })`
    + ".then((exit) => ({ exit }), (e) => ({ rejected: e.message }));"
    + " process.stdout.write(JSON.stringify(settled) + \"\\n\");";
  const parent = "const c = require('node:child_process').spawn(process.execPath,"
    + ` ['--import', 'tsx', '--import', './testing/isolate-host-env.mts', '--input-type=module', '-e', ${JSON.stringify(testProcess)}],`
    + " { stdio: ['pipe', 'inherit', 'inherit'] }); c.on('exit', (code) => process.exit(code ?? 1));";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", parent], { cwd: PKG }), {
    code: 0, signal: null, stdout: `${JSON.stringify({ exit: { code: 0, signal: null, stdout: "读到 0 个字节\n", stderr: "" } })}\n`, stderr: "",
  });
});

test("processExit 给了 env 时它就是子进程的全部环境，不与 workerEnv() 合并", async () => {
  const show = "process.stdout.write(`${process.env.RUN_ID}|${process.env.AWS_EC2_METADATA_DISABLED}|${process.env.PATH}\\n`);";
  assert.deepStrictEqual(await processExit([process.execPath, "-e", show], { env: { RUN_ID: "x" } }),
    { code: 0, signal: null, stdout: "x|undefined|undefined\n", stderr: "" });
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
  assert.deepStrictEqual(await rejected(processExit([process.execPath, "-e", "process.stdout.write(Buffer.from([0x61, 0xff, 0x0a]));"])),
    plainError('标准输出不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："a\ufffd\\n"'));
});

test("processExit 对以截断的多字节序列结尾的标准错误拒绝，说明里点名是标准错误", async () => {
  assert.deepStrictEqual(await rejected(processExit([process.execPath, "-e", "process.stderr.write(Buffer.from([0x61, 0xe4, 0xb8]));"])),
    plainError('标准错误不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："a\ufffd"'));
});

test("processExit 取回结束子进程的信号", async () => {
  assert.deepStrictEqual(await processExit([process.execPath, "-e", "process.kill(process.pid, 'SIGTERM'); setTimeout(() => {}, 5000);"]),
    { code: null, signal: "SIGTERM", stdout: "", stderr: "" });
});

// 起不来的命令以起子进程的错误拒绝：不给 stdin、给一个字节与给远超管道缓冲的 stdin 各一条（给了 stdin 时向起不来的子进程写入同样
// 出错，得到 EPIPE，拒绝的须是起子进程的错误）
const SPAWN_ENOENT: ThrownShape = {
  type: "Error", name: "Error", message: "spawn /nonexistent/prog ENOENT",
  fields: { errno: -2, code: "ENOENT", syscall: "spawn /nonexistent/prog", path: "/nonexistent/prog", spawnargs: [] },
};

test("processExit 对起不来的命令以起子进程的错误拒绝，不交回一次结束", async () => {
  assert.deepStrictEqual(await rejected(processExit(["/nonexistent/prog"])), SPAWN_ENOENT);
});

test("processExit 对起不来的命令给了 stdin 时，同样以起子进程的错误拒绝", async () => {
  assert.deepStrictEqual(await rejected(processExit(["/nonexistent/prog"], { stdin: "x" })), SPAWN_ENOENT);
});

test("processExit 对起不来的命令给了远超管道缓冲的 stdin 时，同样以起子进程的错误拒绝", async () => {
  assert.deepStrictEqual(await rejected(processExit(["/nonexistent/prog"], { stdin: Buffer.alloc(8 * 1024 * 1024, 0x61) })), SPAWN_ENOENT);
});

test("processExit 超时：接住 SIGTERM、以 0 退出的子进程不算正常结束，以超时拒绝，说明里带已收到的两条流", async () => {
  const graceful = "process.on('SIGTERM', () => { process.stdout.write('bye\\n'); process.exit(0); });"
    + " process.stdout.write('started\\n'); process.stderr.write('waiting\\n'); setInterval(() => {}, 1000);";
  assert.deepStrictEqual(await rejected(processExit([process.execPath, "-e", graceful], { timeoutMs: 1000 })),
    plainError('子进程超过 1000 毫秒没有结束，已向它发出 SIGTERM（退出码 0，信号 null）。已收到的标准输出："started\\nbye\\n"；标准错误："waiting\\n"'));
});

test("processExit 超时：没有接 SIGTERM 的子进程被它结束，同样以超时拒绝，说明里写出结束它的信号", async () => {
  const hanging = "process.stdout.write('started\\n'); setInterval(() => {}, 1000);";
  assert.deepStrictEqual(await rejected(processExit([process.execPath, "-e", hanging], { timeoutMs: 500 })),
    plainError('子进程超过 500 毫秒没有结束，已向它发出 SIGTERM（退出码 null，信号 SIGTERM）。已收到的标准输出："started\\n"；标准错误：""'));
});

test("processExit 超时：不理会 SIGTERM 的子进程在 SIGTERM 之后 5 秒收到 SIGKILL，同样以超时拒绝", { timeout: 30_000 }, async () => {
  // 子进程收到 SIGTERM 时写一行 term，说明里的标准输出因此照得出 SIGTERM 先到；从起子进程到拒绝至少隔着 SIGTERM 到 SIGKILL 的 5 秒
  // （另有 500 毫秒的超时，留作计时的误差）
  const stubborn = "process.on('SIGTERM', () => { process.stdout.write('term\\n'); }); process.stdout.write('started\\n'); setInterval(() => {}, 1000);";
  const started = performance.now();
  const error = await rejected(processExit([process.execPath, "-e", stubborn], { timeoutMs: 500 }));
  const waited = performance.now() - started;
  assert.deepStrictEqual({ error, killedAfterFiveSeconds: waited >= 5_000 }, {
    error: plainError('子进程超过 500 毫秒没有结束，已向它发出 SIGTERM 与 SIGKILL（退出码 null，信号 SIGKILL）。已收到的标准输出："started\\nterm\\n"；标准错误：""'),
    killedAfterFiveSeconds: true,
  });
});

test("processExit 超时：已收到的流不是 UTF-8 时说明里只写字节数，报的仍是超时", async () => {
  const badBytes = "process.stdout.write(Buffer.from([0x61, 0xff])); process.stderr.write('w\\n'); setInterval(() => {}, 1000);";
  assert.deepStrictEqual(await rejected(processExit([process.execPath, "-e", badBytes], { timeoutMs: 500 })),
    plainError('子进程超过 500 毫秒没有结束，已向它发出 SIGTERM（退出码 null，信号 SIGTERM）。已收到的标准输出：不是 UTF-8 文本的 2 个字节；标准错误："w\\n"'));
});

// 后代进程一直持有输出管道的两条：辅助在子进程结束之后 2 秒落定，那时后代进程仍在。从起子进程到拒绝的时长有下界（子进程结束之前的
// 时长加 2 秒）与上界（下界再加 4 秒，留给子进程的启动与机器的负载）。辅助一直不落定时 node:test 在 20 秒时中止用例（长于 timeoutMs
// 加 7 秒，见 ProcessOptions 的 timeoutMs），reapingDescendant 随之结束后代进程
test("processExit 子进程在超时之前自己退出、它的后代进程一直持有输出管道：2 秒之后销毁两条流，以后代持有管道拒绝，后代进程仍在；说明里带子进程的退出码与已收到的流", { timeout: 20_000 }, async (t) => {
  await reapingDescendant(t, async (pidFile) => {
    const script = spawnDescendant(HOLDING_DESCENDANT) + " process.stdout.write('started\\n');";
    const started = performance.now();
    const error = await rejected(processExit([process.execPath, "-e", script, pidFile], { timeoutMs: 5_000 }));
    const waited = performance.now() - started;
    assert.deepStrictEqual(
      { error, descendantAlive: alive(Number(readText(pidFile))), settledInTime: waited >= 2_000 && waited < 6_000 }, {
        error: plainError("子进程已结束，它的后代进程仍持有输出管道：子进程结束 2000 毫秒之后两条流仍没有都关闭（退出码 0，信号 null）。"
          + '已收到的标准输出："started\\n"；标准错误：""'),
        descendantAlive: true,
        settledInTime: true,
      });
  });
});

test("processExit 超时结束的子进程留下一直持有输出管道的后代进程：说明里先写超时与发出的信号，再写后代持有管道，后代进程仍在", { timeout: 20_000 }, async (t) => {
  await reapingDescendant(t, async (pidFile) => {
    const script = spawnDescendant(HOLDING_DESCENDANT) + " process.stdout.write('started\\n'); setInterval(() => {}, 1000);";
    const started = performance.now();
    const error = await rejected(processExit([process.execPath, "-e", script, pidFile], { timeoutMs: 500 }));
    const waited = performance.now() - started;
    assert.deepStrictEqual(
      { error, descendantAlive: alive(Number(readText(pidFile))), settledInTime: waited >= 2_500 && waited < 6_500 }, {
        error: plainError("子进程超过 500 毫秒没有结束，已向它发出 SIGTERM（退出码 null，信号 SIGTERM）。"
          + "子进程已结束，它的后代进程仍持有输出管道：子进程结束 2000 毫秒之后两条流仍没有都关闭。"
          + '已收到的标准输出："started\\n"；标准错误：""'),
        descendantAlive: true,
        settledInTime: true,
      });
  });
});

test("processExit 子进程在超时之前退出、后代进程过 1 秒才关上输出管道：不再向已经结束的子进程发信号，等到管道关闭，照常交回并入后代输出的出口", async (t) => {
  // 超时 500 毫秒短于后代持有管道的 1 秒：子进程退出之后超时不再生效；后代在子进程退出之后 2 秒的时限之内关上管道
  await reapingDescendant(t, async (pidFile) => {
    const script = spawnDescendant("setTimeout(() => process.stdout.write('late\\n'), 1000);") + " process.stdout.write('started\\n');";
    assert.deepStrictEqual(await processExit([process.execPath, "-e", script, pidFile], { timeoutMs: 500 }),
      { code: 0, signal: null, stdout: "started\nlate\n", stderr: "" });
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
    const error = await rejected(processExit([process.execPath, "-e", "process.stdin.resume(); setInterval(() => {}, 1000);"], { stdin: "x" }));
    assert.deepStrictEqual({ error, child: await closed },
      { error: { type: "Error", name: "Error", message: "写入失败", fields: { code: "EIO" } }, child: { code: null, signal: "SIGKILL" } });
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

test("processExit 的附加描述符：给两项时依次成为子进程的 3 号与 4 号描述符", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-fds-"));
  const [a, b] = [path.join(dir, "a.txt"), path.join(dir, "b.txt")];
  const fds = [fs.openSync(a, "w"), fs.openSync(b, "w")];
  try {
    const exit = await processExit(
      [process.execPath, "-e", "const fs = require('node:fs'); fs.writeSync(3, 'three\\n'); fs.writeSync(4, 'four\\n');"], { fds });
    assert.deepStrictEqual({ exit, a: readText(a), b: readText(b) },
      { exit: { code: 0, signal: null, stdout: "", stderr: "" }, a: "three\n", b: "four\n" });
  } finally {
    for (const fd of fds) fs.closeSync(fd);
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

/** 在测试进程里临时设上 set 里的变量执行 fn，之后还原。 */
function withHostEnv<T>(set: Record<string, string>, fn: () => T): T {
  const saved = Object.fromEntries(Object.keys(set).map((k) => [k, process.env[k]]));
  Object.assign(process.env, set);
  try {
    return fn();
  } finally {
    for (const [k, v] of Object.entries(saved)) if (v === undefined) delete process.env[k]; else process.env[k] = v;
  }
}

const INHERITED = { PATH: "/p", HOME: "/h", TMPDIR: "/t", NODE_OPTIONS: "--no-warnings" };
// 测试进程里设着、workerEnv 不继承的 locale 变量
const LOCALE = { LANG: "C.UTF-8", LC_ALL: "C" };

test("workerEnv 只继承列出的变量，关掉实例元数据的凭证查询，共享的 AWS 配置文件与凭证文件指向空设备，再加上给出的；值为 undefined 的去掉", () => {
  const got = withHostEnv({ ...INHERITED, ...LOCALE, AWS_REGION: "eu-west-1", MIDSCENE_MODEL_ID: "m" },
    () => workerEnv({ RUN_ID: "run-1", PATH: undefined }));
  assert.deepStrictEqual(got, {
    HOME: "/h", TMPDIR: "/t", NODE_OPTIONS: "--no-warnings", AWS_EC2_METADATA_DISABLED: "true",
    AWS_CONFIG_FILE: "/dev/null", AWS_SHARED_CREDENTIALS_FILE: "/dev/null", RUN_ID: "run-1",
  });
});

test("workerEnv 不继承测试进程里设着的 locale 变量、AWS 凭证、共享文件的位置与 RUN_ID", () => {
  const got = withHostEnv({ ...INHERITED, ...LOCALE, AWS_ACCESS_KEY_ID: "AKIAHOSTEXAMPLE", AWS_CONFIG_FILE: "/host/config", RUN_ID: "host" },
    () => workerEnv());
  assert.deepStrictEqual(got, {
    ...INHERITED, AWS_EC2_METADATA_DISABLED: "true", AWS_CONFIG_FILE: "/dev/null", AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
  });
});

test("workerEnv 的 extra 给了共享的 AWS 配置文件、凭证文件与实例元数据的开关时以给出的为准，给 undefined 时去掉", () => {
  const got = withHostEnv(INHERITED, () => workerEnv({
    AWS_CONFIG_FILE: "/case/config", AWS_SHARED_CREDENTIALS_FILE: undefined, AWS_EC2_METADATA_DISABLED: "false",
  }));
  assert.deepStrictEqual(got, { ...INHERITED, AWS_EC2_METADATA_DISABLED: "false", AWS_CONFIG_FILE: "/case/config" });
});

test("workerEnv 起的子进程读不到测试进程的 HOME 下 ~/.aws 里的区域、FIPS 设置与凭证：S3 客户端取不到区域，FIPS 为关，凭证取不到", async () => {
  // 子进程里两个 S3 客户端：不给区域的取区域；给了区域的取 FIPS 设置与凭证（FIPS 设置要先有区域才解得出）。错误写成 name 与整句
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-home-"));
  try {
    fs.mkdirSync(path.join(home, ".aws"));
    fs.writeFileSync(path.join(home, ".aws", "config"), "[default]\nregion = ap-south-1\nuse_fips_endpoint = true\n");
    fs.writeFileSync(path.join(home, ".aws", "credentials"), "[default]\naws_access_key_id = AKIAFROMHOMEFILE\naws_secret_access_key = secret\n");
    const probe = `const { S3Client } = await import(${JSON.stringify(import.meta.resolve("@aws-sdk/client-s3"))});`
      + " const settled = async (f) => { try { return { value: await f() }; } catch (e) { return { error: `${e.name}: ${e.message}` }; } };"
      + " const bare = new S3Client({}); const regional = new S3Client({ region: 'us-east-1' });"
      + " process.stdout.write(JSON.stringify({ region: await settled(() => bare.config.region()),"
      + " fips: await settled(() => regional.config.useFipsEndpoint()),"
      + " accessKeyId: await settled(async () => (await regional.config.credentials()).accessKeyId) }) + '\\n');";
    const env = withHostEnv({ HOME: home }, () => workerEnv());
    assert.deepStrictEqual(await processExit([process.execPath, "--input-type=module", "-e", probe], { env }), {
      code: 0, signal: null, stderr: "",
      stdout: `${JSON.stringify({
        region: { error: "Error: Region is missing" }, fips: { value: false },
        accessKeyId: { error: "CredentialsProviderError: Could not load credentials from any providers" },
      })}\n`,
    });
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test("midsceneWorkerExit 执行真实的 bin.mts：匹配查询的输入不合形态时以 2 退出、标准输出为空、标准错误恰是那一句", async () => {
  assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}" }), MATCH_REFUSED);
});

test("midsceneWorkerExit 的 nodeArgs 排在 tsx 之前交给 node：关掉原生类型剥离时，先于 tsx 载入的钩子还载入不了 .mts，worker 照常执行", async () => {
  // 钩子载入一个 .mts 文件、把结果写到标准错误：排在 tsx 之后时已能载入；worker 经 tsx 执行，不依赖原生类型剥离
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-hook-"));
  try {
    const typed = path.join(dir, "typed.mts");
    fs.writeFileSync(typed, "export const x: number = 1;\n");
    const code = `try { await import(${JSON.stringify(pathToFileURL(typed).href)}); process.stderr.write("已能载入 .mts\\n"); }`
      + ` catch (e) { process.stderr.write("还不能载入 .mts：" + e.code + "\\n"); }`;
    const nodeArgs = ["--no-experimental-strip-types", "--import", `data:text/javascript,${encodeURIComponent(code)}`];
    assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}", nodeArgs }),
      { ...MATCH_REFUSED, stderr: `还不能载入 .mts：ERR_UNKNOWN_FILE_EXTENSION\n${MATCH_REFUSED.stderr}` });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

/** 先于 tsx 载入的钩子：在 worker 执行之前把 stdout 与 stderr 里的字节写到 1 号与 2 号描述符（同步写，worker 退出时不会丢）。 */
const writingHook = (stdout: number[], stderr: number[]): string[] => {
  const code = `import { writeSync } from "node:fs"; writeSync(1, new Uint8Array(${JSON.stringify(stdout)}));`
    + ` writeSync(2, new Uint8Array(${JSON.stringify(stderr)}));`;
  return ["--import", `data:text/javascript,${encodeURIComponent(code)}`];
};

test("midsceneWorkerExit 的进程写出不是 UTF-8 的字节时拒绝，说明里点名是标准输出", async () => {
  assert.deepStrictEqual(
    await rejected(midsceneWorkerExit(["--match-steps"], { stdin: "{}", nodeArgs: writingHook([0x61, 0xff, 0x0a], []) })),
    plainError('标准输出不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："a\ufffd\\n"'));
});

test("midsceneWorkerExit 的进程在两条流的开头写出 U+FEFF 时，取回的文本里保留它", async () => {
  const bom = [0xef, 0xbb, 0xbf];
  assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}", nodeArgs: writingHook(bom, bom) }),
    { ...MATCH_REFUSED, stdout: "\ufeff", stderr: `\ufeff${MATCH_REFUSED.stderr}` });
});

test("midsceneWorkerExit 的结果不随 cwd 而变：在根目录下起 worker，出口与缺省 cwd 时相同", async () => {
  assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}", cwd: "/" }), MATCH_REFUSED);
});

test("midsceneWorkerExit 不给 stdin 时 worker 读到空输入：自检以不是 job 拒绝，没有 EVENTS_FD 时事件写到标准输出", async () => {
  assert.deepStrictEqual(await midsceneWorkerExit([]), {
    code: 0, signal: null,
    stdout: `${JSON.stringify({ type: "scope_done", scopeId: "unknown", status: "error", errorType: "precheck_failed", message: NOT_A_JOB })}\n`,
    stderr: `worker: precheck failed — ${NOT_A_JOB}\n`,
  });
});

test("midsceneWorkerExit 设 EVENTS_FD=3、经 fds 交出事件文件：事件只写进那个文件，标准输出为空", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-worker-exit-events-"));
  const file = path.join(dir, "events.jsonl");
  const fd = fs.openSync(file, "w");
  try {
    const exit = await midsceneWorkerExit([], { stdin: null, env: workerEnv({ EVENTS_FD: "3" }), fds: [fd] });
    assert.deepStrictEqual({ exit, events: readText(file) }, {
      exit: { code: 0, signal: null, stdout: "", stderr: `worker: precheck failed — ${NOT_A_JOB}\n` },
      events: `${JSON.stringify({ type: "scope_done", scopeId: "unknown", status: "error", errorType: "precheck_failed", message: NOT_A_JOB })}\n`,
    });
  } finally {
    fs.closeSync(fd);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---- readText ----

test("readText 读出文件的全部字节：开头的 U+FEFF 保留", () => {
  assert.deepStrictEqual(readWritten("bom.json", [0xef, 0xbb, 0xbf, 0x7b, 0x7d, 0x0a], readText).read, "\ufeff{}\n");
});

test("readText 把回车与连续的换行原样读出", () => {
  assert.deepStrictEqual(readWritten("crlf.jsonl", [0x7b, 0x7d, 0x0d, 0x0a, 0x0a], readText).read, "{}\r\n\n");
});

test("readText 对不是 UTF-8 的文件拒绝并点名文件", () => {
  const { dir, read } = readWritten("bad.json", [0x7b, 0xff, 0x7d], (file) => thrown(() => readText(file)));
  assert.deepStrictEqual(read, plainError(`${path.join(dir, "bad.json")} 的内容不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："{\ufffd}"`));
});

test("readText 接受 file: URL，说明里点名的是那个 URL", () => {
  const { dir, read } = readWritten("bad.json", [0xc0, 0x80], (file) => thrown(() => readText(pathToFileURL(file))));
  assert.deepStrictEqual(read,
    plainError(`${pathToFileURL(path.join(dir, "bad.json")).href} 的内容不是 UTF-8 文本（2 个字节，坏字节显示成 U+FFFD）："\ufffd\ufffd"`));
});

// ---- decodeText ----

test("decodeText 把字节解成文本：开头的 U+FEFF、回车与连续的换行原样保留", () => {
  assert.strictEqual(decodeText(new Uint8Array([0xef, 0xbb, 0xbf, 0xe4, 0xb8, 0x80, 0x0d, 0x0a, 0x0a]), "请求体"), "\ufeff一\r\n\n");
});

test("decodeText 对不是 UTF-8 的字节拒绝，说明里点名读的是什么", () => {
  assert.deepStrictEqual(thrown(() => decodeText(new Uint8Array([0x7b, 0xe4, 0xb8]), "请求体")),
    plainError('请求体不是 UTF-8 文本（3 个字节，坏字节显示成 U+FFFD）："{\ufffd"'));
});

// ---- streamText ----

test("streamText 收齐全部字节之后再解码：一个汉字的三个字节分在两块里也不被拆坏，开头的 U+FEFF 保留", async () => {
  const chunks = [Buffer.from([0xef, 0xbb, 0xbf, 0x7b, 0xe4]), Buffer.from([0xb8, 0x80, 0x7d])];
  assert.strictEqual(await streamText(Readable.from(chunks), "请求体"), "\ufeff{一}");
});

test("streamText 对不是 UTF-8 的字节拒绝，说明里点名读的是什么", async () => {
  assert.deepStrictEqual(await rejected(streamText(Readable.from([Buffer.from([0x61, 0xff])]), "请求体")),
    plainError('请求体不是 UTF-8 文本（2 个字节，坏字节显示成 U+FFFD）："a\ufffd"'));
});

test("streamText 对设了编码、交出字符串的流拒绝", async () => {
  const decoded = Readable.from([Buffer.from("{}")]).setEncoding("utf-8");
  assert.deepStrictEqual(await rejected(streamText(decoded, "请求体")),
    plainError("请求体交来的一块不是字节（string）：流设了编码，块已经逐块解码过"));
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
  assert.deepStrictEqual(thrown(() => jsonLines('{"a":1}\n\n[2]\n')),
    plainError('第 2 行不是一个完整的 JSON 值（SyntaxError: Unexpected end of JSON input）：""'));
});

test("jsonLines 对不是 JSON 的行抛出", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('{"a":1}\nhello\n')),
    plainError('第 2 行不是一个完整的 JSON 值（SyntaxError: Unexpected token \'h\', "hello" is not valid JSON）："hello"'));
});

test("jsonLines 对 JSON 里没有的字面量 NaN 抛出", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('{"a":NaN}\n')),
    plainError('第 1 行不是一个完整的 JSON 值（SyntaxError: Unexpected token \'N\', "{"a":NaN}" is not valid JSON）："{\\"a\\":NaN}"'));
});

test("jsonLines 对行首的 U+FEFF 抛出：它不是 JSON 的一部分", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('\ufeff{"a":1}\n')),
    plainError('第 1 行不是一个完整的 JSON 值（SyntaxError: Unexpected token \'\ufeff\', "\ufeff{"a":1}" is not valid JSON）："\ufeff{\\"a\\":1}"'));
});

test("jsonLines 对没有以换行结尾的末行抛出", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('{"a":1}')), plainError('输出的末行没有以换行结尾："{\\"a\\":1}"'));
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
  assert.deepStrictEqual(thrown(() => jsonLines(text)), plainError(`第 1 行不是一个完整的 JSON 值（行首或行尾有空白）：${line}`));
});

test("jsonLines 拒绝同一个对象里重复的键", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('{"a":1,"a":2}\n')),
    plainError('第 1 行不是一个完整的 JSON 值（同一个对象里的键重复出现：["a"]）："{\\"a\\":1,\\"a\\":2}"'));
});

test("jsonLines 把转义写法不同的同一个键算作重复，嵌套对象里的同样算", () => {
  assert.deepStrictEqual(thrown(() => jsonLines('{"x":{"b":1,"\\u0062":2}}\n')),
    plainError('第 1 行不是一个完整的 JSON 值（同一个对象里的键重复出现：["b"]）："{\\"x\\":{\\"b\\":1,\\"\\\\u0062\\":2}}"'));
});

// 与 Python 一侧的 json_lines（cli/tests/_exits.py）是同一种读法：两侧各有一条用例读同一份夹具，逐条核接受与否、接受时读出的值。
// 夹具不在时这条用例以读不到文件失败，不跳过
const JSON_LINES_CASES = path.resolve(import.meta.dirname, "..", "..", "..", "fixtures", "json-lines-cases.json");

interface JsonLinesCase {
  name: string;
  text: string;
  accepted: boolean;
  values?: unknown[];
}

test("jsonLines 与 Python 一侧的 json_lines 读同一份跨语言夹具：每一条接受与否与夹具相同，接受时读出的值与夹具的 values 整份相等", () => {
  const { cases } = JSON.parse(fs.readFileSync(JSON_LINES_CASES, "utf-8")) as { cases: JsonLinesCase[] };
  // jsonLines 拒绝时抛出的都恰是 Error；别的抛出物（夹具的 text 不是字符串时的 TypeError 一类）照样抛出，不算作拒绝
  const read = (text: string): { accepted: boolean; values?: unknown[] } => {
    try {
      return { accepted: true, values: jsonLines(text) };
    } catch (e) {
      if (!(e instanceof Error) || e.constructor !== Error) throw e;
      return { accepted: false };
    }
  };
  assert.deepStrictEqual({ empty: cases.length === 0, read: cases.map((c) => ({ name: c.name, ...read(c.text) })) }, {
    empty: false,
    read: cases.map((c) => ({ name: c.name, accepted: c.accepted, ...(c.accepted ? { values: c.values } : {}) })),
  });
});

// ---- jsonValue ----

test("jsonValue 读出一个 JSON 值：值内部的空白与换行照 JSON 的规则接受", () => {
  assert.deepStrictEqual(jsonValue('{"a": [1, {"b":"x"}],\n"c":null}'), { a: [1, { b: "x" }], c: null });
});

test("jsonValue 对空串抛出", () => {
  assert.deepStrictEqual(thrown(() => jsonValue("")), plainError('不是一个完整的 JSON 值（SyntaxError: Unexpected end of JSON input）：""'));
});

test("jsonValue 对两个前后相接的 JSON 值抛出", () => {
  assert.deepStrictEqual(thrown(() => jsonValue("1 2")),
    plainError('不是一个完整的 JSON 值（SyntaxError: Unexpected non-whitespace character after JSON at position 2 (line 1 column 3)）："1 2"'));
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
  assert.deepStrictEqual(thrown(() => jsonValue(text)), plainError(`不是一个完整的 JSON 值（开头或末尾有空白）：${shown}`));
});

test("jsonValue 拒绝同一个对象里重复的键，嵌套对象里的同样拒绝", () => {
  assert.deepStrictEqual(thrown(() => jsonValue('{"x":{"b":1,"b":2}}')),
    plainError('不是一个完整的 JSON 值（同一个对象里的键重复出现：["b"]）："{\\"x\\":{\\"b\\":1,\\"b\\":2}}"'));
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

test("captureStderr 收到 fn 先等待、再写入的内容：替换一直持续到 fn 交回的 promise 落定", async () => {
  const got = await captureStderr(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
    process.stderr.write("late\n");
  });
  assert.strictEqual(got, "late\n");
});

test("captureStderr 对不是 UTF-8 的写入拒绝，拒绝时 process.stderr.write 已还原", async () => {
  const original = process.stderr.write;
  const error = await rejected(captureStderr(() => { process.stderr.write(new Uint8Array([0x61, 0xff])); }));
  assert.deepStrictEqual({ error, restored: process.stderr.write === original },
    { error: plainError('标准错误不是 UTF-8 文本（2 个字节，坏字节显示成 U+FFFD）："a\ufffd"'), restored: true });
});

test("captureStderr 在 fn 抛出时照样还原 process.stderr.write，拒绝的就是 fn 抛出的那个对象", async () => {
  const original = process.stderr.write;
  const boom = new Error("boom");
  const reason = await captureStderr(() => { throw boom; }).then(() => "兑现了", (e: unknown) => e);
  assert.deepStrictEqual({ error: errorShape(reason), same: reason === boom, restored: process.stderr.write === original },
    { error: plainError("boom"), same: true, restored: true });
});

// ---- errorShape、thrown、rejected、plainError ----

test("errorShape 给出 Error 的类名、name 与整句 message；没有自有的可枚举属性时 fields 为空，没有 cause 时不带这个键", () => {
  assert.deepStrictEqual(errorShape(new Error("坏了")), { type: "Error", name: "Error", message: "坏了", fields: {} });
});

test("errorShape 的 type 是确切的类：子类与基类分得开，子类没有改 name 时 name 仍是基类的", () => {
  class NotFound extends TypeError {}
  assert.deepStrictEqual(errorShape(new NotFound("没有")), { type: "NotFound", name: "TypeError", message: "没有", fields: {} });
});

test("errorShape 的 fields 收全部自有可枚举属性（字符串键与 symbol 键），不收不可枚举的；自有可枚举的 name、message 与 stack 也不进 fields", () => {
  // Error 构造时建出的 message 与 stack 是不可枚举的自有属性，这里改成可枚举（AWS SDK 的错误就带可枚举的 name 与 message）：
  // 它们不进 fields 是因为排除在外，不是因为不可枚举
  const tag = Symbol("tag");
  const hidden = Symbol("hidden");
  const e = Object.assign(new Error("原句"), { code: "E1", [tag]: 1, name: "Renamed" });
  Object.defineProperty(e, "message", { value: "改过的句子", enumerable: true });
  Object.defineProperty(e, "stack", { value: "随位置而变", enumerable: true });
  Object.defineProperty(e, hidden, { value: 2, enumerable: false });
  Object.defineProperty(e, "quiet", { value: 3, enumerable: false });
  assert.deepStrictEqual(errorShape(e), { type: "Error", name: "Renamed", message: "改过的句子", fields: { code: "E1", [tag]: 1 } });
});

test("errorShape 对赋值造出的可枚举 cause 同样递归成形态，不进 fields", () => {
  const e: Error & { cause?: unknown } = new Error("外");
  e.cause = new Error("内");
  assert.deepStrictEqual(errorShape(e),
    { type: "Error", name: "Error", message: "外", fields: {}, cause: { type: "Error", name: "Error", message: "内", fields: {} } });
});

test("errorShape 沿 cause 递归同一形态，不是对象的 cause 给出 { value }", () => {
  const e = new Error("外层", { cause: new RangeError("内层", { cause: "根因" }) });
  assert.deepStrictEqual(errorShape(e), {
    type: "Error", name: "Error", message: "外层", fields: {},
    cause: { type: "RangeError", name: "RangeError", message: "内层", fields: {}, cause: { value: "根因" } },
  });
});

test("errorShape 对显式给出的 cause: undefined 也带 cause 键", () => {
  assert.deepStrictEqual(errorShape(new Error("x", { cause: undefined })),
    { type: "Error", name: "Error", message: "x", fields: {}, cause: { value: undefined } });
});

test("errorShape 对不是对象的抛出物给出 { value }", () => {
  assert.deepStrictEqual(errorShape("boom"), { value: "boom" });
});

test("errorShape 对没有原型的对象给出 type 为 null", () => {
  assert.deepStrictEqual(errorShape(Object.assign(Object.create(null), { code: 7 })),
    { type: null, name: undefined, message: undefined, fields: { code: 7 } });
});

test("errorShape 对 cause 链回到链上已有对象的抛出物抛出", () => {
  const e: Error & { cause?: unknown } = new Error("自己");
  e.cause = e;
  assert.deepStrictEqual(thrown(() => errorShape(e)), plainError("抛出物的 cause 链在第 2 层回到了链上已有的对象，形态写不完"));
});

test("plainError 是恰为 Error、没有自有可枚举属性与 cause 的抛出物的形态", () => {
  assert.deepStrictEqual(plainError("一句"), { type: "Error", name: "Error", message: "一句", fields: {} });
});

test("thrown 交回 fn 抛出的东西的形态", () => {
  assert.deepStrictEqual(thrown(() => { throw Object.assign(new SyntaxError("读不出"), { line: 3 }); }),
    { type: "SyntaxError", name: "SyntaxError", message: "读不出", fields: { line: 3 } });
});

test("thrown 在 fn 没有抛出时以断言失败结束，说明里带 fn 交回的值", () => {
  // fields 是 node:assert 给断言错误挂的属性（generatedMessage、operator 等），随 Node 的版本而变，不比
  const { fields: _fields, ...shape } = thrown(() => thrown(() => 42)) as Extract<ThrownShape, { fields: unknown }>;
  assert.deepStrictEqual(shape, { type: "AssertionError", name: "AssertionError", message: "预期抛出，实际交回了 42" });
});

test("rejected 交回 promise 拒绝的理由的形态", async () => {
  assert.deepStrictEqual(await rejected(Promise.reject(new RangeError("越界"))),
    { type: "RangeError", name: "RangeError", message: "越界", fields: {} });
});

test("rejected 在 promise 兑现时以断言失败结束，说明里带兑现的值", async () => {
  // fields 不比，理由同 thrown 那一条
  const { fields: _fields, ...shape } = (await rejected(rejected(Promise.resolve("ok")))) as Extract<ThrownShape, { fields: unknown }>;
  assert.deepStrictEqual(shape, { type: "AssertionError", name: "AssertionError", message: "预期被拒绝，实际交回了 'ok'" });
});

// ---- webdriverErrorOf ----

test("webdriverErrorOf 给出类名、整句、请求地址的字符串与其余自有可枚举属性，不带请求选项 opts", () => {
  class WebDriverRequestError extends Error {}
  const e = Object.assign(new WebDriverRequestError("Request failed"), {
    url: new URL("http://127.0.0.1:4723/session"), opts: { signal: new AbortController().signal }, code: "ECONNREFUSED", statusCode: undefined,
  });
  assert.deepStrictEqual(webdriverErrorOf(e), {
    type: "WebDriverRequestError", message: "Request failed", url: "http://127.0.0.1:4723/session",
    fields: { code: "ECONNREFUSED", statusCode: undefined },
  });
});

// ---- recordingAwsClient 与 fakeAwsClient ----

/** 假的 AWS SDK 命令：类名与入参，与 SDK 的命令对象一样经 constructor.name 与 input 读出。 */
class PutItemCommand {
  constructor(readonly input: unknown) {}
}

test("fakeAwsClient 记下命令的类名、入参与其后的全部实参：AbortSignal.timeout 造出的信号记成毫秒数，缺省交回 {}", async (t) => {
  const aws = fakeAwsClient(t);
  const got = await aws.client.send(new PutItemCommand({ TableName: "ev" }), { abortSignal: AbortSignal.timeout(10_000), requestTimeout: 5 });
  assert.deepStrictEqual({ got, sent: aws.sent }, {
    got: {},
    sent: [{ command: "PutItemCommand", input: { TableName: "ev" }, args: [{ abortSignal: { timeoutMs: 10_000 }, requestTimeout: 5 }] }],
  });
});

test("recordingAwsClient 的 reply 交回的值即 send 的结果，reply 拿到的是记下的这一次调用；不给 reply 时交回 {}", async () => {
  const seen: unknown[] = [];
  const aws = recordingAwsClient(async (call) => { seen.push(call); return { Body: "第一行\n" }; });
  const got = await aws.client.send(new PutItemCommand({ Key: "k" }));
  assert.deepStrictEqual({ got, seen, sent: aws.sent }, {
    got: { Body: "第一行\n" },
    seen: [{ command: "PutItemCommand", input: { Key: "k" }, args: [] }],
    sent: [{ command: "PutItemCommand", input: { Key: "k" }, args: [] }],
  });
  const plain = recordingAwsClient();
  assert.deepStrictEqual({ got: await plain.client.send(new PutItemCommand({ n: 1 }), "实参"), sent: plain.sent },
    { got: {}, sent: [{ command: "PutItemCommand", input: { n: 1 }, args: ["实参"] }] });
});

test("fakeAwsClient 的 reply 抛出时 send 以那个错误拒绝，这一次调用照样记下（超时记成毫秒数）", async (t) => {
  const aws = fakeAwsClient(t, () => { throw new Error("s3 fail"); });
  const error = await rejected(aws.client.send(new PutItemCommand({ Key: "k" }), { abortSignal: AbortSignal.timeout(3_000) }));
  assert.deepStrictEqual({ error, sent: aws.sent }, {
    error: plainError("s3 fail"),
    sent: [{ command: "PutItemCommand", input: { Key: "k" }, args: [{ abortSignal: { timeoutMs: 3_000 } }] }],
  });
});

test("recordingAwsClient 的 reply 拒绝时 send 以那个错误拒绝，这一次调用照样记下", async () => {
  const aws = recordingAwsClient(async () => { throw new Error("s3 fail"); });
  const error = await rejected(aws.client.send(new PutItemCommand({ Key: "k" })));
  assert.deepStrictEqual({ error, sent: aws.sent }, {
    error: plainError("s3 fail"), sent: [{ command: "PutItemCommand", input: { Key: "k" }, args: [] }],
  });
});

test("recordingAwsClient 不替换 AbortSignal.timeout：它造出的信号照原样记下，是交给 send 的那一个对象", async () => {
  const original = AbortSignal.timeout;
  const aws = recordingAwsClient();
  const signal = AbortSignal.timeout(60_000);
  await aws.client.send(new PutItemCommand({ Key: "k" }), { abortSignal: signal });
  const [call] = aws.sent;
  assert.deepStrictEqual({
    sent: aws.sent, same: (call.args[0] as { abortSignal: unknown }).abortSignal === signal, untouched: AbortSignal.timeout === original,
  }, {
    sent: [{ command: "PutItemCommand", input: { Key: "k" }, args: [{ abortSignal: signal }] }], same: true, untouched: true,
  });
});

test("fakeAwsClient 把别处造的信号与别的实参照原样记下：信号是交给 send 的那一个对象", async (t) => {
  const aws = fakeAwsClient(t);
  const controller = new AbortController();
  await aws.client.send(new PutItemCommand({ Key: "k" }), { abortSignal: controller.signal }, "第三个实参");
  const [call] = aws.sent;
  assert.deepStrictEqual({ sent: aws.sent, same: (call.args[0] as { abortSignal: unknown }).abortSignal === controller.signal }, {
    sent: [{ command: "PutItemCommand", input: { Key: "k" }, args: [{ abortSignal: controller.signal }, "第三个实参"] }],
    same: true,
  });
});

test("fakeAwsClient 对 AbortSignal.timeout 的替换只在那一条用例里：同一条用例造两个客户端，两个都记下毫秒数，用例结束后还原成原来的函数", async (t) => {
  const original = AbortSignal.timeout;
  let sent: unknown;
  await t.test("造两个客户端的用例", async (inner) => {
    const first = fakeAwsClient(inner);
    const second = fakeAwsClient(inner);
    await first.client.send(new PutItemCommand({ n: 1 }), { abortSignal: AbortSignal.timeout(1_000) });
    await second.client.send(new PutItemCommand({ n: 2 }), { abortSignal: AbortSignal.timeout(2_000) });
    sent = [first.sent, second.sent];
  });
  assert.deepStrictEqual({ sent, restored: AbortSignal.timeout === original }, {
    sent: [
      [{ command: "PutItemCommand", input: { n: 1 }, args: [{ abortSignal: { timeoutMs: 1_000 } }] }],
      [{ command: "PutItemCommand", input: { n: 2 }, args: [{ abortSignal: { timeoutMs: 2_000 } }] }],
    ],
    restored: true,
  });
});

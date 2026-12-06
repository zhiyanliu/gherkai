// 用例从使用者所用的入口进入、取回整份出口的共用辅助（Midscene 一侧）：经 tsx 以真实子进程执行 src/bin.mts（与 CLI 起 worker 的
// 入口相同），取回退出码、整个标准输出与整个标准错误，使一条用例写成一次整份相等；另有读被测代码写下的文件、读它发出的请求体、
// 逐行读 JSON、读一个 JSON 值与进程内取标准错误的辅助。Python 一侧的同一组辅助在 cli/tests/_exits.py。
//
// 读法一律无损且严格：字节收齐之后用同一个解码器一次解码，不是 UTF-8 时抛出（不把坏字节换成 U+FFFD），开头的 U+FEFF 留在文本里
// （缺省的 TextDecoder 会把它去掉）；不 trim、不滤空行。被测代码多写出的任何一个字符因此都落在与期望相比的文本里。JSON 一律按
// 同一条规则读：恰是一个完整的 JSON 值，首尾没有 JSON 空白，同一个对象里的键不重复（JSON.parse 对这三项都不作声）。
//
// 放在 src 之外：tsc 只编译 src，这里的文件不进 dist、也不随包发布；测试文件经相对路径导入，例如 src/worker 下：
//   import { midsceneWorkerExit, workerEnv } from "../../testing/worker-exit.mjs";
import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";

/** 真实子进程的整份出口：退出码（被信号结束时为 null）、结束它的信号、标准输出与标准错误的全文（都按 UTF-8 严格解码）。 */
export interface WorkerExit {
  code: number | null;
  signal: NodeJS.Signals | null;
  stdout: string;
  stderr: string;
}

export interface ProcessOptions {
  /** 标准输入的全部内容；不给或为 null 时接 /dev/null（读到的是空输入）。子进程不读完输入就退出时，写入遇到的 EPIPE 不算失败。 */
  stdin?: Buffer | string | null;
  /** 子进程的全部环境变量；不给时用 workerEnv()，要加的变量经 workerEnv(extra) 给出。 */
  env?: Record<string, string>;
  cwd?: string;
  /** 超过这么多毫秒没有结束即发 SIGTERM，再过 KILL_AFTER_MS 仍未结束发 SIGKILL，并以「超过 N 毫秒没有结束」拒绝（错误里带已收到的
   *  两条流）；缺省 120 秒。worker 自己接 SIGTERM、可能以 0 退出，所以超时不交给退出码表达。用例另设 node:test 的 timeout 时，要比
   *  这个值加 KILL_AFTER_MS 更长，否则 node:test 先报超时，已收到的两条流不出现在失败里。 */
  timeoutMs?: number;
  /** 交给子进程的附加描述符：第 i 项（从 0 起）成为子进程的 3 + i 号描述符，例如 EVENTS_FD=3 指向的事件文件。 */
  fds?: number[];
  /** 为 true 时子进程起来之后立即关掉标准错误的读端，子进程之后每次写标准错误都遇到 EPIPE；结果里的 stderr 因此是空串。 */
  closeStderr?: boolean;
}

export interface WorkerOptions extends ProcessOptions {
  /** 排在 tsx 之前的 node 参数（V8 开关、先于 tsx 注册的加载钩子）。 */
  nodeArgs?: string[];
}

// 起 worker 子进程时从测试进程继承的环境变量：程序的位置、语言与临时目录、node 的选项。其余（AWS 凭证、区域、RUN_ID……）由用例
// 显式给出，结果不随执行测试的机器上设了什么而变
const INHERITED_ENV = ["PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS"];

/** 起 worker 子进程用的环境：只继承 INHERITED_ENV，关掉 EC2 实例元数据的凭证查询（不连网络），再加上 extra；extra 里值为
 *  undefined 的键去掉。例：workerEnv({ RUN_ID: "run-1", AWS_REGION: "us-east-1" }) */
export function workerEnv(extra: Record<string, string | undefined> = {}): Record<string, string> {
  const env: Record<string, string> = {};
  for (const k of INHERITED_ENV) if (process.env[k] !== undefined) env[k] = process.env[k]!;
  env.AWS_EC2_METADATA_DISABLED = "true";
  for (const [k, v] of Object.entries(extra)) {
    if (v === undefined) delete env[k]; else env[k] = v;
  }
  return env;
}

// 这里全部读法共用这一个解码器：fatal 使不是 UTF-8 的字节抛出，ignoreBOM 使开头的 U+FEFF 留在文本里
const strictUtf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/** 把一段字节按 UTF-8 严格解码，用于被测代码交出的字节（例如假的网络层收到的请求体）：不是 UTF-8 时抛出，说明里点名 what（读的
 *  是什么），并附上把坏字节显示成 U+FFFD 的文本供排查；开头的 U+FEFF 保留。缺省的 TextDecoder 与 Buffer 的 toString 会把坏字节换成
 *  U+FFFD，前者还去掉开头的 U+FEFF。例：decodeText(req.body, "请求体") */
export function decodeText(bytes: Uint8Array, what: string): string {
  try {
    return strictUtf8.decode(bytes);
  } catch {
    throw new Error(`${what}不是 UTF-8 文本（${bytes.length} 个字节，坏字节显示成 U+FFFD）：${JSON.stringify(Buffer.from(bytes).toString("utf-8"))}`);
  }
}

/** 读一个文件的全部字节并按 UTF-8 严格解码，用于读被测代码写下的文件（事件文件、device-session.json、evidence.json……）：不是
 *  UTF-8 时抛出，开头的 U+FEFF 保留。readFileSync(file, "utf-8") 会把坏字节静默换成 U+FFFD，被测代码写坏的文字因此看不出来。 */
export function readText(file: string | URL): string {
  return decodeText(fs.readFileSync(file), `${String(file)} 的内容`);
}

/** 读完一条字节流（例如假端点收到的请求 http.IncomingMessage），收齐全部字节之后按 UTF-8 严格解码一次，规则同 decodeText。逐块拼成
 *  字符串（body += chunk）会把跨两块的多字节字符拆成 U+FFFD。流交出的块不是字节时抛出：那是流设了编码，块已经逐块解码过。
 *  例：const body = await streamText(req, "请求体") */
export async function streamText(stream: AsyncIterable<unknown>, what: string): Promise<string> {
  const chunks: Uint8Array[] = [];
  for await (const chunk of stream) {
    if (!(chunk instanceof Uint8Array)) throw new Error(`${what}交来的一块不是字节（${typeof chunk}）：流设了编码，块已经逐块解码过`);
    chunks.push(chunk);
  }
  return decodeText(Buffer.concat(chunks), what);
}

// 超时之后先发 SIGTERM、让子进程按自己的收尾结束；过了这么久还没有结束再发 SIGKILL
const KILL_AFTER_MS = 5_000;

/** 起一个真实子进程执行 cmd（第一项是程序），等它结束，取回整份出口。两个输出流按字节收齐之后再解码，多字节字符跨两次读取也不会被
 *  拆坏；不是 UTF-8 时抛出。超时、附加描述符与关掉标准错误的读端见 ProcessOptions。 */
export async function processExit(cmd: string[], opts: ProcessOptions = {}): Promise<WorkerExit> {
  const stdin = opts.stdin ?? null;
  const timeoutMs = opts.timeoutMs ?? 120_000;
  return await new Promise<WorkerExit>((resolve, reject) => {
    const proc = spawn(cmd[0], cmd.slice(1), {
      env: opts.env ?? workerEnv(), cwd: opts.cwd,
      stdio: [stdin === null ? "ignore" : "pipe", "pipe", "pipe", ...(opts.fds ?? [])],
    });
    const out: Buffer[] = [];
    const err: Buffer[] = [];
    const sent: NodeJS.Signals[] = [];
    let kill: NodeJS.Timeout | undefined;
    const term = setTimeout(() => {
      sent.push("SIGTERM");
      proc.kill("SIGTERM");
      kill = setTimeout(() => { sent.push("SIGKILL"); proc.kill("SIGKILL"); }, KILL_AFTER_MS);
    }, timeoutMs);
    const settle = () => { clearTimeout(term); clearTimeout(kill); };
    proc.stdout!.on("data", (c: Buffer) => out.push(c));
    if (opts.closeStderr) proc.stderr!.destroy(); else proc.stderr!.on("data", (c: Buffer) => err.push(c));
    proc.on("error", (e) => { settle(); reject(e); });
    proc.on("close", (code, signal) => {
      settle();
      const stdout = Buffer.concat(out);
      const stderr = Buffer.concat(err);
      if (sent.length > 0) {
        reject(new Error(`子进程超过 ${timeoutMs} 毫秒没有结束，已向它发出 ${sent.join(" 与 ")}（退出码 ${code}，信号 ${signal}）。`
          + `已收到的标准输出：${shown(stdout)}；标准错误：${shown(stderr)}`));
        return;
      }
      try {
        resolve({ code, signal, stdout: decodeText(stdout, "标准输出"), stderr: decodeText(stderr, "标准错误") });
      } catch (e) {
        reject(e);
      }
    });
    if (stdin !== null) {
      // 子进程不读完输入就退出时写入遇到 EPIPE：结果仍由退出码与两条流给出（与 Python 一侧 subprocess.run(input=…) 的口径相同）；
      // 别的写入错误拒绝，并结束子进程
      proc.stdin!.on("error", (e: NodeJS.ErrnoException) => {
        if (e.code === "EPIPE") return;
        settle();
        proc.kill("SIGKILL");
        reject(e);
      });
      proc.stdin!.end(stdin);
    }
  });
}

/** 超时说明里显示一条流：是 UTF-8 时给出 JSON 字符串形式的全文，不是时只说字节数（要报的失败是超时）。 */
function shown(bytes: Buffer): string {
  try {
    return JSON.stringify(strictUtf8.decode(bytes));
  } catch {
    return `不是 UTF-8 文本的 ${bytes.length} 个字节`;
  }
}

export const BIN = path.resolve(import.meta.dirname, "..", "src", "bin.mts");

/** 以真实子进程执行 Midscene 的 worker：node [nodeArgs] --import tsx src/bin.mts [args]，取回整份出口。stdin、env、cwd、超时与附加
 *  描述符同 processExit。不设 EVENTS_FD 时事件写到标准输出，可以交给 jsonLines 逐行读。
 *  例：assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: null }), { code: 0, signal: null, stdout: "…\n", stderr: "" }) */
export async function midsceneWorkerExit(args: string[] = [], opts: WorkerOptions = {}): Promise<WorkerExit> {
  return await processExit([process.execPath, ...(opts.nodeArgs ?? []), "--import", import.meta.resolve("tsx"), BIN, ...args], opts);
}

/** 一段 JSON 文本里同一个对象中重复出现的键（排序、去重）。文本须已经 JSON.parse 解析成功：这里只认字符串的边界与括号的嵌套。 */
function repeatedKeys(json: string): string[] {
  const repeated = new Set<string>();
  const objects: (Set<string> | null)[] = [];  // 每层括号一项：对象记下已出现的键，数组为 null
  for (let i = 0; i < json.length; i++) {
    const c = json[i];
    if (c === "{") objects.push(new Set());
    else if (c === "[") objects.push(null);
    else if (c === "}" || c === "]") objects.pop();
    else if (c === '"') {
      let end = i + 1;
      while (json[end] !== '"') end += json[end] === "\\" ? 2 : 1;
      let next = end + 1;
      while (next < json.length && " \t\r\n".includes(json[next])) next++;
      const keys = objects.at(-1);
      if (keys && json[next] === ":") {
        const key = JSON.parse(json.slice(i, end + 1)) as string;  // 按解出的字符比：转义写法不同的同一个键也算重复
        if (keys.has(key)) repeated.add(key); else keys.add(key);
      }
      i = end;
    }
  }
  return [...repeated].sort();
}

/** text 恰是一个完整的 JSON 值时交回它，否则抛出只写原因的错误：首尾有 JSON 空白（空格、制表符、回车、换行；原因写 edges 那一句）、
 *  JSON.parse 不接受、同一个对象里的键重复出现。jsonLines 的每一行与 jsonValue 的整段文本经同一个判断。 */
function oneJsonValue(text: string, edges: string): unknown {
  if (/^[ \t\r\n]|[ \t\r\n]$/.test(text)) throw new Error(edges);
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    throw new Error(String(e));
  }
  const repeated = repeatedKeys(text);
  if (repeated.length > 0) throw new Error(`同一个对象里的键重复出现：${JSON.stringify(repeated)}`);
  return value;
}

/** 把一段逐行写 JSON 的输出（事件、自述、记录）读成值的列表：每一行恰是一个完整的 JSON 值，行首与行尾不许有 JSON 空白（空格、制表符、
 *  回车）；同一个对象里的键不许重复，这一条与 Python 一侧的 json_lines 相同；空行、不是 JSON 的行与没有以换行结尾的末行都抛出（不跳过）。
 *  例：assert.deepStrictEqual(jsonLines(exit.stdout), [{ type: "scope_done", scopeId: "unknown", … }]) */
export function jsonLines(text: string): unknown[] {
  if (text === "") return [];
  if (!text.endsWith("\n")) throw new Error(`输出的末行没有以换行结尾：${JSON.stringify(text.slice(-200))}`);
  return text.slice(0, -1).split("\n").map((line, i) => {
    try {
      return oneJsonValue(line, "行首或行尾有空白");
    } catch (e) {
      throw new Error(`第 ${i + 1} 行不是一个完整的 JSON 值（${(e as Error).message}）：${JSON.stringify(line)}`);
    }
  });
}

/** 把一段 JSON 文本（被测代码发出的请求体、写进 DynamoDB 条目的事件体）读成一个值，规则与 jsonLines 的每一行相同：恰是一个完整的
 *  JSON 值，开头与末尾不许有 JSON 空白（空格、制表符、回车、换行），同一个对象里的键不许重复；空串与不是 JSON 的文本同样抛出。
 *  说明里带原因与整段文本。例：assert.deepStrictEqual(jsonValue(item.body.S), { type: "scope_started", scopeId: "s" }) */
export function jsonValue(text: string): unknown {
  try {
    return oneJsonValue(text, "开头或末尾有空白");
  } catch (e) {
    throw new Error(`不是一个完整的 JSON 值（${(e as Error).message}）：${JSON.stringify(text)}`);
  }
}

/** 执行 fn，取回它执行期间写到本进程标准错误的全文：替换 process.stderr.write，按字节收集（字符串按给出的编码转成字节），结束后还原，
 *  再一次性按 UTF-8 严格解码；逐块解码会把跨两次写入的多字节字符拆坏。写入的回调照常调用。fn 抛出时照样还原并抛出。 */
export async function captureStderr(fn: () => unknown): Promise<string> {
  const chunks: Buffer[] = [];
  const original = process.stderr.write;
  process.stderr.write = ((chunk: string | Uint8Array, encoding?: BufferEncoding | ((e?: Error | null) => void),
                           callback?: (e?: Error | null) => void) => {
    chunks.push(typeof chunk === "string" ? Buffer.from(chunk, typeof encoding === "string" ? encoding : "utf-8") : Buffer.from(chunk));
    const done = typeof encoding === "function" ? encoding : callback;
    if (done) process.nextTick(done);
    return true;
  }) as typeof process.stderr.write;
  try {
    await fn();
  } finally {
    process.stderr.write = original;
  }
  return decodeText(Buffer.concat(chunks), "标准错误");
}

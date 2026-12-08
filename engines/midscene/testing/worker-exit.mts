// 用例从使用者所用的入口进入、取回整份出口的共用辅助（Midscene 一侧）：经 tsx 以真实子进程执行 src/bin.mts（与 CLI 起 worker 的
// 入口相同），取回退出码、整个标准输出与整个标准错误，使一条用例写成一次整份相等；另有读被测代码写下的文件、读它发出的请求体、
// 逐行读 JSON、读一个 JSON 值、进程内取标准错误、取抛出物的可比形态、记下进程内假 AWS 客户端收到的调用与在测试进程里隔离宿主的
// worker 环境变量与 AWS 配置的辅助。Python 一侧对应的辅助在 cli/tests/_exits.py。
//
// 测试进程经预先载入的 testing/isolate-host-env.mts 在载入任何测试文件与被测模块之前执行 isolateHostEnv：生产代码读的环境变量
// （WORKER_ENV）与 AWS SDK 读的宿主配置都从进程环境里去掉，用例的结果因此不随执行测试的 shell 里为 worker 设的变量而变；用例自己要用
// 的变量自己设、结束后还原。本模块经 testing/preload-check.mts 在载入时核对测试进程带上了那个模块，没有带上时以说明怎样执行的错误
// 失败，不悄悄地不隔离。
//
// 读法一律无损且严格：字节收齐之后用同一个解码器一次解码，不是 UTF-8 时抛出（不把坏字节换成 U+FFFD），开头的 U+FEFF 留在文本里
// （缺省的 TextDecoder 会把它去掉）；不 trim、不滤空行。按文本相比的用例里，被测代码多写出或写坏的任何一个字符因此都落在与期望相比
// 的文本里。JSON 一律按同一条规则读：恰是一个完整的 JSON 值，首尾没有 JSON 空白，同一个对象里的键不重复（JSON.parse 对这三项都不
// 作声）；读成值再比的用例比的是值，值内部的空白、键的先后与同一个数或字符串的不同写法不在比较之内。
//
// 放在 src 之外：npm run build 只编译 src，这里的文件不进 dist、也不随包发布（类型检查见 tsconfig.test.json）；测试文件经相对
// 路径导入，例如 src/worker 下：
//   import { midsceneWorkerExit, workerEnv } from "../../testing/worker-exit.mjs";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { TestContext } from "node:test";
import { inspect } from "node:util";
// 先于本模块的语句执行：测试进程没有带上预先载入的模块时，在这里失败
import "./preload-check.mjs";

/** 生产代码（src 下的非测试文件）读的全部环境变量，按名字排序。测试进程在载入被测模块之前把它们从进程环境里去掉（isolateHostEnv），
 *  用例要用的自己设上、结束后还原。这张清单与生产代码里读环境变量的位置逐项对应，由 src/worker/host-env.test.mts 按类型检查核对：
 *  生产代码新读一个变量，先把它加进这里。 */
export const WORKER_ENV: readonly string[] = [
  "ARTIFACT_S3_BUCKET", "ARTIFACT_S3_PREFIX", "AWS_REGION", "EVENTS_DDB_TABLE", "EVENTS_FD", "GHERKAI_EXTRA_HTTP_HEADERS",
  "GHERKAI_NO_ARTIFACTS", "GHERKAI_PARENT_PID", "GHERKAI_SESSION_WARMUP_URL", "GHERKAI_STEPS_DIR", "JOB_S3_URI", "MIDSCENE_MODEL_FAMILY",
  "MIDSCENE_MODEL_ID", "MIDSCENE_REPLANNING_CYCLE_LIMIT", "MIDSCENE_RUN_DIR", "RUN_ID", "SCOPE_ID",
];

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
  /** 超过这么多毫秒没有结束即向子进程发 SIGTERM，再过 KILL_AFTER_MS（5 秒）仍未结束发 SIGKILL，并以「超过 N 毫秒没有结束」拒绝
   *  （错误里带已收到的两条流）；缺省 120 秒。worker 自己接 SIGTERM、可能以 0 退出，所以超时不交给退出码表达。信号只发给直接子进程：
   *  它结束之后再等 STREAMS_AFTER_EXIT_MS（2 秒），它的后代进程仍持有输出管道时销毁两条流并拒绝，见 processExit。用例另设 node:test
   *  的 timeout 时，要比这个值加 KILL_AFTER_MS 与 STREAMS_AFTER_EXIT_MS 更长，否则 node:test 先报超时，已收到的两条流不出现在失败里。 */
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

// 起 worker 子进程时从测试进程继承的环境变量：程序的位置、临时目录、node 的选项。其余（AWS 凭证、区域、RUN_ID……）由用例显式给出，
// 结果不随执行测试的机器上设了什么而变。locale 的变量（LANG、LC_ALL 一类）不继承，子进程在缺省 locale 下执行，与 Python 一侧的
// worker_env 是同一条规则。继承来的 HOME 下若有 ~/.aws，AWS SDK 会从那里读区域、FIPS 设置与凭证，所以 workerEnv 另把共享的配置文件
// 与凭证文件指向空设备（NO_SHARED_AWS_FILES）
const INHERITED_ENV = ["PATH", "HOME", "TMPDIR", "NODE_OPTIONS"];

// AWS SDK 读共享配置文件与凭证文件的位置都指向空设备：测试进程（isolateHostAws）与它起的子进程（workerEnv）都这样设
const NO_SHARED_AWS_FILES = { AWS_CONFIG_FILE: os.devNull, AWS_SHARED_CREDENTIALS_FILE: os.devNull };

/** 起 worker 子进程用的环境：只继承 INHERITED_ENV，关掉 EC2 实例元数据的凭证查询（不连网络），共享的 AWS 配置文件与凭证文件指向
 *  空设备（HOME 下的 ~/.aws 因此不进子进程），再加上 extra；extra 里给了的键以 extra 为准，值为 undefined 的键去掉。
 *  例：workerEnv({ RUN_ID: "run-1", AWS_REGION: "us-east-1" }) */
export function workerEnv(extra: Record<string, string | undefined> = {}): Record<string, string> {
  const env: Record<string, string> = {};
  for (const k of INHERITED_ENV) if (process.env[k] !== undefined) env[k] = process.env[k]!;
  Object.assign(env, { AWS_EC2_METADATA_DISABLED: "true", ...NO_SHARED_AWS_FILES });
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
// 直接子进程结束之后等两条输出流关闭的时限。没有后代进程持有管道时，流在子进程结束之后随即关闭；它的后代进程继承了管道、一直不关时，
// 到时销毁两条流并拒绝，否则辅助一直不落定
const STREAMS_AFTER_EXIT_MS = 2_000;

/** 起一个真实子进程执行 cmd（第一项是程序），等它结束、两条输出流都关闭，取回整份出口。两个输出流按字节收齐之后再解码，多字节字符跨
 *  两次读取也不会被拆坏；不是 UTF-8 时抛出。命令起不来时以起子进程的错误拒绝。直接子进程结束之后 STREAMS_AFTER_EXIT_MS 之内两条流
 *  还没有都关闭（它的后代进程仍持有输出管道），销毁这两条流，以「子进程已结束，它的后代进程仍持有输出管道」拒绝，错误里带至此收到的
 *  两条流；没有超时与超时之后都是如此，后代进程留给用例自己结束。超时、附加描述符与关掉标准错误的读端见 ProcessOptions。 */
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
    let streams: NodeJS.Timeout | undefined;
    let heldByDescendants = false;
    const term = setTimeout(() => {
      sent.push("SIGTERM");
      proc.kill("SIGTERM");
      kill = setTimeout(() => { sent.push("SIGKILL"); proc.kill("SIGKILL"); }, KILL_AFTER_MS);
    }, timeoutMs);
    const stopSignals = () => { clearTimeout(term); clearTimeout(kill); };
    const settle = () => { stopSignals(); clearTimeout(streams); };
    proc.stdout!.on("data", (c: Buffer) => out.push(c));
    if (opts.closeStderr) proc.stderr!.destroy(); else proc.stderr!.on("data", (c: Buffer) => err.push(c));
    proc.on("error", (e) => { settle(); reject(e); });
    proc.on("exit", () => {
      // 直接子进程已经结束：不再向它发信号（发出也送不到）；两条流限时关闭
      stopSignals();
      streams = setTimeout(() => {
        heldByDescendants = true;
        proc.stdout!.destroy();
        proc.stderr!.destroy();
      }, STREAMS_AFTER_EXIT_MS);
    });
    proc.on("close", (code, signal) => {
      settle();
      const stdout = Buffer.concat(out);
      const stderr = Buffer.concat(err);
      if (sent.length > 0 || heldByDescendants) {
        const timedOut = sent.length > 0;
        reject(new Error(
          (timedOut ? `子进程超过 ${timeoutMs} 毫秒没有结束，已向它发出 ${sent.join(" 与 ")}（退出码 ${code}，信号 ${signal}）。` : "")
          + (heldByDescendants
            ? `子进程已结束，它的后代进程仍持有输出管道：子进程结束 ${STREAMS_AFTER_EXIT_MS} 毫秒之后两条流仍没有都关闭`
              + `${timedOut ? "" : `（退出码 ${code}，信号 ${signal}）`}。`
            : "")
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

/** processExit 拒绝的说明里显示一条流（超时与后代进程持有管道两种拒绝共用）：是 UTF-8 时给出 JSON 字符串形式的全文，不是时只说字节数
 *  （要报的失败是超时或管道没有关闭，不是解码失败）。 */
function shown(bytes: Buffer): string {
  try {
    return JSON.stringify(strictUtf8.decode(bytes));
  } catch {
    return `不是 UTF-8 文本的 ${bytes.length} 个字节`;
  }
}

export const BIN = path.resolve(import.meta.dirname, "..", "src", "bin.mts");

/** 在测试进程里隔离宿主的 AWS 配置：移除 AWS_ 开头的环境变量，共享的配置文件与凭证文件指向空设备。SDK 从这些变量与文件补全没有
 *  显式给出的客户端选项（双栈与 FIPS 端点、自定义端点、区域、凭证），它们改变请求的主机名与预签名地址的查询串，在进程内构造 AWS SDK
 *  客户端、把请求或地址整份比对的用例的结果因此会随执行测试的机器而变。只由 isolateHostEnv 调用，不还原，理由同那里。 */
function isolateHostAws(): void {
  for (const name of Object.keys(process.env)) if (name.startsWith("AWS_")) delete process.env[name];
  Object.assign(process.env, NO_SHARED_AWS_FILES);
}

/** 把宿主为 worker 设的环境从测试进程里去掉：删除 WORKER_ENV 里的每一个变量，再隔离宿主的 AWS 配置（isolateHostAws）。测试进程
 *  只经预先载入的 testing/isolate-host-env.mts 调用它一次，在载入任何测试文件与被测模块之前；不还原，测试进程结束时这些改动随之
 *  消失。被测模块有的在载入时读环境变量（模型名、--no-report 方式的开关），所以在用例里删掉已经晚了。 */
export function isolateHostEnv(): void {
  for (const name of WORKER_ENV) delete process.env[name];
  isolateHostAws();
}

/** 以真实子进程执行 Midscene 的 worker：node [nodeArgs] --import tsx src/bin.mts [args]，取回整份出口。tsx 按本文件的位置解析，结果
 *  不随用例的 cwd 而变。stdin、env、cwd、超时与附加描述符同 processExit。不设 EVENTS_FD 时事件写到标准输出，可以交给 jsonLines 逐行读。
 *  例：assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}" }), { code: 2, signal: null, stdout: "",
 *  stderr: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n" }) */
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
 *  回车），同一个对象里的键不许重复；空行、不是 JSON 的行与没有以换行结尾的末行都抛出（不跳过）。行首的 U+FEFF 不是 JSON 的一部分，
 *  那一行同样抛出。与 Python 一侧的 json_lines 是同一种读法，两侧读同一份夹具 engines/fixtures/json-lines-cases.json 核对
 *  （src/worker/worker-exit.test.mts）。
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

/** 一个抛出物的可比形态，见 errorShape。 */
export type ThrownShape =
  | { type: string | null; name: unknown; message: unknown; fields: Record<PropertyKey, unknown>; cause?: ThrownShape }
  | { value: unknown };

// 不进 fields 的自有属性：name 与 message 各有自己的键，cause 递归成同一形态，stack 随抛出的位置而变
const OWN_KEYS_OUTSIDE_FIELDS = new Set<PropertyKey>(["name", "message", "stack", "cause"]);

/** 把一个抛出物变成可比形态，用来与写出的期望整份相比。对象给出：type 是构造函数的名字（确切的类：子类与基类分得开；没有原型或构造
 *  函数时为 null）、name、整句 message、fields 是 name、message、stack、cause 之外的全部自有可枚举属性（字符串键与 symbol 键），有
 *  自有的 cause 时另有 cause 键，递归同一形态（没有时不带这个键）；不是对象的抛出物（字符串、数、undefined……）给出 { value }。
 *  cause 链回到链上已有的对象时抛出：那样的形态写不完。设备一侧挂在异常上的归类标记不可枚举、不在这里，要比它的用例自己读出、并进
 *  期望。例：assert.deepStrictEqual({ ...errorShape(e), classification: readClassification(e) }, { type: "Error", name: "Error",
 *  message: "…", fields: {}, classification: null }) */
export function errorShape(e: unknown): ThrownShape {
  return shapeOf(e, new Set());
}

/** errorShape 的递归：chain 是 cause 链上已经走过的对象。 */
function shapeOf(e: unknown, chain: Set<object>): ThrownShape {
  if (e === null || (typeof e !== "object" && typeof e !== "function")) return { value: e };
  if (chain.has(e)) throw new Error(`抛出物的 cause 链在第 ${chain.size + 1} 层回到了链上已有的对象，形态写不完`);
  chain.add(e);
  const fields: Record<PropertyKey, unknown> = {};
  for (const key of Reflect.ownKeys(e)) {
    if (!OWN_KEYS_OUTSIDE_FIELDS.has(key) && Object.prototype.propertyIsEnumerable.call(e, key)) {
      fields[key] = (e as Record<PropertyKey, unknown>)[key];
    }
  }
  const ctor: unknown = Object.getPrototypeOf(e)?.constructor;
  const shape = {
    type: typeof ctor === "function" ? ctor.name : null,
    name: (e as { name?: unknown }).name, message: (e as { message?: unknown }).message, fields,
  };
  return Object.hasOwn(e, "cause") ? { ...shape, cause: shapeOf((e as { cause: unknown }).cause, chain) } : shape;
}

/** 期望一侧的写法：恰是 Error（类与 name 都是 Error）、说明是整句 message、没有自有的可枚举属性、没有 cause 的抛出物的形态。
 *  例：assert.deepStrictEqual(thrown(() => getRegion()), plainError("…")) */
export function plainError(message: string): ThrownShape {
  return { type: "Error", name: "Error", message, fields: {} };
}

/** 调用 fn，交回它抛出的东西的可比形态（errorShape）；fn 没有抛出时以断言失败结束，说明里带它交回的值。
 *  例：assert.deepStrictEqual(thrown(() => getRegion()), plainError("…")) */
export function thrown(fn: () => unknown): ThrownShape {
  let value: unknown;
  try {
    value = fn();
  } catch (e) {
    return errorShape(e);
  }
  assert.fail(`预期抛出，实际交回了 ${inspect(value)}`);
}

/** 等 promise 落定，交回它拒绝的理由的可比形态（errorShape）；它兑现时以断言失败结束，说明里带兑现的值。
 *  例：assert.deepStrictEqual(await rejected(loadUserSteps({ stepsDir })), plainError("…")) */
export async function rejected(promise: PromiseLike<unknown>): Promise<ThrownShape> {
  let value: unknown;
  try {
    value = await promise;
  } catch (e) {
    return errorShape(e);
  }
  assert.fail(`预期被拒绝，实际交回了 ${inspect(value)}`);
}

/** WebdriverIO 抛出的错误的要素，见 webdriverErrorOf。 */
export interface WebdriverErrorParts {
  type: string;
  message: string;
  url: string;
  fields: Record<PropertyKey, unknown>;
}

/** WebdriverIO 抛出的错误的要素：构造函数的名字（webdriver 不导出它的错误类）、整句、请求地址与其余自有可枚举属性。错误上的 opts 是
 *  webdriver 发这次请求的选项（连接池、这次请求的中止信号与请求头），用例控制不了，所以这类错误按要素比、不用 errorShape。 */
export function webdriverErrorOf(e: unknown): WebdriverErrorParts {
  const { opts: _opts, url, ...fields } = e as Record<PropertyKey, unknown>;
  return { type: (e as Error).constructor.name, message: (e as Error).message, url: String(url), fields };
}

/** 进程内假 AWS 客户端记下的一次 send：命令的类名、命令的入参（command.input）与 send 在命令之后收到的全部实参。实参是带 abortSignal
 *  的对象、而这个信号由 fakeAwsClient 替换后的 AbortSignal.timeout 造出时，这个实参记成换下信号的副本，信号记成 { timeoutMs: 毫秒数 }；
 *  别的实参与别的信号照原样记下（信号是对象，按同一性核）。recordingAwsClient 与 fakeAwsClient 都这样记。 */
export interface SentCommand {
  command: string;
  input: unknown;
  args: unknown[];
}

/** 进程内的假 AWS 客户端：send 交给被测代码，sent 是它收到的每一次调用，按先后记下。 */
export interface FakeAwsClient {
  client: { send(command: unknown, ...args: unknown[]): Promise<unknown> };
  sent: SentCommand[];
}

// 替换后的 AbortSignal.timeout 造出的信号与它的毫秒数；同一条用例只替换一次（node:test 对同一个方法替换两次时，用例结束后还原不回去）
const timeoutSignals = new WeakMap<AbortSignal, number>();
const timeoutReplaced = new WeakSet<TestContext>();

function recordedArg(arg: unknown): unknown {
  if (arg === null || typeof arg !== "object" || !Object.hasOwn(arg, "abortSignal")) return arg;
  const signal = (arg as { abortSignal: unknown }).abortSignal;
  return signal instanceof AbortSignal && timeoutSignals.has(signal)
    ? { ...arg, abortSignal: { timeoutMs: timeoutSignals.get(signal) } } : arg;
}

/** 造一个进程内的假 AWS 客户端，不替换 AbortSignal.timeout：每次 send 先整份记下这一次调用（SentCommand），再由 reply 定结果，reply
 *  交回的值（或它兑现的值）即 send 的结果，reply 抛出或拒绝即 send 拒绝；缺省交回 {}。不要用例的上下文，在拿不到它的辅助里也能构造；
 *  被测代码给单次调用设了超时、要把毫秒数比进去时用 fakeAwsClient。
 *  例：const aws = recordingAwsClient((call) => (call.command === "StopBrowserSessionCommand" ? {} : { sessionId: "s" })) */
export function recordingAwsClient(reply: (call: SentCommand) => unknown = () => ({})): FakeAwsClient {
  const sent: SentCommand[] = [];
  const client = {
    async send(command: unknown, ...args: unknown[]): Promise<unknown> {
      const call: SentCommand = {
        command: (command as object).constructor.name, input: (command as { input?: unknown }).input, args: args.map(recordedArg),
      };
      sent.push(call);
      return await reply(call);
    },
  };
  return { client, sent };
}

/** 造一个进程内的假 AWS 客户端，记法与结果同 recordingAwsClient；另在用例 t 里替换 AbortSignal.timeout：交回一个不会自行中止的信号
 *  并记下毫秒数，被测代码给单次调用设的超时因此进入整份比对；用例结束时 node:test 还原它。
 *  例：const aws = fakeAwsClient(t); (sink as any).client = aws.client; await sink.emit(ev);
 *  assert.deepStrictEqual(aws.sent, [{ command: "PutItemCommand", input: { … }, args: [{ abortSignal: { timeoutMs: 10_000 } }] }]) */
export function fakeAwsClient(t: TestContext, reply?: (call: SentCommand) => unknown): FakeAwsClient {
  if (!timeoutReplaced.has(t)) {
    timeoutReplaced.add(t);
    t.mock.method(AbortSignal, "timeout", (ms: number) => {
      const signal = new AbortController().signal;
      timeoutSignals.set(signal, ms);
      return signal;
    });
  }
  return recordingAwsClient(reply);
}

// 用例从使用者所用的入口进入、取回整份出口的共用辅助（Midscene 一侧）：经 tsx 以真实子进程执行 src/bin.mts（与 CLI 起 worker 的
// 入口相同），取回退出码、整个标准输出与整个标准错误，使一条用例写成一次整份相等。Python 一侧的同一组辅助在 cli/tests/_exits.py。
//
// 放在 src 之外：tsc 只编译 src，这里的文件不进 dist、也不随包发布；测试文件经相对路径导入，例如 src/worker 下：
//   import { midsceneWorkerExit, workerEnv } from "../../testing/worker-exit.mjs";
import { spawn } from "node:child_process";
import * as path from "node:path";

/** 真实子进程的整份出口：退出码（被信号结束时为 null）、结束它的信号、标准输出与标准错误的全文（都按 UTF-8 严格解码）。 */
export interface WorkerExit {
  code: number | null;
  signal: NodeJS.Signals | null;
  stdout: string;
  stderr: string;
}

export interface ProcessOptions {
  /** 标准输入的全部内容；不给或为 null 时接 /dev/null（读到的是空输入）。 */
  stdin?: Buffer | string | null;
  /** 子进程的全部环境变量；不给时用 workerEnv()。 */
  env?: Record<string, string>;
  cwd?: string;
  /** 超过这么多毫秒没有结束即结束子进程（结果里 signal 为 SIGTERM）；缺省 120 秒。 */
  timeoutMs?: number;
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

const strictUtf8 = new TextDecoder("utf-8", { fatal: true });

/** 起一个真实子进程执行 cmd（第一项是程序），等它结束，取回整份出口。两个输出流按字节收齐之后再解码，多字节字符跨两次读取也不会被
 *  拆坏；不是 UTF-8 时抛出。 */
export async function processExit(cmd: string[], opts: ProcessOptions = {}): Promise<WorkerExit> {
  const stdin = opts.stdin ?? null;
  return await new Promise<WorkerExit>((resolve, reject) => {
    const proc = spawn(cmd[0], cmd.slice(1), {
      env: opts.env ?? workerEnv(), cwd: opts.cwd, timeout: opts.timeoutMs ?? 120_000,
      stdio: [stdin === null ? "ignore" : "pipe", "pipe", "pipe"],
    });
    const out: Buffer[] = [];
    const err: Buffer[] = [];
    proc.stdout!.on("data", (c: Buffer) => out.push(c));
    proc.stderr!.on("data", (c: Buffer) => err.push(c));
    proc.on("error", reject);
    proc.on("close", (code, signal) => {
      try {
        resolve({ code, signal, stdout: strictUtf8.decode(Buffer.concat(out)), stderr: strictUtf8.decode(Buffer.concat(err)) });
      } catch (e) {
        reject(e);
      }
    });
    if (stdin !== null) proc.stdin!.end(stdin);
  });
}

export const BIN = path.resolve(import.meta.dirname, "..", "src", "bin.mts");

/** 以真实子进程执行 Midscene 的 worker：node [nodeArgs] --import tsx src/bin.mts [args]，取回整份出口。stdin、env、cwd 与超时同
 *  processExit。不设 EVENTS_FD 时事件写到标准输出，可以交给 jsonLines 逐行读。
 *  例：assert.deepStrictEqual(await midsceneWorkerExit([], { stdin: null }), { code: 0, signal: null, stdout: "…\n", stderr: "" }) */
export async function midsceneWorkerExit(args: string[] = [], opts: WorkerOptions = {}): Promise<WorkerExit> {
  return await processExit([process.execPath, ...(opts.nodeArgs ?? []), "--import", import.meta.resolve("tsx"), BIN, ...args], opts);
}

/** 把一段逐行写 JSON 的输出读成值的列表：每一行都要是一个完整的 JSON 值，空行、不是 JSON 的行与没有以换行结尾的末行都抛出（不跳过）。
 *  例：assert.deepStrictEqual(jsonLines(exit.stdout), [{ type: "scope_done", scopeId: "unknown", … }]) */
export function jsonLines(text: string): unknown[] {
  if (text === "") return [];
  if (!text.endsWith("\n")) throw new Error(`输出的末行没有以换行结尾：${JSON.stringify(text.slice(-200))}`);
  return text.slice(0, -1).split("\n").map((line, i) => {
    try {
      return JSON.parse(line);
    } catch (e) {
      throw new Error(`第 ${i + 1} 行不是一个完整的 JSON 值（${e}）：${JSON.stringify(line)}`);
    }
  });
}

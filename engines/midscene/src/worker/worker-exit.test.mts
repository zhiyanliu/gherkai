// testing/worker-exit.mts 里各个辅助自身的用例：取回的是整份出口，少取一个输出流、不交 stdin、按块解码把多字节字符拆坏、漏掉信号，
// 这里的用例都会失败。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert";
import { jsonLines, midsceneWorkerExit, processExit, workerEnv } from "../../testing/worker-exit.mjs";

const ECHO = [
  "let data = [];",
  "process.stdin.on('data', (c) => data.push(c));",
  "process.stdin.on('end', () => {",
  "  process.stdout.write(Buffer.concat(data));",
  "  process.stderr.write(`${process.env.RUN_ID}|${process.env.AWS_REGION}\\n`);",
  "  process.exitCode = 3;",
  "});",
].join("\n");

test("processExit 把 stdin 与环境变量交给子进程，取回退出码与两个输出流的全文", async () => {
  const env = workerEnv({ RUN_ID: "run-1" });
  assert.deepStrictEqual(await processExit([process.execPath, "-e", ECHO], { stdin: "第一行\n第二行", env }),
    { code: 3, signal: null, stdout: "第一行\n第二行", stderr: "run-1|undefined\n" });
  assert.deepStrictEqual(await processExit([process.execPath, "-e", ECHO], { stdin: Buffer.from([0xe4, 0xb8, 0x80, 0x0a]), env }),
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

test("processExit 取回结束子进程的信号", async () => {
  assert.deepStrictEqual(await processExit([process.execPath, "-e", "process.kill(process.pid, 'SIGTERM'); setTimeout(() => {}, 5000);"]),
    { code: null, signal: "SIGTERM", stdout: "", stderr: "" });
});

test("workerEnv 只继承列出的变量，再加上给出的；值为 undefined 的去掉", () => {
  const saved = process.env.AWS_REGION;
  process.env.AWS_REGION = "eu-west-1";
  try {
    const env = workerEnv({ RUN_ID: "run-1", PATH: undefined });
    assert.equal(env.AWS_REGION, undefined);
    assert.equal(env.PATH, undefined);
    assert.equal(env.RUN_ID, "run-1");
    assert.equal(env.AWS_EC2_METADATA_DISABLED, "true");
    for (const k of Object.keys(env)) {
      assert.ok(["HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_OPTIONS", "RUN_ID", "AWS_EC2_METADATA_DISABLED"].includes(k), k);
    }
  } finally {
    if (saved === undefined) delete process.env.AWS_REGION; else process.env.AWS_REGION = saved;
  }
});

test("midsceneWorkerExit 执行真实的 bin.mts：匹配查询的输入不合形态时以 2 退出、标准输出为空、标准错误恰是那一句", async () => {
  assert.deepStrictEqual(await midsceneWorkerExit(["--match-steps"], { stdin: "{}" }), {
    code: 2, signal: null, stdout: "", stderr: "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n",
  });
});

test("jsonLines 读出每一行，空行、不是 JSON 的行与没有以换行结尾的末行都抛出", () => {
  assert.deepStrictEqual(jsonLines(""), []);
  assert.deepStrictEqual(jsonLines('{"a":1}\n[2]\n'), [{ a: 1 }, [2]]);
  for (const text of ['{"a":1}\n\n[2]\n', '{"a":1}\nhello\n', '{"a":1}', '{"a":NaN}\n']) {
    assert.throws(() => jsonLines(text), Error, JSON.stringify(text));
  }
});

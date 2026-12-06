// JobSource 单测（Midscene，ADR 0024「I/O 边缘可注入接口」）：两个入口都交出 job 行的原始字节（首行、不含换行），解析在建会话前的
// 自检（lib/precheck.mts）。subprocess 态读 stdin 到 EOF 再切首行。运行：node --import tsx --test。
import { test } from "node:test";
import assert from "node:assert/strict";
import { Readable } from "node:stream";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { JOB_KEYS, WORKER_PROTOCOL_VERSION, JobSource } from "../lib/job-source.mjs";
import { decodeText } from "../../testing/worker-exit.mjs";

/** read 交出的字节按 UTF-8 严格解码（不是 UTF-8 时抛出、开头的 U+FEFF 保留），与写出的 job 行整份相比。 */
const jobLine = (bytes: Uint8Array): string => decodeText(bytes, "read 交出的 job 行");

// 用一个 Readable 假冒 process.stdin（for await 可迭代），运行结束后恢复。
async function withStdin<T>(content: string, fn: () => Promise<T>): Promise<T> {
  const saved = Object.getOwnPropertyDescriptor(process, "stdin");
  Object.defineProperty(process, "stdin", { value: Readable.from([Buffer.from(content, "utf-8")]), configurable: true });
  try {
    return await fn();
  } finally {
    if (saved) Object.defineProperty(process, "stdin", saved);
  }
}

test("Python 到 TS 的往返（ADR 0048 决策 3）：golden 三种形态的键集合都在 TS 的字段清单之内、且清单里的每个键至少在某份 golden 出现", () => {
  // golden 只有一份（engines/fixtures/job-lines.json，由 core 的 job_to_json 产出、core/tests/test_wire.py 核 Python 侧逐字相等）。
  // TS 侧用**显式写出**的 JOB_KEYS 对照：JobSource 只是 JSON.parse，「解析再序列化」证不了字段契约；删掉清单里的一个字段，这里就红。
  const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../fixtures/job-lines.json");
  const jobs = JSON.parse(fs.readFileSync(file, "utf-8")).jobs as Record<string, any>;
  // 字段清单只写这一份：TS 的 JOB_KEYS、golden 里各节出现过的键与每份 job 的顶层键都与它相比。一侧增删字段而另一侧没跟上时，改这份
  // 字面量只能让其中一侧通过，另一侧随即失败
  const keys = {
    top: ["schemaVersion", "scope", "engine", "scenarios", "assertionVotes", "timeoutS", "target", "deviceRequest"],
    target: ["device", "uiKind", "app"],
    app: ["alias", "bucket", "key", "sha256", "appId"],
    deviceRequest: ["provider", "deviceArn", "osVersion", "billingMethod", "projectArn", "acquireTimeoutS"],
  };
  const sorted = (list: string[]): string[] => [...list].sort();
  assert.deepStrictEqual(JOB_KEYS, keys);
  // 各节在全部 golden 里出现过的键（取并集、排序）恰是清单里的键：golden 多出清单里没有的键，或清单里的键没在任何一份 golden 出现
  // （Python 侧没跟上），都失败
  const seen = { top: new Set<string>(), target: new Set<string>(), app: new Set<string>(), deviceRequest: new Set<string>() };
  for (const job of Object.values(jobs)) {
    for (const k of Object.keys(job)) seen.top.add(k);
    if (job.target) for (const k of Object.keys(job.target)) seen.target.add(k);
    if (job.target?.app) for (const k of Object.keys(job.target.app)) seen.app.add(k);
    if (job.deviceRequest) for (const k of Object.keys(job.deviceRequest)) seen.deviceRequest.add(k);
  }
  assert.deepStrictEqual(Object.fromEntries(Object.entries(seen).map(([section, got]) => [section, sorted([...got])])),
    Object.fromEntries(Object.entries(keys).map(([section, list]) => [section, sorted(list)])));
  // 键集固定（ADR 0024）：桌面 job 与设备 job 同一组键，无值为 null；每份 golden 的 schemaVersion 都是本 worker 认的值
  for (const job of Object.values(jobs)) {
    assert.deepStrictEqual(Object.keys(job).sort(), sorted(keys.top));
    assert.equal(job.schemaVersion, WORKER_PROTOCOL_VERSION);
  }
  assert.equal(jobs["desktop"].timeoutS, null);
  assert.equal(jobs["desktop"].deviceRequest, null);
  assert.deepEqual(jobs["desktop"].target, { device: "desktop", uiKind: "web" });
});

test("read 交出 stdin 首行的原始字节、不解析", async () => {
  const line = JSON.stringify({ scope: { id: "s:0", name: "S" }, engine: "midscene", scenarios: [], assertionVotes: 3 });
  assert.equal(jobLine(await withStdin(line + "\n", () => JobSource.fromEnv().read())), line);
});

test("read reads to EOF then takes only first line (尾随行不干扰)；没有结尾换行的整行照样交出，空 stdin 交出空字节", async () => {
  const first = JSON.stringify({ scope: { id: "s:0", name: "S" }, engine: "midscene", scenarios: [] });
  assert.equal(jobLine(await withStdin(first + "\n后续噪声行不该被解析\n", () => JobSource.fromEnv().read())), first);  // 只取首行
  assert.equal(jobLine(await withStdin(first, () => JobSource.fromEnv().read())), first);
  assert.equal(jobLine(await withStdin("", () => JobSource.fromEnv().read())), "");  // 由自检按「不是 JSON 对象」拒绝
});

test("S3 态：JOB_S3_URI 注入 → read() = GetObject 取首行字节（注入 fake client，不连真 AWS）", async (t) => {
  // S3 态（Fargate 化，ADR 0024）：mock S3 client send（对称 artifact-upload.test 惯例）；验 s3:// URI 解析 + 首行字节。
  const saved = process.env.JOB_S3_URI;
  process.env.JOB_S3_URI = "s3://bkt/run-1/jobs/browse.json";
  // 单次 GetObject 的超时由 AbortSignal.timeout 给出：替换它，交回一个不会自行中止的信号并记下毫秒数，假客户端把收到的信号记成
  // { timeoutMs }，超时的取值因此进入整份比对；不是这样生成的信号照原样记下
  const timeouts = new Map<AbortSignal, number>();
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    const signal = new AbortController().signal;
    timeouts.set(signal, ms);
    return signal;
  });
  const sent: unknown[] = [];
  const first = JSON.stringify({ scope: { id: "browse", name: "B" }, engine: "midscene", scenarios: [], assertionVotes: 3 });
  const fakeClient = {
    send: async (cmd: any, options: any) => {
      const signal = options?.abortSignal;
      sent.push({ command: cmd.constructor.name, input: cmd.input,
        options: { ...options, abortSignal: timeouts.has(signal) ? { timeoutMs: timeouts.get(signal) } : signal } });
      return { Body: { transformToByteArray: async () => new Uint8Array(Buffer.from(first + "\n", "utf-8")) } };
    },
  };
  try {
    const got = await JobSource.fromEnv().read(fakeClient);
    // 恰发出一次 GetObject，bucket 与 key 由 s3:// URI 解析得出，单次超时 10 秒；交出的是对象首行的字节
    assert.deepStrictEqual({ sent, line: jobLine(got) }, {
      sent: [{ command: "GetObjectCommand", input: { Bucket: "bkt", Key: "run-1/jobs/browse.json" },
        options: { abortSignal: { timeoutMs: 10_000 } } }],
      line: first,
    });
  } finally {
    if (saved === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = saved;
  }
});

test("JOB_S3_URI 非 s3:// → throw（配置错、fail-loud）", async () => {
  const saved = process.env.JOB_S3_URI;
  process.env.JOB_S3_URI = "http://not-s3/job.json";
  try {
    await assert.rejects(() => JobSource.fromEnv().read({ send: async () => ({}) }), /s3:\/\//);
  } finally {
    if (saved === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = saved;
  }
});

test("空串 JOB_S3_URI 当作未注入（|| undefined）→ 走 stdin、不误抛", async () => {
  const saved = process.env.JOB_S3_URI;
  process.env.JOB_S3_URI = "";
  try {
    const line = JSON.stringify({ scope: { id: "s:0", name: "S" }, engine: "midscene", scenarios: [] });
    assert.equal(jobLine(await withStdin(line + "\n", () => JobSource.fromEnv().read())), line);
  } finally {
    if (saved === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = saved;
  }
});

test("s3://bucket（无 key 段）→ fail-loud（对称 Nova：放行会静默算错 bucket/key）", async () => {
  const saved = process.env.JOB_S3_URI;
  try {
    process.env.JOB_S3_URI = "s3://only-bucket";
    await assert.rejects(() => JobSource.fromEnv().read(), /缺 key 段/);
  } finally {
    if (saved === undefined) delete process.env.JOB_S3_URI; else process.env.JOB_S3_URI = saved;
  }
});

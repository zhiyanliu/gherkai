// job 入口（Midscene worker，ADR 0024「I/O 边缘可注入接口」）：worker 主流程唯一的 job 读入口。
//
// 对称 Nova 的 lib/job_source.py（各语言各写、语义契约对称，ADR 0024）+ 对称本引擎 ArtifactUploader 结构骨架
// （fromEnv 唯一读 env、退化态是同类实例、外部 client 惰性建）。
//
// read() 返回 **job 行的原始字节**（首行、不含换行；core 侧 job_to_line 写单行 + \n，ADR 0024）。两态交出同一形态，「从哪读」
// 不漏进 worker 主流程；解码、解析与形态核对都在建会话前的自检里（lib/precheck.mts），两个入口因此走同一条读法：JSON 解析会把
// 2.0、2e0 与 2 解成同一个数，job 行里数字字面量的写法要在解析时取源文本判断（ADR 0024「worker 协议版本与 job 行的键」）。
// read 为 async（stdin 聚合本就 async + S3 态的 GetObject 也 async）。subprocess 态：读整个 stdin 到 EOF 再切首行。
//
// 两态（ADR 0024）：subprocess 态读 stdin 首行；S3 态（JOB_S3_URI 指针 + GetObject，因 RunTask overrides
// 8192 上限塞不下含 feature 的 job）Fargate 化用。判据是有没有注入 JOB_S3_URI，非「是否 Fargate」（ADR 0016 红线）。
// **无「回落调试」分支**：stdin 本就是手动直接运行的入口，subprocess 态即调试态。
import { S3Client, GetObjectCommand } from "@aws-sdk/client-s3";

// core 发来的 job 行（ADR 0024 输入形状与「worker 协议版本与 job 行的键」；0048 决策 3 的目标与设备请求）。必有键恒在、无值为 null。
// 字段清单 JOB_KEYS 由 job-source.test.mts 与 engines/fixtures/job-lines.json（Python 侧 job_to_json 的 golden）对照：任一侧加字段而
// 另一侧没跟，测试就会变红。
/** 本 worker 的 worker 协议版本（ADR 0024「worker 协议版本与 job 行的键」）：一个数、两个方向各带——能力自述写进 schema_version、
 *  job 行核 schemaVersion；与 core 的 wire.WORKER_PROTOCOL_VERSION 同值，由 golden 钉住。 */
export const WORKER_PROTOCOL_VERSION = 2;
// 下面的形状是 job 行通过建会话前的自检（lib/precheck.mts）之后成立的形状：应用目标带应用条目、五项都非空；设备请求在设备目标上
// 是对象、在桌面目标上是 null，deviceArn 与 osVersion 恰有其一（缺省的那一项可以是 null）。
export interface JobApp { alias: string; bucket: string; key: string; sha256: string; appId: string }
export interface JobTargetShape { device: string; uiKind: string; app?: JobApp }
export interface JobDeviceRequest {
  provider: string; deviceArn?: string | null; osVersion?: string | null; billingMethod: string; projectArn: string; acquireTimeoutS: number;
}
export interface Job {
  schemaVersion: number;        // 建会话前先核它（precheck.mts）：没有记下、不是整数或与 WORKER_PROTOCOL_VERSION 不同都拒绝，说明各是一句
  scope: { id: string; name: string };
  engine: string;
  scenarios: unknown[];
  assertionVotes?: number | null;  // 可省键：缺省（键不在或为 null）读作 1，表示单次判定；给出时是 1 到 5 的整数（ADR 0024 输入节）
  timeoutS: number | null;      // job 墙钟预算（秒），只在两处读：建会话前与目标的 max_session_s 比较作自检（ADR 0051 决策 2），以及桌面实现据它设定浏览器会话的服务端存活上限（ADR 0024 泄漏兜底条）；worker 不据此计时、不自停；协议允许为 null（协议不升版），core 不再产出空值（ADR 0054 决策十）
  target: JobTargetShape;       // 桌面也写 desktop/web（ADR 0048 决策 3）
  deviceRequest: JobDeviceRequest | null;
}
/** TS 侧认得的字段清单（显式写出，不从类型推导——job 行的解析只是 JSON.parse，「解析再序列化」证不了什么）。
 *  与上面的接口双向绑定：`satisfies` 保证清单里每个键都是接口的键，下面的类型断言保证接口的每个键都在清单里——任一侧漏一项，
 *  `npm run build` 的类型检查就失败；运行期由 job-source.test.mts 对照 golden。 */
export const JOB_KEYS = {
  top: ["schemaVersion", "scope", "engine", "scenarios", "assertionVotes", "timeoutS", "target", "deviceRequest"] as const satisfies ReadonlyArray<keyof Job>,
  target: ["device", "uiKind", "app"] as const satisfies ReadonlyArray<keyof JobTargetShape>,
  app: ["alias", "bucket", "key", "sha256", "appId"] as const satisfies ReadonlyArray<keyof JobApp>,
  deviceRequest: ["provider", "deviceArn", "osVersion", "billingMethod", "projectArn", "acquireTimeoutS"] as const satisfies ReadonlyArray<keyof JobDeviceRequest>,
};
type Missing<K extends string, L extends readonly string[]> = Exclude<K, L[number]>;
const _everyJobKeyListed: Missing<keyof Job, typeof JOB_KEYS.top> extends never ? true : never = true;
const _everyTargetKeyListed: Missing<keyof JobTargetShape, typeof JOB_KEYS.target> extends never ? true : never = true;
const _everyAppKeyListed: Missing<keyof JobApp, typeof JOB_KEYS.app> extends never ? true : never = true;
const _everyRequestKeyListed: Missing<keyof JobDeviceRequest, typeof JOB_KEYS.deviceRequest> extends never ? true : never = true;
void _everyJobKeyListed; void _everyTargetKeyListed; void _everyAppKeyListed; void _everyRequestKeyListed;

export class JobSource {
  private uri: string | undefined;

  private constructor(uri: string | undefined) {
    // 私有构造只吃已解析值（对称 ArtifactUploader）：uri 为 undefined 即 subprocess 态（读 stdin）。
    this.uri = uri;
  }

  // 从注入的 env 造（唯一读 env 处）。JOB_S3_URI 有 → S3 态（GetObject）；无 → stdin 态。
  static fromEnv(): JobSource {
    return new JobSource(process.env.JOB_S3_URI || undefined);
  }

  // 读一个 job 行（原始字节，不含换行）。subprocess 态：读 stdin 到 EOF、切首行。
  // S3 态（Fargate 化）：JOB_S3_URI=s3://bucket/key → GetObject 取首行。不静默走 stdin（否则 Fargate
  // 无 stdin、会挂在 for await 上；判 uri 分流、fail-loud，对称 Nova）。
  // client 可注入（测试塞 fake、绕真 aws-sdk——对称 artifact-upload.test 的 mock 惯例）；不注入则生产内部 new。
  async read(client?: { send: (cmd: any, opts?: any) => Promise<any> }): Promise<Uint8Array> {
    if (this.uri !== undefined) return JobSource.readS3(this.uri, client);
    const chunks: Buffer[] = [];
    for await (const c of process.stdin) chunks.push(c as Buffer);
    return firstLine(Buffer.concat(chunks));
  }

  // s3://bucket/key → GetObject → 首行字节。用已有 @aws-sdk/client-s3（对称 ArtifactUploader）。
  private static async readS3(uri: string, client?: { send: (cmd: any, opts?: any) => Promise<any> }): Promise<Uint8Array> {
    if (!uri.startsWith("s3://")) throw new Error(`JobSource: JOB_S3_URI 须为 s3:// URI，得到 ${uri}`);
    const rest = uri.slice("s3://".length);
    const slash = rest.indexOf("/");
    if (slash < 0) {
      // fail-loud（对齐本函数的 s3:// 前缀校验 + Nova job_source.py partition 语义）：无 key 段时
      // slice(0,-1)/slice(0) 会静默算出错的 bucket/key（当前组合根恒带 key，此为护栏非活 bug）。
      throw new Error(`JobSource: JOB_S3_URI 缺 key 段（s3://bucket/key），得到 ${uri}`);
    }
    const bucket = rest.slice(0, slash);
    const key = rest.slice(slash + 1);
    // maxAttempts: 1 表示关掉 SDK 重试（对称 Nova boto Config max_attempts=0，ADR 0032）。
    const s3 = client ?? new S3Client({ region: process.env.AWS_REGION, maxAttempts: 1 });
    const resp = await s3.send(new GetObjectCommand({ Bucket: bucket, Key: key }),
      { abortSignal: AbortSignal.timeout(10_000) });
    return firstLine(await resp.Body!.transformToByteArray());  // job 是单行 JSON（core job_to_line + \n）
  }
}

function firstLine(data: Uint8Array): Uint8Array {
  const end = data.indexOf(0x0a);
  return end < 0 ? data : data.subarray(0, end);
}

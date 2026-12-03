// 建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）：把 job 行的原始字节读成 job，依次核协议版本、
// job 行的形态、测试目标与 job 墙钟预算。
//
// 任一项不合都返回 Refusal：说明是一句只陈述事实的产品语言，worker 据此发 scope_done{status: error, errorType: precheck_failed,
// message}、不发 scope_started、零会话费用退出（ADR 0051 决策 4 的执行前失败）。各句与 Nova 的 lib/precheck.py 逐字相同，同一行
// job 在两个 worker 上得到同一个放行或拒绝，由 engines/fixtures/worker-refusals.json 对拍。纯函数、不读 env、不建会话。
//
// 读法与次序（ADR 0024 同一条）：
// - 原始字节按 UTF-8 严格解码（不丢掉开头的 BOM，交给 JSON 解析拒绝）、按标准 JSON 解析，解不出或解出的不是对象，说明是「不是 JSON
//   对象」那一句。
// - 先核 schemaVersion，与本 worker 的相同之后才核别的键：别的版本写出的 job 行连别的键的形态都不保证。
// - 形态按固定的次序逐键核，报第一处不合并点名键的路径。必有键：scope、engine、scenarios、timeoutS、target、deviceRequest；可省键：
//   assertionVotes 与 step 的 argument，缺省（键不在或为 null）时 assertionVotes 读作 1、argument 即没有多行参数。不认识的键忽略。
//   事件照原样回写的两个标识 scope.id、scenarios[i].id 须是能按 UTF-8 编码的非空字符串：事件核对这样要求它们（ADR 0024「事件的
//   读法」条第 2、3、13 项），JSON 的 \ud800 一类转义解析得出、却写不进事件。
// - 设备目标即 device 为 android 或 ios（ADR 0048 决策 1）：它的 deviceRequest 是对象、逐键核；desktop 的为 null；认不出的 device
//   不是设备目标，设备请求只核在场，由目标核对按不受支持拒绝。
// - 「整数」指不带小数点与指数的 JSON 数字字面量。JavaScript 的 JSON 解析把 2.0、2e0 与 2 解成同一个数，所以整数按原始行里的字面量
//   判断：解析时经 reviver 的第三个参数取得每个数的源文本（Node 22 起提供；不提供它的运行时上 bin.mts 在任何入口之前拒绝启动），
//   整数的值取字面量的精确值（BigInt）。Nova 一侧的解析只把整数字面量解成 int，按类型判断即同一口径。「数」（timeoutS、
//   acquireTimeoutS）按解析得到的双精度浮点取值，与 Nova 一侧相同。
import { WORKER_PROTOCOL_VERSION, type Job } from "./job-source.mjs";

export interface TargetEntry { device: string; ui_kinds: string[]; max_session_s?: number }

const DEVICE_LABEL: Record<string, string> = { desktop: "桌面", android: "Android", ios: "iOS" };
const UI_KIND_LABEL: Record<string, string> = { web: "网页", app: "应用" };

// 说明里点名的键带的中文名，按路径的最后一段取；没有列出的键只写路径。
const GLOSS: Record<string, string> = {
  engine: "引擎", scenarios: "场景", assertionVotes: "AI 断言的投票次数", timeoutS: "job 墙钟预算",
  target: "测试目标", deviceRequest: "设备请求", device: "设备", uiKind: "界面类型", app: "应用条目",
  acquireTimeoutS: "获取预算",
};

const DEVICES: ReadonlyArray<string> = ["android", "ios"];  // 设备目标的 device 取值（ADR 0048 决策 1）
const APP_KEYS = ["alias", "bucket", "key", "sha256", "appId"] as const;  // 应用条目的五项，都必有且非空（ADR 0048 决策 3）
const DEVICE_FARM = "aws-device-farm";  // 设备请求的服务商判别值（ADR 0048 决策 3）
const MAX_ASSERTION_VOTES = 5n;  // AI 断言投票次数取 1 到 5（ADR 0024 输入节、ADR 0014）
const INTEGER_LITERAL = /^-?(?:0|[1-9][0-9]*)$/;  // 不带小数点与指数的 JSON 数字字面量
const LONE_SURROGATE = /\p{Cs}/u;  // u 模式按码点匹配，成对的代理码元合成一个码点、不命中，命中的只有孤立的

/** 自检拒绝了这个 job。message 是拒绝说明；scopeId 填进 scope_done 的 scopeId：job 是对象且读得出能按 UTF-8 编码的非空 scope.id
 *  时取它，否则是 unknown——事件核对要求它是能按 UTF-8 编码的非空字符串，事件的归属由通道决定、不读它（ADR 0024「worker 协议版本
 *  与 job 行的键」）。 */
export class Refusal {
  constructor(readonly message: string, readonly scopeId: string) {}
}

/** (device, ui_kind) → 「桌面网页」「iOS 应用」这类名称（产品语言，与命令行工具的呈现同一口径）。 */
export function targetLabel(device: string, uiKind: string): string {
  const d = DEVICE_LABEL[device] ?? device;
  const k = UI_KIND_LABEL[uiKind] ?? uiKind;
  return device === "desktop" ? `${d}${k}` : `${d} ${k}`;
}

function supportedLabel(targets: ReadonlyArray<TargetEntry>): string {
  const names = targets.flatMap((t) => t.ui_kinds.map((k) => targetLabel(t.device, k)));
  return names.length ? names.join("、") : "无";
}

/** 名称嵌进中文句子时，拉丁字母开头或结尾处补一个空格（「在 Android 网页上」），全中文的名称原样；与命令行工具同一规则。 */
function spaced(label: string): string {
  const head = /^[A-Za-z0-9]/.test(label) ? " " : "";
  const tail = /[A-Za-z0-9]$/.test(label) ? " " : "";
  return `${head}${label}${tail}`;
}

/** 秒数的写法：整数值写成不带小数点的十进制全写（BigInt 给出双精度值的精确十进制，与 Nova 侧的 int(float) 相同；JavaScript 的数到
 *  1e21 起改用指数写法），其余按最短的往返写法；与 Nova 侧逐字相同。 */
function num(v: number): string {
  return Number.isInteger(v) ? BigInt(v).toString() : String(v);
}

/** 解析出的 job 行：值，以及每个数的源文本（按所在的对象或数组与键记下）。 */
interface Parsed { value: unknown; literals: WeakMap<object, Map<string, string>> }

const UTF8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/** job 行的原始字节 → JSON 值与数的源文本；不是 UTF-8 文本或不是标准 JSON 时返回 null（reviver 的递归超过调用栈也算解不出）。 */
function parse(line: Uint8Array): Parsed | null {
  const literals = new WeakMap<object, Map<string, string>>();
  try {
    const value: unknown = JSON.parse(UTF8.decode(line), function (this: object, key: string, v: unknown, context?: { source?: string }) {
      if (typeof v === "number" && context?.source !== undefined) {
        let byKey = literals.get(this);
        if (byKey === undefined) literals.set(this, byKey = new Map());
        byKey.set(key, context.source);
      }
      return v;
    });
    return { value, literals };
  } catch {
    return null;
  }
}

type Obj = Record<string, unknown>;

function isObject(v: unknown): v is Obj {
  return v !== null && typeof v === "object" && !Array.isArray(v);  // 数组不算对象（与 Python 侧 isinstance dict 对称）
}

/** 自有的键（JSON 解析只产出自有属性；用它判断在不在，Object.prototype 上的同名属性不算）。 */
function has(holder: Obj, key: string): boolean {
  return Object.hasOwn(holder, key);
}

function own(holder: Obj, key: string): unknown {
  return has(holder, key) ? holder[key] : undefined;
}

/** 能按 UTF-8 编码，即不含孤立的代理码元。 */
function encodable(s: string): boolean {
  return !LONE_SURROGATE.test(s);
}

function readableScopeId(value: unknown): string {
  const scope = isObject(value) ? own(value, "scope") : undefined;
  const sid = isObject(scope) ? own(scope, "id") : undefined;
  return typeof sid === "string" && sid && encodable(sid) ? sid : "unknown";
}

/** 建会话前的全部自检：job 行的原始字节（不含换行）→ 通过时返回 job，不通过时返回 Refusal。
 *  次序：读成 JSON 对象 → 协议版本 → 形态 → 目标与预算（precheckTarget）。 */
export function precheckJob(line: Uint8Array, targets: ReadonlyArray<TargetEntry>): Job | Refusal {
  const parsed = parse(line);
  const scopeId = readableScopeId(parsed?.value);
  if (parsed === null || !isObject(parsed.value)) {
    return new Refusal(`交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，` +
      "没有执行这个 job。", scopeId);
  }
  const job = parsed.value;
  const message = precheckSchema(parsed, job) ?? precheckShape(parsed, job) ?? precheckTarget(job as unknown as Job, targets);
  return message !== null ? new Refusal(message, scopeId) : job as unknown as Job;  // 形态已核过，即 Job 的形状
}

/** 字面量是整数时返回它的精确值，否则 null（不是数、或数字字面量带小数点或指数）。 */
function integerAt(p: Parsed, holder: object, key: string): bigint | null {
  const source = p.literals.get(holder)?.get(key);
  return source !== undefined && INTEGER_LITERAL.test(source) ? BigInt(source) : null;
}

/** 核 job 行的 worker 协议版本（schemaVersion）：没有记下、记下的不是整数或与本 worker 的不同 → 拒绝原因；null 表示相同。
 *  没有记下（缺键或 null）与记下的不是整数是 job 行的形态违约，各是一句、不说成版本不同；版本不同那一句只用于两边都有值的情形，
 *  只陈述两边的值、不说该升级哪一边（ADR 0024「worker 协议版本与 job 行的键」；ADR 0037 决策 7「说明的要点」表）。 */
function precheckSchema(p: Parsed, job: Obj): string | null {
  const found = own(job, "schemaVersion");
  if (found === undefined || found === null) {
    return `交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  const version = integerAt(p, job, "schemaVersion");
  if (version === null) {
    return `交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  if (version !== BigInt(WORKER_PROTOCOL_VERSION)) {
    return `交给这个 worker 的 job 是 worker 协议版本 ${version}，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  return null;
}

/** 形态核对遇到的第一处不合；message 是说明里冒号之后的那一段。 */
class Violation extends Error {}

function name(path: string): string {
  const last = path.slice(path.lastIndexOf(".") + 1);
  return Object.hasOwn(GLOSS, last) ? `${path}（${GLOSS[last]}）` : path;
}

/** 作句子主语的键名：以路径结尾时后接一个空格，再接中文（「scope.id 不是…」「target（测试目标）不是…」）。 */
function lead(path: string): string {
  const n = name(path);
  return n.endsWith("）") ? n : `${n} `;
}

function required(holder: Obj, key: string, path: string): unknown {
  if (!has(holder, key)) throw new Violation(`缺 ${name(path)}`);
  return holder[key];
}

function object(v: unknown, path: string): Obj {
  if (!isObject(v)) throw new Violation(`${lead(path)}不是对象`);
  return v;
}

function array(v: unknown, path: string): unknown[] {
  if (!Array.isArray(v)) throw new Violation(`${lead(path)}不是数组`);
  return v;
}

function string(v: unknown, path: string, nonEmpty = false): string {
  if (typeof v !== "string" || (nonEmpty && !v)) throw new Violation(`${lead(path)}不是${nonEmpty ? "非空字符串" : "字符串"}`);
  return v;
}

/** 事件照原样回写的标识：能按 UTF-8 编码的非空字符串（见模块头）。 */
function identifier(v: unknown, path: string): string {
  const s = string(v, path, true);
  if (!encodable(s)) throw new Violation(`${lead(path)}含不能按 UTF-8 编码的字符`);
  return s;
}

/** 有限的正数，按解析得到的双精度浮点取值（超出双精度范围的字面量解析成无穷，不算有限）。 */
function isPositiveNumber(v: unknown): boolean {
  return typeof v === "number" && Number.isFinite(v) && v > 0;
}

/** 协议版本相同之后核 job 行的形态（各键的约定见 ADR 0024「输入」节与 ADR 0048 决策 3）。返回拒绝原因；null 表示合约定。 */
function precheckShape(p: Parsed, job: Obj): string | null {
  try {
    checkShape(p, job);
  } catch (e) {
    if (!(e instanceof Violation)) throw e;
    return `交给这个 worker 的 job 不合 worker 协议版本 ${WORKER_PROTOCOL_VERSION} 的约定：${e.message}。没有执行这个 job。`;
  }
  return null;
}

function checkShape(p: Parsed, job: Obj): void {
  const scope = object(required(job, "scope", "scope"), "scope");
  identifier(required(scope, "id", "scope.id"), "scope.id");  // 事件的 scopeId 照它回写
  string(required(scope, "name", "scope.name"), "scope.name");
  string(required(job, "engine", "engine"), "engine");
  array(required(job, "scenarios", "scenarios"), "scenarios").forEach((sc, i) => checkScenario(p, sc, `scenarios[${i}]`));
  const votes = own(job, "assertionVotes");  // 可省键：缺省读作 1，表示单次判定
  if (votes !== undefined && votes !== null) {
    const n = integerAt(p, job, "assertionVotes");
    if (n === null || n < 1n || n > MAX_ASSERTION_VOTES) throw new Violation(`${lead("assertionVotes")}不是 1 到 ${MAX_ASSERTION_VOTES} 的整数`);
  }
  const timeoutS = required(job, "timeoutS", "timeoutS");  // 协议允许 null，core 不再产出空值（ADR 0054 决策十）
  if (timeoutS !== null && !isPositiveNumber(timeoutS)) throw new Violation(`${lead("timeoutS")}不是正数或 null`);
  const target = object(required(job, "target", "target"), "target");  // 桌面也写 desktop/web，缺键不当作桌面
  const device = string(required(target, "device", "target.device"), "target.device");
  const uiKind = string(required(target, "uiKind", "target.uiKind"), "target.uiKind");
  if (uiKind === "app") {
    if (!has(target, "app")) throw new Violation(`应用目标缺 ${name("target.app")}`);
    const app = object(target.app, "target.app");
    for (const key of APP_KEYS) string(required(app, key, `target.app.${key}`), `target.app.${key}`, true);
  }
  const request = required(job, "deviceRequest", "deviceRequest");
  if (device === "desktop") {
    if (request !== null) throw new Violation(`桌面目标的 ${lead("deviceRequest")}不是 null`);
    return;
  }
  if (!DEVICES.includes(device)) return;  // 认不出的 device 不是设备目标（见模块头），由目标核对拒绝
  if (!isObject(request)) throw new Violation(`设备目标的 ${lead("deviceRequest")}不是对象`);
  if (string(required(request, "provider", "deviceRequest.provider"), "deviceRequest.provider") !== DEVICE_FARM) {
    throw new Violation(`deviceRequest.provider 不是 ${DEVICE_FARM}`);
  }
  string(required(request, "billingMethod", "deviceRequest.billingMethod"), "deviceRequest.billingMethod", true);
  string(required(request, "projectArn", "deviceRequest.projectArn"), "deviceRequest.projectArn", true);
  if (!isPositiveNumber(required(request, "acquireTimeoutS", "deviceRequest.acquireTimeoutS"))) {
    throw new Violation(`${lead("deviceRequest.acquireTimeoutS")}不是正数`);
  }
  // 设备选择两键恰有其一；缺省（键不在或为 null）即没有这一键（ADR 0048 决策 3）
  const arn = own(request, "deviceArn") ?? null;
  const osVersion = own(request, "osVersion") ?? null;
  if (arn === null && osVersion === null) throw new Violation("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion");
  if (arn !== null && osVersion !== null) throw new Violation("deviceRequest.deviceArn 与 deviceRequest.osVersion 只能给出其中一项");
  if (arn !== null) string(arn, "deviceRequest.deviceArn", true);
  else string(osVersion, "deviceRequest.osVersion", true);
}

function checkScenario(p: Parsed, value: unknown, path: string): void {
  const scenario = object(value, path);
  identifier(required(scenario, "id", `${path}.id`), `${path}.id`);  // 事件的 scenarioId 照它回写
  string(required(scenario, "name", `${path}.name`), `${path}.name`);
  array(required(scenario, "steps", `${path}.steps`), `${path}.steps`).forEach((st, j) => checkStep(p, st, `${path}.steps[${j}]`));
}

function checkStep(p: Parsed, value: unknown, path: string): void {
  const step = object(value, path);
  required(step, "index", `${path}.index`);
  const index = integerAt(p, step, "index");  // 事件的 stepIndex 照它回写，事件核对要求非负整数
  if (index === null || index < 0n) throw new Violation(`${path}.index 不是非负整数`);
  string(required(step, "keyword", `${path}.keyword`), `${path}.keyword`);
  string(required(step, "text", `${path}.text`), `${path}.text`);
  const raw = own(step, "argument");  // 可省键：缺省即没有多行参数（形态见 ADR 0025）
  if (raw === undefined || raw === null) return;
  const argument = object(raw, `${path}.argument`);
  const kind = own(argument, "kind");
  if (kind === "docString") {
    string(required(argument, "content", `${path}.argument.content`), `${path}.argument.content`);
  } else if (kind === "dataTable") {
    array(required(argument, "rows", `${path}.argument.rows`), `${path}.argument.rows`).forEach((row, r) =>
      array(row, `${path}.argument.rows[${r}]`).forEach((cell, c) => string(cell, `${path}.argument.rows[${r}][${c}]`)));
  } else {
    throw new Violation(`${path}.argument.kind 不是 docString 或 dataTable`);
  }
}

/** 目标与预算：目标不在 targets 里、或墙钟预算超过该目标的 max_session_s → 拒绝原因（产品语言）；null 表示通过。
 *  入参是形态已核过的 job（target 带 device 与 uiKind 两个字符串，timeoutS 是 null 或正数）。 */
export function precheckTarget(job: Pick<Job, "target"> & { readonly timeoutS?: number | null }, targets: ReadonlyArray<TargetEntry>): string | null {
  const { device, uiKind } = job.target;
  const entry = targets.find((t) => t.device === device);
  if (!entry || !entry.ui_kinds.includes(uiKind)) {
    return `这个 worker 不支持在${spaced(targetLabel(device, uiKind))}上执行测试（它支持：${supportedLabel(targets)}）。` +
      "请改用支持该目标的引擎。";
  }
  const limit = entry.max_session_s;
  const timeoutS = job.timeoutS;
  if (limit !== undefined && typeof timeoutS === "number" && timeoutS > limit) {
    return `这个 job 的墙钟预算 ${num(timeoutS)} 秒超过了${spaced(targetLabel(device, uiKind))}的会话上限 ${num(limit)} 秒。` +
      "请调低这个 scope 的 @timeout 或 --default-job-timeout。";
  }
  return null;
}

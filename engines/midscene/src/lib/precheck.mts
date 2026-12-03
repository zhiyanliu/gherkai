// 建会话前的自检（ADR 0049 决策 7；ADR 0024「worker 协议版本与 job 行的键」）：先核 job 行的 schemaVersion，再用与能力自述同一份
// targets 核对 Job 携带的测试目标与 job 墙钟预算。job 行的协议版本没有记下、记下的不是整数或与本 worker 的不同，target 缺席或不是对象，
// 目标不在 targets 里，job 墙钟预算超过该目标的 max_session_s，都返回一句只陈述事实的产品语言原因；worker 据此发
// scope_done{status: error, errorType: precheck_failed, message}、不发 scope_started、零会话费用退出（ADR 0051 决策 4 的执行前失败）。
// 各句与 Nova 的 lib/precheck.py 逐字相同，由 engines/fixtures/worker-refusals.json 对拍。纯函数、不读 env、不建会话。target 是 job 行的
// 必有键（恒为对象、桌面也写 desktop/web），缺键不当作桌面。
import { WORKER_PROTOCOL_VERSION, type Job } from "./job-source.mjs";

export interface TargetEntry { device: string; ui_kinds: string[]; max_session_s?: number }

const DEVICE_LABEL: Record<string, string> = { desktop: "桌面", android: "Android", ios: "iOS" };
const UI_KIND_LABEL: Record<string, string> = { web: "网页", app: "应用" };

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

/** 协议版本相同、job 行不合这个版本的约定时的那一句：点名不合哪一条，说明没有执行这个 job（ADR 0024「worker 协议版本与 job 行的键」）。 */
function contractViolation(detail: string): string {
  return `交给这个 worker 的 job 不合 worker 协议版本 ${WORKER_PROTOCOL_VERSION} 的约定：${detail}。没有执行这个 job。`;
}

/** 核 job 行的 worker 协议版本（schemaVersion）：没有记下、记下的不是整数或与本 worker 的不同 → 拒绝原因（产品语言）；null 表示相同。
 *  没有记下（缺键或 null）与记下的不是整数是 job 行的形态违约，各是一句、不说成版本不同；版本不同那一句只用于两边都有值的情形，
 *  只陈述两边的值、不说该升级哪一边（ADR 0024「worker 协议版本与 job 行的键」；ADR 0037 决策 7「说明的要点」表）。
 *  入参来自进程边界，值的类型由这里核，不由类型担保。 */
export function precheckSchema(job: { readonly schemaVersion?: unknown }): string | null {
  const found = job.schemaVersion;
  if (found === undefined || found === null) {
    return `交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  if (typeof found !== "number" || !Number.isInteger(found)) {  // 布尔值与字符串不算整数（与 Python 侧排除 bool 对称）
    return `交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  if (found !== WORKER_PROTOCOL_VERSION) {
    return `交给这个 worker 的 job 是 worker 协议版本 ${found}，这个 worker 是 ${WORKER_PROTOCOL_VERSION}，没有执行这个 job。`;
  }
  return null;
}

/** 建会话前的全部自检：协议版本先于目标与预算。返回拒绝原因；null 表示通过。 */
export function precheckJob(job: Partial<Pick<Job, "schemaVersion" | "target" | "timeoutS">>, targets: ReadonlyArray<TargetEntry>): string | null {
  return precheckSchema(job) ?? precheckTarget(job, targets);
}

/** 返回拒绝原因（产品语言）；null 表示通过。target 须为对象（必有键、桌面也写 desktop/web）。 */
export function precheckTarget(job: Partial<Pick<Job, "target" | "timeoutS">>, targets: ReadonlyArray<TargetEntry>): string | null {
  if (job.target === undefined) return contractViolation("缺 target（测试目标）");  // JSON 解析不产出 undefined：undefined 即缺键
  if (job.target === null || typeof job.target !== "object" || Array.isArray(job.target)) {  // 数组不算对象（与 Python 侧 isinstance dict 对称）
    return contractViolation("target（测试目标）不是对象");
  }
  const device = job.target.device;
  const uiKind = job.target.uiKind;
  const entry = targets.find((t) => t.device === device);
  if (!entry || !entry.ui_kinds.includes(uiKind)) {
    return `这个 worker 不支持在${spaced(targetLabel(device, uiKind))}上执行测试（它支持：${supportedLabel(targets)}）。` +
      "请改用支持该目标的引擎。";
  }
  const limit = entry.max_session_s;
  const timeoutS = job.timeoutS;
  if (limit !== undefined && typeof timeoutS === "number" && timeoutS > limit) {
    return `这个 job 的墙钟预算 ${timeoutS} 秒超过了${spaced(targetLabel(device, uiKind))}的会话上限 ${limit} 秒。` +
      "请调低这个 scope 的 @timeout 或 --default-job-timeout。";
  }
  return null;
}

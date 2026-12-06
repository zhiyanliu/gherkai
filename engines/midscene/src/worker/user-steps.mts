// 使用方 `steps/` 目录的加载（ADR 0037 决策 4；Nova 引擎侧 `*.py` 遍历是其对称版）。
//
// 契约（约定逻辑**不在这里**）：目录由组合根解析成绝对路径（取值顺序见 ADR 0037 决策 4，配置文件那一层见 ADR 0053
// 决策 2）、随 definition 持久化、经 env `GHERKAI_STEPS_DIR` 注给 worker。worker 只认这个 env、不认约定、不重解析
// `./steps`——保持薄（ADR 0016 分层）。
//
// 加载规则：**排序**递归遍历 `*.mts` / `*.mjs`（排除 `_*` 与 `*.test.*`），逐个 `await import(fileURL)`，
// 文件顶层 `deterministic(...)` 的副作用完成注册。排序保证 conflict 清单可复现（ADR 0036）。
// `_*` 是使用方的辅助模块（页面对象、选择器常量、共享 helper），不自动加载、供 step 文件相对 import——
// 与 Nova 侧同义（同一份 `steps/` 目录在两个引擎上能承载的内容必须对称）。**`_` 判在路径的任一段上**：
// `_selectors.mts` 与 `_pages/selectors.mts` 都不自动加载，故辅助模块既可按文件前缀标、也可按目录分组
// （目录级排除两侧同时在，否则同一个 `_pages/login.mts` 会在一侧注册、在另一侧静默落回 AI）。它同时挡住
// 下面零注册检查的一类误报：辅助模块自己一条都不注册，被自动加载就会撞上那条 fail-loud。
//
// 符号链接与 Nova 侧 `rglob` 的行为对齐：指向文件的链接按其目标加载，指向目录的链接不进入。名字筛选看链接自身的
// 名字、且先于读取目标类型，故 `steps/` 里与 step 无关的链接（如悬空的 `notes.txt`、指向目录的 `pages`）两侧都不理会；
// 通过名字筛选的悬空链接照样收进清单，由下面 ① 点名报错；通过名字筛选却指向目录的链接（如 `shared.mts` 指向一个目录）
// 在收集时就以 ① 的措辞报错。Nova 侧对这两种同样在加载该文件时报错，两侧都起不来，不静默跳过。
//
// 两条 fail-loud（本项目最忌静默降级——跳过一个 step 文件就等于把确定性判定静默换成 AI catch-all、run 可能「通过」）：
//   ① import 失败（语法/依赖错）→ 立刻抛，带文件名与原异常；
//   ② **零注册检查**：某文件加载后注册表条数没涨 → 抛。这是 ADR 0037 决策 4「双实例」的显式化——
//      裸 specifier 若解析到第二份包副本，注册会落进 worker 永远不读的表，症状本来是「全部 step 静默走 AI」；
//      这条把它变成起不来的显式失败。（副作用：使用方写了个一条都不注册的文件也会被拒——正确，
//      那个文件对 worker 毫无意义、多半是写错了；真正的共享代码走上面的 `_*` 面。）
//
// 另有一条 fail-loud 在进入遍历之前：env 已设但目录不存在 / 不是目录 → 抛。组合根只在目录存在时才注入，
// 走到这里说明提交后目录被移走或写错，属「没开始执行就被拒」的配置错（Nova 侧同一处理）。
//
// 抛出而非自己 `process.exit`：退出码由入口（`bin.mts`）统一落地（非零、且不是 ADR 0028 的网络专用 80），
// 本模块保持可单测。
import * as fs from "node:fs";
import * as path from "node:path";
import { pathToFileURL } from "node:url";
import { registrySize } from "./deterministic.mjs";
import { redactSecrets } from "../lib/redact.mjs";

const STEP_EXTS = [".mts", ".mjs"];

/** 排序递归收集 step 文件（同层按名字排序、目录深度优先，保加载次序可复现）。
 * 路径任一段以 `_` 开头即辅助模块面：`_*` 目录整棵跳过、`_*` 文件跳过；符号链接按目标类型分流（均见模块头）。 */
export function collectStepFiles(root: string): string[] {
  const out: string[] = [];
  const entries = fs.readdirSync(root, { withFileTypes: true });
  entries.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  for (const e of entries) {
    const full = path.join(root, e.name);
    if (e.isDirectory()) {
      if (e.name.startsWith("_")) continue;  // 辅助模块目录（`_pages/` 之类），整棵不自动加载
      out.push(...collectStepFiles(full));
      continue;
    }
    if (!e.isFile() && !e.isSymbolicLink()) continue;
    if (!STEP_EXTS.includes(path.extname(e.name))) continue;
    if (e.name.startsWith("_")) continue;  // 使用方的辅助模块（页面对象/选择器常量/共享 helper），供 step 文件相对 import
    if (/\.test\./.test(e.name)) continue; // 使用方的测试文件不是 step 文件
    if (e.isSymbolicLink()) {
      // 名字筛选已通过才读目标类型。指向文件的收进清单；悬空链接（返回 undefined）也收，交给 loadUserSteps 的
      // import 失败那条点名报错；指向目录的不进入、就地报错（跳过的话本引擎静默少一批 step，Nova 侧却起不来）。
      const target = fs.statSync(full, { throwIfNoEntry: false });
      if (target?.isDirectory()) throw new Error(`steps 文件加载失败 ${full}：它是指向目录的符号链接`);
    }
    out.push(full);
  }
  return out;
}

export interface LoadUserStepsDeps {
  stepsDir?: string | undefined;                       // 默认取 env GHERKAI_STEPS_DIR
  importer?: (url: string) => Promise<unknown>;        // 默认真 dynamic import（测试可注入）
  size?: () => number;                                 // 默认真注册表条数（测试可注入）
  logFn?: (m: string) => void;                         // 默认 stderr（写出前经 redactSecrets）
}

/** 加载使用方 steps 目录。env 未设 / 空串 → no-op（使用方没定制，正常路径）；env 已设但目录不存在 / 不是目录 → 抛
 * （fail-loud：明确指了一个地方而那里没东西就是配置错，不是「没定制」，ADR 0037 决策 4）。
 * 返回加载了的文件列表（诊断用）。 */
export async function loadUserSteps(deps: LoadUserStepsDeps = {}): Promise<string[]> {
  const stepsDir = deps.stepsDir ?? process.env.GHERKAI_STEPS_DIR;
  if (!stepsDir) return [];
  const size = deps.size ?? registrySize;
  const importer = deps.importer ?? ((url: string) => import(url));
  // 缺省诊断出口写出前经 redactSecrets：目录路径由使用方给出，原样拼进诊断行（ADR 0051 决策 11）
  const logFn = deps.logFn ?? ((m: string) => process.stderr.write(redactSecrets(m) + "\n"));
  if (!fs.existsSync(stepsDir) || !fs.statSync(stepsDir).isDirectory()) {
    // 目录不存在不是静默降级面：组合根解析时已确认存在才注入，走到这里说明提交后目录被移走/写错，
    // 属「没开始执行就被拒」——报错退出，不装作没有确定性 step。
    throw new Error(`GHERKAI_STEPS_DIR 不是目录：${stepsDir}`);
  }
  const files = collectStepFiles(stepsDir);
  for (const file of files) {
    const before = size();
    try {
      await importer(pathToFileURL(file).href);
    } catch (e) {
      // ① 加载失败 fail-loud（带文件名 + 原因）。原因压成一行：转译器/Node 的报错常自带多行
      // （esbuild 的 "Transform failed…" 就是），诊断行留成多行会把 stderr 撕散、不便定位。分行认 CR、LF 与 CRLF（与 lib/error-text.mts
      // 一行化规则的分隔符相同）：只认 LF 时，单独的 CR 留在诊断行里，终端显示到它时光标回到行首，其后的说明覆盖这一行开头的文字。
      const why = String((e as Error).message ?? e).replace(/\s*[\r\n]\s*/g, " | ");
      throw new Error(`steps 文件加载失败 ${file}：${why}`);
    }
    if (size() === before) {
      // ② 零注册 fail-loud（双实例守卫，ADR 0037 决策 4）。
      throw new Error(
        `steps 文件 ${file} 一条确定性 step 都没注册——` +
          `请确认它 import 的是 "@gherkai/worker-midscene" 并在顶层调用了 deterministic(...)`,
      );
    }
  }
  if (files.length > 0) logFn(`worker: 已加载使用方 steps ${files.length} 个文件（${stepsDir}）`);
  return files;
}

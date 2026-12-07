// 测试进程去掉的宿主环境变量（testing/worker-exit.mts 的 WORKER_ENV）与生产代码读的环境变量逐项对应的护栏，以及预先载入的
// testing/isolate-host-env.mts 的用例。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 生产代码读的变量名不靠手列：用 TypeScript 编译器的类型检查扫 src/ 下全部非测试源文件（tsconfig.json 的编译范围），类型是
// NodeJS.ProcessEnv 的表达式上的取值都算读取点。这样的表达式有 process.env、标注成它或以它为缺省值的参数与变量、类型为它的属性
// （例如 DevicePartsEnv.processEnv），以及 options.env ?? process.env 这样求得它的表达式。计入的写法：
//   - 属性访问 env.X 与可选链 env?.X；
//   - 下标 env["X"] 与 env[K]：K 的类型是字符串字面量或它们的联合时取这些名字，例如从 lib/tunnel-warmup.mts 导入的
//     SESSION_WARMUP_URL_ENV；属性访问与下标作赋值的左边（env.X = …、env["X"] = …）或 delete 的操作数时是写，不算读，增量赋值
//     （??= 一类）算读；
//   - 对象解构 const { X, Y: y } = env，参数里的同样写法，属性名可以是字符串字面量或类型为字符串字面量的计算名；
//   - "X" in env，左边的类型是字符串字面量或它们的联合时同样取这些名字。
// 推不出名字的读法记进 unresolved，护栏要求它为空：下标与 in 的左边的类型不是字符串字面量（env[name]、name in env，name 是
// string）、解构的剩余元素（...rest）与计算名推不出字面量、展开整个环境（{ ...env }）、Object.keys / values / entries(env) 与
// for (k in env)。
// 只能靠读的：环境对象整个交给第三方库之后由库自己读的变量（Midscene SDK 读的 MIDSCENE_ 开头的变量，AWS SDK 读的 AWS_ 开头的变量与
// 共享配置文件，后者由 isolateHostAws 整体隔离）；类型放宽成别的（Record<string, string | undefined>、any）之后再取值；解构赋值
// （({ X } = env)，不是声明）；经计算出的名字从 globalThis 取 process。
//
// 生产代码读、而测试进程确有理由不去掉的变量（进程运行要用的 PATH、HOME、TMPDIR、NODE_OPTIONS 一类）按「名字、理由」登记在 KEPT，
// 不同时列在 WORKER_ENV（isolateHostEnv 按 WORKER_ENV 去掉变量，两处都有时 KEPT 的登记不起作用）；生产代码现在不读这一类，所以它是空的。
// 护栏的判定是 envGuardFailures：读到的名字与 WORKER_ENV 加 KEPT 不符、一个变量登记了不止一次、有推不出名字的读法，各给一句说明。
// 有推不出名字的读法时不比名字（那一处读的变量不在读到的名字里，「不再读的」因此未必准确），只给先改写法的那一句。
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import ts from "typescript";
import { processExit, WORKER_ENV, type WorkerExit } from "../../testing/worker-exit.mjs";

const PKG = path.resolve(import.meta.dirname, "..", "..");
const SRC = path.join(PKG, "src");

/** 生产代码读、测试进程不去掉的变量：名字与理由。 */
const KEPT: ReadonlyArray<readonly [name: string, reason: string]> = [];

/** 一次扫描的结果：读到的全部变量名（排序、去重），与推不出名字的读取点（`文件:行: 那处写法`，文件相对 src）。 */
interface EnvReads {
  names: string[];
  unresolved: string[];
}

/** 按 tsconfig.json 建的编译：src 下全部非测试源文件。 */
function projectProgram(): ts.Program {
  const parsed = ts.getParsedCommandLineOfConfigFile(path.join(PKG, "tsconfig.json"), {}, {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic: (d) => { throw new Error(ts.flattenDiagnosticMessageText(d.messageText, "\n")); },
  });
  if (parsed === undefined || parsed.errors.length > 0) throw new Error(`tsconfig.json 读不出：${JSON.stringify(parsed?.errors.map((d) => d.messageText))}`);
  return ts.createProgram(parsed.fileNames, parsed.options);
}

/** 类型（去掉 null 与 undefined 之后，联合里的任一项）是 @types/node 的 NodeJS.ProcessEnv。 */
function isProcessEnv(checker: ts.TypeChecker, node: ts.Node): boolean {
  const type = checker.getNonNullableType(checker.getTypeAtLocation(node));
  return (type.isUnion() ? type.types : [type]).some((t) => {
    const symbol = t.aliasSymbol ?? t.getSymbol();
    return symbol?.getName() === "ProcessEnv"
      && (symbol.declarations ?? []).some((d) => d.getSourceFile().fileName.includes("/node_modules/@types/node/"));
  });
}

/** 表达式的类型是字符串字面量或它们的联合时交回这些字面量，否则为 null。 */
function literalNames(checker: ts.TypeChecker, node: ts.Node): string[] | null {
  const type = checker.getTypeAtLocation(node);
  const parts = type.isUnion() ? type.types : [type];
  return parts.every((t) => t.isStringLiteral()) ? parts.map((t) => (t as ts.StringLiteralType).value) : null;
}

/** 解构里一项的属性名：标识符、字符串字面量，或类型为字符串字面量的计算名；推不出时为 null。 */
function bindingNames(checker: ts.TypeChecker, element: ts.BindingElement): string[] | null {
  const key = element.propertyName ?? element.name;
  if (ts.isIdentifier(key) || ts.isStringLiteralLike(key)) return [key.text];
  if (ts.isComputedPropertyName(key)) return literalNames(checker, key.expression);
  return null;
}

/** 这处访问是写：赋值（=）的左边，或 delete 的操作数。 */
function written(node: ts.Node): boolean {
  const parent = node.parent;
  return (ts.isBinaryExpression(parent) && parent.left === node && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken)
    || ts.isDeleteExpression(parent);
}

/** 扫 files（编译里的绝对路径）里的环境变量读取点，见模块头。 */
function envReads(program: ts.Program, files: readonly string[]): EnvReads {
  const checker = program.getTypeChecker();
  const names = new Set<string>();
  const unresolved: string[] = [];
  for (const file of files) {
    const sf = program.getSourceFile(file);
    if (sf === undefined) throw new Error(`编译里没有 ${file}`);
    const unknown = (node: ts.Node): void => {
      const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
      unresolved.push(`${path.relative(SRC, file).split(path.sep).join("/")}:${line}: ${node.getText(sf)}`);
    };
    const add = (found: string[] | null, node: ts.Node): void => {
      if (found === null) unknown(node); else for (const name of found) names.add(name);
    };
    const visit = (node: ts.Node): void => {
      if (ts.isPropertyAccessExpression(node) && isProcessEnv(checker, node.expression)) {
        if (!written(node)) names.add(node.name.text);
      } else if (ts.isElementAccessExpression(node) && isProcessEnv(checker, node.expression)) {
        if (!written(node)) add(literalNames(checker, node.argumentExpression), node);
      } else if (ts.isObjectBindingPattern(node) && isProcessEnv(checker, node)) {
        for (const element of node.elements) add(element.dotDotDotToken ? null : bindingNames(checker, element), element);
      } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.InKeyword && isProcessEnv(checker, node.right)) {
        add(literalNames(checker, node.left), node);
      } else if ((ts.isSpreadAssignment(node) || ts.isSpreadElement(node)) && isProcessEnv(checker, node.expression)) {
        unknown(node);
      } else if (ts.isForInStatement(node) && isProcessEnv(checker, node.expression)) {
        unknown(node.expression);
      } else if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)
        && ts.isIdentifier(node.expression.expression) && node.expression.expression.text === "Object"
        && ["keys", "values", "entries"].includes(node.expression.name.text)
        && node.arguments.length > 0 && isProcessEnv(checker, node.arguments[0])) {
        unknown(node);
      }
      ts.forEachChild(node, visit);
    };
    visit(sf);
  }
  return { names: [...names].sort(), unresolved };
}

// ---- 扫描本身的用例：每种写法一份构造的源码，放进同一个编译（每格在 src/__cells__/ 下自己的目录里），只扫这一格的文件 ----

const CELLS: Record<string, Record<string, string>> = {
  property: {
    "a.mts": [
      "export const region = process.env.AWS_REGION;",
      "export const id = process.env?.RUN_ID;",
      "process.env.WRITTEN_ONLY = \"x\";",
      "delete process.env.DELETED_ONLY;",
      "process.env.DEFAULTED ??= \"d\";",
    ].join("\n"),
  },
  element: {
    "names.mts": "export const IMPORTED_ENV = \"GHERKAI_IMPORTED\";\nexport type Either = \"EITHER_A\" | \"EITHER_B\";",
    "a.mts": [
      "import { IMPORTED_ENV, type Either } from \"./names.mjs\";",
      "const LOCAL_ENV = \"GHERKAI_LOCAL\";",
      "export const a = process.env[\"LITERAL_KEY\"];",
      "export const b = process.env[LOCAL_ENV];",
      "export const c = process.env[IMPORTED_ENV];",
      "export const d = (k: Either) => process.env[k];",
      "process.env[\"ELEMENT_WRITTEN\"] = \"x\";",
      "delete process.env[\"ELEMENT_DELETED\"];",
      "process.env[\"ELEMENT_DEFAULTED\"] ??= \"d\";",
    ].join("\n"),
  },
  destructuring: {
    "a.mts": [
      "const NAME = \"COMPUTED\";",
      "const { PLAIN, RENAMED: renamed, \"QUOTED\": quoted, [NAME]: computed } = process.env;",
      "export function f({ FROM_PARAM }: NodeJS.ProcessEnv = process.env) { return FROM_PARAM; }",
      "export const all = [PLAIN, renamed, quoted, computed];",
    ].join("\n"),
  },
  passed: {
    "a.mts": [
      "export interface PartsEnv { processEnv: NodeJS.ProcessEnv; other: Record<string, string | undefined> }",
      "export function fromParam(env: NodeJS.ProcessEnv = process.env) { return env.PARAM_DOT ?? env[\"PARAM_KEY\"]; }",
      "export function fromProperty(parts: PartsEnv) { return parts.processEnv.PROPERTY_DOT; }",
      "export function viaFallback(options: { env?: NodeJS.ProcessEnv }) { const e = options.env ?? process.env; return e.FALLBACK_DOT; }",
      "export const present = \"IN_CHECK\" in process.env;",
    ].join("\n"),
  },
  notEnv: {
    "a.mts": [
      "export function f(parts: { other: Record<string, string | undefined>; env: { X: string } }) {",
      "  return [parts.other.RECORD_DOT, parts.env.X, process.argv.length, process.execPath];",
      "}",
    ].join("\n"),
  },
  unresolved: {
    "a.mts": [
      "export const byName = (name: string) => process.env[name];",
      "const { KNOWN, ...rest } = process.env;",
      "export const copy = { ...process.env };",
      "export const keys = Object.keys(process.env);",
      "export const values = Object.values(process.env);",
      "export const entries = Object.entries(process.env);",
      "for (const k in process.env) void k;",
      "export const pick = (key: string) => { const { [key]: v } = process.env; return v; };",
      "export const has = (key: string) => key in process.env;",
      "export const used = [KNOWN, rest];",
    ].join("\n"),
  },
};

const CELLS_DIR = path.join(SRC, "__cells__");

let cellsProgramCache: ts.Program | undefined;

/** CELLS 的全部文件放进同一个编译：编译选项取自 tsconfig.json，文件只在内存里。 */
function cellsProgram(): ts.Program {
  if (cellsProgramCache !== undefined) return cellsProgramCache;
  const virtual = new Map<string, string>();
  for (const [cell, files] of Object.entries(CELLS)) {
    for (const [name, text] of Object.entries(files)) virtual.set(path.join(CELLS_DIR, cell, name), text);
  }
  const options = projectProgram().getCompilerOptions();
  const host = ts.createCompilerHost(options, true);
  const realGetSourceFile = host.getSourceFile.bind(host);
  const isVirtualDir = (dir: string): boolean => dir === CELLS_DIR || path.dirname(dir) === CELLS_DIR;
  host.getSourceFile = (name, language, ...rest) => {
    const text = virtual.get(name);
    return text === undefined ? realGetSourceFile(name, language, ...rest) : ts.createSourceFile(name, text, language, true);
  };
  host.fileExists = (name) => virtual.has(name) || ts.sys.fileExists(name);
  host.readFile = (name) => virtual.get(name) ?? ts.sys.readFile(name);
  host.directoryExists = (dir) => isVirtualDir(dir) || ts.sys.directoryExists(dir);
  cellsProgramCache = ts.createProgram([...virtual.keys()], options, host);
  return cellsProgramCache;
}

/** 只扫一格的文件。 */
function cellReads(cell: string): EnvReads {
  return envReads(cellsProgram(), Object.keys(CELLS[cell]).map((name) => path.join(CELLS_DIR, cell, name)));
}

test("扫描：process.env 上的属性访问与可选链算读，赋值的左边与 delete 的操作数不算，增量赋值算", () => {
  assert.deepStrictEqual(cellReads("property"), { names: ["AWS_REGION", "DEFAULTED", "RUN_ID"], unresolved: [] });
});

test("扫描：下标是字符串字面量、本文件或别的模块里的字符串常量、字面量的联合时取这些名字；下标上的赋值与 delete 不算读，增量赋值算", () => {
  assert.deepStrictEqual(cellReads("element"), {
    names: ["EITHER_A", "EITHER_B", "ELEMENT_DEFAULTED", "GHERKAI_IMPORTED", "GHERKAI_LOCAL", "LITERAL_KEY"], unresolved: [],
  });
});

test("扫描：变量声明与参数里的对象解构取各项的属性名，改名、带引号的属性名与类型为字符串字面量的计算名取原名", () => {
  assert.deepStrictEqual(cellReads("destructuring"), { names: ["COMPUTED", "FROM_PARAM", "PLAIN", "QUOTED", "RENAMED"], unresolved: [] });
});

test("扫描：以 process.env 为缺省值的参数、类型为 NodeJS.ProcessEnv 的属性、?? 求得的环境对象上的读取与 in 都算", () => {
  assert.deepStrictEqual(cellReads("passed"), {
    names: ["FALLBACK_DOT", "IN_CHECK", "PARAM_DOT", "PARAM_KEY", "PROPERTY_DOT"], unresolved: [],
  });
});

test("扫描：类型不是 NodeJS.ProcessEnv 的对象（Record、同名的 env 属性、process 的别的属性）上的取值不算", () => {
  assert.deepStrictEqual(cellReads("notEnv"), { names: [], unresolved: [] });
});

test("扫描：推不出名字的读法逐处记进 unresolved：string 类型的下标、解构的剩余元素与计算名、展开、Object.keys / values / entries、for…in 与 in", () => {
  assert.deepStrictEqual(cellReads("unresolved"), {
    names: ["KNOWN"],
    unresolved: [
      "__cells__/unresolved/a.mts:1: process.env[name]",
      "__cells__/unresolved/a.mts:2: ...rest",
      "__cells__/unresolved/a.mts:3: ...process.env",
      "__cells__/unresolved/a.mts:4: Object.keys(process.env)",
      "__cells__/unresolved/a.mts:5: Object.values(process.env)",
      "__cells__/unresolved/a.mts:6: Object.entries(process.env)",
      "__cells__/unresolved/a.mts:7: process.env",
      "__cells__/unresolved/a.mts:8: [key]: v",
      "__cells__/unresolved/a.mts:9: key in process.env",
    ],
  });
});

// ---- 护栏：生产代码读的变量恰是 WORKER_ENV 加上 KEPT ----

/** 护栏的判定：reads 是生产代码的扫描结果，listed 是 WORKER_ENV 与 KEPT 里的名字（两张表依次接起来）。交回每种不符的一句说明，
 *  都相符时为空，几种都有时依下面的先后：读到的名字与 listed 不符时一句（新读的与不再读的各列出），只在每一处读法都推得出名字时才比；
 *  同一个名字在 listed 里不止一次时一句（列出这些名字）；有推不出名字的读法时一句（逐处列出）。 */
function envGuardFailures(reads: EnvReads, listed: readonly string[]): string[] {
  const failures: string[] = [];
  if (reads.unresolved.length === 0) {
    const added = reads.names.filter((name) => !listed.includes(name));
    const dropped = [...new Set(listed)].filter((name) => !reads.names.includes(name)).sort();
    if (added.length > 0 || dropped.length > 0) {
      failures.push("生产代码读的变量变了：把新读的变量加进 testing/worker-exit.mts 的 WORKER_ENV（确有理由不去掉的登记进本文件的 KEPT），"
        + `不再读的删去。新读的：${JSON.stringify(added)}；不再读的：${JSON.stringify(dropped)}`);
    }
  }
  const repeated = [...new Set(listed.filter((name, i) => listed.indexOf(name) !== i))].sort();
  if (repeated.length > 0) {
    failures.push("有变量在 testing/worker-exit.mts 的 WORKER_ENV 与本文件的 KEPT 里登记了不止一次：每个变量只登记一处，测试进程去掉的只列在"
      + " WORKER_ENV，确有理由不去掉的只登记在 KEPT（两处都有时测试进程照样去掉它，KEPT 的登记不起作用）。登记了不止一次的："
      + JSON.stringify(repeated));
  }
  if (reads.unresolved.length > 0) {
    failures.push("生产代码里有推不出变量名的读法，护栏核不了它读的是哪些变量：改成本文件模块头列出的、推得出名字的写法，"
      + "读到的变量再加进 testing/worker-exit.mts 的 WORKER_ENV（确有理由不去掉的登记进本文件的 KEPT）；写法改好之前，护栏不比读到的"
      + "变量与清单。推不出名字的读法：\n" + reads.unresolved.join("\n"));
  }
  return failures;
}

// 护栏判定的几句说明里固定的部分（其后接上列出的名字或读法）
const NAMES_CHANGED = "生产代码读的变量变了：把新读的变量加进 testing/worker-exit.mts 的 WORKER_ENV（确有理由不去掉的登记进本文件的 KEPT），"
  + "不再读的删去。";
const REPEATED = "有变量在 testing/worker-exit.mts 的 WORKER_ENV 与本文件的 KEPT 里登记了不止一次：每个变量只登记一处，测试进程去掉的只列在"
  + " WORKER_ENV，确有理由不去掉的只登记在 KEPT（两处都有时测试进程照样去掉它，KEPT 的登记不起作用）。登记了不止一次的：";
const UNRESOLVED = "生产代码里有推不出变量名的读法，护栏核不了它读的是哪些变量：改成本文件模块头列出的、推得出名字的写法，"
  + "读到的变量再加进 testing/worker-exit.mts 的 WORKER_ENV（确有理由不去掉的登记进本文件的 KEPT）；写法改好之前，护栏不比读到的"
  + "变量与清单。推不出名字的读法：\n";

test("护栏的判定：读到的名字与清单是同一组名字、先后不同，没有说明", () => {
  assert.deepStrictEqual(envGuardFailures({ names: ["RUN_ID", "SCOPE_ID"], unresolved: [] }, ["SCOPE_ID", "RUN_ID"]), []);
});

test("护栏的判定：生产代码新读一个变量，给出把它加进 WORKER_ENV 的那一句，列出新读的变量", () => {
  assert.deepStrictEqual(envGuardFailures({ names: ["GHERKAI_NEW_SETTING", "RUN_ID"], unresolved: [] }, ["RUN_ID"]), [
    `${NAMES_CHANGED}新读的：["GHERKAI_NEW_SETTING"]；不再读的：[]`,
  ]);
});

test("护栏的判定：清单里有生产代码不再读的变量，给出同一句，列出不再读的变量", () => {
  assert.deepStrictEqual(envGuardFailures({ names: ["RUN_ID"], unresolved: [] }, ["SCOPE_ID", "RUN_ID", "EVENTS_FD"]), [
    `${NAMES_CHANGED}新读的：[]；不再读的：["EVENTS_FD","SCOPE_ID"]`,
  ]);
});

test("护栏的判定：生产代码写了推不出名字的读法，给出先改成推得出名字的写法的那一句，逐处列出", () => {
  assert.deepStrictEqual(envGuardFailures({
    names: ["RUN_ID"], unresolved: ["worker/zz-env.mts:1: process.env[name]", "worker/zz-env.mts:2: ...process.env"],
  }, ["RUN_ID"]), [
    `${UNRESOLVED}worker/zz-env.mts:1: process.env[name]\nworker/zz-env.mts:2: ...process.env`,
  ]);
});

test("护栏的判定：有推不出名字的读法时不比名字，清单里有、读到的名字里没有的不报作不再读的，新读的也不报，只给先改写法的那一句", () => {
  // 把具名的读法改成推不出名字的写法时，那个变量就从读到的名字里消失，清单里却还有它
  assert.deepStrictEqual(envGuardFailures({
    names: ["GHERKAI_NEW_SETTING", "RUN_ID"], unresolved: ["lib/parent-watchdog.mts:25: env[PARENT_PID_ENV]"],
  }, ["GHERKAI_PARENT_PID", "RUN_ID"]), [
    `${UNRESOLVED}lib/parent-watchdog.mts:25: env[PARENT_PID_ENV]`,
  ]);
});

test("护栏的判定：同一个变量在 WORKER_ENV 与 KEPT 里登记了不止一次，给出只登记一处的那一句，名字各列一次、排序", () => {
  // listed 是 WORKER_ENV（RUN_ID、SCOPE_ID、SCOPE_ID）接上 KEPT（RUN_ID、SCOPE_ID）：重复的名字依出现的先后是 SCOPE_ID 在前
  assert.deepStrictEqual(envGuardFailures({ names: ["RUN_ID", "SCOPE_ID"], unresolved: [] }, ["RUN_ID", "SCOPE_ID", "SCOPE_ID", "RUN_ID", "SCOPE_ID"]), [
    `${REPEATED}["RUN_ID","SCOPE_ID"]`,
  ]);
});

test("护栏的判定：读到的名字与清单不符、又有登记了不止一次的变量时，两句都给出，读的变量那一句在前", () => {
  assert.deepStrictEqual(envGuardFailures({ names: ["NEW_ONE", "RUN_ID"], unresolved: [] }, ["RUN_ID", "GONE", "RUN_ID"]), [
    `${NAMES_CHANGED}新读的：["NEW_ONE"]；不再读的：["GONE"]`,
    `${REPEATED}["RUN_ID"]`,
  ]);
});

test("护栏的判定：有登记了不止一次的变量、又有推不出名字的读法时，两句都给出，登记的那一句在前", () => {
  assert.deepStrictEqual(envGuardFailures({
    names: ["RUN_ID"], unresolved: ["worker/zz-env.mts:1: process.env[name]"],
  }, ["RUN_ID", "RUN_ID"]), [
    `${REPEATED}["RUN_ID"]`,
    `${UNRESOLVED}worker/zz-env.mts:1: process.env[name]`,
  ]);
});

test("生产代码读的环境变量恰是测试进程去掉的 WORKER_ENV 加上登记不去掉的 KEPT，每一处读取都推得出名字", () => {
  const program = projectProgram();
  const files = program.getRootFileNames().filter((f) => !f.endsWith(".test.mts"));
  // 说明作为断言的说明整句交出：只留在差异里时，超过一万个字符的部分被截掉，读法里的反斜杠也按字符串字面量转义
  const failures = envGuardFailures(envReads(program, files), [...WORKER_ENV, ...KEPT.map(([name]) => name)]);
  assert.deepStrictEqual(failures, [], failures.join("\n"));
});

// ---- 预先载入的模块 ----

const PRELOAD = "./testing/isolate-host-env.mts";

/** 在子进程里打印的环境：WORKER_ENV 里的、AWS_ 开头的与对照变量 KEEP，按名字排序。不打印整个环境：macOS 给每个进程加上
 *  __CF_USER_TEXT_ENCODING，它不受用例的输入控制。 */
const PRINT_ENV = [
  `const watched = ${JSON.stringify([...WORKER_ENV, "KEEP"])};`,
  "const names = Object.keys(process.env).filter((k) => watched.includes(k) || k.startsWith(\"AWS_\")).sort();",
  "process.stdout.write(JSON.stringify(Object.fromEntries(names.map((k) => [k, process.env[k]]))) + \"\\n\");",
].join(" ");

test("预先载入：以 --import 带上它（排在 tsx 之后）的进程里，宿主设的 WORKER_ENV 各项与 AWS_ 开头的变量在主模块执行之前都已去掉，共享配置文件指向空设备，别的变量照旧", async () => {
  const host = { ...Object.fromEntries(WORKER_ENV.map((name) => [name, "host"])), AWS_PROFILE: "host", AWS_CONFIG_FILE: "/host/config", KEEP: "1" };
  assert.deepStrictEqual(
    await processExit([process.execPath, "--import", "tsx", "--import", PRELOAD, "--input-type=module", "-e", PRINT_ENV], { cwd: PKG, env: host }),
    { code: 0, signal: null, stdout: "{\"AWS_CONFIG_FILE\":\"/dev/null\",\"AWS_SHARED_CREDENTIALS_FILE\":\"/dev/null\",\"KEEP\":\"1\"}\n", stderr: "" });
});

// 没有带上预先载入的模块时，testing/preload-check.mts 在载入时抛出的那一句
const NOT_PRELOADED = "测试进程没有预先载入 testing/isolate-host-env.mts，宿主为 worker 设的环境变量没有从测试进程里去掉，用例的结果会随执行测试的 "
  + `shell 而变。在 ${PKG} 下执行 npm test，或执行 node --import tsx --import ./testing/isolate-host-env.mts --test <测试文件>`;

test("预先载入：没有带上它时，导入 testing/worker-exit.mts 与 testing/preload-check.mts 都以同一句说明怎样执行的错误失败", async () => {
  const imported = async (module: string) => {
    const href = pathToFileURL(path.join(PKG, "testing", module)).href;
    const script = `try { await import(${JSON.stringify(href)}); process.stdout.write("loaded\\n"); }`
      + " catch (e) { process.stdout.write(JSON.stringify({ type: e.constructor.name, message: e.message }) + \"\\n\"); }";
    return await processExit([process.execPath, "--import", "tsx", "--input-type=module", "-e", script], { cwd: PKG, env: { RUN_ID: "host" } });
  };
  const refused = { code: 0, signal: null, stderr: "", stdout: JSON.stringify({ type: "Error", message: NOT_PRELOADED }) + "\n" };
  assert.deepStrictEqual({ workerExit: await imported("worker-exit.mts"), preloadCheck: await imported("preload-check.mts") },
    { workerExit: refused, preloadCheck: refused });
});

test("预先载入：不带它以 node --test 执行一个测试文件，这个文件在载入时以那一句失败，测试进程以 1 退出", async () => {
  // 最小的测试文件：导入 preload-check.mjs，另有一条什么都不做的用例。TAP 输出整份比，其中两类行按要素比：调用栈的各帧（以「#     at 」
  // 开头）去掉，帧里有 Node 内部模块的函数名与行号，随 Node 的版本而变；耗时（YAML 块与末尾计数里的 duration_ms）换成记号，每次执行
  // 都不同。Node 的版本号那一行照执行它的 process.version 写出。说明之前的三行是 Node 打印的抛出处：preload-check.mts 里 throw 所在的
  // 行号与那一行的源码，改了那个文件的写法时照实改这里
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gherkai-host-env-no-preload-"));
  try {
    const file = path.join(dir, "minimal.test.mts");
    fs.writeFileSync(file, `import ${JSON.stringify(pathToFileURL(path.join(PKG, "testing", "preload-check.mjs")).href)};\n`
      + "import { test } from \"node:test\";\ntest(\"一条\", () => {});\n");
    const comparable = (exit: WorkerExit): WorkerExit => ({
      ...exit,
      stdout: exit.stdout.split("\n").filter((line) => !line.startsWith("#     at "))
        .map((line) => line.replace(/^(  duration_ms: |# duration_ms )\d+(\.\d+)?$/, "$1<耗时>")).join("\n"),
    });
    assert.deepStrictEqual(
      comparable(await processExit([process.execPath, "--import", "tsx", "--test", "--test-reporter=tap", file], { cwd: PKG })), {
        code: 1, signal: null, stderr: "",
        stdout: [
          "TAP version 13",
          `# ${path.join(PKG, "testing", "preload-check.mts")}:13`,
          "#   throw new Error(",
          "#         ^",
          `# Error: ${NOT_PRELOADED}`,
          `# Node.js ${process.version}`,
          `# Subtest: ${file}`,
          `not ok 1 - ${file}`,
          "  ---",
          "  duration_ms: <耗时>",
          "  type: 'test'",
          `  location: '${file}:1:1'`,
          "  failureType: 'testCodeFailure'",
          "  exitCode: 1",
          "  signal: ~",
          "  error: 'test failed'",
          "  code: 'ERR_TEST_FAILURE'",
          "  ...",
          "1..1",
          "# tests 1",
          "# suites 0",
          "# pass 0",
          "# fail 1",
          "# cancelled 0",
          "# skipped 0",
          "# todo 0",
          "# duration_ms <耗时>",
          "",
        ].join("\n"),
      });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("预先载入：执行本文件的测试进程里没有 WORKER_ENV 的任何一项，AWS_ 开头的只有指向空设备的两个配置文件", () => {
  const aws = Object.fromEntries(Object.entries(process.env).filter(([name]) => name.startsWith("AWS_")).sort());
  assert.deepStrictEqual({ present: WORKER_ENV.filter((name) => process.env[name] !== undefined), aws },
    { present: [], aws: { AWS_CONFIG_FILE: "/dev/null", AWS_SHARED_CREDENTIALS_FILE: "/dev/null" } },
    "测试进程没有经预先载入的 testing/isolate-host-env.mts 隔离：执行 npm test，或在 node 的参数里带上 --import ./testing/isolate-host-env.mts");
});

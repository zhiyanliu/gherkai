// 查测试文件里与「用例的形态」不合的写法的护栏（Midscene 一侧；Python 一侧是 cli/tests/_case_forms.py 与 cli/tests/test_case_forms.py，
// 规则名尽量对应）。运行：npm test（只执行本文件的命令见 DEVELOPMENT.md「测试」节）。
//
// 用例的形态（docs/ai-eng/peer-review.md 第一节「代码关口」条）：从使用者所用的入口进入，出口整份与测试里写出的期望相比，异常比确切的
// 类与整句，读子进程的输出与被测代码写下的文件取字节、按 UTF-8 严格解码。各种出口的取法是 testing/worker-exit.mts 的共用辅助，见
// DEVELOPMENT.md 讲测试的一节。这里用 TypeScript 编译器的语法树扫 src/ 下全部 *.test.mts，查其中按语法就能判定的旧写法。规则的短名
// 稳定，登记的例外与「尚有旧写法」的登记表都引用它，一句说明在 RULES：
//
// - entry-spawn：调用 node:child_process 的 spawn、spawnSync、exec、execSync、execFile、execFileSync、fork 自己起进程。认得出的
//   取法：按名导入（含改名）、缺省导入与整体导入之后取成员、await import("node:child_process") 的解构与取成员，以及初值是这样一个
//   成员的变量。应经 processExit、midsceneWorkerExit。
// - read-text：readFileSync、fs.promises.readFile、node:fs/promises 的 readFile 与 node:fs 的 readFile 带 "utf-8" 或 "utf8" 编码（第二个
//   参数是这个字符串，或是带这个 encoding 的对象字面量），或读出的字节（直接，或经只赋值为这次读取的变量）再 toString()。应经
//   readText、decodeText。
// - json-parse：JSON.parse。应经 jsonValue、jsonLines。参数是 JSON.stringify(...) 的不报：那是深拷贝，读的不是被测代码给出的文字。
// - assert-loose：从 node:assert（或 assert）导入，而不是 node:assert/strict。
// - throws：assert.throws、assert.rejects 没有第二个参数，或第二个参数是正则（字面量，RegExp 的构造与调用）、类（类声明、类表达式与
//   内建的 Error 一族）、对象字面量、字符串（那只是失败时的说明），或是只赋值为其中一种的变量。应经 thrown、rejected 取抛出物的形态
//   整份比，或给校验函数。
// - exit-partial：assert.match、assert.doesNotMatch（不论比的是什么）；assert.ok、assert(...)、assert.equal、assert.strictEqual 的
//   被核一侧（第一个参数）里，对出口取一部分：在出口上调用 includes、startsWith、endsWith、indexOf、lastIndexOf、match、matchAll、
//   search、some、every、filter（PARTIAL_METHODS）或取 .length，或以出口为参数调用正则（字面量，RegExp 的构造与调用，只赋值为正则的
//   变量）的 test、exec。一条断言只报一次。应把出口整份与期望相比。
// - stderr-write：自己替换 process.stderr.write（赋值、mock.method(process.stderr, "write", …)、Object.defineProperty）。应经
//   captureStderr。
// - no-preload-check：测试文件在执行时既不载入 testing/worker-exit.mjs、也不载入 testing/preload-check.mjs，不带预先载入的模块单独
//   执行时就不报错、也不隔离宿主的环境。认得的载入：两个模块之一的副作用导入（import "…/testing/preload-check.mjs"），或
//   worker-exit.mjs 的导入里有一个按值导入（不是 import type、名字前不带 type）、且在值的位置用到的名字；只在类型里用到的导入在转译
//   时删去，那个模块不会执行。每个文件至多报一次，报在第一句。应导入 preload-check.mjs。
//
// 名字按作用域解析到它的声明（编译器的绑定，只看这一个文件，不做类型检查），一个变量的来源是它的每一处绑定：声明的初值、解构、
// for…of 的迭代对象、赋值；每一处都来自同一种来源时才算那种来源，参数、catch 的变量与没有初值的声明没有来源（let exit; 之后再
// exit = … 的变量因此不算出口）。从别的文件导入的名字只认下面列出的模块与共用辅助。
//
// 出口（exit-partial 的被核一侧）：共用辅助（EXIT_HELPERS，从 testing/worker-exit.mjs 按名导入，不论改成什么名字）的返回值；来源是
// 出口的变量；出口上的属性、下标与方法调用的结果（exit.stderr、lines[0]、text.split("\n")）、展开成数组、加号与模板拼接、任一分支
// 是出口的条件表达式、含出口的对象字面量；本文件里的函数，每一处返回值都是出口；替身记下的调用记录：名字在 RECORDED_NAMES 里或以
// Calls、Trace、Logs 结尾、以空数组字面量开始的变量。共用辅助交回的对象与本文件里交回记录的函数的返回值都是出口，所以它们上面的
// 字段（fakeAwsClient(t).sent、recorder().logs）也是。
//
// 仓库里的文件（read-text 与 json-parse 不报）：路径由 import.meta 推出：import.meta 本身；来源由它推出的变量；在它上面取属性、
// 下标与调方法；node:path 与 node:url 的路径函数、new URL、拼接与模板，任一部分由它推出即算；读文件的函数（fs 的读取、readText、
// JSON.parse）读的是由它推出的路径；本文件里的函数，每一处返回值都由它推出。
//
// 判定的边界：每条规则只报按语法就能确定的，拿不准的不报。只能靠读的写法：
// - 出口的来源：进程内被测函数的返回值（不经共用辅助取的出口）；出口经参数传进本文件的辅助函数，或先赋给对象的字段、数组的元素
//   之后再取；替身的记录不叫 RECORDED_NAMES 里的名字、不以空数组字面量开始，或所在的对象追不到来源（参数、字面量的夹具、从别的
//   模块导入的对象上的 .calls、.sent），node:test 的 mock 函数记下的 mock.calls 也在此列。
// - 取一部分：PARTIAL_METHODS、.length 与正则的 test、exec 之外的取法（find、at、slice、下标）；用 assert.deepStrictEqual 比对出口的
//   一部分（exit.stderr.split("\n")[0]、logs.filter(…)）或只比出口的一个字段；在条件里核出口（if (!exit.stderr.includes(x))
//   assert.fail()）。
// - 抛出物：assert.throws、assert.rejects 的第二个参数是导入的名字（按语法分不出是类还是校验函数，例如 S3ServiceException 与从别的
//   模块导入的错误类）或调用的结果（本文件里造出正则或对象的函数，例如 message("整句")、notXml()）。
// - 子进程与读法：子进程经别的模块（node:worker_threads、execa 一类）起，或起进程的函数经 promisify 一类包装之后再调用；JSON 经别的
//   函数解析；require 与 createRequire 取得的模块；路径只有一部分由 import.meta 推出（path.join(tmp, path.basename(FIXTURE))）时按
//   仓库里的文件算，读的若是被测代码写在临时目录里的文件也不报。
// - 载入：动态导入（await import(…)）与经别的模块转手的载入不算；名字用在值的位置按语法判断，出现在类型标注、类型参数与 typeof
//   类型查询这类类型节点之外即算。
//
// 例外分两种。结构性的例外按「文件、规则、理由」登记在 REGISTERED：写法本身是检查的输入（扫描源码的护栏），或换不成共用辅助
// （共用辅助自己的用例、起子进程只为取进程号）。登记以文件与规则为单位，这个文件里这条规则的命中都不报，不论个数与所在；每项登记都须
// 仍有命中，写法改掉之后删去那一项。其余的命中记在「尚有旧写法」的登记表 PENDING 里，按「文件、规则、个数、原因」：实际的命中数须与
// 它逐文件、逐规则相等，同一文件里新加的同类写法因此照样报出；个数只许降，清理掉之后照失败说明给出的实际个数改小，降到 0 的删去
// 那一行；表清空之后连同对它的核对一并删去。核对的判定是 againstPending：不符时的说明是固定的一句，后接全部命中（每处一行，按文件、
// 行与规则排序），多于、少于登记与表外的文件都是这一句；护栏把这句说明作为断言的说明整句交出。
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import ts from "typescript";
import "../../testing/preload-check.mjs";

const PKG = path.resolve(import.meta.dirname, "..", "..");
const SRC = path.join(PKG, "src");

const RULES = {
  "entry-spawn": "用 node:child_process 自己起进程，不经 processExit、midsceneWorkerExit",
  "read-text": "读文件时带 utf-8 编码或读出字节再 toString()，不经 readText、decodeText 按 UTF-8 严格解码",
  "json-parse": "用 JSON.parse 读 JSON，不经 jsonValue、jsonLines",
  "assert-loose": "从 node:assert 导入宽松的断言，不从 node:assert/strict 导入",
  "throws": "assert.throws、assert.rejects 不核抛出物，或只用正则、类、对象字面量核，不经 thrown、rejected 整份比、也不给校验函数",
  "exit-partial": "对出口只断言一部分：assert.match、doesNotMatch，或 ok、equal 的被核一侧在出口上取 includes、length 一类",
  "stderr-write": "自己替换 process.stderr.write，不经 captureStderr",
  "no-preload-check": "测试文件在执行时既不载入 testing/worker-exit.mjs、也不载入 testing/preload-check.mjs，不带预先载入的模块时不报错",
} as const;
type Rule = keyof typeof RULES;

/** 一处命中：文件（相对包目录）、行、所在的顶层 test(...) 的名字或顶层声明的名字（模块层为空串）、规则的短名、那一行（去掉首尾空白）。 */
interface Hit {
  file: string;
  line: number;
  scope: string;
  rule: Rule;
  text: string;
}

const CHILD_PROCESS_MODULES = new Set(["node:child_process", "child_process"]);
const SPAWNING = new Set(["spawn", "spawnSync", "exec", "execSync", "execFile", "execFileSync", "fork"]);
const FS_MODULES = new Set(["node:fs", "fs"]);
const FS_PROMISES_MODULES = new Set(["node:fs/promises", "fs/promises"]);
const ASSERT_MODULES = new Set(["node:assert", "assert", "node:assert/strict", "assert/strict"]);
const LOOSE_ASSERT_MODULES = new Set(["node:assert", "assert"]);
const PATH_MODULES = new Set(["node:path", "path", "node:url", "url"]);
const PATH_FUNCTIONS = new Set(["join", "resolve", "dirname", "basename", "relative", "normalize", "fileURLToPath", "pathToFileURL"]);
const HELPER_MODULE = /(^|\/)testing\/worker-exit\.m[jt]s$/;
const PRELOAD_CHECK_MODULE = /(^|\/)testing\/preload-check\.m[jt]s$/;
// 共用辅助里交回出口（或出口的读法）的函数
const EXIT_HELPERS = new Set([
  "midsceneWorkerExit", "processExit", "readText", "decodeText", "streamText", "jsonLines", "jsonValue", "captureStderr", "thrown",
  "rejected", "errorShape", "recordingAwsClient", "fakeAwsClient", "webdriverErrorOf",
]);
// 替身记下调用记录的常见名字（另认以 Calls、Trace、Logs 结尾的名字）
const RECORDED_NAMES = new Set(["calls", "trace", "logs", "logged", "seen", "requests", "emitted", "events", "sent", "hits"]);
const RECORDED_SUFFIX = /(Calls|Trace|Logs)$/;
// 在出口上调用即取它的一部分的方法；正则上以出口为参数调用的方法同样是取一部分
const PARTIAL_METHODS = new Set(["includes", "startsWith", "endsWith", "indexOf", "lastIndexOf", "match", "matchAll", "search", "some", "every", "filter"]);
const REGEX_METHODS = new Set(["test", "exec"]);
const ERROR_CLASSES = new Set(["Error", "TypeError", "RangeError", "SyntaxError", "ReferenceError", "EvalError", "URIError", "AggregateError"]);

/** 一个变量（按作用域解析到的那个声明）的一处绑定。value 的 init 是它取值的来源（变量与解构的初值、for…of 的迭代对象、赋值的右边），part 说明名字取的是
 *  init 的哪一部分：whole 是整个值（变量的初值与赋值），key 是对象解构第一层的那个属性，inner 是更深的一部分（嵌套与数组解构、for…of
 *  迭代出的一项）。导入记下模块与导入的名字（缺省导入为 default，整体导入为 *）。参数、catch 与 for…in 的名字、增量赋值与 import 等号
 *  导入记为 other：没有可追的来源。 */
type Binding =
  | { kind: "value"; init: ts.Expression | undefined; part: "whole" | "inner" | { key: string } }
  | { kind: "import"; module: string; imported: string }
  | { kind: "function"; node: ts.FunctionLikeDeclaration }
  | { kind: "class" }
  | { kind: "other" };

const whole = (b: Binding): b is { kind: "value"; init: ts.Expression; part: "whole" } =>
  b.kind === "value" && b.part === "whole" && b.init !== undefined;

function unwrap(e: ts.Expression): ts.Expression {
  for (;;) {
    if (ts.isParenthesizedExpression(e) || ts.isAsExpression(e) || ts.isNonNullExpression(e) || ts.isSatisfiesExpression(e)
      || ts.isTypeAssertionExpression(e) || ts.isAwaitExpression(e)) e = e.expression;
    else return e;
  }
}

function stringValue(e: ts.Expression | undefined): string | null {
  if (e === undefined) return null;
  const u = unwrap(e);
  return ts.isStringLiteral(u) || ts.isNoSubstitutionTemplateLiteral(u) ? u.text : null;
}

/** 只含这一个文件的编译：不带标准库、不解析导入，只为按作用域把名字解析到它的声明（编译器的绑定），不做类型检查。全局的名字
 *  （process、JSON、RegExp 一类）因此解析不到声明，导入的名字解析到导入它的那一句。 */
function bindOne(file: string, text: string): { sf: ts.SourceFile; checker: ts.TypeChecker } {
  const name = path.join(PKG, file);
  const sf = ts.createSourceFile(name, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  const host: ts.CompilerHost = {
    getSourceFile: (n) => (n === name ? sf : undefined),
    getDefaultLibFileName: () => "lib.d.ts",
    writeFile: () => undefined,
    getCurrentDirectory: () => PKG,
    getCanonicalFileName: (n) => n,
    useCaseSensitiveFileNames: () => true,
    getNewLine: () => "\n",
    fileExists: (n) => n === name,
    readFile: () => undefined,
  };
  const program = ts.createProgram([name], { noLib: true, noResolve: true, types: [], target: ts.ScriptTarget.Latest }, host);
  return { sf, checker: program.getTypeChecker() };
}

/** 一个文件的扫描：先收集全部绑定，再逐个节点按规则判定。 */
class FileScan {
  readonly sf: ts.SourceFile;
  readonly hits: Hit[] = [];
  private readonly checker: ts.TypeChecker;
  private readonly bindings = new Map<ts.Symbol, Binding[]>();
  private readonly memo = new Map<string, Map<ts.Node, boolean>>();

  constructor(readonly file: string, text: string) {
    ({ sf: this.sf, checker: this.checker } = bindOne(file, text));
    this.collect(this.sf);
    this.scan(this.sf);
  }

  // ---- 绑定 ----

  /** 名字所指的那个声明的符号；简写的对象属性（{ lines }）取它引用的变量。 */
  private symbolOf(id: ts.Identifier): ts.Symbol | undefined {
    if (ts.isShorthandPropertyAssignment(id.parent) && id.parent.name === id) return this.checker.getShorthandAssignmentValueSymbol(id.parent);
    return this.checker.getSymbolAtLocation(id);
  }

  private bind(id: ts.Identifier, binding: Binding): void {
    const symbol = this.symbolOf(id);
    if (symbol === undefined) return;
    const list = this.bindings.get(symbol);
    if (list) list.push(binding); else this.bindings.set(symbol, [binding]);
  }

  /** 绑定模式里的各个名字。top 为真时 name 是声明的整个绑定（不在别的模式里）。 */
  private bindPattern(name: ts.BindingName, init: ts.Expression | undefined, part: "whole" | "inner", top = true): void {
    if (ts.isIdentifier(name)) {
      this.bind(name, { kind: "value", init, part });
      return;
    }
    for (const element of name.elements) {
      if (ts.isOmittedExpression(element)) continue;
      const prop = element.propertyName ?? (ts.isIdentifier(element.name) ? element.name : undefined);
      const key = prop && (ts.isIdentifier(prop) || ts.isStringLiteralLike(prop)) ? prop.text : undefined;
      if (top && part === "whole" && ts.isObjectBindingPattern(name) && !element.dotDotDotToken && key !== undefined && ts.isIdentifier(element.name)) {
        this.bind(element.name, { kind: "value", init, part: { key } });
      } else {
        this.bindPattern(element.name, init, "inner", false);
      }
    }
  }

  private bindOpaque(name: ts.BindingName): void {
    if (ts.isIdentifier(name)) this.bind(name, { kind: "other" });
    else for (const element of name.elements) if (!ts.isOmittedExpression(element)) this.bindOpaque(element.name);
  }

  private collect(node: ts.Node): void {
    if (ts.isVariableDeclaration(node)) {
      const loop = ts.isVariableDeclarationList(node.parent) ? node.parent.parent : undefined;
      if (loop !== undefined && ts.isForOfStatement(loop)) this.bindPattern(node.name, loop.expression, "inner");
      else if ((loop !== undefined && ts.isForInStatement(loop)) || ts.isCatchClause(node.parent)) this.bindOpaque(node.name);
      else this.bindPattern(node.name, node.initializer, "whole");
    } else if (ts.isParameter(node)) {
      this.bindOpaque(node.name);
    } else if (ts.isFunctionDeclaration(node) && node.name) {
      this.bind(node.name, { kind: "function", node });
    } else if (ts.isClassDeclaration(node) && node.name) {
      this.bind(node.name, { kind: "class" });
    } else if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier) && node.importClause) {
      const module = node.moduleSpecifier.text;
      const clause = node.importClause;
      if (clause.name) this.bind(clause.name, { kind: "import", module, imported: "default" });
      const named = clause.namedBindings;
      if (named && ts.isNamespaceImport(named)) this.bind(named.name, { kind: "import", module, imported: "*" });
      if (named && ts.isNamedImports(named)) {
        for (const spec of named.elements) this.bind(spec.name, { kind: "import", module, imported: (spec.propertyName ?? spec.name).text });
      }
    } else if (ts.isImportEqualsDeclaration(node)) {
      this.bind(node.name, { kind: "other" });
    } else if (ts.isBinaryExpression(node) && ts.isIdentifier(node.left)
      && node.operatorToken.kind >= ts.SyntaxKind.FirstAssignment && node.operatorToken.kind <= ts.SyntaxKind.LastAssignment) {
      this.bind(node.left, node.operatorToken.kind === ts.SyntaxKind.EqualsToken ? { kind: "value", init: node.right, part: "whole" } : { kind: "other" });
    } else if ((ts.isFunctionExpression(node) || ts.isClassExpression(node)) && node.name) {
      this.bind(node.name, { kind: "other" });
    }
    ts.forEachChild(node, (child) => this.collect(child));
  }

  /** 名字所指的变量的全部绑定都满足 pred 时为真；解析不到声明（全局的名字）时为 false。 */
  private every(id: ts.Identifier, pred: (b: Binding) => boolean): boolean {
    const symbol = this.symbolOf(id);
    const list = symbol && this.bindings.get(symbol);
    return list !== undefined && list.every(pred);
  }

  private isGlobal(id: ts.Identifier): boolean {
    return this.symbolOf(id) === undefined;
  }

  /** 名字的全部绑定都是从 modules 之一导入的 imported（imported 为 null 时是缺省导入或整体导入）。 */
  private importedFrom(id: ts.Identifier, modules: ReadonlySet<string> | RegExp, imported: ReadonlySet<string> | null): boolean {
    return this.every(id, (b) => b.kind === "import"
      && (modules instanceof RegExp ? modules.test(b.module) : modules.has(b.module))
      && (imported === null ? b.imported === "default" || b.imported === "*" : imported.has(b.imported)));
  }

  /** 带记忆与防循环的判定：同一个节点与同一种问题只算一次，追到自己时为 false。 */
  private remember(kind: string, node: ts.Node, fn: () => boolean): boolean {
    let known = this.memo.get(kind);
    if (known === undefined) this.memo.set(kind, known = new Map());
    const cached = known.get(node);
    if (cached !== undefined) return cached;
    known.set(node, false);
    const result = fn();
    known.set(node, result);
    return result;
  }

  // ---- 模块对象与函数的认法 ----

  /** e 求值为 modules 之一的模块对象：缺省导入或整体导入的名字、import("…") 的结果、只赋值为这样一个对象的变量。 */
  private isModule(e: ts.Expression, modules: ReadonlySet<string>): boolean {
    const u = unwrap(e);
    if (ts.isCallExpression(u) && u.expression.kind === ts.SyntaxKind.ImportKeyword) {
      const spec = stringValue(u.arguments[0]);
      return spec !== null && modules.has(spec);
    }
    if (!ts.isIdentifier(u)) return false;
    return this.remember(`module:${[...modules].join()}`, u, () => this.importedFrom(u, modules, null)
      || this.every(u, (b) => whole(b) && this.isModule(b.init, modules)));
  }

  /** e 是 modules 之一导出的 names 之一：按名导入、模块对象上的成员、动态导入的解构，或只赋值为这样一个成员的变量。 */
  private isModuleFunction(e: ts.Expression, modules: ReadonlySet<string>, names: ReadonlySet<string>): boolean {
    const u = unwrap(e);
    if (ts.isPropertyAccessExpression(u)) return names.has(u.name.text) && this.isModule(u.expression, modules);
    if (!ts.isIdentifier(u)) return false;
    return this.remember(`fn:${[...modules].join()}:${[...names].join()}`, u, () => this.importedFrom(u, modules, names)
      || this.every(u, (b) => b.kind === "value" && b.init !== undefined && (typeof b.part === "object"
        ? names.has(b.part.key) && this.isModule(b.init, modules)
        : b.part === "whole" && this.isModuleFunction(b.init, modules, names))));
  }

  /** 调用的是读文件的函数：fs 的 readFileSync 与 readFile、fs.promises 与 node:fs/promises 的 readFile。 */
  private isFsRead(callee: ts.Expression): boolean {
    const u = unwrap(callee);
    if (this.isModuleFunction(u, FS_MODULES, new Set(["readFileSync", "readFile"]))) return true;
    if (this.isModuleFunction(u, FS_PROMISES_MODULES, new Set(["readFile"]))) return true;
    return ts.isPropertyAccessExpression(u) && u.name.text === "readFile" && ts.isPropertyAccessExpression(unwrap(u.expression))
      && (unwrap(u.expression) as ts.PropertyAccessExpression).name.text === "promises"
      && this.isModule((unwrap(u.expression) as ts.PropertyAccessExpression).expression, FS_MODULES);
  }

  private isHelper(callee: ts.Expression, names: ReadonlySet<string>): boolean {
    const u = unwrap(callee);
    return ts.isIdentifier(u) && this.importedFrom(u, HELPER_MODULE, names);
  }

  /** 全局的 JSON 上的方法。 */
  private isJson(callee: ts.Expression, method: string): boolean {
    const u = unwrap(callee);
    return ts.isPropertyAccessExpression(u) && u.name.text === method && ts.isIdentifier(u.expression)
      && u.expression.text === "JSON" && this.isGlobal(u.expression);
  }

  /** process.stderr（process 是全局的，或 globalThis.process）。 */
  private isProcessStderr(e: ts.Expression): boolean {
    const u = unwrap(e);
    if (!ts.isPropertyAccessExpression(u) || u.name.text !== "stderr") return false;
    const p = unwrap(u.expression);
    return (ts.isIdentifier(p) && p.text === "process" && this.isGlobal(p))
      || (ts.isPropertyAccessExpression(p) && p.name.text === "process" && ts.isIdentifier(p.expression) && p.expression.text === "globalThis");
  }

  /** assert 模块上的方法 method：assert.method（assert 是从断言模块缺省导入或整体导入的名字），或按名导入的 method。 */
  private isAssert(callee: ts.Expression, methods: ReadonlySet<string>): boolean {
    const u = unwrap(callee);
    if (ts.isPropertyAccessExpression(u)) {
      return methods.has(u.name.text) && ts.isIdentifier(u.expression) && this.importedFrom(u.expression, ASSERT_MODULES, null);
    }
    return ts.isIdentifier(u) && this.importedFrom(u, ASSERT_MODULES, methods);
  }

  /** 直接调用 assert(...)：从断言模块缺省导入的名字。 */
  private isAssertItself(callee: ts.Expression): boolean {
    const u = unwrap(callee);
    return ts.isIdentifier(u) && this.every(u, (b) => b.kind === "import" && ASSERT_MODULES.has(b.module) && b.imported === "default");
  }

  // ---- 来源 ----

  /** e 由 import.meta 推出（仓库里的文件或它的内容），见模块头。 */
  private fromRepo(e: ts.Expression): boolean {
    const u = unwrap(e);
    return this.remember("repo", u, () => {
      if (ts.isMetaProperty(u)) return true;
      if (ts.isIdentifier(u)) {
        return this.every(u, (b) => b.kind === "value" && b.init !== undefined && this.fromRepo(b.init));
      }
      if (ts.isPropertyAccessExpression(u) || ts.isElementAccessExpression(u)) return this.fromRepo(u.expression);
      if (ts.isTemplateExpression(u)) return u.templateSpans.some((s) => this.fromRepo(s.expression));
      if (ts.isBinaryExpression(u)) return this.fromRepo(u.left) || this.fromRepo(u.right);
      if (ts.isConditionalExpression(u)) return this.fromRepo(u.whenTrue) || this.fromRepo(u.whenFalse);
      if (ts.isNewExpression(u)) return ts.isIdentifier(u.expression) && u.expression.text === "URL" && (u.arguments ?? []).some((a) => this.fromRepo(a));
      if (ts.isCallExpression(u)) {
        const callee = unwrap(u.expression);
        if (ts.isPropertyAccessExpression(callee) && this.fromRepo(callee.expression)) return true;
        const pathFn = (ts.isPropertyAccessExpression(callee) && PATH_FUNCTIONS.has(callee.name.text) && this.isModule(callee.expression, PATH_MODULES))
          || (ts.isIdentifier(callee) && this.importedFrom(callee, PATH_MODULES, PATH_FUNCTIONS));
        if (pathFn) return u.arguments.some((a) => this.fromRepo(a));
        const reads = this.isFsRead(callee) || this.isHelper(callee, new Set(["readText"])) || this.isJson(callee, "parse");
        if (reads) return u.arguments.length > 0 && this.fromRepo(u.arguments[0]);
        if (ts.isIdentifier(callee)) return this.returns(callee, (r) => this.fromRepo(r));
      }
      return false;
    });
  }

  /** 名字是本文件里的函数（函数声明，或初值是箭头函数、函数表达式的变量），它的每一处返回值都满足 pred。 */
  private returns(id: ts.Identifier, pred: (returned: ts.Expression) => boolean): boolean {
    const fns: ts.FunctionLikeDeclaration[] = [];
    const ok = this.every(id, (b) => {
      if (b.kind === "function") { fns.push(b.node); return true; }
      if (whole(b)) {
        const init = unwrap(b.init);
        if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) { fns.push(init); return true; }
      }
      return false;
    });
    if (!ok || fns.length === 0) return false;
    return fns.every((fn) => {
      if (fn.body === undefined) return false;
      if (!ts.isBlock(fn.body)) return pred(fn.body);
      const returned: ts.Expression[] = [];
      const walk = (n: ts.Node): void => {
        if (ts.isReturnStatement(n)) { if (n.expression) returned.push(n.expression); return; }
        if (ts.isFunctionLike(n)) return;
        ts.forEachChild(n, walk);
      };
      ts.forEachChild(fn.body, walk);
      return returned.length > 0 && returned.every(pred);
    });
  }

  /** e 是出口或出口的一部分，见模块头。 */
  private fromExit(e: ts.Expression): boolean {
    const u = ts.isSpreadElement(e) ? unwrap(e.expression) : unwrap(e);
    return this.remember("exit", u, () => {
      if (ts.isIdentifier(u)) {
        const recorder = RECORDED_NAMES.has(u.text) || RECORDED_SUFFIX.test(u.text);
        return this.every(u, (b) => (recorder && whole(b) && ts.isArrayLiteralExpression(unwrap(b.init))
          && (unwrap(b.init) as ts.ArrayLiteralExpression).elements.length === 0)
          || (b.kind === "value" && b.init !== undefined && this.fromExit(b.init)));
      }
      if (ts.isPropertyAccessExpression(u)) return this.fromExit(u.expression);
      if (ts.isObjectLiteralExpression(u)) {
        return u.properties.some((p) => (ts.isPropertyAssignment(p) && this.fromExit(p.initializer))
          || (ts.isShorthandPropertyAssignment(p) && this.fromExit(p.name)) || (ts.isSpreadAssignment(p) && this.fromExit(p.expression)));
      }
      if (ts.isElementAccessExpression(u)) return this.fromExit(u.expression);
      if (ts.isArrayLiteralExpression(u)) return u.elements.some((x) => ts.isSpreadElement(x) && this.fromExit(x));
      if (ts.isTemplateExpression(u)) return u.templateSpans.some((s) => this.fromExit(s.expression));
      if (ts.isBinaryExpression(u)) return u.operatorToken.kind === ts.SyntaxKind.PlusToken && (this.fromExit(u.left) || this.fromExit(u.right));
      if (ts.isConditionalExpression(u)) return this.fromExit(u.whenTrue) || this.fromExit(u.whenFalse);
      if (ts.isCallExpression(u)) {
        const callee = unwrap(u.expression);
        if (this.isHelper(callee, EXIT_HELPERS)) return true;
        if (ts.isIdentifier(callee)) return this.returns(callee, (r) => this.fromExit(r));
        return ts.isPropertyAccessExpression(callee) && this.fromExit(callee.expression);
      }
      return false;
    });
  }

  // ---- 规则 ----

  private hit(node: ts.Node, rule: Rule): void {
    this.hits.push(hitAt(this.file, this.sf, node, rule));
  }

  /** 文字读法：第二个参数是 "utf-8" / "utf8"，或带这个 encoding 的对象字面量。 */
  private static textEncoding(arg: ts.Expression | undefined): boolean {
    const utf8 = (v: string | null) => v !== null && /^utf-?8$/i.test(v);
    if (arg === undefined) return false;
    const u = unwrap(arg);
    if (utf8(stringValue(u))) return true;
    return ts.isObjectLiteralExpression(u) && u.properties.some((p) => ts.isPropertyAssignment(p) && ts.isIdentifier(p.name)
      && p.name.text === "encoding" && utf8(stringValue(p.initializer)));
  }

  /** e 是一次读出字节的读取（没有给文字编码），或只赋值为这样一次读取的变量；读的不是仓库里的文件。 */
  private bytesRead(e: ts.Expression): boolean {
    const u = unwrap(e);
    if (ts.isCallExpression(u)) {
      return this.isFsRead(u.expression) && !FileScan.textEncoding(u.arguments[1]) && !(u.arguments.length > 0 && this.fromRepo(u.arguments[0]));
    }
    return ts.isIdentifier(u) && this.remember("bytes", u, () => this.every(u, (b) => whole(b) && this.bytesRead(b.init)));
  }

  /** 第二个参数核不出抛出物的形态：正则、类、对象字面量、字符串，或只赋值为其中一种的变量。 */
  private weakMatcher(arg: ts.Expression): boolean {
    const u = unwrap(arg);
    if (ts.isObjectLiteralExpression(u) || ts.isClassExpression(u)) return true;
    if (ts.isStringLiteral(u) || ts.isNoSubstitutionTemplateLiteral(u) || ts.isTemplateExpression(u)) return true;
    if (!ts.isIdentifier(u)) return this.isRegex(u);
    if (ERROR_CLASSES.has(u.text) && this.isGlobal(u)) return true;
    return this.remember("matcher", u, () => this.every(u, (b) => b.kind === "class" || (whole(b) && this.weakMatcher(b.init))));
  }

  /** e 求值为一个正则：正则字面量、全局的 RegExp 构造或调用的结果，或只赋值为其中一种的变量。 */
  private isRegex(e: ts.Expression): boolean {
    const u = unwrap(e);
    if (ts.isRegularExpressionLiteral(u)) return true;
    if (ts.isNewExpression(u) || ts.isCallExpression(u)) return ts.isIdentifier(u.expression) && u.expression.text === "RegExp" && this.isGlobal(u.expression);
    return ts.isIdentifier(u) && this.remember("regex", u, () => this.every(u, (b) => whole(b) && this.isRegex(b.init)));
  }

  /** 被核一侧里对出口取一部分的地方（找到一处即可）。 */
  private partial(e: ts.Node): boolean {
    let found = false;
    const walk = (n: ts.Node): void => {
      if (found) return;
      if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression) && PARTIAL_METHODS.has(n.expression.name.text)
        && this.fromExit(n.expression.expression)) { found = true; return; }
      if (ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression) && REGEX_METHODS.has(n.expression.name.text)
        && this.isRegex(n.expression.expression) && n.arguments.length > 0 && this.fromExit(n.arguments[0])) { found = true; return; }
      if (ts.isPropertyAccessExpression(n) && n.name.text === "length" && this.fromExit(n.expression)) { found = true; return; }
      ts.forEachChild(n, walk);
    };
    walk(e);
    return found;
  }

  private scan(node: ts.Node): void {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier) && LOOSE_ASSERT_MODULES.has(node.moduleSpecifier.text)
      && !node.importClause?.isTypeOnly) {
      this.hit(node, "assert-loose");
    } else if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)
      && LOOSE_ASSERT_MODULES.has(stringValue(node.moduleReference.expression) ?? "")) {
      this.hit(node, "assert-loose");
    } else if (ts.isCallExpression(node)) {
      this.scanCall(node);
    } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
      const left = unwrap(node.left);
      const writeKey = ts.isPropertyAccessExpression(left) ? left.name.text
        : ts.isElementAccessExpression(left) ? stringValue(left.argumentExpression) : null;
      if (writeKey === "write" && (ts.isPropertyAccessExpression(left) || ts.isElementAccessExpression(left)) && this.isProcessStderr(left.expression)) {
        this.hit(node, "stderr-write");
      }
    }
    ts.forEachChild(node, (child) => this.scan(child));
  }

  private scanCall(call: ts.CallExpression): void {
    const callee = unwrap(call.expression);
    const args = call.arguments;
    if (callee.kind === ts.SyntaxKind.ImportKeyword) {
      if (LOOSE_ASSERT_MODULES.has(stringValue(args[0]) ?? "")) this.hit(call, "assert-loose");
      return;
    }
    if (this.isModuleFunction(callee, CHILD_PROCESS_MODULES, SPAWNING)) {
      this.hit(call, "entry-spawn");
      return;
    }
    if (this.isFsRead(callee) && FileScan.textEncoding(args[1]) && !(args.length > 0 && this.fromRepo(args[0]))) {
      this.hit(call, "read-text");
      return;
    }
    if (ts.isPropertyAccessExpression(callee) && callee.name.text === "toString" && this.bytesRead(callee.expression)) {
      this.hit(call, "read-text");
      return;
    }
    if (this.isJson(callee, "parse")) {
      const arg = args[0];
      const cloned = arg !== undefined && ts.isCallExpression(unwrap(arg)) && this.isJson((unwrap(arg) as ts.CallExpression).expression, "stringify");
      if (arg === undefined || (!cloned && !this.fromRepo(arg))) this.hit(call, "json-parse");
      return;
    }
    if (this.isAssert(callee, new Set(["throws", "rejects"]))) {
      if (args.length < 2 || this.weakMatcher(args[1])) this.hit(call, "throws");
      return;
    }
    if (this.isAssert(callee, new Set(["match", "doesNotMatch"]))) {
      this.hit(call, "exit-partial");
      return;
    }
    if ((this.isAssert(callee, new Set(["ok", "equal", "strictEqual"])) || this.isAssertItself(callee)) && args.length > 0 && this.partial(args[0])) {
      this.hit(call, "exit-partial");
      return;
    }
    const stderrWrite = (target: ts.Expression | undefined, key: ts.Expression | undefined) =>
      target !== undefined && this.isProcessStderr(target) && stringValue(key) === "write";
    if (ts.isPropertyAccessExpression(callee) && callee.name.text === "method" && stderrWrite(args[0], args[1])) {
      this.hit(call, "stderr-write");
    } else if (ts.isPropertyAccessExpression(callee) && callee.name.text === "defineProperty" && ts.isIdentifier(callee.expression)
      && callee.expression.text === "Object" && stderrWrite(args[0], args[1])) {
      this.hit(call, "stderr-write");
    }
  }
}

/** 测试的名字：第一个参数是字符串或模板时取它的文字（模板保留插值的写法），否则取那个表达式的写法。 */
function testName(call: ts.CallExpression): string {
  const first = call.arguments[0];
  if (first === undefined) return "";
  if (ts.isStringLiteral(first) || ts.isNoSubstitutionTemplateLiteral(first)) return first.text;
  if (ts.isTemplateExpression(first)) return first.getText().slice(1, -1);
  return first.getText();
}

const TEST_FUNCTIONS = new Set(["test", "it", "describe", "suite"]);

/** 节点所在的最外层 test(...)（含 it、describe、suite 与它们的 .skip、.only、.todo）的名字；不在其中时取所在的顶层声明的名字
 *  （函数、类、变量），都不是时为空串。 */
function scopeOf(node: ts.Node): string {
  let outerTest: ts.CallExpression | undefined;
  let top: ts.Node = node;
  for (let n: ts.Node | undefined = node; n !== undefined && !ts.isSourceFile(n); n = n.parent) {
    if (ts.isCallExpression(n)) {
      const callee = n.expression;
      const base = ts.isPropertyAccessExpression(callee) && ["skip", "only", "todo"].includes(callee.name.text) ? callee.expression : callee;
      if (ts.isIdentifier(base) && TEST_FUNCTIONS.has(base.text)) outerTest = n;
    }
    top = n;
  }
  if (outerTest !== undefined) return testName(outerTest);
  if ((ts.isFunctionDeclaration(top) || ts.isClassDeclaration(top)) && top.name) return top.name.text;
  if (ts.isVariableStatement(top)) {
    const first = top.declarationList.declarations[0];
    if (first && ts.isIdentifier(first.name)) return first.name.text;
  }
  return "";
}

/** 节点所在那一行上的一处命中。 */
function hitAt(file: string, sf: ts.SourceFile, node: ts.Node, rule: Rule): Hit {
  const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line;
  const start = sf.getPositionOfLineAndCharacter(line, 0);
  const end = line + 1 < sf.getLineStarts().length ? sf.getPositionOfLineAndCharacter(line + 1, 0) : sf.text.length;
  return { file, line: line + 1, scope: scopeOf(node), rule, text: sf.text.slice(start, end).trim() };
}

/** 一个文件里逐个节点判定的各条规则的全部命中（未按登记过滤），按行排序。file 是相对包目录的路径。 */
function caseFormHits(file: string, text: string): Hit[] {
  return new FileScan(file, text).hits.sort((a, b) => a.line - b.line || a.rule.localeCompare(b.rule));
}

/** 这个文件在执行时载入核对预先载入的模块（见模块头 no-preload-check 条）：两个模块之一的副作用导入，或 worker-exit.mjs 的导入里
 *  有一个按值导入、在值的位置用到的名字。 */
function loadsPreloadCheck(sf: ts.SourceFile, checker: ts.TypeChecker): boolean {
  const imported = new Set<ts.Symbol>();
  for (const statement of sf.statements) {
    if (!ts.isImportDeclaration(statement) || !ts.isStringLiteral(statement.moduleSpecifier)) continue;
    const module = statement.moduleSpecifier.text;
    const clause = statement.importClause;
    if ((PRELOAD_CHECK_MODULE.test(module) || HELPER_MODULE.test(module)) && clause === undefined) return true;
    if (!HELPER_MODULE.test(module) || clause === undefined || clause.isTypeOnly) continue;
    const names: ts.Identifier[] = clause.name ? [clause.name] : [];
    const named = clause.namedBindings;
    if (named && ts.isNamespaceImport(named)) names.push(named.name);
    if (named && ts.isNamedImports(named)) names.push(...named.elements.filter((s) => !s.isTypeOnly).map((s) => s.name));
    for (const name of names) {
      const symbol = checker.getSymbolAtLocation(name);
      if (symbol !== undefined) imported.add(symbol);
    }
  }
  let used = false;
  const walk = (node: ts.Node): void => {
    if (used || ts.isImportDeclaration(node) || ts.isTypeNode(node)) return;
    if (ts.isIdentifier(node)) {
      const symbol = ts.isShorthandPropertyAssignment(node.parent) && node.parent.name === node
        ? checker.getShorthandAssignmentValueSymbol(node.parent) : checker.getSymbolAtLocation(node);
      used = symbol !== undefined && imported.has(symbol);
      return;
    }
    ts.forEachChild(node, walk);
  };
  if (imported.size > 0) walk(sf);
  return used;
}

/** 一个文件的 no-preload-check 命中：在执行时不载入核对预先载入的模块时报一处，在第一句（空文件报在第 1 行）；它说的是整个文件，
 *  所在为空串。 */
function preloadHits(file: string, text: string): Hit[] {
  const { sf, checker } = bindOne(file, text);
  return loadsPreloadCheck(sf, checker) ? [] : [{ ...hitAt(file, sf, sf.statements[0] ?? sf, "no-preload-check"), scope: "" }];
}

/** src 下全部 *.test.mts，路径相对包目录、以 / 分隔、排序。 */
function testFiles(): string[] {
  const out: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name.endsWith(".test.mts")) out.push(path.relative(PKG, full).split(path.sep).join("/"));
    }
  };
  walk(SRC);
  return out.sort();
}

/** 全部测试文件的命中。测试文件是用例的输入，读法不经共用辅助：要的是源码文本本身，坏字节交给语法树的解析报出。 */
function repoHits(): Hit[] {
  return testFiles().flatMap((file) => {
    const text = fs.readFileSync(path.join(PKG, file), "utf-8");
    return [...preloadHits(file, text), ...caseFormHits(file, text)];
  });
}

/** 一项登记的例外：这个文件里这条规则的命中都不报。 */
interface Registration {
  file: string;
  rule: Rule;
  reason: string;
}

const REGISTERED: readonly Registration[] = [
  { file: "src/device/read-points.test.mts", rule: "exit-partial",
    reason: "扫描源码的护栏：对源码文本的检索是检查本身，检索的是检查的输入，不是被测代码的出口" },
  { file: "src/device/surface.test.mts", rule: "read-text",
    reason: "接缝模块的静态加载闭包那条用例沿 import 逐个读源码文本（路径经参数传到读的地方，追溯不到 import.meta），是检查的输入，"
      + "不是被测代码写下的文件" },
  { file: "src/worker/no-device-deps.test.mts", rule: "exit-partial",
    reason: "依赖与加载闭包的护栏：用正则核 package.json 里依赖的版本写法，核记录钩子记下的模块解析里有这个模块自己（正向对照），"
      + "是检查本身，不是被测代码的出口" },
  { file: "src/worker/parent-watchdog.test.mts", rule: "entry-spawn",
    reason: "起一个立即退出的子进程只为取得一个已退出进程的进程号，用例不看它的输出" },
  { file: "src/worker/worker-exit.test.mts", rule: "entry-spawn",
    reason: "共用辅助自己的用例：替换 child_process.spawn 造出管道写入错误，替换之后转交给真实的 spawn" },
];

// 等生产代码的说明改了才能整句比的几处：现在的说明里有要改的措辞，钉成整句之后还要再改一遍，所以这几条暂时只核说明里的一段
const AWAITING_WORDING = "说明的整句等生产代码改过措辞之后再钉，在那之前这里只核其中一段";

/** 「尚有旧写法」的登记表的形态：每行是文件、规则、个数（登记的例外之外）与原因。 */
type PendingTable = ReadonlyArray<readonly [file: string, rule: Rule, count: number, reason: string]>;

/** 「尚有旧写法」的登记表。 */
const PENDING: PendingTable = [
  ["src/worker/agentcore-sigv4.test.mts", "exit-partial", 1, `推不出模型家族的那一句：${AWAITING_WORDING}`],
  ["src/worker/event-sink.test.mts", "throws", 2, `事件写进 DynamoDB 时缺 RUN_ID、SCOPE_ID 的那一句：${AWAITING_WORDING}`],
  ["src/worker/job-source.test.mts", "throws", 2, `JOB_S3_URI 不是 s3 地址与缺 key 段的两句：${AWAITING_WORDING}`],
  ["src/worker/run-scope.test.mts", "exit-partial", 2, `命中多条确定性模式时的那一句：${AWAITING_WORDING}`],
];

/** 去掉登记过的文件与规则上的命中（REGISTERED）。 */
function unregistered(hits: readonly Hit[]): Hit[] {
  return hits.filter((h) => !REGISTERED.some((r) => r.file === h.file && r.rule === h.rule));
}

/** 登记了、却已没有对应命中的例外：每项一句说明。hits 是全部命中（不去掉登记的）。 */
function staleRegistrations(hits: readonly Hit[]): string[] {
  return REGISTERED.filter((r) => !hits.some((h) => h.file === r.file && h.rule === r.rule))
    .map((r) => `${r.file} 的 ${r.rule} 登记为例外，却已没有这条规则的命中：从 REGISTERED 里删去这一项`);
}

/** 按文件与规则数命中，排序。 */
function summary(hits: readonly Hit[]): Array<[string, Rule, number]> {
  const counts = new Map<string, number>();
  for (const h of hits) counts.set(`${h.file}\t${h.rule}`, (counts.get(`${h.file}\t${h.rule}`) ?? 0) + 1);
  return [...counts].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)).map(([key, n]) => {
    const [file, rule] = key.split("\t");
    return [file, rule as Rule, n];
  });
}

const shown = (hits: readonly Hit[]): string => hits.map((h) => `${h.file}:${h.line}: ${h.rule} · ${h.scope} · ${h.text}`).join("\n");

/** 登记表的核对：hits 是去掉登记的例外之后的命中，按文件与规则的计数与 table 逐行相等时交回空列表，否则交回一句失败的说明：固定的
 *  一句，后接全部命中，每处一行、按文件、行与规则排序。 */
function againstPending(hits: readonly Hit[], table: PendingTable): string[] {
  if (isDeepStrictEqual(summary(hits), table.map(([file, rule, count]) => [file, rule, count]))) return [];
  const ordered = [...hits].sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1 : a.line - b.line || a.rule.localeCompare(b.rule)));
  return ["实际的命中与 PENDING 不符。清理掉的照实际个数改小，降到 0 的删去那一行；新出现的旧写法改用共用辅助，不加进表里。全部命中：\n"
    + shown(ordered)];
}

// ---- 各条规则的用例：每条至少一格「报出」、一格「放行」，期望是整份命中清单 ----

const hitsIn = (text: string): Hit[] => caseFormHits("src/worker/sample.test.mts", text);
const at = (line: number, scope: string, rule: Rule, text: string): Hit => ({ file: "src/worker/sample.test.mts", line, scope, rule, text });

test("entry-spawn 报出：七个起进程的函数；按名导入、改名、缺省导入与整体导入之后取成员、动态导入的解构与取成员、别名变量；带与不带 node: 的模块名", () => {
  assert.deepStrictEqual(hitsIn([
    "import { spawn, execFileSync as run } from \"node:child_process\";",
    "import { execSync } from \"child_process\";",
    "import * as cp from \"child_process\";",
    "import child from \"node:child_process\";",
    "test(\"起子进程\", async () => {",
    "  spawn(\"a\");",
    "  run(\"b\");",
    "  execSync(\"c\");",
    "  cp.fork(\"d\");",
    "  child.execFile(\"e\");",
    "  const { exec } = await import(\"node:child_process\");",
    "  exec(\"f\");",
    "  (await import(\"child_process\")).spawnSync(\"g\");",
    "  const real = cp.spawn;",
    "  real(\"h\");",
    "});",
  ].join("\n")), [
    at(6, "起子进程", "entry-spawn", "spawn(\"a\");"),
    at(7, "起子进程", "entry-spawn", "run(\"b\");"),
    at(8, "起子进程", "entry-spawn", "execSync(\"c\");"),
    at(9, "起子进程", "entry-spawn", "cp.fork(\"d\");"),
    at(10, "起子进程", "entry-spawn", "child.execFile(\"e\");"),
    at(12, "起子进程", "entry-spawn", "exec(\"f\");"),
    at(13, "起子进程", "entry-spawn", "(await import(\"child_process\")).spawnSync(\"g\");"),
    at(15, "起子进程", "entry-spawn", "real(\"h\");"),
  ]);
});

test("entry-spawn 放行：经 processExit 起进程、同名的本地函数、别的模块的 spawn 与只取进程号以外的成员", () => {
  assert.deepStrictEqual(hitsIn([
    "import { processExit } from \"../../testing/worker-exit.mjs\";",
    "import { spawn as other } from \"./fake-spawn.mjs\";",
    "import * as cp from \"node:child_process\";",
    "function exec(cmd: string) { return cmd; }",
    "test(\"不起子进程\", async () => {",
    "  await processExit([process.execPath, \"-e\", \"0\"]);",
    "  exec(\"x\");",
    "  other(\"y\");",
    "  const { ChildProcess } = cp;",
    "  void ChildProcess;",
    "});",
  ].join("\n")), []);
});

test("read-text 报出：fs 的 readFileSync 与 readFile、fs.promises 与 node:fs/promises 的 readFile 带编码（字符串与对象）读写下的文件，读出字节再 toString()；"
  + "路径由参数经拼接、模板、path 的函数、本文件的函数与不指向仓库的 URL 得出，本文件的函数只有一部分返回值由 import.meta 推出", () => {
  assert.deepStrictEqual(hitsIn([
    "import fs from \"node:fs\";",
    "import path from \"node:path\";",
    "import { readFile } from \"node:fs/promises\";",
    "import * as fsp from \"fs/promises\";",
    "import { readFileSync as read } from \"fs\";",
    "const under = (dir: string) => path.join(dir, \"out.json\");",
    "function either(dir: string, repo: boolean) {",
    "  if (repo) return path.join(import.meta.dirname, \"a.json\");",
    "  return path.join(dir, \"a.json\");",
    "}",
    "async function load(dir: string) {",
    "  const a = fs.readFileSync(dir + \"/events.jsonl\", \"utf-8\");",
    "  const b = await fs.promises.readFile(dir, { encoding: \"utf8\" });",
    "  const c = await readFile(dir, \"UTF-8\");",
    "  const d = await fsp.readFile(dir, \"utf-8\");",
    "  fs.readFile(dir, \"utf8\", () => undefined);",
    "  const e = read(dir).toString();",
    "  const bytes = fs.readFileSync(dir);",
    "  const f = fs.readFileSync(path.join(dir, \"out.json\"), \"utf-8\");",
    "  const g = fs.readFileSync(`${dir}/out.json`, \"utf-8\");",
    "  const h = fs.readFileSync(new URL(\"file:///tmp/x/out.json\"), \"utf-8\");",
    "  const i = fs.readFileSync(under(dir), \"utf-8\");",
    "  const j = fs.readFileSync(either(dir, false), \"utf-8\");",
    "  return [a, b, c, d, e, f, g, h, i, j, bytes.toString(\"utf-8\")];",
    "}",
  ].join("\n")), [
    at(12, "load", "read-text", "const a = fs.readFileSync(dir + \"/events.jsonl\", \"utf-8\");"),
    at(13, "load", "read-text", "const b = await fs.promises.readFile(dir, { encoding: \"utf8\" });"),
    at(14, "load", "read-text", "const c = await readFile(dir, \"UTF-8\");"),
    at(15, "load", "read-text", "const d = await fsp.readFile(dir, \"utf-8\");"),
    at(16, "load", "read-text", "fs.readFile(dir, \"utf8\", () => undefined);"),
    at(17, "load", "read-text", "const e = read(dir).toString();"),
    at(19, "load", "read-text", "const f = fs.readFileSync(path.join(dir, \"out.json\"), \"utf-8\");"),
    at(20, "load", "read-text", "const g = fs.readFileSync(`${dir}/out.json`, \"utf-8\");"),
    at(21, "load", "read-text", "const h = fs.readFileSync(new URL(\"file:///tmp/x/out.json\"), \"utf-8\");"),
    at(22, "load", "read-text", "const i = fs.readFileSync(under(dir), \"utf-8\");"),
    at(23, "load", "read-text", "const j = fs.readFileSync(either(dir, false), \"utf-8\");"),
    at(24, "load", "read-text", "return [a, b, c, d, e, f, g, h, i, j, bytes.toString(\"utf-8\")];"),
  ]);
});

test("read-text 放行：经 readText 与 decodeText 读；读仓库里的夹具、源码与配置（路径由 import.meta 经常量、path、new URL、本文件的函数推出）", () => {
  assert.deepStrictEqual(hitsIn([
    "import fs from \"node:fs\";",
    "import path from \"node:path\";",
    "import { fileURLToPath } from \"node:url\";",
    "import { decodeText, readText } from \"../../testing/worker-exit.mjs\";",
    "const HERE = path.dirname(fileURLToPath(import.meta.url));",
    "const FIXTURES = path.join(HERE, \"fixtures\");",
    "const fixture = (name: string): string => fs.readFileSync(path.join(FIXTURES, name), \"utf-8\");",
    "function source(rel: string) { return path.resolve(import.meta.dirname, \"..\", rel); }",
    "test(\"读法\", () => {",
    "  readText(\"/tmp/out.json\");",
    "  decodeText(fs.readFileSync(\"/tmp/out.json\"), \"x\");",
    "  fs.readFileSync(new URL(\"./fixtures/a.json\", import.meta.url), \"utf-8\");",
    "  fs.readFileSync(source(\"worker/run-scope.mts\"), \"utf8\").toString();",
    "  fixture(\"a.xml\");",
    "  fs.readFileSync(`${FIXTURES}/b.xml`).toString();",
    "});",
  ].join("\n")), []);
});

test("json-parse 报出：JSON.parse 读出口、写下的文件（路径由参数经 path 的函数、模板、本文件的函数与不指向仓库的 URL 得出）、字面量、经类型断言的调用与没有参数的调用", () => {
  assert.deepStrictEqual(hitsIn([
    "import fs from \"node:fs\";",
    "import path from \"node:path\";",
    "import { midsceneWorkerExit, readText } from \"../../testing/worker-exit.mjs\";",
    "const under = (dir: string) => path.join(dir, \"out.json\");",
    "function either(dir: string, repo: boolean) {",
    "  if (repo) return path.join(import.meta.dirname, \"a.json\");",
    "  return `${dir}/a.json`;",
    "}",
    "async function parse(dir: string) {",
    "  const exit = await midsceneWorkerExit([\"--capabilities\"]);",
    "  JSON.parse(exit.stdout);",
    "  JSON.parse(fs.readFileSync(\"/tmp/x/evidence.json\", \"utf-8\"), (_k, v) => v);",
    "  JSON.parse(readText(path.join(dir, \"a.json\")));",
    "  JSON.parse(readText(`${dir}/b.json`));",
    "  JSON.parse(readText(new URL(\"file:///tmp/x/c.json\")));",
    "  JSON.parse(readText(under(dir)));",
    "  JSON.parse(readText(either(dir, false)));",
    "  (JSON.parse as (t: string) => unknown)(\"{}\");",
    "  JSON.parse();",
    "}",
  ].join("\n")), [
    at(11, "parse", "json-parse", "JSON.parse(exit.stdout);"),
    at(12, "parse", "json-parse", "JSON.parse(fs.readFileSync(\"/tmp/x/evidence.json\", \"utf-8\"), (_k, v) => v);"),
    at(12, "parse", "read-text", "JSON.parse(fs.readFileSync(\"/tmp/x/evidence.json\", \"utf-8\"), (_k, v) => v);"),
    at(13, "parse", "json-parse", "JSON.parse(readText(path.join(dir, \"a.json\")));"),
    at(14, "parse", "json-parse", "JSON.parse(readText(`${dir}/b.json`));"),
    at(15, "parse", "json-parse", "JSON.parse(readText(new URL(\"file:///tmp/x/c.json\")));"),
    at(16, "parse", "json-parse", "JSON.parse(readText(under(dir)));"),
    at(17, "parse", "json-parse", "JSON.parse(readText(either(dir, false)));"),
    at(18, "parse", "json-parse", "(JSON.parse as (t: string) => unknown)(\"{}\");"),
    at(19, "parse", "json-parse", "JSON.parse();"),
  ]);
});

test("json-parse 放行：经 jsonValue、jsonLines 读；读仓库里的夹具（含经 for…of 取出的一项）；JSON.parse(JSON.stringify(…)) 的深拷贝；本地的 JSON", () => {
  assert.deepStrictEqual(hitsIn([
    "import fs from \"node:fs\";",
    "import path from \"node:path\";",
    "import { jsonLines, jsonValue } from \"../../testing/worker-exit.mjs\";",
    "const FIXTURE = path.resolve(import.meta.dirname, \"..\", \"fixtures\", \"cases.json\");",
    "const CASES = JSON.parse(fs.readFileSync(FIXTURE, \"utf8\")) as { cases: Array<{ line: string }> };",
    "test(\"读法\", () => {",
    "  jsonValue(\"{}\");",
    "  jsonLines(\"{}\\n\");",
    "  for (const c of CASES.cases) JSON.parse(c.line);",
    "  JSON.parse(JSON.stringify({ a: 1 }));",
    "  { const JSON = { parse: (t: string) => t }; JSON.parse(\"x\"); }",
    "});",
  ].join("\n")), []);
});

test("assert-loose 报出：从 node:assert 与 assert 的缺省导入、按名导入、import 等号导入与动态导入", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert\";",
    "import { deepEqual } from \"assert\";",
    "import loose = require(\"node:assert\");",
    "async function later() { return await import(\"assert\"); }",
  ].join("\n")), [
    at(1, "", "assert-loose", "import assert from \"node:assert\";"),
    at(2, "", "assert-loose", "import { deepEqual } from \"assert\";"),
    at(3, "", "assert-loose", "import loose = require(\"node:assert\");"),
    at(4, "later", "assert-loose", "async function later() { return await import(\"assert\"); }"),
  ]);
});

test("assert-loose 放行：从 node:assert/strict 与 assert/strict 导入", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import { deepStrictEqual } from \"assert/strict\";",
    "async function later() { return await import(\"node:assert/strict\"); }",
  ].join("\n")), []);
});

test("throws 报出：没有第二个参数、正则（字面量、RegExp 的构造与调用）、内建的类与本文件的类声明、类表达式、对象字面量、字符串与模板、只赋值为正则的变量", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import { rejects } from \"node:assert/strict\";",
    "class Failure extends Error {}",
    "const NOT_XML = /不是 XML/;",
    "test(\"抛出物\", async () => {",
    "  assert.throws(() => f());",
    "  assert.throws(() => f(), /说明/);",
    "  assert.throws(() => f(), TypeError);",
    "  assert.throws(() => f(), Failure);",
    "  assert.throws(() => f(), class extends Error {});",
    "  await assert.rejects(p(), { message: \"整句\" });",
    "  await rejects(p(), \"失败时的说明\");",
    "  await rejects(p(), `失败时的说明 ${n}`);",
    "  assert.throws(() => f(), new RegExp(\"说明\"));",
    "  assert.throws(() => f(), RegExp(\"说明\"));",
    "  assert.throws(() => f(), NOT_XML);",
    "});",
  ].join("\n")), [
    at(6, "抛出物", "throws", "assert.throws(() => f());"),
    at(7, "抛出物", "throws", "assert.throws(() => f(), /说明/);"),
    at(8, "抛出物", "throws", "assert.throws(() => f(), TypeError);"),
    at(9, "抛出物", "throws", "assert.throws(() => f(), Failure);"),
    at(10, "抛出物", "throws", "assert.throws(() => f(), class extends Error {});"),
    at(11, "抛出物", "throws", "await assert.rejects(p(), { message: \"整句\" });"),
    at(12, "抛出物", "throws", "await rejects(p(), \"失败时的说明\");"),
    at(13, "抛出物", "throws", "await rejects(p(), `失败时的说明 ${n}`);"),
    at(14, "抛出物", "throws", "assert.throws(() => f(), new RegExp(\"说明\"));"),
    at(15, "抛出物", "throws", "assert.throws(() => f(), RegExp(\"说明\"));"),
    at(16, "抛出物", "throws", "assert.throws(() => f(), NOT_XML);"),
  ]);
});

test("throws 放行：thrown、rejected 整份比；校验函数（直接写出、经变量、由辅助函数造出）；导入的名字与本地同名的 TypeError", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import { S3ServiceException } from \"@aws-sdk/client-s3\";",
    "import { plainError, rejected, thrown } from \"../../testing/worker-exit.mjs\";",
    "const isStale = (e: unknown) => e instanceof Error;",
    "const unclassified = (shape: unknown) => (e: unknown) => { assert.deepStrictEqual(e, shape); return true; };",
    "test(\"抛出物\", async () => {",
    "  assert.deepStrictEqual(thrown(() => f()), plainError(\"整句\"));",
    "  assert.deepStrictEqual(await rejected(p()), plainError(\"整句\"));",
    "  assert.throws(() => f(), (e) => e === stale);",
    "  assert.throws(() => f(), isStale);",
    "  await assert.rejects(p(), unclassified(plainError(\"整句\")));",
    "  await assert.rejects(p(), S3ServiceException);",
    "  { const TypeError = isStale; assert.throws(() => f(), TypeError); }",
    "});",
  ].join("\n")), []);
});

test("exit-partial 报出：match 与 doesNotMatch；ok、assert(...)、equal、strictEqual（按名导入与取成员）的被核一侧在出口上各用一种取法：" +
  "includes、startsWith、endsWith、indexOf、lastIndexOf、match、matchAll、search、some、every、filter、length，正则（字面量、构造、变量）的 test 与 exec", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import { strictEqual } from \"node:assert/strict\";",
    "import { midsceneWorkerExit } from \"../../testing/worker-exit.mjs\";",
    "const MARK = /x/;",
    "test(\"取法\", async () => {",
    "  const exit = await midsceneWorkerExit([]);",
    "  const lines = exit.stderr.split(\"\\n\");",
    "  assert.match(exit.stdout, /x/);",
    "  assert.doesNotMatch(\"文字\", /x/);",
    "  assert.ok(exit.stderr.includes(\"x\"));",
    "  assert(!exit.stderr.startsWith(\"x\"));",
    "  assert.equal(exit.stderr.endsWith(\"\\n\"), true);",
    "  strictEqual(exit.stderr.indexOf(\"x\"), 0);",
    "  assert.strictEqual(exit.stderr.lastIndexOf(\"x\"), 0);",
    "  assert.ok(exit.stderr.match(/x/));",
    "  assert.ok(exit.stderr.matchAll(/x/g));",
    "  assert.equal(exit.stderr.search(/x/), 0);",
    "  assert.ok(lines.some((l) => l === \"x\"));",
    "  assert.ok(lines.every(Boolean));",
    "  assert.ok(lines.filter((l) => l === \"x\"));",
    "  assert.equal(lines.length, 2);",
    "  assert.ok(/x/.test(exit.stderr));",
    "  assert.ok(new RegExp(\"x\").exec(exit.stdout));",
    "  assert.ok(MARK.test(exit.stdout));",
    "});",
  ].join("\n")), [
    at(8, "取法", "exit-partial", "assert.match(exit.stdout, /x/);"),
    at(9, "取法", "exit-partial", "assert.doesNotMatch(\"文字\", /x/);"),
    at(10, "取法", "exit-partial", "assert.ok(exit.stderr.includes(\"x\"));"),
    at(11, "取法", "exit-partial", "assert(!exit.stderr.startsWith(\"x\"));"),
    at(12, "取法", "exit-partial", "assert.equal(exit.stderr.endsWith(\"\\n\"), true);"),
    at(13, "取法", "exit-partial", "strictEqual(exit.stderr.indexOf(\"x\"), 0);"),
    at(14, "取法", "exit-partial", "assert.strictEqual(exit.stderr.lastIndexOf(\"x\"), 0);"),
    at(15, "取法", "exit-partial", "assert.ok(exit.stderr.match(/x/));"),
    at(16, "取法", "exit-partial", "assert.ok(exit.stderr.matchAll(/x/g));"),
    at(17, "取法", "exit-partial", "assert.equal(exit.stderr.search(/x/), 0);"),
    at(18, "取法", "exit-partial", "assert.ok(lines.some((l) => l === \"x\"));"),
    at(19, "取法", "exit-partial", "assert.ok(lines.every(Boolean));"),
    at(20, "取法", "exit-partial", "assert.ok(lines.filter((l) => l === \"x\"));"),
    at(21, "取法", "exit-partial", "assert.equal(lines.length, 2);"),
    at(22, "取法", "exit-partial", "assert.ok(/x/.test(exit.stderr));"),
    at(23, "取法", "exit-partial", "assert.ok(new RegExp(\"x\").exec(exit.stdout));"),
    at(24, "取法", "exit-partial", "assert.ok(MARK.test(exit.stdout));"),
  ]);
});

test("exit-partial 报出：出口的来源，即每个共用辅助（改名导入的也算）的返回值与它上面的字段，解构出的字段、切开的行与其中一项、展开、加号与模板拼接、"
  + "条件表达式、含出口的对象字面量，本文件里转交出口的函数", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import { midsceneWorkerExit as run, processExit, readText, decodeText, streamText, jsonLines, jsonValue, captureStderr, thrown, rejected,",
    "  errorShape, recordingAwsClient, fakeAwsClient, webdriverErrorOf } from \"../../testing/worker-exit.mjs\";",
    "async function runLines() { const exit = await run([]); return { exit, lines: exit.stdout.split(\"\\n\") }; }",
    "test(\"来源\", async (t) => {",
    "  const exit = await run([]);",
    "  const { stderr } = exit;",
    "  const lines = stderr.split(\"\\n\");",
    "  assert.ok(stderr.includes(\"x\"));",
    "  assert.ok(lines[0].startsWith(\"x\"));",
    "  assert.ok([...lines].length > 0);",
    "  assert.ok((exit.stdout + exit.stderr).includes(\"x\"));",
    "  assert.ok(`${exit.stdout}`.includes(\"x\"));",
    "  assert.ok((flag ? exit.stdout : \"\").includes(\"x\"));",
    "  assert.ok({ out: exit.stdout }.out.includes(\"x\"));",
    "  const { lines: got } = await runLines();",
    "  assert.ok(got.includes(\"x\"));",
    "  assert.ok((await processExit([\"x\"])).stdout.includes(\"x\"));",
    "  assert.ok(readText(\"/tmp/e\").endsWith(\"\\n\"));",
    "  assert.ok(decodeText(bytes, \"x\").includes(\"x\"));",
    "  assert.ok((await streamText(req, \"x\")).includes(\"x\"));",
    "  assert.ok(jsonLines(text).length > 0);",
    "  assert.ok((jsonValue(text) as string[]).length > 0);",
    "  assert.ok((await captureStderr(() => f())).length > 0);",
    "  assert.ok(thrown(() => f()).message.includes(\"x\"));",
    "  assert.ok((await rejected(p())).message.includes(\"x\"));",
    "  assert.ok(errorShape(e).message.includes(\"x\"));",
    "  const aws = fakeAwsClient(t);",
    "  assert.equal(aws.sent.length, 1);",
    "  assert.ok(recordingAwsClient().sent.length > 0);",
    "  assert.ok(webdriverErrorOf(e).message.includes(\"x\"));",
    "});",
  ].join("\n")), [
    at(9, "来源", "exit-partial", "assert.ok(stderr.includes(\"x\"));"),
    at(10, "来源", "exit-partial", "assert.ok(lines[0].startsWith(\"x\"));"),
    at(11, "来源", "exit-partial", "assert.ok([...lines].length > 0);"),
    at(12, "来源", "exit-partial", "assert.ok((exit.stdout + exit.stderr).includes(\"x\"));"),
    at(13, "来源", "exit-partial", "assert.ok(`${exit.stdout}`.includes(\"x\"));"),
    at(14, "来源", "exit-partial", "assert.ok((flag ? exit.stdout : \"\").includes(\"x\"));"),
    at(15, "来源", "exit-partial", "assert.ok({ out: exit.stdout }.out.includes(\"x\"));"),
    at(17, "来源", "exit-partial", "assert.ok(got.includes(\"x\"));"),
    at(18, "来源", "exit-partial", "assert.ok((await processExit([\"x\"])).stdout.includes(\"x\"));"),
    at(19, "来源", "exit-partial", "assert.ok(readText(\"/tmp/e\").endsWith(\"\\n\"));"),
    at(20, "来源", "exit-partial", "assert.ok(decodeText(bytes, \"x\").includes(\"x\"));"),
    at(21, "来源", "exit-partial", "assert.ok((await streamText(req, \"x\")).includes(\"x\"));"),
    at(22, "来源", "exit-partial", "assert.ok(jsonLines(text).length > 0);"),
    at(23, "来源", "exit-partial", "assert.ok((jsonValue(text) as string[]).length > 0);"),
    at(24, "来源", "exit-partial", "assert.ok((await captureStderr(() => f())).length > 0);"),
    at(25, "来源", "exit-partial", "assert.ok(thrown(() => f()).message.includes(\"x\"));"),
    at(26, "来源", "exit-partial", "assert.ok((await rejected(p())).message.includes(\"x\"));"),
    at(27, "来源", "exit-partial", "assert.ok(errorShape(e).message.includes(\"x\"));"),
    at(29, "来源", "exit-partial", "assert.equal(aws.sent.length, 1);"),
    at(30, "来源", "exit-partial", "assert.ok(recordingAwsClient().sent.length > 0);"),
    at(31, "来源", "exit-partial", "assert.ok(webdriverErrorOf(e).message.includes(\"x\"));"),
  ]);
});

test("exit-partial 报出：替身的记录，即以空数组开始、名字是各个记录名或以 Calls、Trace、Logs 结尾的变量，与本文件里交回这样一个记录的函数的返回值上的字段", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "function fakeClient() { const sent: unknown[] = []; return { sent, send: (c: unknown) => { sent.push(c); } }; }",
    "function recorder() { const logs: string[] = []; return { logs, log: (m: string) => { logs.push(m); } }; }",
    "test(\"记录\", () => {",
    "  const calls: unknown[] = [], trace: unknown[] = [], logs: unknown[] = [], logged: unknown[] = [], seen: unknown[] = [];",
    "  const requests: unknown[] = [], emitted: unknown[] = [], events: unknown[] = [], sent: unknown[] = [], hits: unknown[] = [];",
    "  const sendCalls: unknown[] = [], navTrace: unknown[] = [], workerLogs: unknown[] = [];",
    "  assert.equal(calls.length, 1);",
    "  assert.equal(trace.length, 1);",
    "  assert.equal(logs.length, 1);",
    "  assert.equal(logged.length, 1);",
    "  assert.equal(seen.length, 1);",
    "  assert.equal(requests.length, 1);",
    "  assert.equal(emitted.length, 1);",
    "  assert.equal(events.length, 1);",
    "  assert.equal(sent.length, 1);",
    "  assert.equal(hits.length, 1);",
    "  assert.equal(sendCalls.length, 1);",
    "  assert.equal(navTrace.length, 1);",
    "  assert.equal(workerLogs.length, 1);",
    "  const fake = fakeClient();",
    "  assert.equal(fake.sent.length, 1);",
    "  const { logs: lines } = recorder();",
    "  assert.ok(lines.includes(\"x\"));",
    "});",
  ].join("\n")), [
    at(8, "记录", "exit-partial", "assert.equal(calls.length, 1);"),
    at(9, "记录", "exit-partial", "assert.equal(trace.length, 1);"),
    at(10, "记录", "exit-partial", "assert.equal(logs.length, 1);"),
    at(11, "记录", "exit-partial", "assert.equal(logged.length, 1);"),
    at(12, "记录", "exit-partial", "assert.equal(seen.length, 1);"),
    at(13, "记录", "exit-partial", "assert.equal(requests.length, 1);"),
    at(14, "记录", "exit-partial", "assert.equal(emitted.length, 1);"),
    at(15, "记录", "exit-partial", "assert.equal(events.length, 1);"),
    at(16, "记录", "exit-partial", "assert.equal(sent.length, 1);"),
    at(17, "记录", "exit-partial", "assert.equal(hits.length, 1);"),
    at(18, "记录", "exit-partial", "assert.equal(sendCalls.length, 1);"),
    at(19, "记录", "exit-partial", "assert.equal(navTrace.length, 1);"),
    at(20, "记录", "exit-partial", "assert.equal(workerLogs.length, 1);"),
    at(22, "记录", "exit-partial", "assert.equal(fake.sent.length, 1);"),
    at(24, "记录", "exit-partial", "assert.ok(lines.includes(\"x\"));"),
  ]);
});

test("exit-partial 放行：出口整份比；期望一侧取一部分；被核的是用例自己的数据（字面量的夹具与其中的记录名字段、for…of 取出的一项、仓库里的夹具、"
  + "别的用例里同名的变量）、追不到来源的参数与导入的对象、不以空数组开始的记录名；正则核的不是出口", () => {
  assert.deepStrictEqual(hitsIn([
    "import assert from \"node:assert/strict\";",
    "import fs from \"node:fs\";",
    "import { midsceneWorkerExit } from \"../../testing/worker-exit.mjs\";",
    "import { shared } from \"./fakes.mjs\";",
    "const CASES = [{ name: \"a\", sent: [\"x\"] }];",
    "const JOB = { events: [1, 2], calls: [\"a\"] };",
    "const FIXTURE = JSON.parse(fs.readFileSync(new URL(\"./fixtures/a.json\", import.meta.url), \"utf-8\")) as { events: unknown[] };",
    "const calls = makeRecorder();",
    "function check(text: string, spec: { events: number[] }) { assert.ok(text.includes(\"x\") && spec.events.length > 0); }",
    "test(\"整份比\", async () => {",
    "  const exit = await midsceneWorkerExit([]);",
    "  assert.deepStrictEqual(exit, { code: 0, signal: null, stdout: \"\", stderr: \"\" });",
    "  assert.equal(2, exit.stdout.length);",
    "  assert.ok(calls.length > 0);",
    "  check(exit.stderr, JOB);",
    "  assert.ok(/a/.test(CASES[0].name));",
    "});",
    "test(\"用例自己的数据\", () => {",
    "  assert.ok(CASES.length > 0);",
    "  assert.equal(JOB.events.length, 2);",
    "  assert.ok(JOB.calls.includes(\"a\"));",
    "  assert.ok(FIXTURE.events.length > 0);",
    "  for (const c of CASES) assert.ok(c.sent.includes(\"x\"));",
    "  assert.ok(shared.calls.length > 0);",
    "});",
    "test(\"同名的夹具\", () => {",
    "  const exit = CASES[0];",
    "  const calls = [\"夹具里的一项\"];",
    "  assert.ok(exit.name.includes(\"a\") && calls.length === 1);",
    "});",
  ].join("\n")), []);
});

test("stderr-write 报出：赋值替换（含下标与 globalThis.process）、mock.method 与 Object.defineProperty", () => {
  assert.deepStrictEqual(hitsIn([
    "test(\"标准错误\", (t) => {",
    "  const original = process.stderr.write;",
    "  process.stderr.write = (() => true) as typeof original;",
    "  globalThis.process.stderr[\"write\"] = original;",
    "  t.mock.method(process.stderr, \"write\", () => true);",
    "  Object.defineProperty(process.stderr, \"write\", { value: original });",
    "});",
  ].join("\n")), [
    at(3, "标准错误", "stderr-write", "process.stderr.write = (() => true) as typeof original;"),
    at(4, "标准错误", "stderr-write", "globalThis.process.stderr[\"write\"] = original;"),
    at(5, "标准错误", "stderr-write", "t.mock.method(process.stderr, \"write\", () => true);"),
    at(6, "标准错误", "stderr-write", "Object.defineProperty(process.stderr, \"write\", { value: original });"),
  ]);
});

test("stderr-write 放行：经 captureStderr 取；写标准错误、替换标准输出与别的对象的 write、本地名为 process 的对象", () => {
  assert.deepStrictEqual(hitsIn([
    "import { captureStderr } from \"../../testing/worker-exit.mjs\";",
    "test(\"标准错误\", async (t) => {",
    "  await captureStderr(() => process.stderr.write(\"x\"));",
    "  process.stdout.write = process.stdout.write;",
    "  t.mock.method(sink, \"write\", () => true);",
    "  { const process = { stderr: { write: () => true } }; process.stderr.write = () => false; }",
    "});",
  ].join("\n")), []);
});

const preloadIn = (text: string): Hit[] => preloadHits("src/worker/sample.test.mts", text);

test("no-preload-check 报出：没有导入那两个模块；worker-exit.mjs 只有 import type、名字都带 type、导入的名字没有用到或只在类型标注、"
  + "类型参数与 typeof 类型查询里出现；按名导入 preload-check.mjs；动态导入；空文件。报在第一句、所在为空串，每个文件一处", () => {
  const cases = {
    none: ["// 文件头", "import { test } from \"node:test\";", "test(\"一条\", () => {});"],
    typeOnly: ["import type { WorkerExit } from \"../../testing/worker-exit.mjs\";", "let exit: WorkerExit;"],
    typeNames: ["import { type WorkerExit, type ThrownShape } from \"../../testing/worker-exit.mjs\";", "let exit: WorkerExit;"],
    unused: ["import { thrown } from \"../../testing/worker-exit.mjs\";", "test(\"一条\", () => {});"],
    typesOnlyUse: [
      "import { thrown, workerEnv, jsonLines } from \"../../testing/worker-exit.mjs\";",
      "let shape: ReturnType<typeof thrown>;",
      "const env = new Map<string, typeof workerEnv>();",
      "function read(f: typeof jsonLines): void { void f; }",
    ],
    namedCheck: ["import {} from \"../../testing/preload-check.mjs\";"],
    dynamic: ["test(\"一条\", async () => { await import(\"../../testing/preload-check.mjs\"); await import(\"../../testing/worker-exit.mjs\"); });"],
    empty: [],
  };
  assert.deepStrictEqual(Object.fromEntries(Object.entries(cases).map(([name, lines]) => [name, preloadIn(lines.join("\n"))])), {
    none: [at(2, "", "no-preload-check", "import { test } from \"node:test\";")],
    typeOnly: [at(1, "", "no-preload-check", "import type { WorkerExit } from \"../../testing/worker-exit.mjs\";")],
    typeNames: [at(1, "", "no-preload-check", "import { type WorkerExit, type ThrownShape } from \"../../testing/worker-exit.mjs\";")],
    unused: [at(1, "", "no-preload-check", "import { thrown } from \"../../testing/worker-exit.mjs\";")],
    typesOnlyUse: [at(1, "", "no-preload-check", "import { thrown, workerEnv, jsonLines } from \"../../testing/worker-exit.mjs\";")],
    namedCheck: [at(1, "", "no-preload-check", "import {} from \"../../testing/preload-check.mjs\";")],
    dynamic: [at(1, "", "no-preload-check",
      "test(\"一条\", async () => { await import(\"../../testing/preload-check.mjs\"); await import(\"../../testing/worker-exit.mjs\"); });")],
    empty: [at(1, "", "no-preload-check", "")],
  });
});

test("no-preload-check 放行：preload-check.mjs 的副作用导入（.mjs 与 .mts、在任一句）与 worker-exit.mjs 的副作用导入；worker-exit.mjs "
  + "按值导入、在值的位置用到：调用、改名、整体导入取成员、简写属性、作为实参、与 type 名字同在一句", () => {
  const cases = {
    sideEffect: ["import { test } from \"node:test\";", "import \"../../testing/preload-check.mjs\";"],
    sideEffectMts: ["import \"../../testing/preload-check.mts\";"],
    helperSideEffect: ["import \"../../testing/worker-exit.mjs\";"],
    called: ["import { thrown } from \"../../testing/worker-exit.mjs\";", "test(\"一条\", () => { thrown(() => f()); });"],
    renamed: ["import { workerEnv as env } from \"../../testing/worker-exit.mjs\";", "const e = env();"],
    namespace: ["import * as helpers from \"../../testing/worker-exit.mjs\";", "void helpers.workerEnv;"],
    shorthand: ["import { workerEnv } from \"../../testing/worker-exit.mjs\";", "const deps = { workerEnv };"],
    argument: ["import { jsonLines } from \"../../testing/worker-exit.mjs\";", "[\"\"].map(jsonLines);"],
    mixed: ["import { type WorkerExit, readText } from \"../../testing/worker-exit.mjs\";", "let exit: WorkerExit;", "readText(\"/tmp/x\");"],
  };
  assert.deepStrictEqual(Object.fromEntries(Object.entries(cases).map(([name, lines]) => [name, preloadIn(lines.join("\n"))])),
    Object.fromEntries(Object.keys(cases).map((name) => [name, []])));
});

test("所在：取最外层的 test、it、describe、suite 与它们的 .skip、.only、.todo（模板名保留插值的写法，不是字符串的名字取它的写法），"
  + "不在其中时取顶层的函数、类与变量，模块层为空串", () => {
  assert.deepStrictEqual(hitsIn([
    "describe(\"一组\", () => { test(\"里面\", () => { JSON.parse(\"1\"); }); });",
    "for (const n of [1]) test.skip(`第 ${n} 条`, () => { JSON.parse(\"2\"); });",
    "it.todo(\"待写\", () => { JSON.parse(\"3\"); });",
    "suite(\"另一组\", () => { it(\"里面\", () => { JSON.parse(\"4\"); }); });",
    "test.only(\"只这一条\", () => { JSON.parse(\"5\"); });",
    "test(CASE.name, () => { JSON.parse(\"6\"); });",
    "function helper() { return JSON.parse(\"7\"); }",
    "class Rig { read() { return JSON.parse(\"8\"); } }",
    "const parsed = JSON.parse(\"9\");",
    "JSON.parse(\"10\");",
  ].join("\n")), [
    at(1, "一组", "json-parse", "describe(\"一组\", () => { test(\"里面\", () => { JSON.parse(\"1\"); }); });"),
    at(2, "第 ${n} 条", "json-parse", "for (const n of [1]) test.skip(`第 ${n} 条`, () => { JSON.parse(\"2\"); });"),
    at(3, "待写", "json-parse", "it.todo(\"待写\", () => { JSON.parse(\"3\"); });"),
    at(4, "另一组", "json-parse", "suite(\"另一组\", () => { it(\"里面\", () => { JSON.parse(\"4\"); }); });"),
    at(5, "只这一条", "json-parse", "test.only(\"只这一条\", () => { JSON.parse(\"5\"); });"),
    at(6, "CASE.name", "json-parse", "test(CASE.name, () => { JSON.parse(\"6\"); });"),
    at(7, "helper", "json-parse", "function helper() { return JSON.parse(\"7\"); }"),
    at(8, "Rig", "json-parse", "class Rig { read() { return JSON.parse(\"8\"); } }"),
    at(9, "parsed", "json-parse", "const parsed = JSON.parse(\"9\");"),
    at(10, "", "json-parse", "JSON.parse(\"10\");"),
  ]);
});

// ---- 登记与登记表的用例 ----

const hitOf = (file: string, line: number, rule: Rule): Hit => ({ file, line, scope: "", rule, text: "" });

test("登记的例外：登记过的文件与规则上的命中不报；同一文件里别的规则、别的文件里同一条规则照报", () => {
  assert.deepStrictEqual(unregistered([
    hitOf("src/worker/parent-watchdog.test.mts", 89, "entry-spawn"),
    hitOf("src/worker/parent-watchdog.test.mts", 90, "json-parse"),
    hitOf("src/worker/argument.test.mts", 3, "entry-spawn"),
  ]), [
    hitOf("src/worker/parent-watchdog.test.mts", 90, "json-parse"),
    hitOf("src/worker/argument.test.mts", 3, "entry-spawn"),
  ]);
});

test("登记的例外：没有这条规则的命中的登记逐项给出一句说明；登记的文件里别的规则的命中不算", () => {
  const present = REGISTERED.filter((r) => r.file !== "src/worker/parent-watchdog.test.mts").map((r) => hitOf(r.file, 1, r.rule));
  assert.deepStrictEqual(staleRegistrations([...present, hitOf("src/worker/parent-watchdog.test.mts", 1, "json-parse")]), [
    "src/worker/parent-watchdog.test.mts 的 entry-spawn 登记为例外，却已没有这条规则的命中：从 REGISTERED 里删去这一项",
  ]);
});

test("登记表的计数：按文件与规则数命中，先按文件、再按规则排序", () => {
  assert.deepStrictEqual(summary([
    hitOf("src/worker/b.test.mts", 1, "throws"),
    hitOf("src/device/a.test.mts", 2, "throws"),
    hitOf("src/worker/b.test.mts", 3, "json-parse"),
    hitOf("src/worker/b.test.mts", 4, "throws"),
  ]), [["src/device/a.test.mts", "throws", 1], ["src/worker/b.test.mts", "json-parse", 1], ["src/worker/b.test.mts", "throws", 2]]);
});

// 登记表核对的几格共用的命中：同一个文件里乱序给出的两处，带所在与那一行
const RUN_SCOPE_HITS: Hit[] = [
  { file: "src/worker/run-scope.test.mts", line: 40, scope: "多条模式", rule: "exit-partial", text: "assert.match(ev.message, /确定性模式/);" },
  { file: "src/worker/run-scope.test.mts", line: 12, scope: "多条模式", rule: "exit-partial", text: "assert.match(exit.stderr, /模式/);" },
];
const MISMATCH = "实际的命中与 PENDING 不符。清理掉的照实际个数改小，降到 0 的删去那一行；新出现的旧写法改用共用辅助，不加进表里。全部命中：\n";

test("登记表的核对：计数与表逐行相等时没有失败的说明", () => {
  assert.deepStrictEqual(againstPending(RUN_SCOPE_HITS, [["src/worker/run-scope.test.mts", "exit-partial", 2, "原因"]]), []);
});

test("登记表的核对：表外的文件有命中时，说明是固定的一句后接全部命中，每处一行、按文件、行与规则排序", () => {
  // 排在前面的文件有比后一个文件更靠后的行，同一文件里规则的先后与行的先后相反，同一行的两处又以规则的逆序给出：只按行、先按规则
  // 再按行、同一行不按规则排，结果都与期望不同
  const hits: Hit[] = [
    ...RUN_SCOPE_HITS,
    { file: "src/device/a.test.mts", line: 60, scope: "读文件", rule: "exit-partial", text: "assert.match(exit.stdout, /读完/);" },
    { file: "src/device/a.test.mts", line: 50, scope: "读文件", rule: "throws", text: "assert.throws(() => JSON.parse(text));" },
    { file: "src/device/a.test.mts", line: 1, scope: "", rule: "no-preload-check", text: "import { test } from \"node:test\";" },
    { file: "src/device/a.test.mts", line: 50, scope: "读文件", rule: "json-parse", text: "assert.throws(() => JSON.parse(text));" },
  ];
  assert.deepStrictEqual(againstPending(hits, [["src/worker/run-scope.test.mts", "exit-partial", 2, "原因"]]), [MISMATCH
    + "src/device/a.test.mts:1: no-preload-check ·  · import { test } from \"node:test\";\n"
    + "src/device/a.test.mts:50: json-parse · 读文件 · assert.throws(() => JSON.parse(text));\n"
    + "src/device/a.test.mts:50: throws · 读文件 · assert.throws(() => JSON.parse(text));\n"
    + "src/device/a.test.mts:60: exit-partial · 读文件 · assert.match(exit.stdout, /读完/);\n"
    + "src/worker/run-scope.test.mts:12: exit-partial · 多条模式 · assert.match(exit.stderr, /模式/);\n"
    + "src/worker/run-scope.test.mts:40: exit-partial · 多条模式 · assert.match(ev.message, /确定性模式/);"]);
});

test("登记表的核对：表里的个数比实际多一处时失败，说明是同一句后接全部命中", () => {
  assert.deepStrictEqual(againstPending(RUN_SCOPE_HITS, [["src/worker/run-scope.test.mts", "exit-partial", 3, "原因"]]), [MISMATCH
    + "src/worker/run-scope.test.mts:12: exit-partial · 多条模式 · assert.match(exit.stderr, /模式/);\n"
    + "src/worker/run-scope.test.mts:40: exit-partial · 多条模式 · assert.match(ev.message, /确定性模式/);"]);
});

test("登记表的核对：表里的个数比实际少一处时失败，说明是同一句后接全部命中", () => {
  assert.deepStrictEqual(againstPending(RUN_SCOPE_HITS, [["src/worker/run-scope.test.mts", "exit-partial", 1, "原因"]]), [MISMATCH
    + "src/worker/run-scope.test.mts:12: exit-partial · 多条模式 · assert.match(exit.stderr, /模式/);\n"
    + "src/worker/run-scope.test.mts:40: exit-partial · 多条模式 · assert.match(ev.message, /确定性模式/);"]);
});

// ---- 护栏：全部测试文件 ----

test("护栏：src 下全部测试文件去掉登记的例外之后，命中与「尚有旧写法」的登记表逐文件、逐规则相等", () => {
  // 说明作为断言的说明整句交出：只留在差异里时，超过一万个字符的部分被截掉，命中里的反斜杠也按字符串字面量转义
  const failures = againstPending(unregistered(repoHits()), PENDING);
  assert.deepStrictEqual(failures, [], failures.join("\n"));
});

test("护栏：每项登记的例外都仍有命中", () => {
  assert.deepStrictEqual(staleRegistrations(repoHits()), []);
});

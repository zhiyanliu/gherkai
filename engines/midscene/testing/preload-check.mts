// 核对测试进程带上了预先载入的 testing/isolate-host-env.mts：它在载入任何测试文件之前设上一个记号（两处用同一个键），这里在载入时
// 核对这个记号，没有时以说明怎样执行的错误失败。没有带上那个模块时，宿主为 worker 设的环境变量留在测试进程里，被测模块在载入时就
// 读了它们，所以在载入时即失败，不等到用例的结果随 shell 而变。
//
// 每个测试文件都在执行时载入本模块：导入 testing/worker-exit.mjs 的经它的导入载入，其余的自己导入，例如 src/worker 下：
//   import "../../testing/preload-check.mjs";
// src/worker/case-forms.test.mts 的 no-preload-check 规则查每个测试文件都是这样。
import * as path from "node:path";

const PKG = path.resolve(import.meta.dirname, "..");

if ((globalThis as Record<symbol, unknown>)[Symbol.for("gherkai.midscene.isolate-host-env")] !== true) {
  throw new Error(
    "测试进程没有预先载入 testing/isolate-host-env.mts，宿主为 worker 设的环境变量没有从测试进程里去掉，用例的结果会随执行测试的 shell "
    + `而变。在 ${PKG} 下执行 npm test，或执行 node --import tsx --import ./testing/isolate-host-env.mts --test <测试文件>`);
}

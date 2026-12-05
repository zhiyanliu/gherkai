#!/usr/bin/env python3
"""基础镜像两个镜像标注的取值：在装好 worker 的镜像里执行能力自述，算出 Dockerfile final stage 要的两个构建参数。

两个标注的键、取值与放哪些键见 ADR 0038「概念模型」节下「镜像标注」段，构建时写入见 ADR 0037 决策 5「两个镜像标注」条：

- `WORKER_PROTOCOL_VERSION`：取自 core 的常量 `gherkai_core.wire.WORKER_PROTOCOL_VERSION`，不取自自述。final stage 的冒烟拿它与自述的
  `schema_version` 比，所以照得出 worker 与 core 的协议版本不同。
- `WORKER_CAPABILITIES`：能力自述里构建时就确定的键（`engine`、`targets`，有 `session_warmup` 时连同它）组成的 JSON 对象，取自镜像里
  那个 worker 的自述，仓库里不另存一份。随执行环境变化的键（停止宽限下限、所用模型）与随定制层变化的确定性 step 清单不放。

镜像是 Dockerfile 的安装阶段（`worker-local` 或 `worker-index`）构建出的那一份：final stage 没有这两个参数就构建失败，所以先只构建
安装阶段、在它里面读自述，再带着两个参数构建整份 Dockerfile，第二遍复用第一遍的层缓存。两个调用方是镜像构建 action
`.github/actions/build-worker-image`（CI 与发布链：日常 CI 的镜像 gate、发布链的镜像 gate 与推往 GHCR 的构建）与 `image_gate.sh`
（本机构建），两边都按上面这样两遍构建。

用法（在仓库根目录下执行）：
    uv run --no-project python .github/scripts/worker_labels.py <novaact|midscene> <镜像>

stdout 是两行 `名字=取值`。两个调用方都把它们设成环境变量、`--build-arg` 只给名字：能力标注的取值是 JSON，含逗号与引号，不内联进
build-push-action 要逐条解析的 build-args 输入。action 里两行写进 `$GITHUB_ENV`，build-push-action 把只给名字的条目交给 buildx、由
buildx 从步骤环境取值；image_gate.sh 里由 docker 从环境变量取值。

只用标准库。core 从本仓库的源码目录 import（wire 模块只依赖标准库），不要求装好工作区；要 Python 3.13（core 的下限）。
护栏：`cli/tests/test_image_labels.py`。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# 两个构建参数的名字：Dockerfile final stage 的 ARG 与 LABEL 用的就是它们。
PROTOCOL_VERSION_ARG = "WORKER_PROTOCOL_VERSION"
CAPABILITIES_ARG = "WORKER_CAPABILITIES"

# 能力标注里的键（ADR 0038「镜像标注」段）：必有的两个与可省的会话预热支持键。读的一方都按 JSON 解析，键的次序不是约定。
REQUIRED_CAPABILITY_KEYS = ("engine", "targets")
OPTIONAL_CAPABILITY_KEYS = ("session_warmup",)

# 在镜像里执行能力自述的命令，与两个 Dockerfile 的 CMD 是同一个入口。midscene 要写出完整命令：上游 node 镜像的 entrypoint 会把以 `-`
# 开头的首个参数当成 node 的选项。
WORKER_COMMAND = {
    "novaact": ("python", "-m", "gherkai_worker_novaact"),
    "midscene": ("gherkai-worker-midscene",),
}


class LabelError(Exception):
    """算不出两个标注的取值；消息写给执行构建的人看。"""


def _wire():
    """core 的 wire 模块，从本仓库的 core 源码目录 import：协议版本常量与标准 JSON 的读法都取自它。"""
    core = str(REPO / "core")
    if core not in sys.path:
        sys.path.insert(0, core)
    from gherkai_core import wire

    return wire


def protocol_version() -> int:
    """core 的 worker 协议版本常量。"""
    return _wire().WORKER_PROTOCOL_VERSION


def capabilities_label(self_description: object, engine: str) -> dict:
    """能力标注的取值：自述里的 `engine`、`targets` 与（有的话）`session_warmup`，原样取值。

    自述不是 JSON 对象、缺必有键或 `engine` 不是所构建的引擎时抛 LabelError：这样的自述算不出合约定的标注。别的键的取值合不合约定
    不在这里核，推送时由命令行工具核。"""
    if not isinstance(self_description, dict):
        raise LabelError(f"{engine} worker 的能力自述不是 JSON 对象")
    missing = [k for k in REQUIRED_CAPABILITY_KEYS if k not in self_description]
    if missing:
        raise LabelError(f"{engine} worker 的能力自述缺 {'、'.join(missing)}，算不出能力标注")
    if self_description["engine"] != engine:
        raise LabelError(f"构建的是 {engine} 的基础镜像，镜像里 worker 的能力自述写的引擎却是 {self_description['engine']!r}")
    return {k: self_description[k] for k in REQUIRED_CAPABILITY_KEYS + OPTIONAL_CAPABILITY_KEYS if k in self_description}


def build_args(self_description: object, engine: str) -> list[tuple[str, str]]:
    """两个构建参数的（名字，取值）：协议版本写成十进制整数，能力标注写成紧凑的 JSON。"""
    caps = json.dumps(capabilities_label(self_description, engine), separators=(",", ":"))
    return [(PROTOCOL_VERSION_ARG, str(protocol_version())), (CAPABILITIES_ARG, caps)]


def read_self_description(engine: str, image: str) -> object:
    """在镜像里执行 worker 的能力自述（不需要 AWS，不挂 steps 目录），返回解析出的 JSON。worker 的 stderr 原样留在构建日志里。

    输出按 UTF-8 严格解码之后按会被写回记录的内容的标准 JSON 读法读（`wire.read_record_json`，ADR 0037 决策 7「读的一方」的「标准 JSON」
    条）：算出的能力标注要记进对应关系记录。与两个引擎 Dockerfile 里 final stage 的构建核对同一条规则（Midscene 一侧的数字按双精度读，见
    那份 Dockerfile 的注释）。命令行工具读能力自述用的是只供显示的内容的读法（ADR 0036「4.」「回答的读法」条），照收不成对的代理项，这里
    不收。读不成时说明照实写是哪一种，不带解码器或解析器的原话（原错误留在异常链上）：解码不了的说不是 UTF-8 编码的文本；开头带 BOM 的
    与文法不对的一样说不是合法的 JSON（字节串直接交给 json.loads 时，它会自行认出 BOM 与 UTF-16、UTF-32 并照常读出，命令行工具对同一份
    输出却读不出）；NaN、Infinity、-Infinity 不属标准 JSON，出现在任何位置（含不认识的键里）同样按不是 JSON 失败，说明点名读到的是
    哪一个；文法合法而读不成的三种（读成无穷的数字、不成对的代理项、超出可读范围的整数）各说各的，不说成不是 JSON。"""
    cmd = ["docker", "run", "--rm", "--platform", "linux/amd64", image, *WORKER_COMMAND[engine], "--capabilities"]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=False)
    if proc.returncode != 0:
        raise LabelError(f"在镜像 {image} 里执行 {engine} worker 的能力自述失败，退出码 {proc.returncode}")
    wire = _wire()
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        raise LabelError(f"镜像 {image} 里 {engine} worker 的能力自述不是 UTF-8 编码的文本") from e
    try:
        return wire.read_record_json(text)
    except wire.NonStandardJsonConstant as e:
        raise LabelError(f"镜像 {image} 里 {engine} worker 的能力自述不是 JSON：其中的 {e.literal} 不属标准 JSON") from e
    except wire.UnreadableJsonValue as e:  # 文字是陈述哪一种的半句（「有……」）
        raise LabelError(f"镜像 {image} 里 {engine} worker 的能力自述里{e}") from e
    except ValueError as e:
        raise LabelError(f"镜像 {image} 里 {engine} worker 的能力自述不是合法的 JSON") from e


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="算出基础镜像两个镜像标注的构建参数，stdout 输出两行「名字=取值」。")
    ap.add_argument("engine", choices=sorted(WORKER_COMMAND), help="所构建的引擎")
    ap.add_argument("image", help="Dockerfile 安装阶段构建出的镜像")
    args = ap.parse_args(argv)
    try:
        pairs = build_args(read_self_description(args.engine, args.image), args.engine)
    except LabelError as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    for name, value in pairs:
        print(f"{name}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

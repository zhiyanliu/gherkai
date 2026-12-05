#!/usr/bin/env bash
# 挑出 worker 产物、放进 local 态的 build context（ADR 0037 决策 8「发布前镜像 gate」里「三处的差别只在输入」与「本机构建与 action
# 一致」）：产物目录里恰有一个这个引擎的产物才往下，把它以原文件名拷进调用方给的空目录，stdout 输出 local 态的两个构建参数（每行一个
# `名字=取值`）。调用方是镜像构建 action（.github/actions/build-worker-image）的 local 态与本机构建的 image_gate.sh。
#
# - 恰好一个：零个说明上游没产出，多个则无法判断哪一个是将要发布的那一份。产物目录里可以有别的文件（发布链的 dist/ 里还有其它包的
#   wheel 与 sdist），context 里只放挑出的那一个：local stage 把整个 context COPY 进镜像构建。
# - 保留原文件名：pip 从 wheel 文件名解析发行名与版本，改名会被拒（见 engines/novaact/Dockerfile 的 local stage）。
# - context 目录由调用方建、由调用方清理：它要活到第二遍构建结束。action 建在 RUNNER_TEMP 下、随 job 结束清空；image_gate.sh 在自己
#   退出时删去。
#
# 用法：stage_artifact.sh <novaact|midscene> <产物目录> <context 目录>
# 退出码：0 已放好；1 产物目录里这个引擎的产物不是恰好一个；2 参数不对（不是恰好三个非空的参数、引擎不认识、产物目录不存在、context
# 目录不存在或不是空的）。

set -euo pipefail

usage='用法：stage_artifact.sh <novaact|midscene> <产物目录> <context 目录>'
if [ $# -ne 3 ] || [ -z "$1" ] || [ -z "$2" ] || [ -z "$3" ]; then
  echo "::error::参数不对：应恰好给出三个非空的参数。${usage}" >&2
  exit 2
fi
engine="$1"
src="$2"
ctx="$3"

case "$engine" in
  novaact)
    pattern='gherkai_worker_novaact-*.whl'
    build_arg='WORKER_WHEEL'
    ;;
  midscene)
    pattern='gherkai-worker-midscene-*.tgz'
    build_arg='WORKER_TARBALL'
    ;;
  *)
    echo "::error::第一个参数只能是 novaact 或 midscene，收到：${engine}" >&2
    exit 2
    ;;
esac

# 变量紧挨中文标点时一律加花括号：bash 会把多字节字符的字节并进变量名。
if [ ! -d "$src" ]; then
  echo "::error::产物目录不存在：${src}" >&2
  exit 2
fi
if [ ! -d "$ctx" ] || [ -n "$(ls -A "$ctx")" ]; then
  echo "::error::context 目录不存在或不是空的：${ctx}。local 态把整个 context 拷进镜像，这里只放挑出的那一个产物，所以要给一个已存在的空目录" >&2
  exit 2
fi

shopt -s nullglob
matches=("$src"/$pattern)
shopt -u nullglob
if [ "${#matches[@]}" -ne 1 ]; then
  echo "::error::${src} 里应恰有一个 ${pattern}，实际 ${#matches[@]} 个：${matches[*]:-（无）}" >&2
  exit 1
fi
name="$(basename "${matches[0]}")"
cp "${matches[0]}" "$ctx/$name"

echo "WORKER_SOURCE=local"
echo "${build_arg}=${name}"

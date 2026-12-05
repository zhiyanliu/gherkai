#!/usr/bin/env bash
# 在本机构建 worker 基础镜像（ADR 0037 决策 8「发布前镜像 gate」里「本机构建与 action 一致」）：用一份已经构建好的 worker 产物，按
# Dockerfile 的 local 态（ADR 0037 决策 5「两态」）以 linux/amd64 构建，不推送。复现 CI 的镜像 gate、发行前在本机验证基础镜像都用它；
# Dockerfile 缺构建参数时的提示也指向它。
# CI 与发布链不经本脚本：日常 CI 的镜像 gate、发布链的镜像 gate 与正式推送都经镜像构建 action（.github/actions/build-worker-image）。
# 两边共用 .github/scripts/ 下挑产物（stage_artifact.sh）、算两个镜像标注的取值（worker_labels.py）与读回标注比对（check_image_labels.sh）
# 三个脚本，只差构建那一步：这里由 docker build 直接构建，action 经 docker/build-push-action；两边构建那一步的安装阶段名、构建参数名与
# 平台由 cli/tests/test_image_labels.py 对照。本机构建不写 OCI 标注的 version 与 revision（它们由 action 的调用方给）。
#
# 两遍构建（ADR 0037 决策 5「两个镜像标注」条）：final stage 要两个镜像标注的取值作构建参数，能力标注的取值要在装好 worker 的镜像里
# 执行能力自述才有。所以先只构建安装阶段（worker-local），由 worker_labels.py 在这份镜像里读自述、算出两个构建参数（协议版本取自
# core 的常量），再构建整份 Dockerfile；第二遍复用第一遍的层缓存，装进去的是同一份 worker。final stage 的冒烟执行 `--capabilities`，
# 核对传入的两个构建参数与能力自述一致（midscene 另有设备接缝模块的 import），冒烟失败即构建失败、本脚本以非零退出；镜像上实际写成的
# 两个标注在第二遍之后读回、与传入的取值逐字比对。
#
# 用法：
#   image_gate.sh novaact  <产物目录>   # 目录里恰有一个 gherkai_worker_novaact-*.whl（uv build 的产物）
#   image_gate.sh midscene <产物目录>   # 目录里恰有一个 gherkai-worker-midscene-*.tgz（npm pack 的产物）
# 产物目录里可以有别的文件：只有匹配的那一个产物拷进临时 build context。
# 要 docker 与 uv（worker_labels.py 用仓库的 Python 执行）。
# 镜像打本地 tag `gherkai-worker-<引擎>:gate`（安装阶段那一份是 `:gate-install`），构建之后可以再 `docker run` 或
# `docker image inspect` 查看。
# 退出码：0 构建完成、读回的两个标注与传入的相同；参数不是恰好两个非空的参数时为 2；其余失败的退出码取自失败的那一步（挑产物与读回
# 比对两步的退出码见 stage_artifact.sh 与 check_image_labels.sh 的头注释，引擎不认识、产物目录不存在同样为 2）。

set -euo pipefail

usage='用法：image_gate.sh <novaact|midscene> <产物目录>'
if [ $# -ne 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
  echo "::error::参数不对：应恰好给出两个非空的参数。${usage}" >&2
  exit 2
fi
engine="$1"
src="$2"

scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$scripts/../.." && pwd)"
# 临时 context 要活到第二遍构建结束：本脚本建、本脚本退出时删。
ctx="$(mktemp -d)"
trap 'rm -rf "$ctx"' EXIT
source_lines="$(bash "$scripts/stage_artifact.sh" "$engine" "$src" "$ctx")"

source_args=(--platform linux/amd64 -f "$repo_root/engines/$engine/Dockerfile")
while IFS= read -r assignment; do
  source_args+=(--build-arg "$assignment")
done <<<"$source_lines"

echo "::notice::本机构建：${engine} 按 local 态构建，产物 ${source_lines##*=}"
docker build "${source_args[@]}" --target worker-local -t "gherkai-worker-$engine:gate-install" "$ctx"

labels="$(cd "$repo_root" && uv run --no-project python .github/scripts/worker_labels.py "$engine" "gherkai-worker-$engine:gate-install")"
echo "::notice::本机构建：${engine} 的两个镜像标注取值"
printf '%s\n' "$labels"

# 两个构建参数设成环境变量、`--build-arg` 只给名字，与镜像构建 action 同一种传法（能力标注的取值是 JSON，含逗号与引号，那里不内联进
# build-args）。这里由 docker 从环境变量取值；读回比对的脚本也从同名的环境变量取传入的取值。
label_args=()
while IFS= read -r assignment; do
  export "$assignment"
  label_args+=(--build-arg "${assignment%%=*}")
done <<<"$labels"

image="gherkai-worker-$engine:gate"
docker build "${source_args[@]}" "${label_args[@]}" -t "$image" "$ctx"
bash "$scripts/check_image_labels.sh" "$image"

#!/usr/bin/env bash
# 发布前镜像 gate 的构建（ADR 0037 决策 8「发布前镜像 gate」）：用一份已经构建好的 worker 产物，按 Dockerfile 的
# local 态（ADR 0037 决策 5「两态」）以 linux/amd64 构建基础镜像，不推送。final stage 的冒烟（`--capabilities` 并核对两个镜像标注，
# midscene 另有设备接缝模块的 import）在构建中执行，冒烟失败即构建失败、本脚本以非零退出。
# release.yml 与 ci.yml 的 image-gate job 调用的都是本脚本，两条工作流的 gate 由此共用同一份构建逻辑；
# 本地复现 gate、发行前在本地构建基础镜像也用同一条命令。
#
# 两遍构建（ADR 0037 决策 5「两个镜像标注」条）：final stage 要两个镜像标注的取值作构建参数，能力标注的取值要在装好 worker 的镜像里
# 执行能力自述才有。所以先只构建安装阶段（worker-local），由 worker_labels.py 在这份镜像里读自述、算出两个构建参数（协议版本取自
# core 的常量），再构建整份 Dockerfile；第二遍复用第一遍的层缓存，装进去的是同一份 worker。release.yml 的 images job 按同样的两遍构建。
# 第二遍之后读回镜像上的两个标注，与传入的取值逐字比对。
#
# 用法：
#   image_gate.sh novaact  <产物目录>   # 目录里恰有一个 gherkai_worker_novaact-*.whl（uv build 的产物）
#   image_gate.sh midscene <产物目录>   # 目录里恰有一个 gherkai-worker-midscene-*.tgz（npm pack 的产物）
# 产物目录里可以有别的文件（发布链的 dist/ 里还有其它包的 wheel 与 sdist）：本脚本只把匹配的那一个产物拷进一个
# 临时目录作 build context，因为 local stage 会把整个 context COPY 进镜像构建。
# 要 docker 与 uv（worker_labels.py 用仓库的 Python 执行）。
# 镜像打本地 tag `gherkai-worker-<引擎>:gate`（安装阶段那一份是 `:gate-install`），便于本地复现后再 `docker run` 或
# `docker image inspect` 查看；CI 上不使用它们。

set -euo pipefail

usage='用法: image_gate.sh <novaact|midscene> <产物目录>'
engine="${1:?$usage}"
src="${2:?$usage}"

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

if [ ! -d "$src" ]; then
  echo "::error::产物目录不存在：${src}" >&2
  exit 2
fi

# 恰好一个匹配才往下构建：零个说明上游没产出，多个则无法判断哪一个是将要发布的那一份。
# 变量紧挨中文标点时一律加花括号：bash 会把多字节字符的字节并进变量名。
shopt -s nullglob
matches=("$src"/$pattern)
shopt -u nullglob
if [ "${#matches[@]}" -ne 1 ]; then
  echo "::error::${src} 里应恰有一个 ${pattern}，实际 ${#matches[@]} 个：${matches[*]:-（无）}" >&2
  exit 1
fi
artifact="${matches[0]}"
name="$(basename "$artifact")"

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ctx="$(mktemp -d)"
trap 'rm -rf "$ctx"' EXIT
# 保留原文件名：pip 从 wheel 文件名解析发行名与版本，改名会被拒（见 engines/novaact/Dockerfile 的 local stage）。
cp "$artifact" "$ctx/$name"

source_args=(
  --platform linux/amd64
  -f "$repo_root/engines/$engine/Dockerfile"
  --build-arg WORKER_SOURCE=local
  --build-arg "$build_arg=$name"
)

echo "::notice::镜像 gate：${engine} 按 local 态构建，产物 ${name}"
docker build "${source_args[@]}" --target worker-local -t "gherkai-worker-$engine:gate-install" "$ctx"

labels="$(cd "$repo_root" && uv run --no-project python .github/scripts/worker_labels.py "$engine" "gherkai-worker-$engine:gate-install")"
echo "::notice::镜像 gate：${engine} 的两个镜像标注取值"
printf '%s\n' "$labels"

# 两个构建参数设成环境变量、`--build-arg` 只给名字，与 release.yml 的 images job 同一种传法（能力标注的取值是 JSON，含逗号与引号，
# 那里不内联进 build-args）。这里由 docker 从环境变量取值；那里多经 build-push-action 一层，本脚本不经过它。
label_args=()
while IFS= read -r assignment; do
  export "$assignment"
  label_args+=(--build-arg "${assignment%%=*}")
done <<<"$labels"

image="gherkai-worker-$engine:gate"
docker build "${source_args[@]}" "${label_args[@]}" -t "$image" "$ctx"

# 读回镜像上的两个标注，与传入的构建参数逐字比对：final stage 的冒烟比的是构建参数与自述，标注实际写成什么只有读镜像才知道
# （LABEL 排到 ARG 之前时两个标注是空串；含引号的 JSON 取值在 LABEL 里被改写时与传入的不同）。标注的键与
# gherkai_runtime.names 的 IMAGE_LABEL_* 常量相同（cli/tests/test_image_labels.py 钉住）。
# containerd 镜像存储下本机平台不是 amd64 时（如 arm Mac），镜像是多平台索引，顶层视图是空的，标注要从 linux/amd64 的视图读
# （同 deploy_aws/gherkai_deploy_aws/container.py 的 inspect）。
view=()
if [ -z "$(docker image inspect --format '{{.Architecture}}' "$image")" ]; then
  view=(--platform linux/amd64)
fi
check_label() { # $1 标注的键，$2 放着取值的构建参数名
  local actual
  actual="$(docker image inspect ${view[@]+"${view[@]}"} --format "{{index .Config.Labels \"${1}\"}}" "$image")"
  if [ "$actual" != "${!2}" ]; then
    echo "::error::镜像 ${image} 上标注 ${1} 的取值与构建参数 ${2} 不同：镜像上是「${actual}」，构建参数是「${!2}」" >&2
    exit 1
  fi
}
check_label gherkai.worker-protocol-version WORKER_PROTOCOL_VERSION
check_label gherkai.worker-capabilities WORKER_CAPABILITIES
echo "::notice::镜像 gate：${image} 上的两个镜像标注与构建参数相同"

#!/usr/bin/env bash
# 读回镜像上的两个镜像标注，与传入的构建参数逐字比对（ADR 0037 决策 5「两个镜像标注」条、决策 8「发布前镜像 gate」里「读回两个标注只在
# 不推送时」）。final stage 的冒烟比的是构建参数与能力自述，标注实际写成什么只有读镜像才知道（LABEL 排到 ARG 之前时两个标注是空串；
# 含引号的 JSON 取值在 LABEL 里被改写时与传入的不同）。
# 调用方是镜像构建 action（.github/actions/build-worker-image，不推送时）与本机构建的 image_gate.sh，两边都在第二遍构建之后调用，
# 传入的取值放在与构建参数同名的环境变量 WORKER_PROTOCOL_VERSION 与 WORKER_CAPABILITIES 里（第二遍构建也从这两个环境变量取值）。
# 标注的键与 gherkai_runtime.names 的 IMAGE_LABEL_* 常量相同（cli/tests/test_image_labels.py 钉住）。
# containerd 镜像存储下本机平台不是 amd64 时（如 arm Mac），镜像是多平台索引，顶层视图是空的，标注要从 linux/amd64 的视图读
# （同 deploy_aws/gherkai_deploy_aws/container.py 的 inspect）。
#
# 用法：check_image_labels.sh <镜像>
# 退出码：0 两个标注都与传入的取值相同；1 有不同；2 无法比对（参数不是恰好一个非空的镜像引用、没有设两个环境变量、docker 读不出这个
# 镜像）。要 docker。

set -euo pipefail

usage='用法：check_image_labels.sh <镜像>'
if [ $# -ne 1 ] || [ -z "$1" ]; then
  echo "::error::参数不对：应恰好给出一个非空的镜像引用。${usage}" >&2
  exit 2
fi
image="$1"

for name in WORKER_PROTOCOL_VERSION WORKER_CAPABILITIES; do
  if [ -z "${!name+set}" ]; then
    echo "::error::没有设环境变量 ${name}：读回的标注要与传入构建的同名构建参数比对，取值从这个环境变量读。先用 .github/scripts/worker_labels.py 算出两个取值、设成环境变量再执行本脚本，或改用 image_gate.sh 构建并读回" >&2
    exit 2
  fi
done

# docker 读不出镜像时（本机没有这个镜像、docker 不可用）它自己的报错先写到 stderr，这里再补一行说明、以 2 退出，与「有不同」分开。
unreadable() {
  echo "::error::docker 读不出镜像 ${image}（报错见上），无法比对两个镜像标注。确认 docker 可用、这个镜像已构建并载入本机" >&2
  exit 2
}
if ! arch="$(docker image inspect --format '{{.Architecture}}' "$image")"; then
  unreadable
fi
view=()
if [ -z "$arch" ]; then
  view=(--platform linux/amd64)
fi
check_label() { # $1 标注的键，$2 放着取值的构建参数名
  local actual
  # 逐字比，末尾的换行也算：命令替换会去掉末尾的全部换行，所以在 docker 的输出之后多写一个哨兵字符、读出之后去掉它，再去掉 docker
  # 在模板输出之后补的那一个换行；构建参数一侧直接取环境变量，同样不去掉什么。
  if ! actual="$(docker image inspect ${view[@]+"${view[@]}"} --format "{{index .Config.Labels \"${1}\"}}" "$image" && printf x)"; then
    unreadable
  fi
  actual="${actual%x}"
  actual="${actual%$'\n'}"
  if [ "$actual" != "${!2}" ]; then
    echo "::error::镜像 ${image} 上标注 ${1} 的取值与构建参数 ${2} 不同：镜像上是「${actual}」，构建参数是「${!2}」" >&2
    exit 1
  fi
}
check_label gherkai.worker-protocol-version WORKER_PROTOCOL_VERSION
check_label gherkai.worker-capabilities WORKER_CAPABILITIES
echo "::notice::镜像 ${image} 上的两个镜像标注与构建参数相同"

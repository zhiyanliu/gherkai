#!/usr/bin/env bash
# 发布链 ③ 的「版本镜像已存在则跳过」：查询 <镜像>:<版本> 在不在，在就跳过构建（release.yml 的 images job 调用）。
#
# 版本 tag `X.Y.Z` 不可变（ADR 0037 决策 5）：index 态构建的依赖在构建时才解析（上游基础镜像、pip / npm 的传递依赖），重建出来的
# digest 几乎必然不同，「Re-run all jobs」或重新运行已成功的镜像 job 就会覆盖已发行的版本镜像。做法与 pypi（--check-url）、npm
# （npm view）两个 job 一致：已存在就跳过；镜像缺失时照常构建，半发布态的修复语义不变（ADR 0037 决策 8）。
#
# 只有确认不存在才往下构建，其余一律按查询失败处理：查询失败时误入构建，推送成功就覆盖了已发行的版本镜像。认作「不存在」的只有两种
# 回答：输出里有一行恰是 `ERROR: <镜像>:<版本>: not found`（GHCR 对已有镜像名之下不存在的 tag 的回答，实测：退出码 1、只有这一行），
# 或带 registry 的错误码 `manifest unknown`。只看输出里有没有 `not found` 会把容器引擎或凭证工具不在 PATH 上（`executable file not
# found in $PATH`）也当作不存在。查询成功而输出里没有 `Digest:` 一行时同样失败：记不下已发行的是哪一份。
#
# 这一步排在镜像构建 action 之前（那时还没有执行 setup-buildx），查询用 runner 上自带的 buildx。
#
# 用法：version_image_exists.sh <镜像> <版本>
# 结果写进 GitHub Actions 给出的两个文件：GITHUB_OUTPUT 追加 `skip=true`（已存在）或 `skip=false`（不存在）；已存在时
# GITHUB_STEP_SUMMARY 追加一行，记下查询结果里的 digest（构建时 digest 取自 action 的输出，由 images job 的「记 digest」一步记下）。
# 退出码：0 查到了结果（在或不在）；1 查询失败或取不到 digest，没有往下构建；2 参数不对或没有设上面两个环境变量。要 docker。

set -euo pipefail

usage='用法：version_image_exists.sh <镜像> <版本>'
if [ $# -ne 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
  echo "::error::参数不对：应恰好给出非空的镜像名与版本两个参数。${usage}" >&2
  exit 2
fi
for name in GITHUB_OUTPUT GITHUB_STEP_SUMMARY; do
  if [ -z "${!name:-}" ]; then
    echo "::error::没有设环境变量 ${name}：查询结果写进它指向的文件。本脚本在 GitHub Actions 的步骤里执行" >&2
    exit 2
  fi
done
ref="$1:$2"

# 失败的说明写到标准错误（同目录别的脚本的做法），处置写在查询的输出之前：输出可能有多行，GitHub 的标注只取 ::error:: 所在的第一行
if ! command -v docker >/dev/null 2>&1; then
  echo "::error::查询 ${ref} 失败：PATH 上没有 docker，没有往下构建。让 PATH 上有 docker 之后单独重新运行这个 job" >&2
  exit 1
fi
if out="$(docker buildx imagetools inspect "$ref" 2>&1)"; then
  digest="$(awk '/^Digest:/ {print $2; exit}' <<<"$out")"
  if [ -z "$digest" ]; then
    echo "::error::查询 ${ref} 失败：输出里没有 Digest: 一行，取不到这个版本镜像的 digest，没有往下构建。在 GHCR 上核对这个版本镜像、排除原因之后单独重新运行这个 job。查询的输出：$out" >&2
    exit 1
  fi
  echo "::notice::${ref} 已存在，跳过构建（版本 tag 不可变）"
  echo "- \`${ref}\` 已存在 → \`${digest}\`（未重建）" >> "$GITHUB_STEP_SUMMARY"
  echo "skip=true" >> "$GITHUB_OUTPUT"
elif grep -qxF -- "ERROR: ${ref}: not found" <<<"$out" || grep -qF -- 'manifest unknown' <<<"$out"; then
  echo "skip=false" >> "$GITHUB_OUTPUT"
else
  echo "::error::查询 ${ref} 失败，没有往下构建。排除原因（网络、鉴权，容器引擎或凭证工具不可用）之后单独重新运行这个 job。查询的输出：$out" >&2
  exit 1
fi

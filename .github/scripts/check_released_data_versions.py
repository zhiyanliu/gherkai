#!/usr/bin/env python3
"""发布链在构建之前的检查：本次 tag 的版本号必须递增，已发行的数据版本文件不许改。

规则是 ADR 0037 决策 7「加号的纪律」护栏里「簿记」一项的检查两步，位置在决策 8「tag 触发全链」的 tag 形态检查之后、构建之前；
任一步不满足就不发行：

1. 本次 tag 的版本号大于仓库里其它每一个 `vX.Y.Z` tag。不是这个形态的 tag（如预发行的 `v1.4.0rc1`）不参与比较。
2. 取版本号排在本次之前的最近一个 `vX.Y.Z` tag，那个 tag 的提交里数据版本目录（`core/tests/data_versions/` 整树）下的每个文件，
   本次 tag 所在的提交里必须有、且内容逐字节相同；本次新增的文件不受限。那个 tag 里没有这个目录，就没有要对照的文件。

只对照最近的前一个 tag 就够：发行按版本号递增、一次只发一个，打了而没有产物发出的 tag 先删去，所以逐版对照即逐版传递，
任一发行里的这些文件在之后的每个发行里都不变；给较旧的发行线补发在第一步被拒（ADR 0037「被拒方案」里「发布链对照每一个已发行
tag」一条）。

两边的文件都从 git 对象读，不读工作区：受守的是 tag 所在提交里的文件。`git ls-tree` 给出每个文件的 blob id，blob id 由内容算出，
相同即内容逐字节相同。

tag 必须看得全：浅克隆只带着取回的那几个提交上的 tag，看不到更早的发行，两步都会在没有可比对象的情况下通过，所以遇到浅克隆就不检查、
以退出码 2 结束。两个调用方是 release.yml 的 build job 与 ci.yml 的 build-smoke 里的发布 gate 演练（打下本地 tag `v99.0.0` 之后执行，
已发行文件的改动在日常提交上就被拦下）；两处的 checkout 都是 `fetch-depth: 0`，它取回全部 tag（含 annotated tag）。

用法（在仓库里执行）：
    uv run --no-project python .github/scripts/check_released_data_versions.py --tag vX.Y.Z

退出码：0 可以发行；1 不能发行（哪一个 tag、哪一个文件写在 stderr 的 `::error::` 行里）；2 无法检查（tag 不是 `vX.Y.Z` 形态、
仓库里没有这个 tag、浅克隆、git 执行失败）。只用标准库与 git。护栏：`cli/tests/test_check_released_data_versions.py`。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# 受守的目录，相对仓库根（ADR 0037 决策 7 护栏「数据文件与测试的放置」）。
GUARDED_DIR = "core/tests/data_versions"

# 与 release.yml「tag 形态检查」一步同一个形态；只认 ASCII 数字。
_RELEASE_TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")


class CannotCheck(Exception):
    """检查无法进行（退出码 2）；消息是给发布方的说明。"""


def release_version(tag: str) -> tuple[int, int, int] | None:
    """`vX.Y.Z` 形态的 tag 的版本号；别的形态返回 None，不参与比较。"""
    m = _RELEASE_TAG.fullmatch(tag)
    if m is None:
        return None
    major, minor, patch = (int(g) for g in m.groups())
    return major, minor, patch


def _release_order(tag: str) -> tuple[tuple[int, int, int], str]:
    version = release_version(tag)
    assert version is not None
    return version, tag


def not_lower_than(tag: str, tags: Iterable[str]) -> list[str]:
    """第一步：除 tag 自身之外、版本号不小于它的 `vX.Y.Z` tag，按版本号升序；空列表即通过。"""
    own = release_version(tag)
    assert own is not None
    found = [t for t in tags if t != tag and (v := release_version(t)) is not None and v >= own]
    return sorted(found, key=_release_order)


def previous_release(tag: str, tags: Iterable[str]) -> str | None:
    """第二步的对照对象：版本号排在 tag 之前的最近一个 `vX.Y.Z` tag；没有则 None。"""
    own = release_version(tag)
    assert own is not None
    lower = [t for t in tags if (v := release_version(t)) is not None and v < own]
    return max(lower, key=_release_order, default=None)


def file_problems(released: Mapping[str, str], current: Mapping[str, str]) -> tuple[list[str], list[str]]:
    """第二步的比较：路径 → blob id 两张表，返回（前一个 tag 有而本次缺的，两边内容不同的），各按路径排序；本次新增的不算。"""
    missing = sorted(p for p in released if p not in current)
    changed = sorted(p for p in released if p in current and current[p] != released[p])
    return missing, changed


# ---- git ------------------------------------------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8",
                       errors="surrogateescape", stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise CannotCheck(f"执行 git {' '.join(args)} 失败：{r.stderr.strip()}")
    return r.stdout


def repo_root(cwd: Path) -> Path:
    """cwd 所在仓库的根；浅克隆看不全 tag，在这里拒绝。"""
    root = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise CannotCheck("这是浅克隆，看不全已发行的 tag，无法确认版本号是否递增、已发行的数据版本文件有没有被改动。"
                          "在完整克隆里重新执行（GitHub Actions 的 checkout 设 fetch-depth: 0）")
    return root


def repo_tags(root: Path) -> list[str]:
    """仓库里全部 tag 的名字（annotated 与轻量 tag 都在内）。"""
    return _git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/tags/").splitlines()


def guarded_files(root: Path, tag: str) -> dict[str, str]:
    """tag 所在提交里受守目录下的文件：路径 → blob id。目录不存在时为空表。"""
    out = _git(root, "ls-tree", "-r", "-z", f"refs/tags/{tag}^{{commit}}", "--", GUARDED_DIR)
    files: dict[str, str] = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        files[path] = meta.split(" ")[2]
    return files


# ---- 判定与说明 -----------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Outcome:
    tag: str
    others: int  # 除本次之外的 `vX.Y.Z` tag 个数
    not_lower: list[str]
    previous: str | None
    compared: int  # 前一个 tag 里受守的文件数
    missing: list[str]
    changed: list[str]

    @property
    def releasable(self) -> bool:
        return not (self.not_lower or self.missing or self.changed)


def evaluate(cwd: Path, tag: str) -> Outcome:
    if release_version(tag) is None:
        raise CannotCheck(f"tag {tag} 不是 vX.Y.Z 形态，无法按版本号检查：只有正式发行的 tag 才能发行")
    root = repo_root(cwd)
    tags = repo_tags(root)
    if tag not in tags:
        raise CannotCheck(f"仓库里没有 tag {tag}，无法检查。先打下这个 tag 再执行")
    previous = previous_release(tag, tags)
    released = guarded_files(root, previous) if previous else {}
    missing, changed = file_problems(released, guarded_files(root, tag))
    return Outcome(tag=tag, others=sum(1 for t in tags if t != tag and release_version(t) is not None),
                   not_lower=not_lower_than(tag, tags), previous=previous, compared=len(released),
                   missing=missing, changed=changed)


def failure_lines(o: Outcome) -> list[str]:
    """不能发行时的说明，每项一行：发生了什么（哪个 tag、哪个文件）、为什么不发行、怎么办。"""
    lines: list[str] = []
    if o.not_lower:
        newest = o.not_lower[-1]
        found = (f"版本号不小于它的正式发行 tag {newest}" if len(o.not_lower) == 1
                 else f" {len(o.not_lower)} 个版本号不小于它的正式发行 tag，其中最大的是 {newest}")
        lines.append(
            f"tag {o.tag} 不能发行：仓库里已有{found}。"
            f"发行只按版本号递增，不给较旧的版本补发。要发布新的改动，换一个大于 {newest} 的版本号打 tag，"
            "打了却没有发出任何产物的 tag 先从远端与本地删去；要补齐已发行版本缺的产物，只单独重新运行失败的那个 job，"
            "不重新运行整个发布")
    if o.missing or o.changed:
        lines += [f"已发行的 {o.previous} 里有 {p}，tag {o.tag} 所在的提交里没有这个文件" for p in o.missing]
        lines += [f"{p} 在 tag {o.tag} 所在的提交里与已发行的 {o.previous} 里内容不同" for p in o.changed]
        # 缺文件不等于删去了文件：提交还没有包含上一个发行时（分支起点早于那次发行，或 tag 打在了别的提交上），
        # 那次发行新增的文件在这里同样没有，所以「怎么办」两种情形都给。
        lines.append(
            f"tag {o.tag} 所在的提交不能发行：已发行版本里的数据版本文件（{GUARDED_DIR}/ 之下）在之后的每个版本里都要原样保留，"
            "之后的版本靠它们判断同一个数据版本之下的改动是否安全。"
            f"这个提交还没有包含 {o.previous} 时（git merge-base --is-ancestor {o.previous} <提交> 不成立），"
            f"先把 {o.previous} 合并进来，发布时改在包含它的提交上打 tag；"
            f"已经包含时，把上面列出的文件恢复成 {o.previous} 里的内容（git checkout {o.previous} -- <文件>），"
            "要做的改动放进新增的文件，或提高相应的数据版本")
    return lines


def summary(o: Outcome) -> str:
    """可以发行时的一行摘要：两步各对照了什么。"""
    first = "仓库里没有别的正式发行 tag" if o.others == 0 else "版本号大于仓库里其它每一个正式发行 tag"
    if o.previous is None:
        second = "没有版本号在它之前的正式发行 tag，没有要对照的数据版本文件"
    elif o.compared == 0:
        second = f"版本号在它之前的 {o.previous} 里没有数据版本文件，没有要对照的文件"
    else:
        second = f"{o.previous} 里的 {o.compared} 个数据版本文件在本次都在、内容相同"
    return f"tag {o.tag} 可以发行：{first}；{second}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", required=True, help="本次发行的 tag，形如 v1.5.0；须已打在仓库里")
    ns = ap.parse_args(argv)
    try:
        outcome = evaluate(Path.cwd(), ns.tag)
    except CannotCheck as e:
        print(f"::error::{e}", file=sys.stderr)
        return 2
    if outcome.releasable:
        print(summary(outcome))
        return 0
    for line in failure_lines(outcome):
        print(f"::error::{line}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

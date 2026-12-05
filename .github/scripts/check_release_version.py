#!/usr/bin/env python3
"""发布链在构建之前的检查：本次 tag 的版本号必须大于仓库里其它每一个 `vX.Y.Z` tag，否则不发行。

规则见 ADR 0037 决策 8「tag 触发全链」：产品只有一条发行线、按版本号递增发行，三个数据版本的值沿这一条线只增、不复用；给较旧的
发行线补发不支持，在这一步被拒。不是 `vX.Y.Z` 形态的 tag（如预发行的 `v1.4.0rc1`）不参与比较。这一步只证明数值递增，不证明 tag
打在哪个分支上。

tag 必须看得全：浅克隆只带着取回的那几个提交上的 tag，看不到更早的发行，检查会在没有可比对象的情况下通过，所以遇到浅克隆就不检查、
以退出码 2 结束。两个调用方是 release.yml 的 build job 与 ci.yml 的 build-smoke 里的发布 gate 演练（打下本地 tag `v99.0.0` 之后执行，
它大于任何已发行的 tag，演练的是这一步在日常提交上照常执行）；两处的 checkout 都是 `fetch-depth: 0`，它取回全部 tag（含 annotated tag）。

用法（在仓库里执行）：
    uv run --no-project python .github/scripts/check_release_version.py --tag vX.Y.Z

退出码：0 可以发行；1 不能发行（说明写在 stderr 的 `::error::` 行里）；2 无法检查（tag 不是 `vX.Y.Z` 形态、仓库里没有这个 tag、
浅克隆、起不了 git 或 git 执行失败）。只用标准库与 git。护栏：`cli/tests/test_check_release_version.py`。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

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
    """除 tag 自身之外、版本号不小于它的 `vX.Y.Z` tag，按版本号升序；空列表即通过。"""
    own = release_version(tag)
    assert own is not None
    found = [t for t in tags if t != tag and (v := release_version(t)) is not None and v >= own]
    return sorted(found, key=_release_order)


# ---- git ------------------------------------------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="surrogateescape", stdin=subprocess.DEVNULL)
    except OSError:
        # 起不了 git：与 git 执行失败同一个出口（无法检查、退出码 2），不带解释器的原话。说明不分是哪一种：PATH 上没有 git 与 PATH 上的
        # git 是脚本而它的解释器不在，execve 报的同是 ENOENT（同为 FileNotFoundError），按异常的类型分会把后者说成没有 git
        raise CannotCheck(f"无法执行 git {' '.join(args)}：PATH 上没有 git，或 PATH 上的 git 不能启动。装好 git、让一个能执行的 git 在 PATH 上"
                          "之后重新执行") from None
    if r.returncode != 0:
        raise CannotCheck(f"执行 git {' '.join(args)} 失败：{r.stderr.strip()}。请在这个仓库的检出里执行（工作流里排在取代码之后），并确认 git 可用")
    return r.stdout


def repo_root(cwd: Path) -> Path:
    """cwd 所在仓库的根；浅克隆看不全 tag，在这里拒绝。"""
    root = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise CannotCheck("这是浅克隆，看不全已发行的 tag，无法确认版本号是否递增。"
                          "在完整克隆里重新执行（GitHub Actions 的 checkout 设 fetch-depth: 0）")
    return root


def repo_tags(root: Path) -> list[str]:
    """仓库里全部 tag 的名字（annotated 与轻量 tag 都在内）。"""
    return _git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/tags/").splitlines()


# ---- 判定与说明 -----------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Outcome:
    tag: str
    others: int  # 除本次之外的 `vX.Y.Z` tag 个数
    not_lower: list[str]


def evaluate(cwd: Path, tag: str) -> Outcome:
    if release_version(tag) is None:
        raise CannotCheck(f"tag {tag} 不是 vX.Y.Z 形态，无法按版本号检查：只有正式发行的 tag 才能发行，改用 vX.Y.Z 形态的 tag 再执行")
    tags = repo_tags(repo_root(cwd))
    if tag not in tags:
        raise CannotCheck(f"仓库里没有 tag {tag}，无法检查。先打下这个 tag 再执行")
    return Outcome(tag=tag, others=sum(1 for t in tags if t != tag and release_version(t) is not None),
                   not_lower=not_lower_than(tag, tags))


def failure_line(o: Outcome) -> str:
    """不能发行时的说明：发生了什么（哪个 tag 挡住）、为什么不发行、怎么办。"""
    newest = o.not_lower[-1]
    found = (f"版本号不小于它的正式发行 tag {newest}" if len(o.not_lower) == 1
             else f" {len(o.not_lower)} 个版本号不小于它的正式发行 tag，其中最大的是 {newest}")
    return (f"tag {o.tag} 不能发行：仓库里已有{found}。"
            f"发行只按版本号递增，不给较旧的版本补发。要发布新的改动，换一个大于 {newest} 的版本号打 tag，"
            "打了却没有发出任何产物的 tag 先从远端与本地删去；要补齐已发行版本缺的产物，只单独重新运行失败的那个 job，"
            "不重新运行整个发布")


def summary(o: Outcome) -> str:
    """可以发行时的一行摘要。"""
    found = "仓库里没有别的正式发行 tag" if o.others == 0 else "版本号大于仓库里其它每一个正式发行 tag"
    return f"tag {o.tag} 可以发行：{found}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", required=True, help="本次发行的 tag，形如 v1.5.0；须已打在仓库里")
    ns = ap.parse_args(argv)
    try:
        outcome = evaluate(Path.cwd(), ns.tag)
    except CannotCheck as e:
        print(f"::error::{e}", file=sys.stderr)
        return 2
    if outcome.not_lower:
        print(f"::error::{failure_line(outcome)}", file=sys.stderr)
        return 1
    print(summary(outcome))
    return 0


if __name__ == "__main__":
    sys.exit(main())

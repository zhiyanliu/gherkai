"""`.github/scripts/release_notes.py` 的行为护栏：gate 的「本 tag 在 CHANGELOG 里有节」（ADR 0045 决策五）与「README 的 skill
安装命令钉本 tag」（ADR 0043 决策三），以及 Release 正文渲染。

脚本只用标准库：发布链的 CHANGELOG gate 步用 `uv run --no-project python`（那个 job 已装 uv），Release 正文渲染步用
runner 自带 `python3`，两条路径都不带项目依赖。这里按模块直接 import 测纯函数，再执行一次 CLI 面
（子进程）确认退出码语义——gate 靠的就是非零退出。
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

from _exits import Raised, WorkerExit, matching, outcome, process_exit, typed

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github/scripts/release_notes.py"
FOOTER = REPO / ".github/release_body_footer.md"

SAMPLE = """# Changelog

## [Unreleased]

### 新增
- 还没发的东西

## [1.4.4] - 2026-09-20

### 变化
- Midscene 默认模型改为 GPT-5.6 Terra。

### 升级须知
- 部署方须重新运行 `gherkai deploy`。

## [1.4.3] - 2026-09-16

### 修复
- 一条修复。

## [1.4.2] - 2026-09-16

### 新增
"""


def _mod():
    spec = importlib.util.spec_from_file_location("release_notes", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_section_extracts_exactly_one_version():
    """节边界停在下一个 `## `（前后两节的条目不进来）；正文不含版本标题行（Release 页已用 tag 作标题），两端的空行去掉。"""
    m = _mod()
    assert outcome(m.section, SAMPLE, "1.4.4") == (
        "### 变化\n"
        "- Midscene 默认模型改为 GPT-5.6 Terra。\n"
        "\n"
        "### 升级须知\n"
        "- 部署方须重新运行 `gherkai deploy`。"
    )


def test_section_missing_or_empty_is_an_error():
    m = _mod()
    assert outcome(m.section, SAMPLE, "9.9.9") == Raised(
        ValueError, "CHANGELOG 里没有版本 9.9.9 的节（需要一行 `## [9.9.9] - YYYY-MM-DD`）")
    assert outcome(m.section, SAMPLE, "1.4.2") == Raised(  # 只有小标题、没有条目
        ValueError, "CHANGELOG 里版本 1.4.2 的节是空的：至少写一条使用者可见的变化")


def test_render_pins_links_to_the_tag():
    """正文以 CHANGELOG 的节开头，接 footer；占位符全部替换，文档链接锁定 tag（不随 HEAD 变），装法与 skill 安装命令钉本版。"""
    m = _mod()
    assert outcome(m.render, SAMPLE, FOOTER.read_bytes().decode("utf-8"), "1.4.4", "zhiyanliu", "gherkai") == (
        "### 变化\n"
        "- Midscene 默认模型改为 GPT-5.6 Terra。\n"
        "\n"
        "### 升级须知\n"
        "- 部署方须重新运行 `gherkai deploy`。\n"
        "\n"
        "## 安装\n"
        "\n"
        "```bash\n"
        "uv tool install 'gherkai[local]==1.4.4'          # CLI + 本机 Nova Act worker\n"
        "npm i -g @gherkai/worker-midscene@1.4.4          # 本机 Midscene worker\n"
        "uv tool install 'gherkai[deploy-aws]==1.4.4'     # 部署方：云端后端的部署命令\n"
        "gherkai skill install                                  "
        "# 让 AI agent 替你做：把 agent skill 装进项目（Claude Code；--agent codex / all）\n"
        "npx skills add https://github.com/zhiyanliu/gherkai/tree/v1.4.4/cli/gherkai_cli/skills/gherkai -a claude-code -a codex   "
        "# 不经 gherkai 命令的同一份\n"
        "```\n"
        "\n"
        "worker 基础镜像（linux/amd64）：\n"
        "`ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.4` · `ghcr.io/zhiyanliu/gherkai-worker-midscene:1.4.4`\n"
        "\n"
        "## 升级\n"
        "\n"
        "1. 部署方升级 CLI：`uv tool upgrade gherkai`（安装时带的 extras 沿用）。\n"
        "2. 部署方立刻执行 `gherkai deploy --vpc <与上次相同的取值> --prefix <同前缀>`，让云端后端与 CLI 同版本。"
        "这两步之间，只有这台刚升级的机器自己的提交与查询会被拒绝（以退出码 2 结束），属预期；团队其他成员不受影响。\n"
        "3. 团队其他成员再升级各自的 CLI；在本机运行用例的人同时把 Midscene worker 升到同版本：`npm i -g @gherkai/worker-midscene@1.4.4`。"
        "有自定义 worker 镜像 variant 的团队，从新版本的基础镜像重新构建后，用 `gherkai deploy push-worker` 推送一次。\n"
        "\n"
        "本版文档：https://github.com/zhiyanliu/gherkai/blob/v1.4.4/docs/user-guide/README.md\n"
        "· 云端后端升级细节：https://github.com/zhiyanliu/gherkai/blob/v1.4.4/docs/user-guide/cloud-backend.md\n"
        "· 完整变更历史：https://github.com/zhiyanliu/gherkai/blob/v1.4.4/CHANGELOG.md\n"
    )


SKILL_CMD = "npx skills add https://github.com/zhiyanliu/gherkai/tree/v{v}/cli/gherkai_cli/skills/gherkai -a claude-code -a codex"


def test_skill_install_tag_problems():
    m = _mod()
    assert outcome(m.skill_install_tag_problems, SKILL_CMD.format(v="1.4.4"), "1.4.4", required=True) == []
    assert outcome(m.skill_install_tag_problems, "x\n" + SKILL_CMD.format(v="1.4.3"), "1.4.4", required=True) == [
        "第 2 行 skill 安装命令钉的是 v1.4.3，本版是 v1.4.4"]
    assert outcome(m.skill_install_tag_problems, "没有命令", "1.4.4", required=True) == [
        "没有 `npx skills add …/tree/v1.4.4/cli/gherkai_cli/skills/gherkai` 这条 skill 安装命令"], "README 里丢了这条命令也要红"
    assert outcome(m.skill_install_tag_problems, "没有命令", "1.4.4", required=False) == [], "user guide 允许没有"
    placeholder = SKILL_CMD.replace("v{v}", "v<版本>")
    assert outcome(m.skill_install_tag_problems, placeholder, "1.4.4", required=False) == [], "占位符不是具体版本，不算"
    fork = SKILL_CMD.format(v="1.4.4").replace("zhiyanliu/gherkai", "someone/fork")
    assert outcome(m.skill_install_tag_problems, fork, "1.4.4", required=True) == [], "owner / repo 不写死"


def _check(tmp_path: Path, version: str, readme_tag: str, guide_tag: str | None = None) -> WorkerExit:
    cl = tmp_path / "CHANGELOG.md"
    cl.write_text(SAMPLE, encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text(f"# x\n\n```bash\n{SKILL_CMD.format(v=readme_tag)}\n```\n" if readme_tag else "# x\n", encoding="utf-8")
    guide = tmp_path / "user-guide"
    guide.mkdir(exist_ok=True)
    (guide / "getting-started.md").write_text(SKILL_CMD.format(v=guide_tag) if guide_tag else SKILL_CMD.replace("v{v}", "v<版本>"),
                                              encoding="utf-8")
    return process_exit([sys.executable, str(SCRIPT), "check", "--version", version, "--changelog", str(cl),
                         "--readme", str(readme), "--user-guide", str(guide)])


def test_cli_check_exit_codes(tmp_path: Path):
    readme = tmp_path / "README.md"
    guide = tmp_path / "user-guide" / "getting-started.md"
    pinned = "skill 安装命令没钉到本版 tag，发版前改成 v1.4.4："
    assert _check(tmp_path, "1.4.4", readme_tag="1.4.4") == WorkerExit(
        0, "CHANGELOG 有版本 1.4.4 的节；README 的 skill 安装命令钉 v1.4.4\n", "")
    assert _check(tmp_path, "1.4.5", readme_tag="1.4.5") == WorkerExit(
        1, "", "::error::CHANGELOG 里没有版本 1.4.5 的节（需要一行 `## [1.4.5] - YYYY-MM-DD`）\n"), \
        "缺节必须非零退出并用 ::error:: 标注（gate 靠它红）"
    assert _check(tmp_path, "1.4.4", readme_tag="1.4.3") == WorkerExit(
        1, "", f"::error::{pinned}{readme}：第 4 行 skill 安装命令钉的是 v1.4.3，本版是 v1.4.4\n"), "README 的 tag 忘了改要红"
    assert _check(tmp_path, "1.4.4", readme_tag="") == WorkerExit(
        1, "", f"::error::{pinned}{readme}：没有 `npx skills add …/tree/v1.4.4/cli/gherkai_cli/skills/gherkai` 这条 skill 安装命令\n"), \
        "README 里没有这条命令要红"
    assert _check(tmp_path, "1.4.4", readme_tag="1.4.4", guide_tag="1.4.2") == WorkerExit(
        1, "", f"::error::{pinned}{guide}：第 1 行 skill 安装命令钉的是 v1.4.2，本版是 v1.4.4\n"), "user guide 里带具体旧版本也要红"


def _released_versions(tags: str) -> list[str]:
    """`git tag --list 'v*'` 列出的 tag 里形如 `vX.Y.Z` 的那些去掉 v 之后的版本号，按字面排序。"""
    return sorted(t[1:] for t in tags.split() if t.count(".") == 2 and t[1:].replace(".", "").isdigit())


def test_repo_changelog_has_every_released_tag_and_unreleased():
    """真 CHANGELOG.md 对照真值集：每个已发行 tag `vX.Y.Z` 都要有非空节；`## [Unreleased]` 要在。"""
    m = _mod()
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]" in changelog
    listed = process_exit(["git", "-C", str(REPO), "tag", "--list", "v*"])
    # 真值集是仓库里已有的 tag，随仓库而变，按要素比：每行一个 v 开头的 tag 名，其中至少有一个 vX.Y.Z
    assert typed(listed) == WorkerExit(0, matching(
        "<每行一个 v 开头的 tag 名，其中至少有一个 vX.Y.Z>",
        lambda out: re.fullmatch(r"(v\S*\n)+", out) is not None and _released_versions(out) != []), ""), "仓库里没有 vX.Y.Z tag？"
    missing = []
    for v in _released_versions(listed.out):
        try:
            m.section(changelog, v)
        except ValueError as e:
            missing.append(str(e))
    assert not missing, "已发行版本在 CHANGELOG.md 里缺节或为空：\n" + "\n".join(missing)


def test_repo_readme_pins_skill_install_to_changelog_top_version():
    """真 README / user guide 对照真值集：skill 安装命令钉的 tag 等于 CHANGELOG 顶部已发行版本（发版前两处同一次改）。"""
    m = _mod()
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    released = [mt.group("version") for line in changelog.splitlines() if (mt := m.HEADING.match(line)) and mt.group("version") != "Unreleased"]
    assert released, "CHANGELOG 里没有已发行版本节？"
    top = released[0]
    problems = [f"README.md：{p}" for p in m.skill_install_tag_problems((REPO / "README.md").read_text(encoding="utf-8"), top, required=True)]
    for doc in sorted((REPO / "docs/user-guide").rglob("*.md")):
        problems += [f"{doc.relative_to(REPO)}：{p}" for p in m.skill_install_tag_problems(doc.read_text(encoding="utf-8"), top, required=False)]
    assert not problems, f"skill 安装命令没钉到 CHANGELOG 顶部版本 v{top}：\n" + "\n".join(problems)

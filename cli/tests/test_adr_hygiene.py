"""ADR、journey 与长期文档的机械卫生项（CLAUDE.md 文档纪律里能逐行判定的那几条，此前每轮 doc-health 靠人查）。

- 每篇 ADR 第 3 行是标准 Status 头，枚举只有 Accepted / Superseded-by / Partially-superseded-by / Draft / Historical；
- 「被取代」链双向：Status 头点名 NNNN，NNNN 那篇必须回指本篇编号（doc-health 第 7 轮曾一轮三处同犯反向链缺口）；
- `docs/` 下文件名全是英文 kebab-case、路径里不带空白，`docs/adr/` 与 `docs/journey/` 带四位编号且各自不复用；
- `docs/journey/` 每份首行声明 `> 类型:`；
- 长期文档与 AI 侧文档不指向具体的 journey 文件（仓库路径与相对路径两种写法）、不写裸 WP 编号（悬空指针红线），两条规则的形态
  另有正反例单测；AI 侧文档也不用决策六形态②的自造复合词，它的扫描面含已入库的项目 skill 与 skill 评测的 grader 提示（按 git 清单取）。
- 全仓已跟踪的 markdown（含 journey 与工具说明，扫原文含行内代码）不写本机坐标，即个人目录下的绝对路径与本地 clone 目录名；规则形态另有正反例单测，TS / JS 注释里反引号包着的路径另有一条单测。
- `CLAUDE.md` 引入 `.claude/README.md` 的那一行符合 ADR 0046 决策 7 的写法约束，形态另有正反例单测。
规则与扫描面在 `_doc_rules`；同一束由 hook 在写完即查（ADR 0046）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from _doc_rules import REPO, ai_side_docs, all_markdown, classify, long_term_docs, prose_lines, scan, BARE_WP, DANGLING_JOURNEY, MACHINE_COORDINATE
from _exits import WorkerExit, matching_text, process_exit, typed

ADR_DIR = REPO / "docs" / "adr"
JOURNEY_DIR = REPO / "docs" / "journey"
STATUS = re.compile(r"^> \*\*Status:\*\* (Accepted|Draft|Historical|Superseded-by|Partially-superseded-by)\b")
NUMBERED = re.compile(r"^\d{4}-[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
KEBAB = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*\.(md|json|svg|html|png|pptx|mp4|srt|zip)$")
# 约定俗成的全大写入口文件（CLAUDE.md 文档纪律「文档文件名」条的唯一例外）。
UPPER_OK = {"README.md", "REFERENCES.md"}
# CLAUDE.md 引入 `.claude/README.md` 那一行的写法约束，定义与依据在 ADR 0046 决策 7。本正则与约束逐项对应：`@` 在行首或紧跟一个
# 空格，路径之后直接是行尾；每一段反引号包着的内容在匹配之前换成一个反引号（`_imports_tool_notes`），写在反引号里的、路径之后
# 紧跟一段反引号内容的都不符合。本检查通过不证明文件已被载入。
TOOL_NOTES_IMPORT = re.compile(r"(?:^| )@\.claude/README\.md$")


def _rel(p: Path) -> str:
    return str(p.relative_to(REPO))


def _adrs() -> list[Path]:
    return sorted(ADR_DIR.glob("*.md"))


def _status_line(adr: Path) -> str:
    lines = adr.read_text(encoding="utf-8").splitlines()
    return lines[2] if len(lines) > 2 else ""


@pytest.mark.parametrize("adr", _adrs(), ids=lambda p: p.name[:4])
def test_adr_has_standard_status_head(adr: Path):
    line = _status_line(adr)
    assert STATUS.match(line), f"{adr.name} 第 3 行不是标准 Status 头（Accepted / Superseded-by NNNN / Partially-superseded-by NNNN / Draft / Historical）：{line[:80]!r}"


def _superseders(status_line: str) -> list[str]:
    """Status 头里点名的取代方编号（只看 superseded-by 之后、到第一个注解分隔符为止那一段）。"""
    m = re.search(r"superseded-by\s+(.*)$", status_line, re.I)
    if not m:
        return []
    head = re.split(r"——|—|（|\(|：|:", m.group(1), maxsplit=1)[0]
    return re.findall(r"\b(\d{4})\b", head)


@pytest.mark.parametrize("adr", _adrs(), ids=lambda p: p.name[:4])
def test_superseded_links_are_bidirectional(adr: Path):
    """被取代方点了谁，谁就得回指它——机械差集，不靠读。"""
    mine = adr.name[:4]
    missing = []
    for other in _superseders(_status_line(adr)):
        targets = sorted(ADR_DIR.glob(f"{other}-*.md"))
        if not targets:
            missing.append(f"{adr.name} 的 Status 头指向不存在的 ADR {other}")
            continue
        text = targets[0].read_text(encoding="utf-8")
        if not re.search(rf"\b{mine}\b", text):
            missing.append(f"{adr.name} 被 {targets[0].name} 取代，但后者全文没有回指 {mine}（反向链缺口）")
    assert not missing, "\n".join(missing)


def _tracked_paths(*pathspecs: str, including: str = r"[^\n]+") -> list[str]:
    """git 跟踪的、落在 pathspecs 之下的文件（仓库相对路径），是检查的输入。列出的文件随仓库内容而变，git 的出口因此按要素比：
    退出码 0、标准错误为空、标准输出逐行一个路径，其中至少有一行整行匹配正则 including（缺省即至少列出一个文件）。"""
    listed = process_exit(["git", "ls-files", *pathspecs], cwd=REPO, env=dict(os.environ))
    assert typed(listed) == WorkerExit(0, matching_text(rf"(?:[^\n]+\n)*(?:{including})\n(?:[^\n]+\n)*"), "")
    return listed.out.splitlines()


def test_docs_filenames_are_kebab_case():
    """docs/ 下已跟踪的文件名是英文 kebab-case（ADR / journey 带四位编号），路径的各级目录名里也没有空白。"""
    bad = []
    for rel in _tracked_paths("docs"):
        name = Path(rel).name
        if re.search(r"\s", rel):
            bad.append(rel)
        elif name in UPPER_OK:
            continue
        elif rel.startswith(("docs/adr/", "docs/journey/")):
            if not NUMBERED.match(name):
                bad.append(rel)
        elif not KEBAB.match(name):
            bad.append(rel)
    assert not bad, "docs/ 下文件名须是英文 kebab-case（ADR / journey 带四位编号），路径里不带空白：\n" + "\n".join(bad)


@pytest.mark.parametrize("folder", ["adr", "journey"])
def test_numbered_docs_do_not_reuse_numbers(folder: str):
    d = REPO / "docs" / folder
    if not d.exists():
        return
    seen: dict[str, str] = {}
    dup = []
    for p in sorted(d.glob("*.md")):
        n = p.name[:4]
        if n in seen:
            dup.append(f"{folder}/{p.name} 与 {seen[n]} 编号重复")
        seen[n] = p.name
    assert not dup, "\n".join(dup)


def test_journey_files_declare_their_type():
    if not JOURNEY_DIR.exists():
        return
    bad = [p.name for p in sorted(JOURNEY_DIR.glob("*.md"))
           if not p.read_text(encoding="utf-8").lstrip().startswith("> 类型:")]
    assert not bad, "docs/journey/ 里每份首行要有 `> 类型:` 头（进度总纲 / 调查记录 / 待批报告 …）：" + ", ".join(bad)


@pytest.mark.parametrize("doc", long_term_docs(), ids=_rel)
def test_long_term_docs_have_no_dangling_pointers(doc: Path):
    """长期文档只指稳定物：不链具体的 journey 文件、不写裸 WP 编号（代码块与行内代码不算）。"""
    hits = [f"{_rel(doc)}:{i}: {line.strip()[:110]}" for i, line in prose_lines(doc.read_text(encoding="utf-8"))
            if DANGLING_JOURNEY.search(line) or BARE_WP.search(line)]
    assert not hits, "长期文档里的悬空指针（吸收后即断）——把证据内联、血缘写成自明的事件描述：\n" + "\n".join(hits)


@pytest.mark.parametrize("text, hit", [
    ("docs/journey/0015-a.md", True),
    ("../journey/0015-a.md", True),                     # 从 docs/ 下的子目录（如 docs/adr/）出发的相对链接
    ("./journey/0015-a.md", True),                      # 从 docs/ 出发的相对链接
    ("(journey/0015-a.md)", True),                      # 标点之后
    ("[进度](../journey/0015-a.md)", True),
    ("journey/0015-a.md 记了进度", True),               # 行首
    ("docs/journey/", False),                           # 提到目录本身是分层描述
    ("过程产物放 docs/journey/", False),
    ("journeys/0015", False),
    ("my-journey/0015-a.md", False),                    # 别的目录名以 journey 结尾
    ("user_journey/0015-a.md", False),
])
def test_dangling_journey_rule_shape(text: str, hit: bool):
    """指向 journey 文件的规则正反例：仓库路径与相对路径（`../`、`./`、行首或标点之后）都命中；目录名本身、别的以 journey
    结尾或打头的目录名不命中。"""
    assert bool(DANGLING_JOURNEY.search(text)) is hit, text


@pytest.mark.parametrize("text, hit", [
    ("进度见 WP3", True),
    ("WP-3 收尾", True),
    ("WP3-B 的结论", True),
    ("WP12a-2", True),
    ("WP-S 已完成", True),                              # 带连字符的单字母形态
    ("WPS 文档", False),                                # 连写的词不是编号
    ("WP 编号", False),                                 # 只提到这个说法
    ("WP-Sync", False),
])
def test_bare_wp_rule_shape(text: str, hit: bool):
    """裸 WP 编号的规则正反例：数字形态与带连字符的单字母形态命中；连写成词的 `WPS`、只提到「WP 编号」这个说法不命中。"""
    assert bool(BARE_WP.search(text)) is hit, text


def test_journey_files_are_outside_the_pointer_scan_surface():
    """journey 是暂存区、彼此引用合法：不在长期文档的扫描面里，归类为只拦本机坐标的 other-md。"""
    journeys = sorted(JOURNEY_DIR.glob("*.md"))
    assert journeys, "docs/journey/ 下没有文件，这条断言无从核对"
    assert not set(journeys) & set(long_term_docs())
    assert {classify(p) for p in journeys} == {"other-md"}


@pytest.mark.parametrize("doc", all_markdown(), ids=_rel)
def test_markdown_has_no_machine_coordinates(doc: Path):
    """全仓 markdown（含 journey 与工具说明，原文含行内代码）不写本机坐标：个人目录下的绝对路径、本地 clone 目录名只在产出机器上
    成立，对别的 contributor 是悬空的——文件写 repo 相对路径。"""
    hits = [f"{_rel(doc)}:{i}: {line.strip()[:110]}" for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1)
            if MACHINE_COORDINATE.search(line)]
    assert not hits, "本机坐标（只在产出机器上成立）——改成 repo 相对路径：\n" + "\n".join(hits)


# AI 侧扫描面收的 skill 文档：`.claude/skills/` 下一级目录里的 SKILL.md，与 skill 评测的 grader 提示
_SKILL_DOC = r"\.claude/skills/[^/\n]+/SKILL\.md|skills/gherkai-evals/grader-prompt\.md"


def test_ai_side_docs_take_only_tracked_skills():
    """AI 侧扫描面里的项目 skill 与 grader 提示恰是 git 已跟踪的那几份：本机装的、不入库的 skill 不在内，入库的那几份不漏。git
    列出的文件里至少有一份这样的文档，比对才有对象。"""
    tracked = _tracked_paths(".claude/skills", "skills/gherkai-evals", including=_SKILL_DOC)
    expected = {d for d in tracked if re.fullmatch(_SKILL_DOC, d)}
    from_skills = {d for d in map(_rel, ai_side_docs()) if d.startswith((".claude/skills/", "skills/"))}
    assert from_skills == expected, "AI 侧扫描面里的 skill 文档（左）与 git 已跟踪的 skill 文档（右）不同"


@pytest.mark.parametrize("doc", ai_side_docs(), ids=_rel)
def test_ai_side_docs_avoid_coined_compounds(doc: Path):
    """AI 侧文档口吻放开，但决策六形态②的自造复合词全仓不用（歧义不是效率）；讨论这些词本身的文档除外。"""
    hits = [f"{_rel(doc)}:{line_no}: {label} · {text}" for line_no, label, text in scan("ai-doc", doc)]
    assert not hits, "\n".join(hits)


@pytest.mark.parametrize("text, hit", [
    ("见 /Users/alice/repo/x.py", True),
    ("见 /home/ubuntu/gherkai/x.py", True),
    ("见 /Users/王伟/repo/x.py", True),                 # 名字可含非 ASCII
    ("file:///Users/alice/repo/", True),
    ("C:\\Users\\Alice\\repo", True),                  # Windows
    ("c:\\users\\alice\\repo", True),                  # 不分大小写
    ("C:\\\\Users\\\\Alice\\\\repo", True),            # 转义成两个反斜杠
    ("`yaozhou/` 指仓库根", True),                       # clone 目录名
    ("https://example.com/home/alice/profile", False),  # URL 路径不是个人目录
    ("容器内 /tmp/gherkai-run/<run_id>/ 与 /app", False),  # 容器布局是设计事实
    ("~/.cache/gherkai/cdk-context", False),           # 约定路径
    ("runtime/gherkai_runtime/compose.py", False),      # repo 相对路径
])
def test_machine_coordinate_rule_shape(text: str, hit: bool):
    """本机坐标规则的正反例：个人目录（含非 ASCII 名字、Windows 两种反斜杠写法）与 clone 目录名命中；URL 路径、容器布局、约定路径、repo 相对路径不命中。"""
    assert bool(MACHINE_COORDINATE.search(text)) is hit, text


def test_machine_coordinate_is_caught_inside_js_comments(tmp_path):
    """TS / JS 注释里反引号包着的路径也要拦（注释抽取会先遮蔽字符串，本机坐标另按注释原文扫）。"""
    f = tmp_path / "x.mts"
    f.write_text("const a = 1;\n// 参见 `/Users/alice/repo/file.ts`\n/* 块注释 /home/bob/x */\nconst u = \"https://h/home/alice/\";\n", encoding="utf-8")
    assert scan("code", f) == [(3, "本机坐标（个人目录下的绝对路径或 clone 目录名）", "块注释 /home/bob/x"),
                               (2, "本机坐标（个人目录下的绝对路径或 clone 目录名）", "参见 `/Users/alice/repo/file.ts`")]


def _imports_tool_notes(line: str) -> bool:
    return bool(TOOL_NOTES_IMPORT.search(re.sub(r"`[^`]*`", "`", line)))


def test_claude_md_import_line_follows_the_writing_constraint():
    """CLAUDE.md 里恰有一行按写法约束引入 `.claude/README.md`，被引入的文件在仓库里。"""
    lines = (REPO / "CLAUDE.md").read_text(encoding="utf-8").splitlines()
    hits = [line for line in lines if _imports_tool_notes(line)]
    assert len(hits) == 1, f"CLAUDE.md 里按写法约束引入 .claude/README.md 的行应恰有一行，实际 {len(hits)} 行（`@` 在行首或紧跟一个空格，路径之后直接是行尾）"
    assert (REPO / ".claude" / "README.md").is_file()


@pytest.mark.parametrize(("text", "hit"), [
    ("- 要点随本文加载：见 @.claude/README.md", True),
    ("@.claude/README.md", True),                       # 单独成行
    ("- 要点随本文加载： @.claude/README.md", True),
    ("- 要点随本文加载：@.claude/README.md", False),      # `@` 紧跟在全角冒号之后
    ("- 要点见 @.claude/README.md。", False),             # 路径之后不是行尾
    ("- 要点见 @.claude/README.md 后续说明", False),
    ("- 要点见 @.claude/README.md ", False),             # 行尾多一个空格
    ("- 要点见\t@.claude/README.md", False),             # `@` 前是制表符，不是空格
    ("- 引入写法是 `@.claude/README.md`", False),         # 写在反引号里
    ("- 要点见 @.claude/README.md`补充`", False),        # 路径之后紧跟一段反引号内容
    ("- 见 .claude/README.md", False),
])
def test_tool_notes_import_rule_shape(text: str, hit: bool):
    """写法约束的正反例：`@` 在行首或紧跟一个空格、路径之后直接是行尾才符合；紧跟标点或制表符、路径之后还有字符、写在反引号里都不符合。"""
    assert _imports_tool_notes(text) is hit, text

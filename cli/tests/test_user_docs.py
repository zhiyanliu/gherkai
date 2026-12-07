"""仓库内用户文档的护栏：`docs/user-guide/**`、根 `README.md`、`CHANGELOG.md`、演示材料 `docs/presentations/**`
（ADR 0045 决策一 / 六；产品面口径同 ADR 0039）。扫描面取 `_doc_rules.user_docs()`，与 hook 同源。

这些页面在 GitHub 上渲染、有仓库上下文，所以**允许相对链接**——但每个相对链接必须指向真实存在的文件；
读者是使用者与替使用者操作的 agent，所以**零内部指代**（禁词表与包 README 共用同一张 `_doc_rules.FORBIDDEN`），
且不把读者引到 contributor 侧 AI agent 的文档（ADR / CONTEXT / CLAUDE.md / journey / ai-eng）——那些不是给他们读的。
用词还要跟上词表：`CONTEXT.md` 已给出规范名的旧名（`_doc_rules.RETIRED_TERMS`）一个不留，两份清单逐词同源。
口吻表与形态①③启发式的适用范围由 `_doc_rules.wording_scope` 截取：CHANGELOG 已发行节与定稿口播稿（文件 SHA-256
等于同目录 manifest 所记，`_doc_rules.final_transcript`）是当时的原话、不回溯改写；退役表只豁免 CHANGELOG 已发行节，
内部指代与相对链接扫全篇。
另外 owner 表与页面文件一一对应：表里列的页必须存在、目录里的页必须登记，差集法两向都查。
图统一用 archify（ADR 0045 决策七）：`docs/diagrams/` 里 JSON 图源与导出 SVG 成对入库、图源零内部指代；
正文不再有 ```mermaid 块（两套图形态并存即漂移的开始）。
`test_default_model_ids_match_the_engine_constants` 的扫描面多带上随包 agent skill：默认模型 id 的披露面
横跨用户文档与 skill，真值在引擎常量，两边一起对着常量校才是完整差集（ADR 0044「现值」）。
"""
from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

import pytest
from _doc_rules import (ARROW, COLLOQUIAL, FORBIDDEN, NUMERIC_SHORTHAND, PRESENTATIONS, REPO, RETIRED_TERMS,
                        RETIRED_TERMS_WORDS, SYMBOL_PREDICATE, TRANSCRIPT_MANIFEST_KEYS, changelog_unreleased,
                        final_transcript, prose_lines, scan, skill_markdown_files, user_docs, wording_scope)
from _exits import WorkerExit, matching_text, process_exit, typed

USER_GUIDE = REPO / "docs" / "user-guide"
DIAGRAMS = REPO / "docs" / "diagrams"
ALL_DOCS = [REPO / "README.md", REPO / "CONTRIBUTING.md"] + sorted((REPO / "docs").rglob("*.md"))
USER_DOCS = user_docs()

LINK = re.compile(r"\]\(([^)\s]+)\)")
BUILDER_ONLY = re.compile(r"(^|/)(docs/adr|docs/journey|docs/ai-eng)(/|$)|(^|/)(CONTEXT\.md|CLAUDE\.md)$")


def _rel(p: Path) -> str:
    return str(p.relative_to(REPO))


@pytest.mark.parametrize("doc", USER_DOCS, ids=_rel)
def test_user_doc_has_no_internal_references(doc: Path):
    """内部指代扫全篇；口头语 / 用词表（含量词「档」）在 CHANGELOG 上只扫未发布段，定稿口播稿不扫。

    豁免理由见 `_doc_rules.changelog_unreleased` 与 `_doc_rules.final_transcript`：那是当时的原话，不回溯改写。
    """
    text = doc.read_text(encoding="utf-8")
    scanned = wording_scope(doc, text)
    cutoff = len(scanned.splitlines())  # 口头语表扫到这一行为止（截断保前缀，故行号与原文一致）
    hits = [f"{_rel(doc)}:{i}: {line.strip()[:120]}" for i, line in enumerate(text.splitlines(), 1)
            if FORBIDDEN.search(line) or (i <= cutoff and COLLOQUIAL.search(line))]
    assert not hits, "用户文档面向使用者：不写 ADR 编号 / 决策号 / 内部机制名 / 口头语：\n" + "\n".join(hits)


@pytest.mark.parametrize("doc", USER_DOCS, ids=_rel)
def test_user_doc_uses_current_terminology(doc: Path):
    """退役旧名一个不留：词表给了规范名的旧词若留在使用者面，同一概念在文档里就有两个名字。

    CHANGELOG 只查「未发布」段（见 `_doc_rules.changelog_unreleased`）——已发行节是当时的原话。定稿口播稿照查：
    它的豁免只覆盖口吻表与形态①③。
    """
    text = doc.read_text(encoding="utf-8")
    scanned = changelog_unreleased(text) if doc.name == "CHANGELOG.md" else text
    hits = [f"{_rel(doc)}:{i}: {line.strip()[:120]}" for i, line in enumerate(scanned.splitlines(), 1)
            if RETIRED_TERMS.search(line)]
    assert not hits, "用户文档里还有已退役的旧名，换成 CONTEXT.md 词表里的规范名：\n" + "\n".join(hits)


@pytest.mark.parametrize("doc", USER_DOCS, ids=_rel)
def test_user_doc_prose_has_no_symbolic_shorthand(doc: Path):
    """正文不把 = 当谓语、不写「退 N」、不用箭头（ADR 0045 决策六形态①③）；代码块与行内代码不算。

    读者含非技术的使用者：「job = scope」「命令退 2」「A → B」是程序式写法，改成完整句。CHANGELOG 只查未发布段，
    定稿口播稿不查（见 `_doc_rules.wording_scope`）。
    """
    text = doc.read_text(encoding="utf-8")
    scanned = wording_scope(doc, text)
    hits = []
    for line_no, line in prose_lines(scanned):
        if SYMBOL_PREDICATE.search(line):
            hits.append(f"{_rel(doc)}:{line_no}: 符号当谓语 · {line.strip()[:110]}")
        if NUMERIC_SHORTHAND.search(line):
            hits.append(f"{_rel(doc)}:{line_no}: 省略中心词的「退 N」 · {line.strip()[:110]}")
        if ARROW.search(line):
            hits.append(f"{_rel(doc)}:{line_no}: 正文箭头 · {line.strip()[:110]}")
    assert not hits, "用户文档正文写完整句（即 / 是 / 表示；退出码 N；然后 / 得到），符号留给代码块：\n" + "\n".join(hits)


def _link_targets(markdown: str) -> list[str]:
    """Markdown 渲染出来的全部链接与图片目标。用 CommonMark 解析器（markdown-it-py，开发依赖）而不是正则：引用式定义要按
    「不能打断段落」「可以跟在标题、列表项、围栏之后」「目标可以换行」等规则解析，代码块里的 `[x]: y` 不是定义，没被引用的定义
    不渲染也不算——正则逐条补这些规则补不完（同僚复核三轮各找出新的漏网形态）。按目标判断而不是按几种相对写法的黑名单匹配：
    黑名单漏掉的写法（不带 ./ 的目录路径、括号内带空格、引用式定义）到了 Releases 页面同样是死链。"""
    from markdown_it import MarkdownIt
    targets: list[str] = []

    def walk(tokens) -> None:
        for token in tokens:
            if token.type == "link_open":
                targets.append(token.attrGet("href") or "")
            elif token.type == "image":
                targets.append(token.attrGet("src") or "")
                continue  # 图片的子节点是替代文本，里面的链接写法不渲染
            if token.children:
                walk(token.children)

    walk(MarkdownIt("commonmark").parse(markdown))
    return targets


def test_link_target_extraction_covers_relative_forms():
    """提取器本身的护栏：同僚复核三轮列出的漏网与误报形态都要按 CommonMark 的渲染结果判——会渲染成链接的提出来，不会渲染成链接的不提。"""
    rendered = (
        "[引擎](engines/midscene/README.md) [指南]( docs/user-guide/README.md ) [a](./x.md) [b](../y.md) [c](https://e.com/p) [d](<docs/z.md>)\n\n"
        "[指南][g]\n\n[g]: docs/user-guide/README.md\n[h]: https://e.com/q \"标题\"\n\n[文档][h]\n\n"
        "> [引用块][q]\n>\n> [q]: docs/quoted.md\n\n"
        "### 修复\n[t]: docs/after-heading.md\n\n[标题后][t]\n\n"
        "- [l]: docs/in-list.md\n  升级步骤见[列表项][l]\n\n"
        "[m]:\n  docs/multiline.md\n\n[换行目标][m]\n\n"
        "![图](docs/pic.png) <https://e.com/auto>\n"
    )
    assert _link_targets(rendered) == [
        "engines/midscene/README.md", "docs/user-guide/README.md", "./x.md", "../y.md", "https://e.com/p", "docs/z.md",
        "docs/user-guide/README.md", "https://e.com/q", "docs/quoted.md", "docs/after-heading.md", "docs/in-list.md", "docs/multiline.md",
        "docs/pic.png", "https://e.com/auto",
    ]
    not_links = (
        "正文一行\n[错误]: 无法连接浏览器，请确认浏览器已启动。\n\n"      # 紧跟正文的定义形态是段落续行
        "> 连接失败时显示具体原因：\n> [错误]: 说明\n\n"
        "~~~text\n\n[x]: docs/in-fence.md\n~~~\n\n    [y]: docs/indented.md\n\n"  # 代码块
        "[unused]: docs/never-referenced.md\n\n"                             # 没被引用的定义不渲染
        "![[替代文本里的链接](docs/alt.md)](https://e.com/a.png)\n"           # 图片替代文本里的链接写法不渲染（图片本身是绝对地址）
    )
    assert _link_targets("![[替代文本里的链接](docs/alt.md)](https://e.com/a.png)\n") == ["https://e.com/a.png"]
    assert [t for t in _link_targets(not_links) if not _absolute(t)] == []
    assert [t for t in _link_targets(rendered) if not _absolute(t)] == [
        "engines/midscene/README.md", "docs/user-guide/README.md", "./x.md", "../y.md", "docs/z.md", "docs/user-guide/README.md",
        "docs/quoted.md", "docs/after-heading.md", "docs/in-list.md", "docs/multiline.md", "docs/pic.png",
    ]


def _absolute(target: str) -> bool:
    return target.startswith(("https://", "http://", "mailto:", "#"))


def test_changelog_uses_absolute_links_only():
    """CHANGELOG 全文只写绝对 URL（ADR 0039）：Release 正文由发布脚本直接截取本版那一节、不改写链接，相对链接到了 Releases 页面就是死链。
    按链接目标判断（行内与引用式都算），不按相对写法的黑名单。"""
    text = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    relative = [t for t in _link_targets(text) if not _absolute(t)]
    assert relative == [], f"CHANGELOG 里有相对链接（改成 https://github.com/zhiyanliu/gherkai/blob/HEAD/<path>）：{relative}"


def test_retired_terms_are_all_in_the_glossary():
    """护栏的退役词表是词表各条 `_Avoid_` 的子集：两份清单同源，禁词才有「规范名是什么」的出处。

    差集单向即够：`_Avoid_` 比护栏宽（不少旧名只在 AI 侧文档里留着、未列入使用者面禁词），
    反向差集会把那批正常项报成红。
    """
    glossary = REPO / "CONTEXT.md"
    avoid = [line for line in glossary.read_text(encoding="utf-8").splitlines() if line.startswith("_Avoid_")]
    assert avoid, "CONTEXT.md 里扫不到 `_Avoid_` 行——词表格式换了？先修扫描面，别让护栏空转"
    orphans = [w for w in RETIRED_TERMS_WORDS if not any(w in line for line in avoid)]
    assert not orphans, ("这些词在 `_doc_rules.RETIRED_TERMS_WORDS` 里禁着，但 CONTEXT.md 没有哪条把它列进 "
                         f"`_Avoid_`（先在词表对应条落下旧名，规范名才有出处）：{orphans}")


@pytest.mark.parametrize("doc", USER_DOCS, ids=_rel)
def test_user_doc_links_resolve_and_stay_in_user_land(doc: Path):
    text = doc.read_text(encoding="utf-8")
    broken, leaks = [], []
    for i, line in enumerate(text.splitlines(), 1):
        for target in LINK.findall(line):
            if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue  # 外部 URL / 页内锚点
            path_part = target.split("#", 1)[0]
            resolved = (doc.parent / path_part).resolve()
            if not resolved.exists():
                broken.append(f"{_rel(doc)}:{i}: {target}")
                continue
            if BUILDER_ONLY.search(str(resolved.relative_to(REPO)).replace("\\", "/")):
                leaks.append(f"{_rel(doc)}:{i}: {target}")
    assert not broken, "相对链接指向不存在的文件：\n" + "\n".join(broken)
    assert not leaks, "用户文档不把读者引到 contributor 侧 AI agent 的文档（ADR / CONTEXT / CLAUDE.md / journey / ai-eng）：\n" + "\n".join(leaks)


def test_user_guide_index_matches_directory():
    """owner 表（docs/user-guide/README.md）与目录里的页一一对应：两向差集。"""
    index = (USER_GUIDE / "README.md").read_text(encoding="utf-8")
    listed = set(re.findall(r"\]\(\./([a-z0-9-]+\.md)\)", index))
    present = {p.name for p in USER_GUIDE.glob("*.md")} - {"README.md"}
    assert listed == present, f"owner 表列了但目录没有：{sorted(listed - present)}；目录有但表里没登记：{sorted(present - listed)}"


def test_diagram_sources_and_exports_come_in_pairs():
    """docs/diagrams/<name>.json（图源）与 <name>.svg（导出）成对：缺任一半即视为不同步（HTML 默认不入库，只有发布到 Pages 的交互图入库，见 test_published_interactive_html_is_tracked_and_indexed）。"""
    jsons = {p.stem for p in DIAGRAMS.glob("*.json")}
    svgs = {p.stem for p in DIAGRAMS.glob("*.svg")}
    assert jsons == svgs, f"有图源没导出：{sorted(jsons - svgs)}；有导出没图源：{sorted(svgs - jsons)}"
    assert (DIAGRAMS / "index.html").is_file(), "缺 docs/diagrams/index.html（Pages 站点首页）"


def test_published_interactive_html_is_tracked_and_indexed():
    """交互 HTML 只对发布到 Pages 的图入库：git 跟踪的每个 <name>.html 必须有同名图源，且在 index.html 里有链接
    （发布由 .gitignore 白名单、index 链接与 HTML 入库三件事组成，三者同 commit）。"""
    # 环境照搬测试进程的：git 读到的仓库、索引与配置与开发者在同一个环境里执行 git 时相同（GIT_DIR、GIT_INDEX_FILE 一类变量照样生效）
    listed = process_exit(["git", "-C", str(REPO), "ls-files", "docs/diagrams/*.html"], env=os.environ)
    # 列出的是随提交而变的仓库内容，标准输出按要素比：各个路径每个一行
    assert typed(listed) == WorkerExit(0, matching_text(r"(?:[^\n]+\n)*"), "")
    published = {Path(t).stem for t in listed.out.split("\n") if t and Path(t).name != "index.html"}
    index = (DIAGRAMS / "index.html").read_text(encoding="utf-8")
    linked = set(re.findall(r'href="\./([a-z0-9-]+)\.html"', index))
    jsons = {p.stem for p in DIAGRAMS.glob("*.json")}
    assert published <= jsons, f"入库的交互 HTML 没有图源：{sorted(published - jsons)}"
    assert published == linked, f"入库了但 index.html 没链：{sorted(published - linked)}；index 链了但没入库：{sorted(linked - published)}"


@pytest.mark.parametrize("spec", sorted(DIAGRAMS.glob("*.json")), ids=lambda p: p.name)
def test_diagram_source_has_no_internal_references(spec: Path):
    """图源里的文字会原样进 SVG / 站点，读者含使用者：零 ADR 编号 / 决策号 / 内部机制名 / 退役旧名。"""
    text = spec.read_text(encoding="utf-8")
    hits = [f"{_rel(spec)}:{i}: {line.strip()[:120]}" for i, line in enumerate(text.splitlines(), 1)
            if FORBIDDEN.search(line) or COLLOQUIAL.search(line) or RETIRED_TERMS.search(line)
            or SYMBOL_PREDICATE.search(line) or NUMERIC_SHORTHAND.search(line)]
    assert not hits, ("图源不得含内部指代、口头语 / 隐喻、退役旧名或 = / 「退 N」式缩写（图上的字读者直接看到，改图源后记得重导 SVG）：\n"
                      + "\n".join(hits))


def test_no_mermaid_blocks_remain():
    """图统一 archify：正文里不再有 ```mermaid 块（README / CONTRIBUTING / docs/**）。"""
    hits = [f"{_rel(doc)}:{i}" for doc in ALL_DOCS for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1)
            if line.strip().startswith("```mermaid")]
    assert not hits, "仍有 mermaid 块，按 ADR 0045 决策七 转成 docs/diagrams 的 archify 图：\n" + "\n".join(hits)


@pytest.mark.parametrize("spec", sorted(DIAGRAMS.glob("*.json")), ids=lambda p: p.name)
def test_diagram_exports_match_their_sources(spec: Path):
    """导出的 SVG 末尾带 `gherkai:source-sha256=<sha256(json)>` 指纹（tools/build_diagrams.mjs 写入）：
    改了 JSON 图源没重导 SVG 在 CI 里就红（mtime 在 git checkout 后无意义，故用内容指纹）。"""
    import hashlib
    svg = spec.with_suffix(".svg")
    assert svg.is_file(), f"缺 {svg.name}"
    want = hashlib.sha256(spec.read_bytes()).hexdigest()
    tail = svg.read_bytes()[-200:].decode("utf-8", "replace")
    m = re.search(r"gherkai:source-sha256=([0-9a-f]{64})", tail)
    assert m, f"{svg.name} 末尾没有图源指纹——用 tools/build_diagrams.mjs 重导（不要手工改 SVG）"
    assert m.group(1) == want, f"{svg.name} 是旧图源导出的：运行 node tools/build_diagrams.mjs docs/diagrams/{spec.name}"


def test_diagram_skill_points_at_the_method():
    """作图入口是项目级 skill `.claude/skills/doc-diagram/SKILL.md`，它只指向方法文档 docs/ai-eng/diagram-authoring.md 与
    构建脚本，不复述规则（规则单一真源在方法文档；ADR 0045 决策七）。"""
    skill = REPO / ".claude" / "skills" / "doc-diagram" / "SKILL.md"
    method = REPO / "docs" / "ai-eng" / "diagram-authoring.md"
    assert skill.is_file() and method.is_file(), "缺作图 skill 入口或方法文档"
    body = skill.read_text(encoding="utf-8")
    assert "docs/ai-eng/diagram-authoring.md" in body and "tools/build_diagrams.mjs" in body, "skill 须指向方法文档与构建脚本"
    assert body.count("\n") < 12, "skill 入口只放指令与指针（不复述方法，免同步漂移）"


# ── 默认模型 id：从 code 常量校用户面（ADR 0044「现值」）────────────────────────────────────

NOVA_CONSTANTS = REPO / "engines" / "novaact" / "gherkai_worker_novaact" / "lib" / "constants.py"
MIDSCENE_CONSTANTS = REPO / "engines" / "midscene" / "src" / "lib" / "agentcore-sigv4.mts"

# 模型 id 的书写形态，按引擎分。只认**完整 id**：Midscene 家族推断表里的片段（`openai.gpt-6` /
# `qwen.qwen3-vl`）与不带版本的别名（`nova-act-preview`）不是默认值的候选，进扫描面只会制造假红。
MODEL_ID_SHAPES = {
    "novaact": re.compile(r"nova-act-v[0-9][0-9a-z.-]*"),
    "midscene": re.compile(r"(?:us|eu|apac|global)\.openai\.[a-z0-9][a-z0-9.-]*"
                           r"|(?:(?:us|eu|apac|global)\.)?qwen\.qwen3-vl-[0-9a-z-]+"),
}
# 「这个 id 不是在讲默认」的框定词：替代值（换成 / 设为 / 例如）与历史值（原默认 / 曾 / 此前）。
NON_DEFAULT_MARKERS = re.compile(r"换成|换到|改成|设为|设成|原默认|原来的|此前|曾|不再|如\s*`")
_MARKER_WINDOW = 16          # 框定词只在紧贴 id 前的这么多字里才算（同一行更远处的词管的是别的 id）
_CLAUSE_END = re.compile(r"[，。；：|]")   # 从句边界：框定词管不过它（「、」是列举分隔、不切）
_LIST_SEP_ONLY = re.compile(r"[`、,，/或\s]*")  # 列举分隔符：`A`、`B` 里的 B 沿用 A 的框定


def _default_model_claims(line: str, shape: re.Pattern[str]) -> list[str]:
    """一行里被当成「默认模型」讲的那些 id。

    判据反着来——**没有非默认框定即算默认语境**：描述默认值的写法太多（「默认模型」「默认值是」
    「默认锁定」「改为」、表格里干脆只有一列表头写着默认），逐种正则必漏；替代值与历史值反而总带
    明确的框定词，枚举得完。漏判的方向因此是「多查一处」而不是「漏查一处」。
    """
    out, pos, framed = [], 0, False
    for m in shape.finditer(line):
        gap = line[pos:m.start()]
        near = _CLAUSE_END.split(gap)[-1][-_MARKER_WINDOW:]   # 同一从句内、紧贴 id 前的那一小段
        if NON_DEFAULT_MARKERS.search(near):
            framed = True
        elif not _LIST_SEP_ONLY.fullmatch(gap):
            framed = False       # 隔着实义文字即为新的一句，框定不延续
        if not framed:
            out.append(m.group(0).rstrip(".-"))
        pos = m.end()
    return out


def _default_model_ids() -> dict[str, str]:
    """两引擎的默认模型 id 即各自 code 常量的缺省值（env 覆盖的那一半与文档无关）。"""
    nova = re.search(r"""MODEL_ID\s*=\s*os\.environ\.get\(\s*["']NOVA_MODEL_ID["']\s*,\s*["']([^"']+)["']""",
                     NOVA_CONSTANTS.read_text(encoding="utf-8"))
    midscene = re.search(r"""export const DEFAULT_MODEL\s*=\s*["']([^"']+)["']""",
                         MIDSCENE_CONSTANTS.read_text(encoding="utf-8"))
    assert nova and midscene, ("取不到引擎默认模型常量（常量写法变了？）——先修这里的抽取式，"
                              f"别让护栏空转：{_rel(NOVA_CONSTANTS)} / {_rel(MIDSCENE_CONSTANTS)}")
    return {"novaact": nova.group(1), "midscene": midscene.group(1)}


def test_default_model_ids_match_the_engine_constants():
    """换默认模型时漏改某份用户面文档即红：默认模型 id 的真值是引擎常量，披露面有十来处、靠人一次改齐。

    扫描面是用户文档（CHANGELOG 只扫未发布段，已发行节是发行当时的原话）与随包 agent skill；
    新增披露面（新页面、skill 新 reference）自动进面，不必维护清单。历史值与替代值由框定词放行，
    见 `_default_model_claims`。code 侧另有两引擎各自的单测把默认常量钉在字面量上作升级闸门
    （midscene 的 `DEFAULT_MODEL` 断言、nova 的 `--capabilities` 自报断言，换默认得连它们一起改），
    本护栏只管文档面跟上常量，两层不重叠。
    """
    defaults = _default_model_ids()
    surfaces: list[tuple[Path, str]] = []
    for doc in USER_DOCS:
        text = doc.read_text(encoding="utf-8")
        surfaces.append((doc, changelog_unreleased(text) if doc.name == "CHANGELOG.md" else text))
    skills = skill_markdown_files()
    surfaces += [(p, p.read_text(encoding="utf-8")) for p in skills]

    stale: list[str] = []
    stated: dict[str, set[Path]] = {engine: set() for engine in MODEL_ID_SHAPES}
    for path, text in surfaces:
        for i, line in enumerate(text.splitlines(), 1):
            for engine, shape in MODEL_ID_SHAPES.items():
                for model_id in _default_model_claims(line, shape):
                    if model_id == defaults[engine]:
                        stated[engine].add(path)
                    else:
                        stale.append(f"{_rel(path)}:{i}: {model_id}（{engine} 现默认 = {defaults[engine]}）: "
                                     f"{line.strip()[:100]}")
    assert not stale, ("这些地方把旧模型 id 当默认在讲（换默认时漏改，或该给它「原默认 / 换成 / 例如」的框定）：\n"
                       + "\n".join(stale))

    blind = [f"{engine} 的默认 id {defaults[engine]} 在{where}一处都没出现"
             for engine in MODEL_ID_SHAPES
             for where, group in (("用户文档", set(USER_DOCS)), ("随包 skill", set(skills)))
             if not (stated[engine] & group)]
    assert not blind, "护栏空转（默认模型 id 的披露面消失了？先确认是有意删除，再改扫描面）：\n" + "\n".join(blind)


def test_scan_checks_internal_references_across_the_whole_changelog(tmp_path):
    """hook 与提交闸门用的 `scan("user-doc", …)` 与本文件口径一致：内部指代扫 CHANGELOG 全篇（已发行节也不豁免），
    口头语与退役旧名只扫未发布段（见 `_doc_rules.changelog_unreleased`）。"""
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# 变更记录\n\n## [Unreleased]\n\n- 新增一项。\n\n## [1.0.0]\n\n- 见 ADR 0039。\n- 跑一遍即可。\n",
                         encoding="utf-8")
    assert scan("user-doc", changelog) == [(9, "内部指代", "- 见 ADR 0039。")]


# ── 演示材料的定稿口播稿（ADR 0045 决策六「演示材料的定稿口播稿」条）──────────────────────────────

def test_presentation_manifests_record_their_transcripts():
    """每份演示材料的 manifest 记着同目录口播稿的 SHA-256：键缺了，定稿口播稿的豁免就悄悄失效、整份按普通用户文档扫。

    只断言键在、形态对，不断言哈希相等：口播改写后尚未重新配音时哈希本就不等，那时整份照扫是设计内的状态。
    """
    manifests = sorted(PRESENTATIONS.glob("*/manifest.json"))
    assert manifests, "docs/presentations/ 下找不到 manifest.json——目录结构变了？先修扫描面，别让护栏空转"
    import json
    missing = []
    for manifest in manifests:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for name, key in TRANSCRIPT_MANIFEST_KEYS.items():
            if (manifest.parent / name).is_file() and not re.fullmatch(r"[0-9a-f]{64}", str(data.get(key, ""))):
                missing.append(f"{_rel(manifest)}: 缺 {key}（{name} 的 SHA-256）")
    assert not missing, "演示材料的 manifest 要记口播稿的 SHA-256（交付时按定稿文件计算）：\n" + "\n".join(missing)


def test_final_transcript_exemption_follows_the_manifest_hash(tmp_path):
    """定稿口播稿免扫口吻表与形态①③，退役表、内部指代与悬空指针照扫；文件一改、哈希不等，整份照扫。"""
    import hashlib
    import json
    narration = tmp_path / "narration.md"
    manifest = tmp_path / "manifest.json"
    narration.write_text("# 口播\n\n测试自动跑起来之后，A → B。\n\n见 ADR 0039。\n\n进度见 WP3。\n\n打开深链。\n",
                         encoding="utf-8")
    manifest.write_text(json.dumps({"narration_sha256": hashlib.sha256(narration.read_bytes()).hexdigest()}),
                        encoding="utf-8")
    assert final_transcript(narration) and wording_scope(narration, narration.read_text(encoding="utf-8")) == ""
    assert scan("user-doc", narration) == [(5, "内部指代", "见 ADR 0039。"), (9, "退役旧名", "打开深链。"),
                                           (7, "裸 WP 编号", "进度见 WP3。")]

    narration.write_text(narration.read_text(encoding="utf-8") + "\n新写的一句。\n", encoding="utf-8")
    assert not final_transcript(narration)
    assert scan("user-doc", narration) == [
        (5, "内部指代", "见 ADR 0039。"), (3, "口头语或自造复合词", "测试自动跑起来之后，A → B。"), (9, "退役旧名", "打开深链。"),
        (3, "正文箭头", "测试自动跑起来之后，A → B。"), (7, "裸 WP 编号", "进度见 WP3。")]


@pytest.mark.parametrize("flag, label", [("--config", "`--config FILE`"), ("--steps-dir", "`--steps-dir DIR`")])
def test_cross_command_option_rows_list_exactly_the_commands_that_have_the_option(flag, label):
    """configuration.md 跨命令选项表里 `--config FILE` 与 `--steps-dir DIR` 两行的「出现在」一列，与 argparse 按差集对照：列出的命令恰是
    带这个选项的子命令（不含使用方不直接调用的、以下划线开头的入口）；`--config` 另对照读项目配置文件的命令名单
    `settings.CONFIG_COMMANDS`。有命令开始读配置文件或加上 `--steps-dir` 而这一页没有跟上，或这一页多列了命令，即红。"""
    from gherkai_cli import __main__ as m
    from gherkai_cli import settings

    parser = m._build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    having = {name for name, p in sub.choices.items()
              if not name.startswith("_") and any(flag in a.option_strings for a in p._actions)}
    rows = [line for line in (USER_GUIDE / "configuration.md").read_text(encoding="utf-8").splitlines()
            if line.startswith(f"| {label} |")]
    assert len(rows) == 1, f"configuration.md 里应恰有一行 {label}"
    listed = set(re.findall(r"`([a-z][a-z-]*)`", rows[0].split("|")[2]))
    assert listed == having, f"{label} 一行列出的命令与 argparse 不符：多列 {sorted(listed - having)}，漏列 {sorted(having - listed)}"
    if flag == "--config":
        assert having == set(settings.CONFIG_COMMANDS)


def test_supported_filesystem_list_in_user_docs_matches_the_code():
    """本机后端支持的文件系统清单的真值在 `run_dir.ALLOWED_FILESYSTEMS`（ADR 0054 决策四）：用户文档里照写的那一句由它拼出，
    清单改了而文档没有跟上即红。扫描面是讲报告目录要求的那一页与 CHANGELOG 的未发布段。"""
    from gherkai_cli.__main__ import _allowed_filesystems_text

    phrase = _allowed_filesystems_text()
    page = (REPO / "docs" / "user-guide" / "running-and-results.md").read_text(encoding="utf-8")
    unreleased = changelog_unreleased((REPO / "CHANGELOG.md").read_text(encoding="utf-8"))
    assert phrase in page, f"running-and-results.md 里支持的文件系统清单应是：{phrase}"
    assert phrase in unreleased, f"CHANGELOG.md 未发布段里支持的文件系统清单应是：{phrase}"


def test_troubleshooting_quotes_the_cloud_copyable_command_sentences_as_the_cli_prints_them():
    """排障篇逐字引用的两句说明，真值在命令行入口：`submit --backend cloud` 建 run 结果不确定的那一句（`_cloud_create_uncertain`）连同
    命令里没有 profile 时命令之后的提醒，与云端找不到 run 时括号里的那一句（`_cloud_run_not_found`）。用占位值渲染，把 run 标识、
    原错误与 `gherkai status` 之后的命令换成「…」，与表格里的引文比对；句子改了而排障篇没有跟上即红。引文取命令里带着 profile 的形态，
    没有 profile 的形态另渲染一次，核它与引文只差「查看」之后的那句提醒（排障篇在引文之后注明了这一点）。"""
    from gherkai_cli import __main__ as m
    from gherkai_runtime import compose

    page = (USER_GUIDE / "troubleshooting.md").read_text(encoding="utf-8")
    given = compose.resolve_cloud_target(prefix="p-", region="r-1", profile="x")  # 命令行给的 profile：命令里带着它，没有提醒
    line = m._cloud_create_uncertain("RUN", "CAUSE", target=given, report_dir="d", tunneled=False)
    quoted = (line.replace(m._status_cmd("RUN", cloud=given, report_dir="d"), "gherkai status …")
              .replace("RUN", "…").replace("（CAUSE）", "（…）"))
    assert f"| `{quoted}`（命令里没有 profile 时，「查看」之后另有一句括号里的提醒，见处置一列） |" in page
    # 命令里没有 profile 时的那句提醒：排障篇引用它，命令行在「查看」之后写出它
    reminder = "（这条命令没有带 profile，请在环境变量与这次提交时相同的终端里、同一个项目目录下执行，提交时给过 --config 的照样带上）"
    assert f"「{reminder}」" in page
    bare = compose.resolve_cloud_target(prefix="p-", region="r-1", profile=None)  # 没有给 profile：与引文只差「查看」之后的提醒
    bare_line = m._cloud_create_uncertain("RUN", "CAUSE", target=bare, report_dir="d", tunneled=False)
    assert f"查看{reminder}；" in bare_line
    assert (bare_line.replace(m._PROFILE_FROM_TERMINAL_REMINDER, "")
            .replace(m._status_cmd("RUN", cloud=bare, report_dir="d"), "gherkai status …")
            .replace("RUN", "…").replace("（CAUSE）", "（…）")) == quoted
    assert f"`{m._cloud_run_not_found('RUN').split('RUN', 1)[1]}`" in page

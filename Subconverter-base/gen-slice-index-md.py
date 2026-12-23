#!/usr/bin/env python3
"""按「大表分组 ↔ 切片文件」对应关系生成 *.md 索引（Domestic / PROXY 等）。

对应关系用域名子集匹配确定：切片的规则集属于大表某个 `## > 分组`。
标题用大表分组名（权威），链接指向切片，子项列出切片内的 `## >>` 子分组。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, List, Set, Tuple

REPO = Path(__file__).resolve().parent.parent
RULE_RE = re.compile(r"^(DOMAIN|DOMAIN-SUFFIX|DOMAIN-KEYWORD|DOMAIN-REGEX|IP-CIDR|IP-CIDR6),", re.I)
GH = "https://github.com/LM-Firefly/Rules/blob/master"

EMOJI_RE = re.compile(
    "^[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0001F1E6-\U0001F1FF\uFE0F\u200D]+\\s*"
)


def clean_name(raw: str) -> str:
    s = raw.strip().lstrip("#").strip()
    s = s.lstrip(">").strip()
    s = EMOJI_RE.sub("", s).strip()
    return s


# 导航标记：`>` 层级信号，兼容单/双井号（仓库里 `## >>` 与 `# >>` 混用标注子分组）
NAV_RE = re.compile(r"^#+\s*(>+)\s*\S")


def header_level(line: str):
    """`#+ >+ 名称` 返回 > 的个数（1/2…）；`## 段名`（无 >）返回 0；其余返回 None。"""
    s = line.strip()
    m = NAV_RE.match(s)
    if m:
        return len(m.group(1))
    if s.startswith("##"):
        after = s[2:].strip()
        if after and not after.startswith(">"):
            return 0
    return None


def rule_values(lines: List[str]) -> Set[str]:
    out: Set[str] = set()
    for line in lines:
        s = line.strip()
        if not RULE_RE.match(s):
            continue
        rtype, value = s.split(",", 1)
        value = value.strip()
        if rtype.upper() in ("IP-CIDR", "IP-CIDR6") and value.lower().endswith(",no-resolve"):
            value = value[:-len(",no-resolve")].rstrip()
        if value:
            out.add(value.lower())
    return out


def parse_big_groups(big: Path) -> List[Tuple[str, Set[str]]]:
    """返回大表顶级分组 [(分组名, 域名集合)]，按文件顺序。"""
    lines = big.read_text(encoding="utf-8", errors="ignore").splitlines()
    groups: List[Tuple[str, List[str]]] = []
    cur_name = None
    cur_lines: List[str] = []
    for line in lines:
        lv = header_level(line)
        if lv == 1:  # 新顶级分组
            if cur_name is not None:
                groups.append((cur_name, cur_lines))
            cur_name = clean_name(line)
            cur_lines = []
        elif lv is not None and lv <= 0:  # 顶级段，结束当前分组
            if cur_name is not None:
                groups.append((cur_name, cur_lines))
                cur_name = None
                cur_lines = []
        elif cur_name is not None:
            cur_lines.append(line)
    if cur_name is not None:
        groups.append((cur_name, cur_lines))
    return [(n, rule_values(ls)) for n, ls in groups]


def slice_info(path: Path) -> Tuple[Set[str], List[str]]:
    """返回切片 (域名集合, 子分组名列表)。

    子分组判定按最浅层级：唯一最浅标题视为主标题（丢弃），其余更深的为子分组；
    若多个标题并列最浅（如 AppleMedia 全是 `## >>`，主标题来自大表分组），则全部视为子分组。
    """
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    headers = [l for l in lines if (header_level(l) or 0) >= 1]
    if not headers:
        return rule_values(lines), []
    levels = [header_level(h) or 0 for h in headers]
    min_level = min(levels)
    if levels.count(min_level) == 1:
        subs = [clean_name(h) for h, lv in zip(headers, levels) if lv > min_level]
    else:
        subs = [clean_name(h) for h in headers]
    subs = [s for s in subs if s]
    return rule_values(lines), subs


def section_title(big: Path) -> str:
    for line in big.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if s.startswith("##"):
            s = s.lstrip("#").strip()
            # 首个标题若是 `> 分组` 导航标记，说明大表没有文档级标题，退回文件名
            return big.stem if s.startswith(">") else s
    return big.stem


def first_header(path: Path) -> str:
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.strip().startswith("##"):
            return line
    return ""


# 内联进大表、但仍由各自 *.md 索引的区块：生成该大表的 md 时跳过，
# 否则按域名重叠配对会把属于原列表的切片错配到这个副本分组下。
SKIP_GROUPS = {
    # PROXY.list 内联了 Developer.list 的整块内容（Developer.md 索引）
    "PROXY.list": {"Developer", "Dev-Others"},
}


def generate(big_rel: str, slice_paths: List[Path]) -> str:
    from collections import defaultdict

    big = REPO / big_rel
    skip = SKIP_GROUPS.get(big_rel, set())
    groups = [g for g in parse_big_groups(big) if g[0] not in skip]

    slices = sorted(slice_paths)
    slice_dom: Dict[Path, Set[str]] = {}
    slice_subs: Dict[Path, List[str]] = {}
    slice_best: Dict[Path, int] = {}
    for sp in slices:
        dom, subs = slice_info(sp)
        slice_dom[sp] = dom
        slice_subs[sp] = subs
        best_i, best_score = -1, 0
        for i, (_, gdom) in enumerate(groups):
            score = len(dom & gdom)
            if score > best_score:
                best_i, best_score = i, score
        slice_best[sp] = best_i if best_score > 0 else -1

    # 每个大表分组按重叠量降序排其候选切片；第一个为主切片（标题用分组名）
    group_slices: Dict[int, List[Path]] = defaultdict(list)
    for sp in slices:
        if slice_best[sp] >= 0:
            group_slices[slice_best[sp]].append(sp)
    for gi, sps in group_slices.items():
        sps.sort(key=lambda s: len(slice_dom[s] & groups[gi][1]), reverse=True)

    def entry(title: str, sp: Path) -> List[str]:
        url = f"{GH}/{sp.relative_to(REPO).as_posix()}"
        rows = [f"- # [{title}]({url})"]
        for sub in slice_subs.get(sp, []):
            if sub and sub.lower() != title.lower():
                rows.append(f"  - ## {sub}")
        return rows

    out: List[str] = [section_title(big)]
    emitted: Set[Path] = set()
    used_titles: Set[str] = set()

    def unique_title(preferred: str, sp: Path) -> str:
        """标题去重：重名时退回文件名，仍冲突则追加序号。"""
        t = preferred or sp.stem
        if t not in used_titles:
            used_titles.add(t)
            return t
        t = sp.stem
        if t not in used_titles:
            used_titles.add(t)
            return t
        k = 2
        while f"{t} ({k})" in used_titles:
            k += 1
        t = f"{t} ({k})"
        used_titles.add(t)
        return t

    for i, (gname, _) in enumerate(groups):
        for j, sp in enumerate(group_slices.get(i, [])):
            title = gname if j == 0 else (clean_name(first_header(sp)) or sp.stem)
            out.extend(entry(unique_title(title, sp), sp))
            emitted.add(sp)
    for sp in slices:  # 无任何重叠的切片（空规则等）
        if sp not in emitted:
            print(f"[warn] 未匹配到大表分组: {sp.relative_to(REPO).as_posix()}", file=sys.stderr)
            title = clean_name(first_header(sp)) or sp.stem
            out.extend(entry(unique_title(title, sp), sp))

    return "\n\n".join(out) + "\n"


def main():
    targets = [
        ("AI-Oversea.list", sorted((REPO / "AI-Oversea").rglob("*.list")), "AI-Oversea.md"),
        ("Domestic.list", sorted((REPO / "Domestic-Services").rglob("*.list")), "Domestic.md"),
        ("PROXY.list", sorted((REPO / "PROXY").rglob("*.list")), "PROXY.md"),
        # GlobalMedia 聚合 Global-Services/* 与 Apple/AppleMedia.list（跨目录切片）
        ("GlobalMedia.list",
         sorted((REPO / "Global-Services").rglob("*.list")) + [REPO / "Apple" / "AppleMedia.list"],
         "GlobalMedia.md"),
    ]
    for big_rel, slice_paths, md in targets:
        content = generate(big_rel, slice_paths)
        (REPO / md).write_text(content, encoding="utf-8")
        print(f"生成 {md}（{content.count('- # [')} 个切片条目）")
    # Apple / Game 是文件级索引（标题=文件名，子分组=切片内所有标题）
    for section_src, slice_dir, md in [
        ("Apple.list", "Apple", "Apple.md"),
        ("Game.list", "Game", "Game.md"),
    ]:
        content = generate_file_based(section_src, slice_dir)
        (REPO / md).write_text(content, encoding="utf-8")
        print(f"生成 {md}（文件级，{content.count('- # [')} 个切片条目）")
    mirror_to_rulesets()


def generate_file_based(section_src: str, slice_dir: str) -> str:
    out: List[str] = [section_title(REPO / section_src)]
    for sp in sorted((REPO / slice_dir).glob("*.list")):
        name = sp.stem
        url = f"{GH}/{sp.relative_to(REPO).as_posix()}"
        out.append(f"- # [{name}]({url})")
        for line in sp.read_text(encoding="utf-8", errors="ignore").splitlines():
            lv = header_level(line)
            if lv and lv >= 1:
                sub = clean_name(line)
                if sub and sub.lower() != name.lower():
                    out.append(f"  - ## {sub}")
    return "\n\n".join(out) + "\n"


# 根 .md 镜像进 Clash-RuleSet-Classical / -MRS（仅改写链接目标）
MD_NAMES = ["Apple.md", "Game.md", "AI-Oversea.md", "GlobalMedia.md", "Domestic.md", "PROXY.md"]
LINK_RE = re.compile(r"blob/master/([^)]+)\.list\)")


def mirror_to_rulesets():
    unresolved: List[str] = []

    def mrs_repl(m: "re.Match") -> str:
        sub = m.group(1)
        base = REPO / "Clash-RuleSet-MRS" / sub
        dom = base.with_name(base.name + ".domain.mrs")
        ip = base.with_name(base.name + ".ipcidr.mrs")
        if dom.exists():
            ext = ".domain.mrs"
        elif ip.exists():
            ext = ".ipcidr.mrs"
        else:
            ext = ".domain.mrs"
            unresolved.append(sub)
        return f"blob/master/Clash-RuleSet-MRS/{sub}{ext})"

    for md in MD_NAMES:
        root_md = REPO / md
        if not root_md.exists():
            continue
        text = root_md.read_text(encoding="utf-8")
        classical = LINK_RE.sub(r"blob/master/Clash-RuleSet-Classical/\1.yaml)", text)
        (REPO / "Clash-RuleSet-Classical" / md).write_text(classical, encoding="utf-8")
        mrs = LINK_RE.sub(mrs_repl, text)
        (REPO / "Clash-RuleSet-MRS" / md).write_text(mrs, encoding="utf-8")
        print(f"镜像 {md} -> Classical / MRS")
    if unresolved:
        print(f"[warn] MRS 无对应 .mrs（回退 .domain.mrs）: {len(unresolved)} 处 -> " + ", ".join(sorted(set(unresolved))[:20]))


if __name__ == "__main__":
    main()

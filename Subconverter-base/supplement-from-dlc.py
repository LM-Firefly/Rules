#!/usr/bin/env python3
"""Supplement this repo's Clash rule lists with v2fly/domain-list-community (dlc).

分流逻辑：本仓库的 .list 规则按 `## > 分组` 组织（Netflix / Google / Adobe …），
dlc 的 `data/` 目录同样按服务/厂商分类（netflix / google / adobe …）。本脚本依据
`dlc-mapping.json` 把 dlc 分类解析为 Clash 规则，对照本仓库**全量**已有规则去重，
仅把缺失的域名就地补全到对应 .list 文件的对应分组末尾。

dlc 条目 -> Clash 规则映射：
  domain:x / 裸 x   -> DOMAIN-SUFFIX,x
  full:x            -> DOMAIN,x
  keyword:x         -> DOMAIN-KEYWORD,x
  regexp:x          -> DOMAIN-REGEX,x

去重：候选域名若已被任意现有 DOMAIN-SUFFIX（含父域）、DOMAIN、DOMAIN-KEYWORD 覆盖则跳过。
天然幂等：补进去的条目在下次运行时已属于现有规则，不会被重复添加。
slice_dir：mapping 条目可指定切片目录，大表内每个标题与目录下同名标题的 .list 双向同步（在 mappings 之后执行）。
route_includes：按 dlc include 溯源把新规则写进对应 Header（同名 -> 唯一前缀 -> 规则重叠率）。

用法：
  python supplement-from-dlc.py --data-dir path/to/domain-list-community/data
  python supplement-from-dlc.py --clone            # 自动浅克隆 dlc 仓库
  python supplement-from-dlc.py --dry-run --report out.md
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

DLC_REPO = "https://github.com/v2fly/domain-list-community"
RULE_PREFIXES = ("domain:", "full:", "keyword:", "regexp:")
# dlc 条目类型 -> Clash 规则类型
TYPE_TO_CLASH = {
    "domain": "DOMAIN-SUFFIX",
    "full": "DOMAIN",
    "keyword": "DOMAIN-KEYWORD",
    "regexp": "DOMAIN-REGEX",
}
# 新增条目的输出顺序（与人工维护风格一致：后缀优先）
CLASH_ORDER = ["DOMAIN-SUFFIX", "DOMAIN", "DOMAIN-KEYWORD", "DOMAIN-REGEX"]
# 新条目默认插到目标分组内第一个子分组之前，保持「主分组条目 -> 子分组」的层次；
# mapping 条目/子分组可用 "position": "end" 改回末尾插入。
DEFAULT_POSITION = "before-subgroups"
# 默认不排除任何属性：dlc 的 @ads 等域名保留在各分组切片与大表中；
# 需要丢弃时可在 mapping 条目里用 exclude_attrs 覆盖（如 ["ads"]）。
DEFAULT_EXCLUDE_ATTRS = []

# 大表 -> 对应的小切片目录（分流数据流向：dlc -> 切片 -> 聚合进大表）
BIGLIST_TO_SLICE_DIR = {
    "GlobalMedia.list": "Global-Services",
    "PROXY.list": "PROXY",
    "Domestic.list": "Domestic-Services",
    "Apple.list": "Apple",
    "Game.list": "Game",
    "CCC-CN.list": "CCC-CN",
    "CCC-Global.list": "CCC-Global",
}


class Rule:
    __slots__ = ("rtype", "value", "attrs", "neg_attrs", "section")

    def __init__(self, rtype: str, value: str, attrs: Set[str], neg_attrs: Optional[Set[str]] = None,
                 section: str = ""):
        self.rtype = rtype
        self.value = value
        self.attrs = attrs
        self.neg_attrs = neg_attrs or set()
        # dlc 文件用 `# 段名` 注释分段（如 data/riot 的 `# Valorant`），
        # mapping 的 subgroups 可按该段名拆分。
        self.section = section

    def key(self) -> Tuple[str, str]:
        return (self.rtype, self.value)

    def matches_attr(self, attr: str) -> bool:
        """属性匹配：'cn' 对应 @cn，'!cn' 对应 @!cn / @-cn。"""
        attr = attr.lower()
        if attr.startswith("!"):
            return attr[1:] in self.neg_attrs
        return attr in self.attrs


# --------------------------------------------------------------------------- #
# dlc 解析（含 include 递归与属性筛选）
# --------------------------------------------------------------------------- #
def _parse_line(line: str, section: str = ""):
    """返回 ('rule', Rule) / ('include', name, require_set, exclude_set) / None。"""
    # 去掉注释
    hash_idx = line.find("#")
    if hash_idx != -1:
        line = line[:hash_idx]
    line = line.strip()
    if not line:
        return None

    tokens = line.split()
    head = tokens[0]
    rest = tokens[1:]

    if head.startswith("include:"):
        name = head[len("include:"):].strip()
        require: Set[str] = set()
        exclude: Set[str] = set()
        for tok in rest:
            if tok.startswith("@-") or tok.startswith("@!"):
                exclude.add(tok[2:].lower())
            elif tok.startswith("@"):
                require.add(tok[1:].lower())
        if not name:
            return None
        return ("include", name, require, exclude)

    # 普通规则
    if ":" in head and head.split(":", 1)[0] in TYPE_TO_CLASH:
        rtype, value = head.split(":", 1)
    else:
        rtype, value = "domain", head
    value = value.strip()
    if not value:
        return None

    attrs: Set[str] = set()
    neg_attrs: Set[str] = set()
    for tok in rest:
        if tok.startswith("@-") or tok.startswith("@!"):
            neg_attrs.add(tok[2:].lower())
            continue
        if tok.startswith("@"):
            attrs.add(tok[1:].lower())
        # '&affiliation' 仅用于数据管理，忽略
    return ("rule", Rule(rtype, value, attrs, neg_attrs, section))


def parse_category(name: str, data_dir: Path, cache: Dict[str, List[Rule]],
                   stack: Set[str]) -> List[Rule]:
    """解析一个 dlc 分类文件，递归展开 include，返回去重后的规则列表。"""
    if name in cache:
        return cache[name]
    if name in stack:  # 循环 include 保护
        return []

    path = data_dir / name
    if not path.is_file():
        raise FileNotFoundError(f"dlc category not found: {name}")

    collected: List[Rule] = []
    seen: Set[Tuple[str, str, frozenset, frozenset]] = set()
    stack.add(name)
    try:
        section = ""
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if stripped.startswith("#"):
                # 整行注释 = 分段标记；行尾注释不改变当前段。
                section = stripped.lstrip("#").strip()
                continue
            parsed = _parse_line(raw, section)
            if parsed is None:
                continue
            if parsed[0] == "rule":
                rule: Rule = parsed[1]
                sig = (rule.rtype, rule.value.lower(), frozenset(rule.attrs), frozenset(rule.neg_attrs))
                if sig not in seen:
                    seen.add(sig)
                    collected.append(rule)
            else:  # include
                _, inc_name, require, exclude = parsed
                for inc in parse_category(inc_name, data_dir, cache, stack):
                    if require and not require.issubset(inc.attrs):
                        continue
                    if exclude and (exclude & inc.attrs):
                        continue
                    sig = (inc.rtype, inc.value.lower(), frozenset(inc.attrs), frozenset(inc.neg_attrs))
                    if sig not in seen:
                        seen.add(sig)
                        collected.append(inc)
    finally:
        stack.discard(name)

    cache[name] = collected
    return collected


# --------------------------------------------------------------------------- #
# 现有规则收集与去重
# --------------------------------------------------------------------------- #
def read_text_keep_newline(path: Path) -> Tuple[List[str], str]:
    text = path.read_bytes().decode("utf-8")
    crlf = text.count("\r\n")
    newline = "\r\n" if crlf > text.count("\n") - crlf else "\n"
    # 统一按行切分（保留内容，稍后用探测到的 newline 重新拼接）
    return text.replace("\r\n", "\n").split("\n"), newline


def _accumulate_rules(lines, suffix, exact, keyword, regex):
    """把 .list 文本行里的规则累加进四个集合（collect_existing 与单文件收集共用）。"""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("DOMAIN-SUFFIX,"):
            suffix.add(line.split(",", 1)[1].strip().lower())
        elif upper.startswith("DOMAIN-KEYWORD,"):
            keyword.add(line.split(",", 1)[1].strip().lower())
        elif upper.startswith("DOMAIN-REGEX,"):
            regex.add(line.split(",", 1)[1].strip())
        elif upper.startswith("DOMAIN,"):
            exact.add(line.split(",", 1)[1].strip().lower())


def collect_existing(repo_root: Path):
    suffix: Set[str] = set()
    exact: Set[str] = set()
    keyword: Set[str] = set()
    regex: Set[str] = set()
    skip_dirs = {".git", ".github", ".venv", "Subconverter-base",
                 "Clash-RuleSet-Classical", "Clash-RuleSet-MRS"}

    for path in repo_root.rglob("*.list"):
        rel_parts = path.relative_to(repo_root).parts
        if rel_parts and rel_parts[0] in skip_dirs:
            continue
        _accumulate_rules(path.read_bytes().decode("utf-8", "ignore").splitlines(),
                          suffix, exact, keyword, regex)
    return suffix, exact, keyword, regex


def collect_target_rules(path: Path):
    """只收集单个目标文件内的规则（include_attrs 镜像条目按目标文件自身去重用）。"""
    suffix: Set[str] = set()
    exact: Set[str] = set()
    keyword: Set[str] = set()
    regex: Set[str] = set()
    _accumulate_rules(path.read_bytes().decode("utf-8", "ignore").splitlines(),
                      suffix, exact, keyword, regex)
    return suffix, exact, keyword, regex


def find_block_range(lines: List[str], group: str, header_text: str = "") -> Tuple[int, int]:
    """返回分组标题所在区间 [start, end)；找不到返回 (-1, -1)。"""
    target = header_text.strip() if header_text else ("## > " + group)
    tcf = target.casefold()
    start = next((i for i, l in enumerate(lines) if l.strip().casefold() == tcf), -1)
    if start == -1:
        return -1, -1
    boundary = max(header_level(lines[start]) or 0, 1)
    end = len(lines)
    for i in range(start + 1, len(lines)):
        lv = header_level(lines[i])
        if lv is not None and lv <= boundary:
            end = i
            break
    return start, end


def collect_group_rules(path: Path, group: str, header_text: str = ""):
    """只收集大表中某个分组的规则（按标题定位，包含其下所有子分组）。"""
    lines, _ = read_text_keep_newline(path)
    start, end = find_block_range(lines, group, header_text)
    if start == -1:
        return None
    suffix: Set[str] = set()
    exact: Set[str] = set()
    keyword: Set[str] = set()
    regex: Set[str] = set()
    _accumulate_rules(lines[start:end], suffix, exact, keyword, regex)
    return suffix, exact, keyword, regex


def group_rule_lines(path: Path, group: str, header_text: str = "") -> List[str]:
    """返回分组内的原始规则行（跳过标题/注释/空行），用于双向同步。"""
    lines, _ = read_text_keep_newline(path)
    start, end = find_block_range(lines, group, header_text)
    if start == -1:
        return []
    return [l.strip() for l in lines[start:end] if l.strip() and not l.strip().startswith("#")]


def rule_key(line: str) -> Tuple[str, str]:
    """规则行的归一化键：(类型, 值)。域名统一小写，正则保留大小写。"""
    clash_type, _, value = line.partition(",")
    clash_type = clash_type.strip().upper()
    value = value.strip()
    return clash_type, value if clash_type == "DOMAIN-REGEX" else value.lower()


def sig_covered(clash_type: str, value: str, cov) -> bool:
    """按「已有更宽规则也算覆盖」判断一条规则是否已存在。"""
    suffix, exact, keyword, regex = cov
    if clash_type == "DOMAIN-SUFFIX":
        return value in suffix or covered_by_suffix(value, suffix) or covered_by_keyword(value, keyword)
    if clash_type == "DOMAIN":
        return value in exact or covered_by_suffix(value, suffix) or covered_by_keyword(value, keyword)
    if clash_type == "DOMAIN-KEYWORD":
        return value in keyword or any(k in value for k in keyword)
    return value in regex


def sig_member(clash_type: str, value: str, cov) -> bool:
    """精确成员判断：双边补全只补另一侧确实存在的原样规则，避免按覆盖关系无限扩张。"""
    suffix, exact, keyword, regex = cov
    pool = {"DOMAIN-SUFFIX": suffix, "DOMAIN": exact,
            "DOMAIN-KEYWORD": keyword, "DOMAIN-REGEX": regex}[clash_type]
    return value in pool


def add_lines_to_cov(cov, lines: List[str]) -> None:
    """把刚写入的行累加进内存中的规则集合（模拟写入，dry-run 也要保持一致）。"""
    suffix, exact, keyword, regex = cov
    pools = {"DOMAIN-SUFFIX": suffix, "DOMAIN": exact,
             "DOMAIN-KEYWORD": keyword, "DOMAIN-REGEX": regex}
    for line in lines:
        clash_type, _, value = line.partition(",")
        pools.get(clash_type, set()).add(value)


def dedup_rule_map(rules: Dict[str, List[str]], suffix_base: Set[str]) -> None:
    """就地整理某一侧的规则：后缀保留最宽者，exact 被后缀覆盖时丢弃。"""
    all_suffix = set(suffix_base) | set(rules["DOMAIN-SUFFIX"])
    rules["DOMAIN-SUFFIX"] = sorted(
        d for d in set(rules["DOMAIN-SUFFIX"])
        if not any(d != o and d.endswith("." + o) for o in all_suffix)
    )
    cover = set(rules["DOMAIN-SUFFIX"]) | suffix_base
    rules["DOMAIN"] = sorted({d for d in rules["DOMAIN"] if not covered_by_suffix(d, cover)})
    rules["DOMAIN-KEYWORD"] = sorted(set(rules["DOMAIN-KEYWORD"]))
    rules["DOMAIN-REGEX"] = sorted(set(rules["DOMAIN-REGEX"]))


def covered_by_suffix(domain: str, suffix_set: Set[str]) -> bool:
    parts = domain.split(".")
    for i in range(len(parts)):
        if ".".join(parts[i:]) in suffix_set:
            return True
    return False


def covered_by_keyword(domain: str, kw_set: Set[str]) -> bool:
    return any(kw in domain for kw in kw_set)


# --------------------------------------------------------------------------- #
# 文件分组定位与插入
# --------------------------------------------------------------------------- #
def header_level(line: str):
    """返回标题行层级：顶级段 `## 段名`=0，`## >`=1，`## >>`=2 …；非标题行返回 None。"""
    s = line.strip()
    if not s.startswith("##"):
        return None
    after = s[2:].lstrip()
    n = 0
    while n < len(after) and after[n] == ">":
        n += 1
    return n


def find_group_block(lines: List[str], group: str, header_text: str = "",
                     position: str = DEFAULT_POSITION) -> Tuple[int, int]:
    """返回 (header_index, insert_index)。找不到返回 (-1, -1)。

    未指定 header_text 时匹配顶级分组 `## > {group}`；指定时按完整标题行匹配
    （支持子分组 `## >> X` 或顶级段）。边界 = 下一个层级 <= 目标层级的标题行。
    insert_index 默认指向第一个子分组标题之前（主分组条目排在子分组前），
    无子分组时即分组内容末尾（跳过尾部空行）；position="end" 时始终插到末尾。
    """
    target = header_text.strip() if header_text else ("## > " + group)
    target_cf = target.casefold()
    header = -1
    for i, line in enumerate(lines):
        if line.strip().casefold() == target_cf:
            header = i
            break
    if header == -1:
        return -1, -1

    level = header_level(lines[header])
    if level is None:
        level = 0
    # 顶级段 `## 段名` 在本仓库是标记而非容器（例如 `## 🙈 Google` 之后仍跟着
    # `## > Gucci` 等独立分组），因此其内容边界按 `## >` 层级计算。
    boundary = max(level, 1)
    end = len(lines)
    for i in range(header + 1, len(lines)):
        lv = header_level(lines[i])
        if lv is not None and lv <= boundary:
            end = i
            break

    if position == "before-subgroups":
        insert = end
        for i in range(header + 1, end):
            lv = header_level(lines[i])
            if lv is not None and lv > boundary:
                insert = i
                break
        while insert - 1 > header and lines[insert - 1].strip() == "":
            insert -= 1
        return header, insert

    insert = end
    while insert - 1 > header and lines[insert - 1].strip() == "":
        insert -= 1
    return header, insert


_slice_index_cache: Dict[str, Dict[str, Path]] = {}


def build_slice_index(repo_root: Path, slice_dir: str) -> Dict[str, Path]:
    """为某切片目录建索引：顶级分组名（`## > X` 的 X）-> 切片文件路径。"""
    if slice_dir in _slice_index_cache:
        return _slice_index_cache[slice_dir]
    index: Dict[str, Path] = {}
    base = repo_root / slice_dir
    if base.is_dir():
        for path in sorted(base.rglob("*.list")):
            for raw in path.read_bytes().decode("utf-8", "ignore").splitlines():
                s = raw.strip()
                if s.startswith("## > ") and not s.startswith("## >>"):
                    index.setdefault(s[len("## > "):].strip().casefold(), path)
    _slice_index_cache[slice_dir] = index
    return index


def insert_into_group(path: Path, group: str, header_text: str,
                      new_lines: List[str], dry_run: bool,
                      position: str = DEFAULT_POSITION) -> bool:
    """把 new_lines 插入目标文件对应分组末尾；分组不存在返回 False。"""
    lines, newline = read_text_keep_newline(path)
    header, insert = find_group_block(lines, group, header_text, position)
    if header == -1:
        return False
    if not dry_run:
        lines[insert:insert] = new_lines
        path.write_bytes(newline.join(lines).encode("utf-8"))
    return True


def locate_group(path: Path, group: str, header_text: str = "",
                 position: str = DEFAULT_POSITION) -> Optional[Tuple[int, int]]:
    """预检目标分组，返回 (header_index, insert_index)；不存在返回 None。"""
    lines, _ = read_text_keep_newline(path)
    header, insert = find_group_block(lines, group, header_text, position)
    return None if header == -1 else (header, insert)


def bucket_matches(bucket: dict, rule: Rule) -> bool:
    """subgroups 匹配：attrs 与 sections 都需满足，留空表示不限制。"""
    attrs: List[str] = bucket["attrs"]
    if attrs and not any(rule.matches_attr(a) for a in attrs):
        return False
    sections: List[str] = bucket["sections"]
    if sections and rule.section.casefold() not in sections:
        return False
    return True


def header_name(line: str) -> str:
    """去掉 `##` 与 `>` 标记，返回标题名。"""
    s = line.strip().lstrip("#").strip()
    return s.lstrip(">").strip()


def first_header_line(path: Path) -> str:
    """返回文件里第一个标题行（用于把切片与同名分组配对）。"""
    for line in path.read_bytes().decode("utf-8", "ignore").splitlines():
        if header_level(line) is not None:
            return line.strip()
    return ""


def normalize_name(name: str) -> str:
    """标题/分类名归一化：忽略大小写、空格、点、横线与标点。"""
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def cov_pairs(cov) -> Set[Tuple[str, str]]:
    """把 collect_target_rules 的四个集合还原成 (类型, 值) 集合。"""
    suffix, exact, keyword, regex = cov
    return ({("DOMAIN-SUFFIX", v) for v in suffix}
            | {("DOMAIN", v) for v in exact}
            | {("DOMAIN-KEYWORD", v) for v in keyword}
            | {("DOMAIN-REGEX", v) for v in regex})


def include_provenance(categories: List[str], data_dir: Path):
    """按 include 递归溯源，返回 (规则 -> 最深 include 名, include 名 -> 规则集合)。

    展开顺序与 parse_category 一致：同一规则多次出现时，归入首次命中的最深 include。
    """
    prov: Dict[Tuple[str, str], str] = {}
    by_include: Dict[str, Set[Tuple[str, str]]] = {}

    def walk(name: str, stack: Set[str]) -> None:
        path = data_dir / name
        if name in stack or not path.is_file():
            return
        stack = stack | {name}
        section = ""
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if stripped.startswith("#"):
                section = stripped.lstrip("#").strip()
                continue
            parsed = _parse_line(raw, section)
            if parsed is None:
                continue
            if parsed[0] == "include":
                walk(parsed[1], stack)
                continue
            rule: Rule = parsed[1]
            clash_type = TYPE_TO_CLASH[rule.rtype]
            value = rule.value if clash_type == "DOMAIN-REGEX" else rule.value.lower()
            sig = (clash_type, value)
            if sig in prov:
                continue
            prov[sig] = name
            by_include.setdefault(name, set()).add(sig)

    for cat in categories:
        walk(cat, set())
    return prov, by_include


def route_include(include: str, headers: List[str],
                  header_rules: Dict[str, Set[Tuple[str, str]]],
                  include_rules: Set[Tuple[str, str]], threshold: float = 0.8) -> str:
    """把 dlc include 归到最匹配的 Header：同名 -> 唯一前缀 -> 规则重叠率。"""
    norm = normalize_name(include)
    exact = [h for h in headers if normalize_name(h) == norm]
    if len(exact) == 1:
        return exact[0]
    prefix = [h for h in headers
              if normalize_name(h).startswith(norm) or norm.startswith(normalize_name(h))]
    if len(prefix) == 1:
        return prefix[0]
    if not include_rules:
        return ""
    scored = sorted(((len(include_rules & header_rules.get(h, set())), h) for h in headers),
                    reverse=True)
    best, name = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0
    if best > second and best >= threshold * len(include_rules):
        return name
    return ""


def apply_slice_dir_syncs(entries, repo_root: Path, dry_run: bool, file_cov,
                          files_changed: Set[str]) -> Tuple[int, int, List[str]]:
    """按 slice_dir 声明把大表与其切片目录双向同步。

    大表内每个标题与切片目录下「首个标题相同」的 .list 配对，复用 apply_syncs
    的并集补全。该步骤在 mappings 之后执行，因此本轮刚补进分组的规则会在同一次
    运行内同步到同名切片；目录里没有对应标题的切片不会被动到。
    """
    total = 0
    errors = 0
    rows: List[str] = []
    for entry in entries or []:
        slice_dir = entry.get("slice_dir")
        if not slice_dir:
            continue
        rel_file = entry["file"]
        big = repo_root / rel_file
        sdir = repo_root / slice_dir
        if not big.is_file() or not sdir.is_dir():
            print(f"[warn] slice_dir 目标不存在: {rel_file} / {slice_dir}", file=sys.stderr)
            errors += 1
            continue

        index: Dict[str, Path] = {}
        for sp in sorted(sdir.rglob("*.list")):
            head = first_header_line(sp)
            if not head:
                continue
            key = head.casefold()
            if key in index:
                print(f"[warn] 切片标题重复: {head} ({index[key]} / {sp})", file=sys.stderr)
                continue
            index[key] = sp

        target = (entry.get("header")
                  or (("## > " + entry["group"]) if entry.get("group") else "")).strip().casefold()
        skip_headers = {h.strip().casefold() for h in entry.get("skip_headers") or []}
        pairs = []
        seen: Set[str] = set()
        unmatched: List[str] = []
        for line in big.read_bytes().decode("utf-8", "ignore").splitlines():
            if header_level(line) is None:
                continue
            head = line.strip()
            key = head.casefold()
            # 跳过条目自身的目标标题与重复标题
            if key == target or key in seen or key in skip_headers:
                continue
            seen.add(key)
            sp = index.get(key)
            if sp is None:
                unmatched.append(head)
                continue
            pairs.append({"members": [
                {"file": rel_file, "group": entry.get("group", ""), "header": head},
                {"file": sp.relative_to(repo_root).as_posix(),
                 "group": header_name(head), "header": head},
            ]})
        if unmatched:
            shown = ", ".join(unmatched[:5]) + (" …" if len(unmatched) > 5 else "")
            print(f"[warn] {len(unmatched)} 个标题无同名切片（跳过）: {shown} ({slice_dir})",
                  file=sys.stderr)

        t, e, r = apply_syncs(pairs, repo_root, dry_run, file_cov, files_changed)
        total += t
        errors += e
        rows.extend(r)
    return total, errors, rows


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def ensure_data_dir(args) -> Path:
    if args.data_dir:
        data = Path(args.data_dir)
        if not data.is_dir():
            sys.exit(f"--data-dir 不存在: {data}")
        return data
    if not args.clone:
        sys.exit("必须提供 --data-dir 或 --clone")
    clone_dir = Path(args.clone_dir) if args.clone_dir else Path(tempfile.mkdtemp(prefix="dlc-"))
    if not (clone_dir / "data").is_dir():
        print(f"克隆 {DLC_REPO} -> {clone_dir}")
        subprocess.run(
            ["git", "clone", "--depth", "1", DLC_REPO, str(clone_dir)],
            check=True,
        )
    return clone_dir / "data"


def apply_syncs(syncs, repo_root: Path, dry_run: bool, file_cov,
                files_changed: Set[str]) -> Tuple[int, int, List[str]]:
    """按 syncs 声明把多个分组的规则取并集并双向补齐（与 dlc 无关）。

    每个成员声明 file/group，可选 header/position；types 默认只同步四种域名规则。
    任一成员分组不存在时整对跳过并计错，避免只写一侧。
    """
    total = 0
    errors = 0
    rows: List[str] = []
    order = {t: i for i, t in enumerate(CLASH_ORDER)}
    # 同一文件可能被多个 sync 引用（如 PROXY/Google.list 同时有 Google-ads 与
    # YouTube），缓存分组行并在写入后更新，保证 dry-run 与真实运行结果一致。
    line_cache: Dict[Tuple[Path, str, str], List[str]] = {}

    def cached_lines(path: Path, group: str, header: str) -> List[str]:
        key = (path, group.casefold(), header.casefold())
        if key not in line_cache:
            line_cache[key] = group_rule_lines(path, group, header)
        return line_cache[key]

    for sync in syncs or []:
        members = sync.get("members") or []
        allowed = {t.upper() for t in sync.get("types", CLASH_ORDER)}
        sides = []
        for m in members:
            path = repo_root / m["file"]
            group = m["group"]
            header = m.get("header", "")
            pos = m.get("position", DEFAULT_POSITION)
            if not path.is_file() or locate_group(path, group, header, pos) is None:
                print(f"[error] 同步分组不存在: {m['file']} / {header or group}", file=sys.stderr)
                errors += 1
                sides = []
                break
            sides.append({
                "path": path, "file": m["file"], "group": group, "header": header,
                "pos": pos, "lines": cached_lines(path, group, header),
            })
        if len(sides) < 2:
            continue

        union: Dict[Tuple[str, str], str] = {}
        for side in sides:
            for line in side["lines"]:
                key = rule_key(line)
                if key[0] in allowed:
                    union.setdefault(key, line)

        for side in sides:
            have = {rule_key(l) for l in side["lines"]}
            # 同一文件其它分组已有、或被更宽规则覆盖的条目不再重复写入
            side_cov = side.get("skip_cov") or file_cov(side["path"])
            missing = sorted(
                (k for k in union
                 if k not in have and not sig_covered(k[0], k[1], side_cov)),
                key=lambda k: (order.get(k[0], len(order)), k[1]),
            )
            if not missing:
                continue
            new_lines = [union[k] for k in missing]
            if not insert_into_group(side["path"], side["group"], side["header"],
                                     new_lines, dry_run, side["pos"]):
                print(f"[error] 同步写入失败: {side['file']} / {side['header'] or side['group']}")
                errors += 1
                continue
            total += len(new_lines)
            files_changed.add(side["file"])
            side["lines"].extend(new_lines)
            add_lines_to_cov(file_cov(side["path"]), new_lines)
            detail = ", ".join(
                f"{t}:{sum(1 for k in missing if k[0] == t)}"
                for t in CLASH_ORDER if any(k[0] == t for k in missing)
            )
            other = ", ".join(f"{s['file']}/{s['header'] or s['group']}" for s in sides if s is not side)
            print(f"[sync +{len(new_lines):>3}] {side['header'] or side['group']:<24} -> {side['file']}  ({detail})")
            rows.append(f"| `{side['file']}` | {side['group']} | sync ← {other} | ✓ | {len(new_lines)} | {detail} |")
    return total, errors, rows


def main() -> int:
    parser = argparse.ArgumentParser(description="用 domain-list-community 去重补全 Clash 规则")
    script_dir = Path(__file__).resolve().parent
    parser.add_argument("--repo-root", default=str(script_dir.parent))
    parser.add_argument("--mapping", default=str(script_dir / "dlc-mapping.json"))
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--clone", action="store_true", help="dlc data 未提供时自动浅克隆")
    parser.add_argument("--clone-dir", default="")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写文件")
    parser.add_argument("--report", default="", help="写出 Markdown 汇总")
    args = parser.parse_args()

    repo_root = Path(args.repo_root).resolve()
    mapping_cfg = json.loads(Path(args.mapping).read_text(encoding="utf-8"))
    mappings = mapping_cfg.get("mappings", [])
    data_dir = ensure_data_dir(args)

    suffix, exact, keyword, regex = collect_existing(repo_root)
    cache: Dict[str, List[Rule]] = {}
    # include_attrs 镜像条目按各自目标文件收集的规则集（见下方说明），跨条目复用
    mirror_cache: Dict[str, Tuple[Set[str], Set[str], Set[str], Set[str]]] = {}
    # 双边补全用的单文件规则缓存（切片/大表各一份，模拟写入后就地更新）
    file_cov_cache: Dict[Path, Tuple[Set[str], Set[str], Set[str], Set[str]]] = {}

    def file_cov(path: Path):
        if path not in file_cov_cache:
            file_cov_cache[path] = collect_target_rules(path)
        return file_cov_cache[path]

    report_rows: List[str] = []
    total_added = 0
    errors = 0
    files_changed: Set[str] = set()

    # 先做与 dlc 无关的双向同步，让后面的补全看到同步后的切片内容
    sync_total, sync_errors, sync_rows = apply_syncs(
        mapping_cfg.get("syncs"), repo_root, args.dry_run, file_cov, files_changed)
    total_added += sync_total
    errors += sync_errors
    report_rows.extend(sync_rows)

    for entry in mappings:
        rel_file = entry["file"]
        group = entry["group"]
        categories = entry.get("categories") or entry.get("dlc") or []
        if isinstance(categories, str):
            categories = [categories]
        exclude_attrs = {a.lower() for a in entry.get("exclude_attrs", DEFAULT_EXCLUDE_ATTRS)}
        include_attrs = {a.lower() for a in entry.get("include_attrs", [])}

        target_path = repo_root / rel_file
        if not target_path.is_file():
            print(f"[skip] 目标文件不存在: {rel_file}")
            continue

        # 去重基线：普通条目按全仓库去重；include_attrs 条目（如 ads -> Adblock.list
        # 镜像）只按目标文件自身去重——否则规则已在别处（如代理切片）就会被全局
        # 去重挡下，永远镜像不进目标文件。镜像条目因此必须排在对应普通条目之后。
        if include_attrs:
            cov_suffix, cov_exact, cov_keyword, cov_regex = mirror_cache.setdefault(
                rel_file, collect_target_rules(target_path))
        else:
            cov_suffix, cov_exact, cov_keyword, cov_regex = suffix, exact, keyword, regex

        # 1) 解析 dlc 分类 -> 候选规则
        raw_rules: List[Rule] = []
        missing_cat = False
        for cat in categories:
            try:
                raw_rules.extend(parse_category(cat, data_dir, cache, set()))
            except FileNotFoundError:
                print(f"[warn] dlc 分类不存在: {cat} (file={rel_file}, group={group})")
                missing_cat = True
        if missing_cat and not raw_rules:
            continue

        # 2) 属性过滤 + 转 Clash：先得到完整候选集，再分别做全局去重与双边补全
        candidates: Dict[str, List[str]] = {t: [] for t in CLASH_ORDER}
        local_seen: Set[Tuple[str, str]] = set()
        rule_meta: Dict[Tuple[str, str], Rule] = {}

        for rule in raw_rules:
            if rule.attrs & exclude_attrs:
                continue
            if include_attrs and not (rule.attrs & include_attrs):
                continue
            clash_type = TYPE_TO_CLASH[rule.rtype]
            value = rule.value if clash_type == "DOMAIN-REGEX" else rule.value.lower()
            sig = (clash_type, value)
            if sig in local_seen:
                continue
            local_seen.add(sig)
            rule_meta[sig] = rule
            candidates[clash_type].append(value)

        cov = (cov_suffix, cov_exact, cov_keyword, cov_regex)
        additions: Dict[str, List[str]] = {
            t: [v for v in candidates[t] if not sig_covered(t, v, cov)]
            for t in CLASH_ORDER
        }

        # 3) 候选内部去重：被同批次后缀覆盖的子域 / exact 丢弃
        batch_suffix = set(additions["DOMAIN-SUFFIX"])
        additions["DOMAIN-SUFFIX"] = sorted(
            d for d in additions["DOMAIN-SUFFIX"]
            if not any(
                ".".join(d.split(".")[i:]) in batch_suffix
                for i in range(1, len(d.split(".")))
            )
        )
        batch_suffix = set(additions["DOMAIN-SUFFIX"])
        additions["DOMAIN"] = sorted(d for d in additions["DOMAIN"] if not covered_by_suffix(d, batch_suffix))
        additions["DOMAIN-KEYWORD"] = sorted(additions["DOMAIN-KEYWORD"])
        additions["DOMAIN-REGEX"] = sorted(additions["DOMAIN-REGEX"])

        # 4) 分流数据流向：dlc -> 小切片（按分组标题定位）-> 聚合进大表
        #    同一批去重后的新条目同时写入切片与大表，维持「大表 ⊇ 切片」不变式
        header_text = entry.get("header", "")
        subgroups = entry.get("subgroups") or []

        # 显式 slice 优先：子分组（## >> X）在切片目录里可能重名（如 BMW 的 Alphabet
        # 与 Alphabet Inc.），不能靠文件名猜测。
        slice_path = None
        if entry.get("slice"):
            slice_path = repo_root / entry["slice"]
            if not slice_path.is_file():
                print(f"[error] 切片不存在: {entry['slice']}", file=sys.stderr)
                errors += 1
                continue
        else:
            slice_dir = BIGLIST_TO_SLICE_DIR.get(rel_file)
            if slice_dir:
                slice_path = build_slice_index(repo_root, slice_dir).get(group.casefold())

        # 4b) 双边补全：配对映射（切片 + 大表分组）两侧互相补齐。
        #     切片侧：规则在大表分组里、切片文件里没有 -> 补切片；
        #     大表侧：规则在切片里、整个大表文件都没有 -> 补大表分组
        #     （大表侧按文件而非分组判断，避免把同一文件其它分组的规则重复灌进来）。
        slice_repair: Dict[str, List[str]] = {t: [] for t in CLASH_ORDER}
        big_repair: Dict[str, List[str]] = {t: [] for t in CLASH_ORDER}
        if slice_path is not None and not include_attrs:
            slice_cov = file_cov(slice_path)
            big_file_cov = file_cov(target_path)
            big_group_cov = collect_group_rules(target_path, group, entry.get("header", ""))
            added_sigs = {(t, v) for t in CLASH_ORDER for v in additions[t]}
            if big_group_cov is not None:
                for t in CLASH_ORDER:
                    for v in candidates[t]:
                        if (t, v) in added_sigs:
                            continue
                        if sig_member(t, v, big_group_cov) and not sig_member(t, v, slice_cov):
                            slice_repair[t].append(v)
                        elif sig_member(t, v, slice_cov) and not sig_member(t, v, big_file_cov):
                            big_repair[t].append(v)
            new_suffix = set(additions["DOMAIN-SUFFIX"])
            dedup_rule_map(slice_repair, new_suffix | slice_cov[0])
            dedup_rule_map(big_repair, new_suffix | big_file_cov[0])

        # 4a) 生成写入目标：默认整组一个目标；配置 subgroups 时按 dlc 属性/注释段拆分。
        #     条目按 mapping 顺序匹配，attrs/sections 为空的分组是兜底
        #     （如 { "attrs": ["!cn"] } -> 库洛国际服，其余 -> 库洛中国）。
        #     每个目标带三份行：both=两侧都写，slice/big=仅补缺失的那一侧。
        targets: List[Tuple[str, List[str], List[str], List[str], str]] = []
        if subgroups:
            buckets = [
                {
                    "header": sg.get("header", ""),
                    "attrs": [a.lower() for a in sg.get("attrs", [])],
                    "sections": [s.casefold() for s in sg.get("sections", [])],
                    "position": sg.get("position", DEFAULT_POSITION),
                    "both": [], "slice": [], "big": [],
                }
                for sg in subgroups
            ]
            for clash_type in CLASH_ORDER:
                for side, values in (("both", additions[clash_type]),
                                     ("slice", slice_repair[clash_type]),
                                     ("big", big_repair[clash_type])):
                    for value in values:
                        rule = rule_meta[(clash_type, value)]
                        line = f"{clash_type},{value}"
                        hit = next(
                            (b for b in buckets if bucket_matches(b, rule)),
                            None,
                        )
                        if hit is None:
                            print(f"[warn] 无匹配子分组，跳过: {line} ({rel_file}/{group})", file=sys.stderr)
                            continue
                        hit[side].append(line)
            targets = [(b["header"], b["both"], b["slice"], b["big"], b["position"])
                       for b in buckets if b["both"] or b["slice"] or b["big"]]
        elif entry.get("route_includes") and not include_attrs:
            # 按 include 溯源路由：新规则写进最匹配的子分组 Header，
            # 再由 slice_dir 同步进同名切片；匹配不到时落到 route_fallback（默认主分组）。
            prov, by_include = include_provenance(categories, data_dir)
            headers = [l.strip() for l in
                       target_path.read_bytes().decode("utf-8", "ignore").splitlines()
                       if header_level(l) is not None]
            own = (header_text or ("## > " + group)).strip().casefold()
            headers = [h for h in headers if h.casefold() != own]
            header_rules = {h: (lambda c: set() if c is None else cov_pairs(c))(
                                collect_group_rules(target_path, group, h))
                            for h in headers}
            order = {h: i for i, h in enumerate(headers)}
            fallback = entry.get("route_fallback", "")
            route_cache: Dict[str, str] = {}
            routed: Dict[str, List[str]] = {}
            root_cat = categories[0] if categories else ""
            for clash_type in CLASH_ORDER:
                for value in additions[clash_type]:
                    inc = prov.get((clash_type, value), root_cat)
                    if inc not in route_cache:
                        route_cache[inc] = (route_include(
                            inc, headers, header_rules, by_include.get(inc, set()))
                            or fallback)
                    routed.setdefault(route_cache[inc], []).append(f"{clash_type},{value}")
            targets = [(hdr, lines, [], [], entry.get("position", DEFAULT_POSITION))
                       for hdr, lines in sorted(
                           routed.items(), key=lambda kv: order.get(kv[0], len(headers)))]
        else:
            targets = [(header_text,
                        [f"{t},{v}" for t in CLASH_ORDER for v in additions[t]],
                        [f"{t},{v}" for t in CLASH_ORDER for v in slice_repair[t]],
                        [f"{t},{v}" for t in CLASH_ORDER for v in big_repair[t]],
                        entry.get("position", DEFAULT_POSITION))]

        # 先定位全部目标分组：大表缺失时绝不只写切片，否则下次运行会因全局去重而无法补回大表
        missing = [hdr or ("## > " + group) for hdr, _, _, _, pos in targets
                   if locate_group(target_path, group, hdr, pos) is None]
        if missing:
            print(f"[error] 未找到分组 {', '.join(repr(m) for m in missing)} in {rel_file}")
            errors += 1
            continue
        if not any(both or sl or bg for _, both, sl, bg, _ in targets):
            # 主目标无新增时仍继续：属性镜像按自身文件去重，可能仍有内容要写。
            targets = []

        written = 0
        written_slice_repair = 0
        written_big_repair = 0
        slice_ok = False
        big_ok = False
        for hdr, both, slice_lines, big_lines, pos in targets:
            want_slice = both + slice_lines
            want_big = both + big_lines
            # 切片侧：subgroups 必须精确命中子分组标题；普通条目沿用「先 group 后 header」的兼容顺序
            if slice_path is not None and want_slice:
                slice_loc = None
                slice_header = ""
                if subgroups and hdr:
                    slice_loc = locate_group(slice_path, group, hdr, pos)
                    slice_header = hdr
                else:
                    slice_loc = locate_group(slice_path, group, position=pos)
                    if slice_loc is None and hdr:
                        slice_loc = locate_group(slice_path, group, hdr, pos)
                        slice_header = hdr
                if slice_loc is None:
                    want = hdr or ("## > " + group)
                    # 仅补切片的行：大表已有该规则，切片结构不接收时静默跳过，
                    # 避免稳态下每次运行都重复告警。
                    if both:
                        print(f"[warn] 切片 {slice_path.relative_to(repo_root).as_posix()} 未找到分组 '{want}'，仅写大表")
                elif insert_into_group(slice_path, group, slice_header, want_slice, args.dry_run, pos):
                    files_changed.add(slice_path.relative_to(repo_root).as_posix())
                    slice_ok = True
                    written += len(slice_lines)
                    written_slice_repair += len(slice_lines)
                    add_lines_to_cov(file_cov(slice_path), want_slice)

            if want_big and insert_into_group(target_path, group, hdr, want_big, args.dry_run, pos):
                files_changed.add(rel_file)
                big_ok = True
                written += len(both) + len(big_lines)
                written_big_repair += len(big_lines)
                add_lines_to_cov(file_cov(target_path), want_big)
            elif want_big:  # 预检通过后仍失败：运行期间文件被外部修改等
                want = hdr or ("## > " + group)
                print(f"[warn] 写入失败 '{want}' in {rel_file}")
                errors += 1
                break

        # 5) 更新运行态集合，避免跨分组/跨文件重复补全
        #    普通条目时 cov_* 与全局集合是同一对象，重复 update 无副作用；
        #    镜像条目时同时更新目标文件集合，保证后续镜像条目不重复写入。
        #    双边补全的规则本来就在仓库某处，单文件缓存已在写入时就地更新。
        suffix.update(additions["DOMAIN-SUFFIX"])
        exact.update(additions["DOMAIN"])
        keyword.update(additions["DOMAIN-KEYWORD"])
        regex.update(additions["DOMAIN-REGEX"])
        cov_suffix.update(additions["DOMAIN-SUFFIX"])
        cov_exact.update(additions["DOMAIN"])
        cov_keyword.update(additions["DOMAIN-KEYWORD"])
        cov_regex.update(additions["DOMAIN-REGEX"])

        total_added += written
        if written:
            parts = [f"{t}:{len(v)}" for t, v in additions.items() if v]
            if written_slice_repair:
                parts.append(f"补切片:{written_slice_repair}")
            if written_big_repair:
                parts.append(f"补大表:{written_big_repair}")
            detail = ", ".join(parts)
            slice_label = slice_path.relative_to(repo_root).as_posix() if (slice_ok and slice_path is not None) else "—"
            print(f"[+{written:>4}] {group:<24} 切片={slice_label}  大表={rel_file if big_ok else '—'}  ({detail})")
            report_rows.append(
                f"| `{rel_file}` | {group} | {', '.join(categories)} | "
                f"{'✓' if slice_ok else '—'} | {written} | {detail} |"
            )

        # 6) 属性镜像：把带指定属性的条目额外写入另一个文件的分组
        #    （如 @ads -> Adblock 的 X-ads 分组）。镜像目标按自身文件去重，
        #    与 include_attrs 条目一致；目标缺失时只告警，不影响主目标写入。
        for mirror in entry.get("mirrors") or []:
            m_file = mirror["file"]
            m_group = mirror["group"]
            m_header = mirror.get("header", "")
            m_attrs = [a.lower() for a in mirror.get("attrs", [])]
            m_path = repo_root / m_file
            if not m_path.is_file():
                print(f"[warn] 镜像目标不存在: {m_file} ({rel_file}/{group})", file=sys.stderr)
                continue
            m_suffix, m_exact, m_keyword, m_regex = mirror_cache.setdefault(
                m_file, collect_target_rules(m_path))
            m_new: Dict[str, List[str]] = {t: [] for t in CLASH_ORDER}
            m_seen: Set[Tuple[str, str]] = set()
            # 镜像可自带 categories（如 Google-ads 同时覆盖 google/alphabet/youtube），
            # 未指定时继承主条目的分类。
            m_raw: List[Rule] = []
            for cat in (mirror.get("categories") or categories):
                try:
                    m_raw.extend(parse_category(cat, data_dir, cache, set()))
                except FileNotFoundError:
                    print(f"[warn] dlc 分类不存在: {cat} (mirror={m_group})", file=sys.stderr)
            # 直接基于 dlc 原始条目（而非主目标去重后的 additions），
            # 这样即使域名已存在于别处，也能像 include_attrs 条目一样镜像进来。
            for rule in m_raw:
                if m_attrs and not any(rule.matches_attr(a) for a in m_attrs):
                    continue
                clash_type = TYPE_TO_CLASH[rule.rtype]
                value = rule.value if clash_type == "DOMAIN-REGEX" else rule.value.lower()
                sig = (clash_type, value)
                if sig in m_seen:
                    continue
                if clash_type == "DOMAIN-SUFFIX":
                    if value in m_suffix or covered_by_suffix(value, m_suffix) or covered_by_keyword(value, m_keyword):
                        continue
                    m_suffix.add(value)
                elif clash_type == "DOMAIN":
                    if value in m_exact or covered_by_suffix(value, m_suffix) or covered_by_keyword(value, m_keyword):
                        continue
                    m_exact.add(value)
                elif clash_type == "DOMAIN-KEYWORD":
                    if value in m_keyword or any(k in value for k in m_keyword):
                        continue
                    m_keyword.add(value)
                else:  # DOMAIN-REGEX
                    if value in m_regex:
                        continue
                    m_regex.add(value)
                m_seen.add(sig)
                m_new[clash_type].append(value)
            m_lines = [f"{t},{v}" for t in CLASH_ORDER for v in m_new[t]]
            if not m_lines:
                continue
            if locate_group(m_path, m_group, m_header) is None:
                want = m_header or ("## > " + m_group)
                print(f"[warn] 镜像分组未找到 '{want}' in {m_file}", file=sys.stderr)
                continue
            if insert_into_group(m_path, m_group, m_header, m_lines, args.dry_run):
                files_changed.add(m_file)
                m_detail = ", ".join(f"{t}:{len(v)}" for t, v in m_new.items() if v)
                print(f"[mirror +{len(m_lines):>3}] {m_group:<24} -> {m_file}  ({m_detail})")
                report_rows.append(
                    f"| `{m_file}` | {m_group} | {', '.join(categories)} | — | {len(m_lines)} | {m_detail} |"
                )

    # slice_dir：在 mappings 之后同步，使本轮新增规则同一轮进入同名切片
    dir_total, dir_errors, dir_rows = apply_slice_dir_syncs(
        mappings + list(mapping_cfg.get("slice_dirs") or []),
        repo_root, args.dry_run, file_cov, files_changed)
    total_added += dir_total
    errors += dir_errors
    report_rows.extend(dir_rows)

    print(f"\n完成。新增 {total_added} 条，涉及 {len(files_changed)} 个文件"
          + ("（dry-run，未写入）" if args.dry_run else ""))

    if args.report:
        lines_md = [
            "## domain-list-community 补全汇总",
            "",
            f"- 来源：{DLC_REPO}",
            f"- 新增规则：**{total_added}** 条",
            f"- 涉及文件：**{len(files_changed)}** 个",
            "",
        ]
        if report_rows:
            lines_md += [
                "| 大表 | 分组 | dlc 分类 | 切片 | 新增 | 明细 |",
                "| --- | --- | --- | :-: | --: | --- |",
                *report_rows,
            ]
        else:
            lines_md.append("本次无新增（规则已是最新）。")
        Path(args.report).write_text("\n".join(lines_md) + "\n", encoding="utf-8")

    if errors:
        print(f"[error] {errors} 条映射的目标分组缺失，未写入；请修正 dlc-mapping.json",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

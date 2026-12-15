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
    __slots__ = ("rtype", "value", "attrs")

    def __init__(self, rtype: str, value: str, attrs: Set[str]):
        self.rtype = rtype
        self.value = value
        self.attrs = attrs

    def key(self) -> Tuple[str, str]:
        return (self.rtype, self.value)


# --------------------------------------------------------------------------- #
# dlc 解析（含 include 递归与属性筛选）
# --------------------------------------------------------------------------- #
def _parse_line(line: str):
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
    for tok in rest:
        if tok.startswith("@-") or tok.startswith("@!"):
            continue
        if tok.startswith("@"):
            attrs.add(tok[1:].lower())
        # '&affiliation' 仅用于数据管理，忽略
    return ("rule", Rule(rtype, value, attrs))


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
    seen: Set[Tuple[str, str, frozenset]] = set()
    stack.add(name)
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            parsed = _parse_line(raw)
            if parsed is None:
                continue
            if parsed[0] == "rule":
                rule: Rule = parsed[1]
                sig = (rule.rtype, rule.value.lower(), frozenset(rule.attrs))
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
                    sig = (inc.rtype, inc.value.lower(), frozenset(inc.attrs))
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


def find_group_block(lines: List[str], group: str, header_text: str = "") -> Tuple[int, int]:
    """返回 (header_index, insert_index)。找不到返回 (-1, -1)。

    未指定 header_text 时匹配顶级分组 `## > {group}`；指定时按完整标题行匹配
    （支持子分组 `## >> X` 或顶级段）。边界 = 下一个层级 <= 目标层级的标题行。
    insert_index 指向分组内容末尾（跳过尾部空行）之后的位置。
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
                      new_lines: List[str], dry_run: bool) -> bool:
    """把 new_lines 插入目标文件对应分组末尾；分组不存在返回 False。"""
    lines, newline = read_text_keep_newline(path)
    header, insert = find_group_block(lines, group, header_text)
    if header == -1:
        return False
    if not dry_run:
        lines[insert:insert] = new_lines
        path.write_bytes(newline.join(lines).encode("utf-8"))
    return True


def locate_group(path: Path, group: str, header_text: str = "") -> Optional[Tuple[int, int]]:
    """预检目标分组，返回 (header_index, insert_index)；不存在返回 None。"""
    lines, _ = read_text_keep_newline(path)
    header, insert = find_group_block(lines, group, header_text)
    return None if header == -1 else (header, insert)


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

    report_rows: List[str] = []
    total_added = 0
    errors = 0
    files_changed: Set[str] = set()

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

        # 2) 属性过滤 + 转 Clash + 全局去重
        new_suffix: List[str] = []
        new_exact: List[str] = []
        new_keyword: List[str] = []
        new_regex: List[str] = []
        local_seen: Set[Tuple[str, str]] = set()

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

            if clash_type == "DOMAIN-SUFFIX":
                if value in cov_suffix or covered_by_suffix(value, cov_suffix) or covered_by_keyword(value, cov_keyword):
                    continue
                local_seen.add(sig)
                new_suffix.append(value)
            elif clash_type == "DOMAIN":
                if value in cov_exact or covered_by_suffix(value, cov_suffix) or covered_by_keyword(value, cov_keyword):
                    continue
                local_seen.add(sig)
                new_exact.append(value)
            elif clash_type == "DOMAIN-KEYWORD":
                # 已有更宽的关键字（是它的子串）时无需重复
                if value in cov_keyword or any(k in value for k in cov_keyword):
                    continue
                local_seen.add(sig)
                new_keyword.append(value)
            else:  # DOMAIN-REGEX
                if value in cov_regex:
                    continue
                local_seen.add(sig)
                new_regex.append(value)

        # 3) 候选内部去重：被同批次后缀覆盖的子域 / exact 丢弃
        batch_suffix = set(new_suffix)
        new_suffix = sorted(
            d for d in new_suffix
            if not any(
                ".".join(d.split(".")[i:]) in batch_suffix
                for i in range(1, len(d.split(".")))
            )
        )
        batch_suffix = set(new_suffix)
        new_exact = sorted(d for d in new_exact if not covered_by_suffix(d, batch_suffix))
        new_keyword = sorted(new_keyword)
        new_regex = sorted(new_regex)

        additions = {
            "DOMAIN-SUFFIX": new_suffix,
            "DOMAIN": new_exact,
            "DOMAIN-KEYWORD": new_keyword,
            "DOMAIN-REGEX": new_regex,
        }
        count = sum(len(v) for v in additions.values())

        # 4) 分流数据流向：dlc -> 小切片（按分组标题定位）-> 聚合进大表
        #    同一批去重后的新条目同时写入切片与大表，维持「大表 ⊇ 切片」不变式
        new_lines = [f"{t},{v}" for t in CLASH_ORDER for v in additions[t]]
        header_text = entry.get("header", "")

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

        # 先定位两侧分组：大表缺失时绝不只写切片，否则下次运行会因全局去重而无法补回大表
        big_loc = locate_group(target_path, group, header_text)
        slice_loc = locate_group(slice_path, group) if slice_path is not None else None
        slice_header = ""
        if slice_loc is None and slice_path is not None and header_text:
            # 切片里的同名分组可能是同样的子分组标题（## >> X）
            slice_loc = locate_group(slice_path, group, header_text)
            if slice_loc is not None:
                slice_header = header_text
        if big_loc is None:
            want = header_text or ("## > " + group)
            extra = "（切片命中，但为保证「大表 ⊇ 切片」两处都不写）" if slice_loc is not None else ""
            print(f"[error] 未找到分组 '{want}' in {rel_file}{extra}")
            errors += 1
            continue
        if count == 0:
            continue
        if slice_path is not None and slice_loc is None:
            want = header_text or ("## > " + group)
            print(f"[warn] 切片 {slice_path.relative_to(repo_root).as_posix()} 未找到分组 '{want}'，仅写大表")

        slice_ok = False
        if slice_loc is not None:
            slice_ok = insert_into_group(slice_path, group, slice_header, new_lines, args.dry_run)
            if slice_ok:
                files_changed.add(slice_path.relative_to(repo_root).as_posix())

        big_ok = insert_into_group(target_path, group, header_text, new_lines, args.dry_run)
        if big_ok:
            files_changed.add(rel_file)
        else:  # 预检通过后仍失败：运行期间文件被外部修改等
            want = header_text or ("## > " + group)
            print(f"[warn] 写入失败 '{want}' in {rel_file}")
            errors += 1
            continue

        # 5) 更新运行态集合，避免跨分组/跨文件重复补全
        #    普通条目时 cov_* 与全局集合是同一对象，重复 update 无副作用；
        #    镜像条目时同时更新目标文件集合，保证后续镜像条目不重复写入。
        suffix.update(new_suffix)
        exact.update(new_exact)
        keyword.update(new_keyword)
        regex.update(new_regex)
        cov_suffix.update(new_suffix)
        cov_exact.update(new_exact)
        cov_keyword.update(new_keyword)
        cov_regex.update(new_regex)

        total_added += count
        detail = ", ".join(f"{t}:{len(v)}" for t, v in additions.items() if v)
        slice_label = slice_path.relative_to(repo_root).as_posix() if (slice_ok and slice_path is not None) else "—"
        print(f"[+{count:>4}] {group:<24} 切片={slice_label}  大表={rel_file if big_ok else '未命中'}  ({detail})")
        report_rows.append(
            f"| `{rel_file}` | {group} | {', '.join(categories)} | "
            f"{'✓' if slice_ok else '—'} | {count} | {detail} |"
        )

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

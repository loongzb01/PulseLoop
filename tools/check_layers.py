#!/usr/bin/env python3
"""按 docs/architecture/components.yaml 检查仓库结构。

    PYTHONPATH=src python3 tools/check_layers.py [--root 仓库根]

逐条报错（`路径:行 — 原因`），全过 exit 0，否则 exit 1。检查：
(a) 登记的每个路径存在、exceptions 都有理由；(b) src/pulseloop 下的包、模块与仓库顶层目录都已登记；
(c) 登记的 AGENTS.md 含声明的节标题；(d) 跨层 import 命中 allowed 或 exceptions；
(e) 文档预算；(f) 本地链接目标与标题锚点；(g) IO 所有权；(h) 动态导入登记。
静态语法门禁，不做数据流分析；src 下禁止符号链接目录；Python 源码只接受 UTF-8/ASCII。
规则解释以 ARCHITECTURE.md 为准；本脚本只认登记。token 口径是 pulseloop.authoring.catalog.token_count。
"""
from __future__ import annotations

import argparse
import ast
import codecs
from collections.abc import Callable
from functools import cache, partial
import os
import tokenize
import unicodedata
from urllib.parse import unquote
import re
import sys
from pathlib import Path

import yaml

REGISTRY = "docs/architecture/components.yaml"
PACKAGE = "src/pulseloop"
# 顶层目录里不需要登记的：源码根与本地生成物。隐藏目录只有 .agent 要登记。
UNREGISTERED_TOP = {"src", "__pycache__", "build", "dist", "node_modules", "runs"}
TOKEN_BUDGETS = {"AGENTS.md": 2000, "ARCHITECTURE.md": 6000}
LAYER_AGENTS_BUDGET = 8000
LINE_BUDGETS = {"STATUS.md": 40, REGISTRY: 120}
LINK_GLOBS = ["AGENTS.md", "ARCHITECTURE.md", "STATUS.md", "README.md", "docs/decisions/*.md", "docs/history/*.md",
              "docs/architecture/**/*.md", "docs/local.md", "tasks/**/*.md"]
LINK = re.compile(r'\]\((?:<([^>]+)>|([^\s)]+))(?:\s+"[^"\n]*")?\)')


def _err(errors: list[str], path: str, line: int | None, why: str) -> None:
    errors.append(f"{path}:{line or 1} — {why}")


def _entries(reg: dict) -> list[dict]:
    return list(reg.get("layers") or []) + list(reg.get("other") or [])


def _has_reason(item: dict) -> bool:
    """三类例外登记（exceptions、dynamic_imports、ownership_exceptions）共用的理由判定：去掉空白后非空。"""
    return bool(str(item.get("reason") or "").strip())


def _paths_of(entry: dict) -> list[str]:
    return [entry[k] for k in ("root", "agents_md", "details") if entry.get(k)]


def check_registered_paths(root: Path, reg: dict, errors: list[str]) -> None:
    for entry in _entries(reg):
        for rel in _paths_of(entry):
            if not (root / rel).exists():
                _err(errors, REGISTRY, None, f"{entry.get('id')} 登记的路径不存在：{rel}")
    for exc in reg.get("exceptions") or []:
        if not (root / exc.get("file", "")).is_file():
            _err(errors, REGISTRY, None, f"例外登记的文件不存在：{exc.get('file')}")
        if not _has_reason(exc):
            _err(errors, REGISTRY, None, f"exceptions 必须登记理由：{exc.get('file')}")


def check_coverage(root: Path, reg: dict, errors: list[str]) -> None:
    roots = {Path(e["root"]).as_posix().rstrip("/") for e in _entries(reg) if e.get("root")}
    layer_roots = [Path(e["root"]) for e in reg.get("layers") or []]
    pkg = root / PACKAGE
    for init in sorted(pkg.rglob("__init__.py")):
        d = init.parent
        if d == pkg or "__pycache__" in d.parts:
            continue
        rel = d.relative_to(root)
        if not any(rel == r or r in rel.parents for r in layer_roots):
            _err(errors, rel.as_posix() + "/__init__.py", 1, "包没有登记到任何层")
    # 不在任何层下的 .py：包根的顶层模块（__init__.py 除外），或没有 __init__.py 的目录里的模块；
    # 有 __init__.py 的目录已由上面按包报。
    for path in sorted(pkg.rglob("*.py")):
        if "__pycache__" in path.parts or path == pkg / "__init__.py":
            continue
        rel = path.relative_to(root)
        if any(r in rel.parents for r in layer_roots):
            continue
        if path.parent == pkg:
            _err(errors, rel.as_posix(), 1, "包根下的顶层模块不属于任何登记层")
        elif not (path.parent / "__init__.py").is_file():
            _err(errors, rel.as_posix(), 1, "所在目录没有 __init__.py，模块不属于任何登记层")
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name in UNREGISTERED_TOP or d.name.endswith(".egg-info"):
            continue
        if d.name.startswith(".") and d.name != ".agent":
            continue
        if not any(r == d.name or r.startswith(d.name + "/") for r in roots):
            _err(errors, d.name + "/", None, "仓库顶层目录没有登记")


def _fenced(lines: list[str]) -> list[bool]:
    """每行是否在代码围栏里（含开合行）。围栏只认行首三个以上反引号或波浪号开合。"""
    inside, fence = [], None
    for line in lines:
        mark = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if mark:
            if fence is None:
                fence = (mark[1][0], len(mark[1]))
            elif mark[1][0] == fence[0] and len(mark[1]) >= fence[1]:
                fence = None
            inside.append(True)
            continue
        inside.append(fence is not None)
    return inside


def _headings(lines: list[str]) -> list[tuple[int, str]]:
    fenced = _fenced(lines)
    return [(i, line[3:].strip()) for i, line in enumerate(lines) if line.startswith("## ") and not fenced[i]]


def _heading_matches(title: str, required: str) -> bool:
    return title == required or title.startswith((required + "（", required + "："))


def check_headings(root: Path, reg: dict, errors: list[str]) -> None:
    for entry in _entries(reg):
        md = entry.get("agents_md")
        if not md or not (root / md).is_file():
            continue
        heads = _headings((root / md).read_text(encoding="utf-8").splitlines())
        for need in entry.get("required_headings") or []:
            if not any(_heading_matches(title, need) for _, title in heads):
                _err(errors, md, None, f"缺少节标题：## {need}")


def _module_exists(root: Path, dotted: str) -> bool:
    base = root / PACKAGE / Path(*dotted.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _from_module(node: ast.ImportFrom, package: list[str]) -> str:
    if node.level:
        base = package[:len(package) - (node.level - 1)]
        return ".".join(base + ([node.module] if node.module else []))
    return node.module or ""


def _targets(module_exists: Callable[[str], bool], node: ast.AST, package: list[str],
             exports: dict | None = None) -> list[str]:
    """静态 import 的模块目标；根包再导出在消费者处按原模块检查。"""
    if isinstance(node, ast.Import):
        names = [a.name for a in node.names]
    elif isinstance(node, ast.ImportFrom):
        module = _from_module(node, package)
        names = []
        for alias in node.names:
            if module == "pulseloop" and exports and alias.name in exports:
                names.extend(exports[alias.name])
                continue
            sub = f"{module}.{alias.name}"
            inner = sub.removeprefix("pulseloop.")
            names.append(sub if sub.startswith("pulseloop.") and module_exists(inner) else module)
    else:
        return []
    return [n.removeprefix("pulseloop.") for n in names if n.startswith("pulseloop.")]


def _dotted(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def _bindings(nodes: list[ast.AST], package: list[str]) -> dict[str, set[str]]:
    """文件内每一处静态 import 绑定的并集：不分作用域、分支与先后，不跟踪调用。"""
    names: dict[str, set[str]] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.name if alias.asname else alias.name.split(".")[0]
                names.setdefault(alias.asname or bound, set()).add(bound)
        elif isinstance(node, ast.ImportFrom):
            module = _from_module(node, package)
            for alias in node.names:
                names.setdefault(alias.asname or alias.name, set()).add(f"{module}.{alias.name}")
    return names


def _qualified(node: ast.AST, names: dict[str, set[str]]) -> set[str]:
    """属性链按首名的每个 import 绑定展开；名字本身（内置或未绑定）也算一个可能。"""
    dotted = _dotted(node)
    if not dotted:
        return set()
    first, sep, rest = dotted.partition(".")
    return {bound + sep + rest for bound in names.get(first, set()) | {first}}


def _sources(root: Path, errors: list[str]) -> dict[str, ast.AST]:
    # 不跟随目录链接，先明确拒绝，避免 rglob 静默漏扫或循环。
    for parent, dirs, _ in os.walk(root / "src", followlinks=False):
        for name in sorted(dirs):
            path = Path(parent) / name
            if path.is_symlink():
                _err(errors, path.relative_to(root).as_posix(), 1, "src 下不许符号链接目录")
    trees = {}
    for path in sorted((root / PACKAGE).rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            with tokenize.open(path) as stream:
                if codecs.lookup(stream.encoding).name not in {"utf-8", "utf-8-sig", "ascii"}:
                    _err(errors, rel, 1, f"不支持的编码：{stream.encoding}（只支持 UTF-8/ASCII）")
                    continue
                source = stream.read()
            trees[rel] = ast.parse(source, filename=rel)
        except (SyntaxError, UnicodeError, LookupError, OSError) as exc:
            _err(errors, rel, getattr(exc, "lineno", 1), f"解析失败：{exc}")
    return trees


def check_imports(root: Path, reg: dict, errors: list[str]) -> None:
    module_exists = cache(partial(_module_exists, root))
    layers = {Path(e["root"]).name: e for e in reg.get("layers") or [] if e.get("root", "").startswith(PACKAGE + "/")}
    exceptions = {(x.get("file"), m) for x in reg.get("exceptions") or []
                  for m in ([x["imports"]] if isinstance(x.get("imports"), str) else x.get("imports") or [])}
    trees = _sources(root, errors)
    exports: dict[str, list[str]] = {}
    root_tree = trees.get(PACKAGE + "/__init__.py")
    if root_tree:
        for node in ast.walk(root_tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    single = ast.Import(names=[alias]) if isinstance(node, ast.Import) else ast.ImportFrom(module=node.module, names=[alias], level=node.level)
                    targets = _targets(module_exists, single, ["pulseloop"])
                    if targets:
                        exports.setdefault(alias.asname or alias.name.split(".")[0], []).extend("pulseloop." + t for t in targets)
    seen = set()
    # 登记是否生效只看文件（与规则），与 exceptions 同口径；理由是否非空白由下面的登记检查各报一条。
    dynamic = {x.get("file") for x in reg.get("dynamic_imports") or []}
    ownership = {(x.get("file"), rule) for x in reg.get("ownership_exceptions") or [] for rule in x.get("rules", [])}
    for rel, tree in trees.items():
        parts = Path(rel).relative_to(PACKAGE).parts
        package = ["pulseloop", *parts[:-1]]
        me = parts[0] if len(parts) > 1 else None
        allowed = [str(a) for a in layers.get(me, {}).get("allowed") or []]
        nodes = list(ast.walk(tree))
        names = _bindings(nodes, package)
        # ast.walk 先父后子；倒序合并子树标记，下面仍按原顺序诊断。
        contains_ledger = {node for node in nodes
                           if isinstance(node, ast.Constant) and isinstance(node.value, str) and "ledger.jsonl" in node.value}
        if contains_ledger:
            for node in reversed(nodes):
                if any(child in contains_ledger for child in ast.iter_child_nodes(node)):
                    contains_ledger.add(node)
        # 只解析完整属性链；链内前缀已含在整条链里。
        inner = {node.value for node in nodes if isinstance(node, ast.Attribute)}
        for node in nodes:
            targets = _targets(module_exists, node, package, exports)
            if isinstance(node, ast.Attribute) and node not in inner:
                for dotted in _qualified(node, names):
                    if not dotted.startswith("pulseloop."):
                        continue
                    head, _, tail = dotted[len("pulseloop."):].partition(".")
                    if head in exports:
                        targets.extend(t.removeprefix("pulseloop.") + ("." + tail if tail else "") for t in exports[head])
                    else:
                        targets.append(dotted[len("pulseloop."):])
            for target in set(targets):
                # 属性/调用的符号后缀不改变模块所有权，例外仍按模块精确匹配。
                bits = target.split(".")
                target = next((".".join(bits[:i]) for i in range(len(bits), 0, -1)
                               if module_exists(".".join(bits[:i]))), target)
                # 属性访问命中的模块也算登记在用：并集口径的误报靠登记例外消掉。
                seen.add((rel, target))
                other = target.split(".")[0]
                if me not in layers or other == me or other not in layers:
                    continue
                if any(target == a or target.startswith(a + ".") for a in allowed) or (rel, target) in exceptions:
                    continue
                _err(errors, rel, node.lineno,
                     f"{me} 不许依赖 pulseloop.{target}（allowed：{', '.join(allowed) or '无'}；也不在 exceptions）")
            if isinstance(node, ast.Call):
                calls = _qualified(node.func, names) or ({"." + node.func.attr} if isinstance(node.func, ast.Attribute) else set())
                if any(call in {"importlib.import_module", "__import__", "builtins.__import__", "importlib.metadata.EntryPoint", "importlib.metadata.entry_points"} or call.endswith((".entry_points", ".EntryPoint")) for call in calls):
                    if rel not in dynamic:
                        _err(errors, rel, node.lineno, "dynamic_imports 未登记动态导入（文件 + 理由）")
                rule = None
                if me == "kernel" and rel != PACKAGE + "/kernel/store.py" and any(call in {"open", "os.open", "os.replace"} or call.endswith((".open", ".write_text", ".write_bytes")) for call in calls):
                    rule = "kernel_io_owner"
                if node in contains_ledger and rel != PACKAGE + "/runtime/ledger_io.py" and any(call in {"open", "os.open", "os.replace"} or call.endswith((".open", ".write_text", ".write_bytes", ".append")) for call in calls):
                    rule = "ledger_io_owner"
                if rule and (rel, rule) not in ownership:
                    _err(errors, rel, node.lineno, f"{rule}：IO 所有权违规")
            if isinstance(node, ast.Constant) and node.value == "events.jsonl" and rel != PACKAGE + "/kernel/store.py":
                if (rel, "events_log_owner") not in ownership:
                    _err(errors, rel, node.lineno, "events_log_owner：events.jsonl 字面量只许在 kernel/store.py，其他模块经 Store/常量取路径")
    for rel, target in sorted(exceptions - seen):
        _err(errors, REGISTRY, None, f"过期登记：{rel} 的 import {target} 不存在")
    for section in ("dynamic_imports", "ownership_exceptions"):
        for item in reg.get(section) or []:
            if not (root / item.get("file", "")).is_file() or not _has_reason(item):
                _err(errors, REGISTRY, None, f"{section} 必须登记存在的文件 + 理由：{item.get('file')}")


def check_budgets(root: Path, reg: dict, errors: list[str]) -> None:
    from pulseloop.authoring.catalog import token_count

    budgets = dict(TOKEN_BUDGETS)
    for entry in _entries(reg):
        if entry.get("agents_md") and entry["agents_md"] not in budgets:
            budgets[entry["agents_md"]] = LAYER_AGENTS_BUDGET
    for rel, cap in budgets.items():
        p = root / rel
        if p.is_file():
            n = token_count(p.read_text(encoding="utf-8"))
            if n > cap:
                _err(errors, rel, None, f"{n} token，超过预算 {cap}")
    for entry in _entries(reg):
        rel = entry.get("agents_md")
        if not rel or not (root / rel).is_file():
            continue
        lines = (root / rel).read_text(encoding="utf-8").splitlines()
        headings = _headings(lines)
        for index, (i, title) in enumerate(headings):
            if not _heading_matches(title, "现状"):
                continue
            end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
            if end - i - 1 > 15:
                _err(errors, rel, i + 17, f"现状节 {end - i - 1} 行，超过预算 15")
    for rel, cap in LINE_BUDGETS.items():
        p = root / rel
        if p.is_file():
            n = len(p.read_text(encoding="utf-8").splitlines())
            if n > cap:
                _err(errors, rel, cap + 1, f"{n} 行，超过预算 {cap}")


def _anchors(text: str) -> set[str]:
    anchors, counts = set(), {}
    lines = text.splitlines()
    for line, fenced in zip(lines, _fenced(lines)):
        if fenced:
            continue
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if not heading:
            continue
        title = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", heading[1]).lower()
        slug = "".join(c for c in title if c in "-_ " or not unicodedata.category(c).startswith(("P", "S", "C"))).replace(" ", "-")
        count = counts.get(slug, 0)
        counts[slug] = count + 1
        anchors.add(slug + (f"-{count}" if count else ""))
    return anchors


def check_links(root: Path, reg: dict, errors: list[str]) -> None:
    files: set[Path] = set()
    for pattern in LINK_GLOBS:
        files.update(p for p in root.glob(pattern) if p.is_file())
    files.update(root / e["agents_md"] for e in _entries(reg) if e.get("agents_md") and (root / e["agents_md"]).is_file())
    anchors = {}
    for path in sorted(files):
        rel = path.relative_to(root).as_posix()
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in LINK.finditer(line):
                raw = match.group(1) or match.group(2)
                if re.match(r"^[a-z][a-z0-9+.-]*:", raw) or raw.startswith("//"):
                    continue
                target, _, fragment = raw.partition("#")
                dest = path.parent / unquote(target) if target else path
                if not dest.exists():
                    _err(errors, rel, no, f"链接目标不存在：{raw}")
                elif fragment and dest.suffix.lower() == ".md" and dest.is_file():
                    if dest not in anchors:
                        anchors[dest] = _anchors(dest.read_text(encoding="utf-8"))
                    if unquote(fragment) not in anchors[dest]:
                        _err(errors, rel, no, f"链接锚点不存在：{raw}")


def run(root: Path) -> list[str]:
    errors: list[str] = []
    reg_path = root / REGISTRY
    if not reg_path.is_file():
        return [f"{REGISTRY}:1 — 登记文件不存在"]
    try:
        reg = yaml.safe_load(reg_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        return [f"{REGISTRY}:1 — YAML 无效：{e}"]
    for check in (check_registered_paths, check_coverage, check_headings, check_imports, check_budgets, check_links):
        check(root, reg, errors)
    return list(dict.fromkeys(errors))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = ap.parse_args(argv)
    errors = run(args.root.resolve())
    for e in errors:
        print(e)
    if not errors:
        print("check_layers: ok")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

"""测试命令退出码转判决，失败详情限于输出尾部，并附跨模块失败归因（范围外与重复受阻识别）。"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import posixpath
import re
import shlex

from pulseloop.kernel.events import digest
from ..supervisor import run_process
from ..support import check_process, redact

PY_TRACE_RE = re.compile(r'File "([^"]+)", line (\d+)(?:, in ([A-Za-z_][A-Za-z0-9_]*))?')
PYTEST_FAIL_RE = re.compile(
    r"(?m)^(?:FAILED|ERROR)[ \t]+([^\s:]+?)(?:::((?:[^\s\[\]]+|\[[^\n\]]*\])+))?(?=[ \t\r\n]|$)"
)
RUST_LOC_RE = re.compile(r"(?:-->|panicked at)\s+([^\s:']+?):(\d+)(?::\d+)?")
JS_FAIL_RE = re.compile(r"(?m)^FAIL[ \t]+([^\s:]+\.[jt]sx?)(?=[ \t\r\n]|$)")
ADDR_RE = re.compile(r"(?i)(\bat[\s_-]+|@|\b(?:addr(?:ess)?|ptr)\s*[=:]\s*)0x[0-9a-f]{4,}\b")
TIMING_RE = re.compile(r"\bin\s+\d+(?:\.\d+)?\s*(?:ms|s)\b|\b\d+(?:\.\d+)?\s*(?:ms|s)\b")
GENERIC_ROOTS = frozenset({"tests", "test", "src", "python", "crates", "packages", "lib", "pkg", "app", ".agent"})
IGNORE_PARTS = (".venv/", "site-packages/", "dist-packages/", "/usr/", "/opt/", "/Library/", "<frozen", "<string>")
TEST_FILE_SUFFIXES = (
    "_test.py",
    ".test.js",
    ".test.ts",
    ".test.jsx",
    ".test.tsx",
    ".spec.js",
    ".spec.ts",
    ".spec.jsx",
    ".spec.tsx",
)


def _normalize_repo_path(raw: str, ws: Path, cwd: Path | None = None) -> str | None:
    cleaned = raw.strip().strip("'\"")
    if not cleaned or "\x00" in cleaned or any(tok in cleaned for tok in IGNORE_PARTS):
        return None
    try:
        ws_real = ws.resolve()
        cwd_path = ws if cwd is None else (cwd if cwd.is_absolute() else ws / cwd)
        cwd_real = cwd_path.resolve()
        p = Path(cleaned)
        if p.is_absolute():
            for base in (ws_real, ws):
                try:
                    rel = p.resolve().relative_to(base).as_posix()
                except ValueError:
                    try:
                        rel = p.relative_to(base).as_posix()
                    except ValueError:
                        continue
                if rel and rel != "." and not rel.startswith("..") and not any(tok in rel for tok in IGNORE_PARTS):
                    return rel
            return None

        cand_real = (cwd_real / p).resolve()
        try:
            rel = cand_real.relative_to(ws_real).as_posix()
        except ValueError:
            return None
        if not rel or rel == "." or rel == ".." or rel.startswith("../") or any(tok in rel for tok in IGNORE_PARTS):
            return None
        if cand_real.exists():
            return rel
        if cwd_real != ws_real:
            ws_cand = (ws_real / p).resolve()
            try:
                ws_rel = ws_cand.relative_to(ws_real).as_posix()
            except ValueError:
                ws_rel = ""
            if ws_rel and ws_rel != "." and not ws_rel.startswith("..") and ws_cand.exists():
                if not any(tok in ws_rel for tok in IGNORE_PARTS):
                    return ws_rel
        if rel.split("/", 1)[0] in GENERIC_ROOTS:
            return rel
        if cand_real.is_relative_to(cwd_real):
            cwd_rel = cand_real.relative_to(cwd_real).as_posix()
            if cwd_rel and cwd_rel.split("/", 1)[0] in GENERIC_ROOTS:
                return rel
        return None
    except (OSError, ValueError):
        return None


def _is_test_file(rel_path: str) -> bool:
    parts = [p for p in rel_path.split("/") if p]
    if not parts:
        return False
    if parts[0] in ("tests", "test"):
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith(TEST_FILE_SUFFIXES)


def _module_bucket(rel_path: str) -> str | None:
    """提取文件的模块归属桶名：仅对具有明确模块子目录的仓库布局返回桶名（扁平单目录返回 None 防误伤）。"""
    parts = [p for p in rel_path.split("/") if p]
    if len(parts) < 2:
        return None
    first = parts[0]
    if first in ("tests", "test", "crates", "packages"):
        return parts[1] if len(parts) >= 3 else None
    if first in ("src", "python", "lib", "pkg"):
        if len(parts) >= 4:
            return parts[2]
        if len(parts) >= 3:
            return parts[1]
        return None
    return first


def _normalize_write_prefix(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm.rstrip("/") + "/"


def _parse_write_paths(raw_paths) -> tuple[bool, list[str] | None]:
    """解析 write_paths 声明：区分未声明/整仓通配（None）与显式空列表（[]）及受限前缀列表。"""
    if not isinstance(raw_paths, (list, tuple)):
        return False, None
    if len(raw_paths) == 0:
        return True, []
    prefixes: list[str] = []
    for p in raw_paths:
        if not isinstance(p, str):
            continue
        norm = _normalize_write_prefix(p)
        if norm == "":
            return True, None
        if norm is not None:
            prefixes.append(norm)
    return True, prefixes


def _narrowed_write_paths(ctx) -> list[str] | None:
    boundary = (ctx.loop or {}).get("boundary") or {}
    _, prefixes = _parse_write_paths(boundary.get("write_paths"))
    retry_from = ((ctx.node_def or {}).get("retry") or {}).get("from")
    if retry_from:
        target_def = ((ctx.loop or {}).get("nodes") or {}).get(retry_from) or {}
        node_writes = (target_def.get("params") or {}).get("write_paths")
        declared, narrow = _parse_write_paths(node_writes)
        if declared and narrow is not None:
            return narrow
    return prefixes


def _within_prefixes(rel_path: str, prefixes: list[str]) -> bool:
    for pref in prefixes:
        stem = pref.rstrip("/")
        if rel_path == stem or rel_path.startswith(pref):
            return True
    return False


def _prefix_source_bucket(pref: str, ws: Path) -> str | None:
    stem = pref.rstrip("/")
    if not stem or _is_test_file(stem):
        return None
    p = ws / stem
    if p.is_file() or (not p.is_dir() and "." in Path(stem).name):
        return _module_bucket(stem)
    return _module_bucket(f"{stem}/__file__")


def _normalize_signature_text(text: str) -> str:
    text = ADDR_RE.sub(r"\1<addr>", text)
    text = TIMING_RE.sub("", text)
    return text.strip()


def _extract_failure_details(
    text: str, ws: Path, cwd: Path | None = None
) -> tuple[list[str], list[str], int | None, str]:
    failed_files: list[str] = []
    failed_tests: list[str] = []
    file_lines: dict[str, int] = {}

    def add_file(raw: str, lineno: int | None = None) -> None:
        rel = _normalize_repo_path(raw, ws, cwd)
        if rel:
            if rel not in failed_files:
                failed_files.append(rel)
            if lineno is not None and lineno >= 1 and rel not in file_lines:
                file_lines[rel] = lineno

    for m in PYTEST_FAIL_RE.finditer(text):
        add_file(m.group(1))
        if m.group(2) and m.group(2) not in failed_tests:
            failed_tests.append(m.group(2))
    for m in PY_TRACE_RE.finditer(text):
        add_file(m.group(1), int(m.group(2)))
        fn = m.group(3)
        if fn and fn.startswith("test_") and fn not in failed_tests:
            failed_tests.append(fn)
    for m in RUST_LOC_RE.finditer(text):
        add_file(m.group(1), int(m.group(2)))
    for m in JS_FAIL_RE.finditer(text):
        add_file(m.group(1))

    first_line = file_lines.get(failed_files[0]) if failed_files else None

    # 归一化失败签名：去掉运行耗时与指针上下文中的内存地址（保留 0x01/0x02 等普通字面值），并归一化测试名中的内存地址
    err_lines = [
        _normalize_signature_text(ln)
        for ln in text.splitlines()[-20:]
        if ln.strip() and not ln.strip().startswith("---")
    ]
    norm_tests = sorted({_normalize_signature_text(t) for t in failed_tests})
    sig_payload = {"files": sorted(failed_files), "tests": norm_tests, "tail": err_lines[-6:]}
    return failed_files, failed_tests, first_line, digest(sig_payload)


def _build_attribution(ctx, text: str, ws: Path, cwd: Path | None = None) -> tuple[dict | None, int | None]:
    failed_files, failed_tests, first_line, signature = _extract_failure_details(text, ws, cwd)
    if not failed_files:
        return None, None
    changed_files: list[str] = []
    for val in (ctx.inputs or {}).values():
        if isinstance(val, Mapping) and isinstance(val.get("changed_files"), list):
            for f in val["changed_files"]:
                if isinstance(f, str) and f and f not in changed_files:
                    changed_files.append(f)

    write_prefixes = _narrowed_write_paths(ctx)
    changed_set = set(changed_files)
    changed_buckets = {b for f in changed_files if (b := _module_bucket(f))}
    writable_source_buckets: set[str] = set()
    if write_prefixes is not None:
        writable_source_buckets.update(
            b for pref in write_prefixes if (b := _prefix_source_bucket(pref, ws))
        )
        writable_source_buckets.update(
            b
            for f in changed_files
            if not _is_test_file(f) and _within_prefixes(f, write_prefixes) and (b := _module_bucket(f))
        )

    def covered_by_write_scope(rel_path: str, bucket: str | None) -> bool:
        if write_prefixes is None:
            return True
        if _within_prefixes(rel_path, write_prefixes):
            return True
        return _is_test_file(rel_path) and bucket is not None and bucket in writable_source_buckets

    in_scope: list[str] = []
    out_of_scope: list[str] = []

    for f in failed_files:
        bucket = _module_bucket(f)
        if f in changed_set:
            in_scope.append(f)
        elif not covered_by_write_scope(f, bucket):
            out_of_scope.append(f)
        elif changed_buckets and bucket is not None and bucket in changed_buckets:
            in_scope.append(f)
        elif changed_buckets and bucket is not None and bucket not in changed_buckets:
            out_of_scope.append(f)
        else:
            in_scope.append(f)

    if out_of_scope and not in_scope and (changed_files or write_prefixes is not None):
        scope = "out_of_scope"
    elif in_scope and out_of_scope:
        scope = "mixed"
    elif in_scope:
        scope = "in_scope"
    else:
        scope = "unknown"

    outside_write = (write_prefixes is not None) and all(
        not covered_by_write_scope(f, _module_bucket(f)) for f in failed_files
    )
    prior = ctx.prior_attribution if isinstance(getattr(ctx, "prior_attribution", None), Mapping) else None
    repeated = bool(prior and prior.get("scope") == "out_of_scope" and prior.get("signature") == signature)
    stop_retry = scope == "out_of_scope" and (outside_write or repeated)

    attr = {
        "scope": scope,
        "signature": signature,
        "failed_files": failed_files,
        "failed_tests": failed_tests,
        "in_scope_files": in_scope,
        "out_of_scope_files": out_of_scope,
        "changed_files": changed_files,
        "outside_write_paths": outside_write,
        "repeated": repeated,
        "stop_retry": stop_retry,
    }
    return attr, first_line


class TestsProvider:
    META = {"help": "跑测试命令，退出码 0 为 pass，否则 fail", "args": [
        {"name": "command", "required": False, "type": "string", "help": "测试命令，shlex 拆分、不经 shell；与 argv 二选一"},
        {"name": "argv", "required": False, "type": "list", "help": "命令参数列表；与 command 二选一"}]}

    async def check(self, ctx, attempt):
        args = ctx.params.get("args", {})
        argv = args.get("argv", args.get("command"))
        if isinstance(argv, str):
            argv = shlex.split(argv)
        if not argv:
            raise ValueError("tests 需要 command 或 argv")
        ws = Path(ctx.workspace)
        cwd = ws / (ctx.params.get("cwd") or ".")
        proc = await run_process(argv, cwd,
                                 env=ctx.environment, timeout=ctx.timeout,
                                 idle_timeout=ctx.idle_timeout, on_line=attempt.line)
        attempt.record("stdout", proc.stdout)
        attempt.record("stderr", proc.stderr)
        if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
            check_process(proc)
        if proc.exit_code == 0:
            return {"status": "pass", "findings": []}
        combined = proc.stdout + proc.stderr
        attr, first_line = _build_attribution(ctx, combined, ws, cwd=cwd)
        code = "TEST_FAILED_OUT_OF_SCOPE" if (attr and attr["scope"] == "out_of_scope") else "TEST_FAILED"
        finding: dict = {
            "severity": "error",
            "code": code,
            "message": redact(combined, attempt.secrets)[-4000:],
        }
        if attr and attr["failed_files"]:
            finding["path"] = attr["failed_files"][0]
            if first_line is not None:
                finding["line"] = first_line
            finding["data"] = {"attribution": attr}
        result: dict = {"status": "fail", "findings": [finding]}
        if attr:
            result["data"] = {"attribution": attr}
            if attr["scope"] == "out_of_scope":
                locs = "、".join(attr["out_of_scope_files"][:3])
                suffix = "（连续重复受阻，已停止返工）" if attr["repeated"] else (
                    "（不在本任务可写范围内，已停止返工）" if attr["outside_write_paths"] else "（与本次改动无交集）"
                )
                result["summary"] = f"跨模块/范围外测试失败：{locs}{suffix}"
        return result

"""CLI / MCP 共用的编译、填空、回读边界；不执行模型给出的结构命令。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from ..authoring import catalog as C, compile as compiler, mutations as M, programs
from ..services.common import digest
from ..services.explain import explain
from . import commands, pools


def error(code, message, at=""):
    return {"code": code, "message": message, "at": at, "fix": ""}


def check_notes(notes):
    if not isinstance(notes, list) or any(
        not isinstance(n, dict) or set(n) != {"at", "text"}
        or not all(isinstance(n[k], str) and n[k].strip() for k in ("at", "text")) for n in notes
    ):
        return [error("NOTES_SCHEMA", "notes 必须是 [{at: 非空字符串, text: 非空字符串}]")]
    return []


def design_check(draft, catalog, directory=None):
    """compile。给了程序目录时，"不在 catalog" 的程序文件其实在目录里的，补上它为什么没被列出（如 YAML 重复键），
    免得人只看到"不在 catalog"去猜。"""
    result = compiler.compile(draft, catalog)
    if directory is None:
        return result
    for ref in set(program_refs(draft)):
        gone = [e for e in result.errors if e["code"] == "PROGRAM_UNAVAILABLE" and e["message"].startswith(f"{ref} ")]
        if not gone or not (Path(directory) / ref).is_file():
            continue
        why = [e["message"] for e in programs.check({"node_file": ref}, Path(directory)) if e["code"] == "NODE_FILE"]
        for e in gone if why else []:
            e["message"] += f"（文件在，但没进目录：{why[0]}）"
    return result


def fill(loop, holes, records, node, path, value, catalog):
    """先查精确白名单，再在副本上校验；null 是值而非删除命令。"""
    try:
        value = commands.strict_json(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (ValueError, TypeError):
        return [error("HOLE_VALUE", "填写值必须是有限 JSON", f"{node}.{path}")]
    errors = compiler.fill(loop, holes, node, path, value, catalog)
    if errors:
        return errors
    # provider 改变可能重设 model 默认值；旧填写不能代替对新模型的确认。
    def retained(r):
        current = loop["nodes"][r["node"]]
        for part in r["path"].split("."):
            current = current[part]
        return (r["node"], r["path"]) != (node, path) and current == r["value"]
    records[:] = [r for r in records if retained(r)]
    records.append({"node": node, "path": path, "value": copy.deepcopy(value)})
    return []


def restore(loop, holes, previous, catalog):
    records = []
    for r in previous:
        fill(loop, holes, records, r["node"], r["path"], r["value"], catalog)
    return records


def validate(loop, holes, records, directory, *, catalog=None):
    done = {(r["node"], r["path"]) for r in records}
    missing = [error("HOLE_REQUIRED", "请明确填写或确认 prefill", f"{h['node']}.{h['path']}")
               for h in holes if (h["node"], h["path"]) not in done]
    def placeholder(value):
        if isinstance(value, str):
            return "<待填写>" in value
        if isinstance(value, dict):
            return any(placeholder(v) for v in value.values())
        return isinstance(value, list) and any(placeholder(v) for v in value)
    missing += [error("HOLE_REQUIRED", "仍含待填写占位符", f"{r['node']}.{r['path']}")
                for r in records if placeholder(r["value"])]
    return (missing + M.validate(loop, channels=C.channel_names(catalog))["errors"]
            + compiler.check_args_errors(loop, catalog) + programs.check_loop(loop, Path(directory), limits=True))


def render_fills(records):
    # JSON 保留换行转义，保证每个 hole 正好一行。
    return [f"{r['node']} | {r['path']} | " + json.dumps(r["value"], ensure_ascii=False) for r in records]


async def readback(spec, loop, records, executors=None, *, directory=None, holes=(), catalog=None):
    errors = validate(loop, holes, records, directory or Path.cwd(), catalog=catalog)
    if errors:
        return {"errors": errors}
    errors = compiler.verify(spec, loop, executors)
    if errors:
        return {"errors": [error("COMPILER_BUG", json.dumps(errors, ensure_ascii=False))]}
    out = await explain(copy.deepcopy(loop), program_dir=Path(directory or Path.cwd()))
    return {"errors": out.errors, "explain": (out.data or {}).get("lines", []),
            "fills": copy.deepcopy(records), "lines": render_fills(records) + (out.data or {}).get("lines", [])}


def record(spec, notes, records, loop):
    return {"spec": copy.deepcopy(spec), "notes": copy.deepcopy(notes), "holes": copy.deepcopy(records),
            "loop_digest": digest(loop), "readback": True}


def relocate_programs(loop, directory, output_dir):
    """与 programs.check_loop 相同的引用范围（programs.reference_holders：契约定义的程序引用位置）；
    程序的业务参数、schema、vars 里同名的 node_file 是数据，原样保留。"""
    for _, holder in programs.reference_holders(loop):
        holder["node_file"] = os.path.relpath((directory / holder["node_file"]).resolve(), output_dir.resolve())


def relocate(loop, spec, records, directory, output_dir):
    """存到 output_dir：loop、设计源码、填写记录里的程序引用一起改成相对 output_dir 的拼写，返回三份副本。
    recompile 按旁文件 compile(spec) 再套回填写，填写不跟着改就会把保存前的拼写写回 loop。"""
    saved, saved_spec = copy.deepcopy(loop), copy.deepcopy(spec)
    relocate_programs(saved, Path(directory), Path(output_dir))
    relocate_spec(saved_spec, loop, saved)
    saved_records = [{**copy.deepcopy(r), "value": relocate_hole(r, loop, directory, output_dir)} for r in records]
    return saved, saved_spec, saved_records


def relocate_hole(record, loop, directory, output_dir):
    """一条填写按它在 loop 里的位置（node + path）重定位，与整份 loop 同一规则：把值放回 loop 副本的原位置，
    按契约的程序引用位置重定位后取回。同样的字符串落在业务参数里（如 program 的 params.args.node_file）不是引用。"""
    parts = record["path"].split(".")
    scratch = copy.deepcopy(loop)
    holder = scratch["nodes"][record["node"]]
    for part in parts[:-1]:
        holder = holder.setdefault(part, {})
    holder[parts[-1]] = copy.deepcopy(record["value"])
    relocate_programs(scratch, Path(directory), Path(output_dir))
    return holder[parts[-1]]


def relocate_spec(spec, before, after):
    """保存目录变化只变程序引用的拼写，设计与产物保持同一文件身份。"""
    source = spec.get('value', spec) if set(spec) == {'value', 'assumed'} else spec
    steps = source['steps']
    if isinstance(steps, dict):
        steps = steps['value']
    for wrapped in steps:
        step = wrapped.get('value', wrapped) if set(wrapped) == {'value', 'assumed'} else wrapped
        nid = step['id']
        if isinstance(nid, dict):
            nid = nid['value']
        if before['nodes'][nid]['kind'] != 'program':
            continue
        program = step['program']
        if set(program) == {'value', 'assumed'}:
            program = program['value']
        ref = after['nodes'][nid]['params']['node_file']
        if isinstance(program['node_file'], dict):
            program['node_file']['value'] = ref
        else:
            program['node_file'] = ref


def _bare(value):
    return value["value"] if isinstance(value, dict) and set(value) == {"value", "assumed"} else value


def program_refs(spec):
    """设计源码里 program 步骤的 node_file 引用（剥掉 assumed 包装）。"""
    steps = _bare(_bare(spec).get("steps")) if isinstance(_bare(spec), dict) else None
    for wrapped in steps if isinstance(steps, list) else []:
        step = _bare(wrapped)
        program = _bare(step.get("program")) if isinstance(step, dict) else None
        if isinstance(program, dict) and isinstance(_bare(program.get("node_file")), str):
            yield _bare(program["node_file"])


def program_catalog(installed, spec, directory):
    """重编用的 catalog：保存时程序引用已重定位成相对 loop 所在目录，逐个到程序所在目录扫描，条目按原引用登记。"""
    entries, scanned = {}, {}
    for ref in program_refs(spec):
        target = (Path(directory) / ref).resolve()
        if target.parent not in scanned:
            try:
                scanned[target.parent] = {(target.parent / e["node_file"]).resolve(): e
                                          for e in C.scan_node_files(target.parent)}
            except FileNotFoundError:
                scanned[target.parent] = {}
        if target in scanned[target.parent]:
            entries[ref] = {**scanned[target.parent][target], "node_file": ref}
    return pools.build_catalog(installed, list(entries.values()))


def check_record(saved):
    """设计记录（create/MCP save 写的旁文件）够不够重编：spec、notes、holes 填写都要在。"""
    if not isinstance(saved, dict) or not isinstance(saved.get("spec"), dict):
        return "缺 spec（设计稿）"
    if check_notes(saved.get("notes")):
        return "的 notes 不是 [{at, text}]"
    holes = saved.get("holes")
    if not isinstance(holes, list) or any(not isinstance(h, dict) or not isinstance(h.get("node"), str)
                                          or not isinstance(h.get("path"), str) or "value" not in h for h in holes):
        return "缺 holes 填写记录 [{node, path, value}]"
    return ""


def recompile(saved, name, catalog, directory):
    """当前编译器重编已确认的设计稿并套回原填写：compile → fill → validate → verify，任何一步不过都只返回错误。
    返回 (loop, 新设计记录, errors)；设计稿、notes、填写原样沿用，只有 loop 与 loop_digest 跟着编译器变。"""
    compiled = design_check(saved["spec"], catalog, directory)
    if compiled.errors:
        return None, None, compiled.errors
    loop = compiled.loop
    loop["name"] = name
    records, errors = [], []
    for r in saved["holes"]:
        errors += fill(loop, compiled.holes, records, r["node"], r["path"], r["value"], catalog)
    errors = errors or validate(loop, compiled.holes, records, directory, catalog=catalog)
    if errors:
        return None, None, errors
    mismatch = compiler.verify(saved["spec"], loop, catalog.get("executors"))
    if mismatch:
        return None, None, [error("COMPILER_BUG", json.dumps(mismatch, ensure_ascii=False))]
    return loop, record(saved["spec"], saved["notes"], records, loop), []

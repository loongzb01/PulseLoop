"""程序节点共用执行路径；argv 的权限检查由调用方负责。"""
import os
from dataclasses import replace
from pathlib import Path

import yaml

from .base import node
from ..supervisor import run_process
from ..support import RuntimeFailure, check_process, object_output, validate


MERGE_TAG = "tag:yaml.org,2002:merge"


class UniqueSafeLoader(yaml.SafeLoader):
    """与创建期 authoring/programs.py 的 StrictLoader 同一份规则（两层不许互相依赖，
    tests/authoring/test_strict_node_yaml.py 逐例核对）：重复键与合并键 << 拒绝；不可哈希的键按 YAML 无效。"""

    def construct_mapping(self, node, deep=False):
        keys = set()
        for key_node, _ in node.value:
            line = f"（第 {key_node.start_mark.line + 1} 行）"
            if key_node.tag == MERGE_TAG:
                raise ValueError(f"node_file 不支持 YAML 合并键 <<{line}")
            key = self.construct_object(key_node, deep=deep)
            try:
                seen = key in keys
            except TypeError:
                continue
            if seen:
                raise ValueError(f"node_file 含重复键 {key!r}{line}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


async def load_node(path):
    try:
        definition = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=UniqueSafeLoader)
    except OSError:
        raise ValueError("node_file 无法读取") from None
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise ValueError("node_file YAML 无效" + (f"（第 {mark.line + 1} 行）" if mark else "")) from exc
    validate("node", definition)
    return definition


async def resolve_argv(ctx, definition=None) -> list[str]:
    """宿主先核对返回的最终命令；同一 ctx 执行时复用此快照。definition 是宿主已读入（并计入输入身份）的
    node_file 定义：给了就用这一份，不再读文件，预检、执行与输入身份是同一份内容（C-09）。"""
    if ctx.resolved_argv is not None:
        return ctx.resolved_argv
    if ctx._program_resolution is None:
        p = ctx.params.get("args", {}) if ctx.node_def["kind"] == "check" else ctx.params
        if "node_file" in p:
            path = Path(ctx.workspace) / p["node_file"]
            if definition is None:
                definition = await load_node(path)
            argv = definition["command"]["argv"][:]
            for i, arg in enumerate(argv):
                if not arg.startswith("-") and not Path(arg).is_absolute() and os.path.isfile(path.parent / arg):
                    argv[i] = str((path.parent / arg).resolve())
        else:
            definition = None
            argv = list(p["argv"])
        ctx._program_resolution = (tuple(argv), definition)
    return list(ctx._program_resolution[0])


async def execute_program(ctx, attempt, params=None):
    if ctx.program_error is not None:
        raise RuntimeFailure("invalid_output", ctx.program_error)
    p = ctx.params if params is None else params
    cwd = Path(ctx.workspace) / p.get("cwd", ".")
    timeout, idle = ctx.timeout, ctx.idle_timeout
    schema = p.get("output_schema")
    args = p.get("args", {})
    argv = ctx.resolved_argv if ctx.resolved_argv is not None else await resolve_argv(ctx)
    if "node_file" in p:
        definition = (ctx._program_resolution[1] if ctx._program_resolution is not None
                      else await load_node(Path(ctx.workspace) / p["node_file"]))
        object_output(args, definition.get("params_schema"))
        cwd = Path(ctx.workspace) / definition["command"].get("cwd", ".")
        timeout = min(t for t in (definition["timeout_seconds"], ctx.timeout) if t is not None)
        idle = definition.get("idle_timeout_seconds", ctx.node_def.get("idle_timeout_seconds", timeout))
        schema = definition["output_schema"]
        if ctx.env_allow is None:
            ctx = replace(ctx, env_allow=list(dict.fromkeys([*ctx.params.get("env", []), *definition.get("env", [])])))
    attempt.secrets = ctx.environment
    try:
        proc = await run_process(argv, cwd, ctx.stdin(args), ctx.environment, timeout, idle, attempt.line,
                                 stdout_errors="strict")
    except UnicodeDecodeError as exc:
        failure = RuntimeFailure("invalid_output", "程序 JSON stdout 不是有效 UTF-8 编码")
        failure.stdout, failure.stderr = exc.stdout, exc.stderr
        raise failure from None
    attempt.record("stdout", proc.stdout)
    attempt.record("stderr", proc.stderr)
    check_process(proc)
    return object_output(proc.stdout, schema)


@node("program")
async def run(ctx, attempt):
    return await execute_program(ctx, attempt)

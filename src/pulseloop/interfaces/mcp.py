"""stdio MCP：commands.yaml 的薄适配器；每个服务进程持有一份创建会话。"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import shlex
import sys
from contextlib import suppress
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator
from pulseloop.authoring import catalog as C
from pulseloop.kernel import types as T
from pulseloop.services.common import design_path as sidecar, design_warning, digest
from . import cli, commands as K
from .creator import program_limits, render_design, DESIGN_EXAMPLE, DESIGN_GUIDE
from . import creation, pools

if TYPE_CHECKING:
    from mcp import types
    from mcp.server.fastmcp import FastMCP

FLOW = """## 创建流程（通过 pulseloop MCP 工具）
init 命名 → 设计 → design_check(draft, notes) → 向人展示 lines → 等人确认 → confirm_spec(digest)
→ 代码编译并返回 holes 与 explain → fill(node,path,value) → validate → readback → 人确认 → save(path)。
不能跳过两次人的确认；没有回复就等，不能把模型自己的判断当成人同意。
notes:[{at,text}] 记录补充和假设；assumed 值须向人说明。design_check 通过时返回 errors=[]、lines（给人看的确认表）、digest、phase；
不通过时 errors 列出 schema 与编译错误，先修设计。完整 schema 在 design_schema。
设计稿字段写法不清楚先调 design_schema（design.schema.json 全文与最小示例），不要逐条试错。
目录分两段：设计段（种类、谁来做与强度、字段表、规则）写设计稿时看；填空段（参数、模板、程序契约）填 holes 时看。
catalog 按当前阶段返回对应那段，phase=design/fill 可显式要；不给 dir 用本会话已选的程序目录，只有设计段给了别的 dir 才切换。
confirm_spec 使用最近一次 design_check 的 digest；确认即编译，骨架不经过模型。
digest 绑定设计稿、notes 与这次编出来的样子（结构、执行者池展开、默认执行者、holes、确认表）：这些变了旧 digest 作废，重新 design_check、给人看、再确认。
描述里点名后端或模型（如“用 claude”）必须写进 with，不能当备注；例 "with": {"backend": "claude", "model": "claude-sonnet-5-5"}。
设计段目录列出本机池名时，agent/judge 可写 with.pool=池名代替 backend/model/effort（互斥）；编译时池展开成候选冻结进 loop，改池后用 recompile 重编。
fill 只接受 holes 中的精确 (node,path)，有 choices 时只许选其中值，prefill 也须明确确认。禁止结构命令；改结构请 revise_spec(draft,notes)，
回设计段重新检查、请人确认和编译，兼容的填写按 (node,path) 保留。
validate 通过后 readback 由代码 verify(spec,loop)，必须无差异；COMPILER_BUG 停下，不得用模型修结构。
给人看每个 hole 的完整填写内容及 explain，等确认再 save；改填写后须再次 validate/readback。
save 默认存 ~/.pulseloop/loops/<loop 名>.json（之后在任何目录都能按名字跑）；同时写设计稿、notes、holes 填写、loop_digest、readback=true。
save 不覆盖已存在文件；确认覆盖传 force=true。保存后告诉人返回的绝对路径，建议 `pulseloop tui design --loop <路径>` 看结构。
保存后再建一个：init 或 design_check 开始新一段（上一段的设计稿、填写与确认已清空，程序目录回到服务当前目录）；
要换程序目录就在 saved 后 catalog(dir) 开新段。编译器升级后已保存的 loop 用 recompile(loop) 按旁文件重编。
## 运行（run / resume / wait / inspect）
run 的 loop 可以写路径，也可以写注册表里的名字（不含 / 且不以 .json 结尾；名字 = 文件名去掉 .json，
扫 ./loops、./loop.json、PULSELOOP_LOOPS、~/.pulseloop/loops，同名前面的优先）。每个已注册的 loop 还有一个 run-<名字> prompt。
run 起跑后等到第一个暂停或结束才返回（最多等 wait 秒，默认 600），返回 lines（给人看的进度）、pause 与 seq；
到点还没停返回 status=running，用 wait(run_dir, since_seq=seq) 接着等，直到 paused 或结束。
wait 是观察窗口：最多看 wait 秒，到停点就返回；wait=0 立即返回当前快照。等运行器初始化（第一条事件）与旧运行器放锁
只在 run/resume 里，wait 不等。status 只有四种：starting（运行器待认领或还没写出第一条事件，seq=0）、running（在跑；
或回答已记录、等运行器接手）、paused（等人回答）、结束（success/failure/stopped）；目录坏了返回错误。
running 时 next 给 wait（有进程持着运行目录）或 resume（没人在跑：进程被杀或机器重启）。seq 是日志里实际可见的事件数。
暂停时把 lines 和暂停的问题、选项原样转述给人，等人回答；拿到人的答案再 resume(run_dir, action, pause_seq)，
同样跑到下一个停点。批准、驳回、放行、选支线、停止都是人的决定：模型不得替人回答审批，
不得按自己的判断或"看起来没问题"代答；人没回复就等。inspect 随时看状态，也带 lines。
运行在独立进程里跑（日志与 runner.log 在 run_dir），关闭服务、断开连接都不影响它；重连后用 wait(run_dir) 接着等。
一两个小时的代码任务就这样跑：run 到点返回 running，反复 wait，直到暂停或结束。
""" + DESIGN_GUIDE
READBACK = "向人展示每个 hole 的完整内容与 explain（含分支终点），等人确认后 save；修改填写须再次 validate/readback。"
READ_ONLY = {"catalog", "validate", "explain", "design_schema"}
RUNTIME = {"run", "resume", "inspect", "recompile", "executors"}
# 创建会话状态变更工具：共用会话级 asyncio.Lock 串行化，防止并发交错污染 phase / loop / readback_digest。
SESSION_TOOLS = frozenset({
    "init", "design_check", "confirm_spec", "revise_spec",
    "fill", "validate", "readback", "save", "catalog", "recompile",
})
# commands.yaml 里只给 CLI 直搭的结构命令：MCP 的结构由设计稿决定（改结构走 revise_spec），这些不注册成工具
CLI_STRUCTURE = {"add", "remove", "set", "var", "boundary", "iterate", "then", "branch", "retry", "fanout", "publish"}
# 编译核对失败（compiler_bug）后创建停止，但已有运行照常可等、可看、可回答：运行器是独立进程，不受创建会话影响。
# recompile 属于编译，同样停。
AFTER_COMPILER_BUG = READ_ONLY | {"run", "resume", "wait", "inspect", "executors"}
# 起运行器后至少等这么久看到这次的第一条新事件（初始化、建工作树）；之前退出的按它的结果行当场报错
FIRST_EVENT_WAIT = 5.0
# run / resume / wait 等到停点的默认秒数；到点没停返回 running，客户端再调 wait
WAIT_DEFAULT = cli.MCP_WAIT_DEFAULT
RELAY = "暂停时把 lines 和问题、选项原样转述给人，拿到人的答案再 resume；模型不得替人回答审批"
JSON_VALUE = {"type": ["string", "number", "boolean", "object", "array", "null"]}
# MCP 工具的参数名必须是 ASCII（Claude 等客户端按 ^[a-zA-Z0-9_.-]+$ 过滤，否则整个工具被丢弃）。
# commands.yaml 里的中文位置参数在这里换成别名；命令行渲染时再换回去。
ALIAS = {"参数": "params", "目标": "target", "路径": "path", "值": "value"}


# SSOT 里只给 CLI 的参数（按 commands.yaml 的完整参数名）：MCP 的 run/resume 总是起独立运行器，没有 detach 可选；
# resume 的 --run-dir 是位置参数 run_dir 的 CLI 别写法，MCP 只有 run_dir 一个参数
CLI_ONLY = {"run": {"--detach"}, "resume": {"--run-dir", "--detach"}}
# 只给 MCP 的参数：catalog 按阶段返回设计段或填空段目录，phase 可显式要另一段（CLI 的 catalog 给人看三段全文）
MCP_ONLY = {"catalog": {"phase": {"type": "string", "enum": ["design", "fill"],
                                  "description": "要哪段目录：design 写设计稿用，fill 填 holes 用；不给按当前阶段"}}}
# SSOT 没标类型、MCP 侧只能是字符串的选项（F-14）：catalog 的 dir 是路径，数字、对象过不了对外 schema
MCP_TYPES = {"catalog": {"dir": {"type": "string"}}}


def argument_schema(spec: dict) -> dict:
    """SSOT 的 name/required/help/type → MCP schema；未标类型的选项沿用命令解析器的 JSON 值。"""
    props, required = {}, []
    for arg in spec["args"]:
        key = K._key(arg["name"])
        if arg["name"] in CLI_ONLY.get(spec["name"], ()):
            continue
        name = ALIAS.get(key, key)
        typ = arg.get("type")
        if typ:
            schema = {"type": {"int": "integer", "bool": "boolean", "list": "array"}.get(typ, typ)}
        elif key == "参数":
            schema = {"type": "object"}
        elif arg["name"].startswith("--") or key == "值":
            schema = dict(JSON_VALUE)
        else:
            schema = {"type": "string"}
        schema = MCP_TYPES.get(spec["name"], {}).get(name, schema)
        props[name] = {**schema, "description": arg["help"]}
        if arg["required"]:
            required.append(name)
    props.update(MCP_ONLY.get(spec["name"], {}))
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def command_line(spec: dict, args: dict) -> str:
    """结构化参数转现有命令协议，不经过 shell。--x=值 防止值被当成选项。"""
    def value(v):
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, allow_nan=False)

    tokens = [spec["name"]]
    for arg in spec["args"]:
        key = K._key(arg["name"])
        name = ALIAS.get(key, key)
        if name not in args:
            continue
        v = args[name]
        if not arg["name"].startswith("--"):
            if v is None and not arg["required"]:
                continue
            tokens.append(json.dumps(v, ensure_ascii=False, allow_nan=False) if key == "值" else value(v))
            continue
        if v is None and not arg["required"]:
            continue
        options = v.items() if key == "参数" else [(key, v)]
        for opt, val in options:
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", opt):
                raise cli.CliError("BAD_ARGS", f"无效参数名 {opt}")
            if val is None and not arg["required"]:
                continue
            repeated = (spec["name"] == "iterate" and opt in {"metric", "accept", "exit", "pause"}
                        or spec["name"] == "branch" and opt == "equals" or opt == "var")
            values = val if repeated and isinstance(val, list) else [val]
            if not values:
                tokens.append("--" + opt.replace("_", "-"))
            for item in values:
                tokens.append("--" + opt.replace("_", "-") + "=" + value(item))
    return shlex.join(tokens)


def part_text(cat: dict, part: str) -> str:
    """该段目录文本；超 2000 时省略 installed 参数细节再渲染。"""
    try:
        return C.render(cat, part)
    except C.CatalogBudgetError:
        return C.render(cat, part, installed_details=False)


def instructions(cat: dict | None = None) -> str:
    """服务说明。cat 给了就用它（服务启动时传会话刚建好的那份，同一目录不扫第二遍，E-16）；不给才现扫当前目录。"""
    if cat is None:
        cat = pools.build_catalog(cli._installed(), C.scan_node_files("."))
    # 创建从设计段开始：先给设计段目录；填空时 catalog 工具按阶段返回填空段目录。
    return "本机设计段目录（写设计稿用）：\n" + part_text(cat, "design") + "\n\n" + FLOW


def loops_home() -> Path:
    """save 不给 path 时的目录：注册表里 ~/.pulseloop/loops，任何 cwd 下都能按名字找到。每次取，跟着 HOME 走。"""
    return Path.home() / ".pulseloop" / "loops"


def same_dir(a: Path, b: Path) -> bool:
    """同一物理目录（大小写不敏感的卷、符号链接、不同写法）不算变化。"""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(a).resolve() == Path(b).resolve()


def same_file(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


class _PulseLoopTools:
    def __init__(self):
        from mcp import types

        self._session_lock = asyncio.Lock()
        self.new_segment()
        # 本服务起过的运行器（services.detach）；只用来更快知道子进程退出，状态一律从运行目录的日志读
        self.runners: dict = {}
        self.command_specs = {s["name"]: s for s in cli.all_commands()
                              if s["group"] == "authoring" and s["name"] not in CLI_STRUCTURE or s["name"] in RUNTIME}
        self.definitions = {name: types.Tool(name=name, description=s["help"], inputSchema=argument_schema(s))
                            for name, s in self.command_specs.items()}
        for name, description, properties in [
            ("design_schema", "只读：返回设计稿的 design.schema.json 全文与一个能编译的最小示例", {}),
            ("design_check", "检查设计 schema 与 compile errors，返回确认文案；字段写法见 design_schema", {"draft": {"type": "object"}, "notes": {"type": "array"}}),
            ("revise_spec", "改结构请 revise_spec；返回设计段重新确认编译", {"draft": {"type": "object"}, "notes": {"type": "array"}}),
            ("fill", "只填写编译器给出的 hole", {"node": {"type": "string"}, "path": {"type": "string"}, "value": JSON_VALUE}),
            ("confirm_spec", "人确认设计稿后提交 digest，代码编译并返回 holes 与 explain", {"digest": {"type": "string"}}),
            ("readback", "校验后回读，与设计稿对照并请人确认", {}),
            ("save", "人确认回读后保存 loop 与设计回读记录；path 不给时存到 ~/.pulseloop/loops/<loop 名>.json（注册表按名字可找到）；已存在不覆盖，确认覆盖传 force=true",
             {"path": {"type": "string"}, "force": {"type": "boolean"}}),
            ("simulate", "不调模型不跑程序，模拟内存中当前 loop", {}),
            ("wait", "接着等 run/resume 没跑完的运行，到下一个暂停或结束（最多 wait 秒，默认 600）才返回；wait=0 立即返回当前快照。"
                     "返回 since_seq 之后的 lines、pause 与 seq（日志里实际可见的事件数）；status 是 starting/running/paused/"
                     "结束（success/failure/stopped）之一，到点没停仍是 running。" + RELAY,
             {"run_dir": {"type": "string", "description": "运行目录"},
              "since_seq": {"type": "integer", "minimum": 0, "description": "只列这个 seq 之后的事件；用上次返回的 seq"},
              "wait": {"type": "number", "minimum": 0, "description": "最多等多少秒，默认 600"}}),
        ]:
            self.definitions[name] = types.Tool(name=name, description=description, inputSchema={
                "type": "object", "properties": properties, "required": [k for k in properties if k != "notes" and not (name == "save" and k in {"path", "force"})
                             and not (name == "wait" and k in {"since_seq", "wait"})],
                "additionalProperties": False})

        # 运行在独立进程里（services.detach），服务关闭不取消、不等待它们
        super().__init__("pulseloop", instructions=instructions(self.catalog))

        @self.prompt(name="create", description="用自己的模型设计、代码编译、填空、人回读确认一个 loop")
        def create(description: str) -> str:
            return self.instructions + "\n用户想搭的 loop：\n" + description

        self.run_prompts = run_prompts()   # 启动扫一次；list_prompts / get_prompt 时重扫

    async def list_tools(self) -> list[types.Tool]:
        return list(self.definitions.values())

    async def list_prompts(self) -> list[types.Prompt]:
        """固定的 create 加注册表里每个 loop 的 run-<名字>；每次重扫，新存的 loop 不用重启服务。"""
        from mcp import types

        self.run_prompts = run_prompts()
        return [*await super().list_prompts(), *(types.Prompt(
            name=name, description=run_description(x),
            arguments=[types.PromptArgument(name=v["name"], description=var_description(v), required=v["required"])
                       for v in x["vars"]]) for name, x in self.run_prompts.items())]

    async def get_prompt(self, name: str, arguments: dict | None = None) -> types.GetPromptResult:
        from mcp import types

        self.run_prompts = run_prompts()
        if name not in self.run_prompts:
            return await super().get_prompt(name, arguments)
        x, given = self.run_prompts[name], {k: v for k, v in (arguments or {}).items() if v is not None}
        known = {v["name"] for v in x["vars"]}
        extra = sorted(set(given) - known)
        if extra:
            raise ValueError(f"{name} 没有参数 {'、'.join(extra)}（有：{'、'.join(sorted(known)) or '无'}）")
        missing = [v["name"] for v in x["vars"] if v["required"] and v["name"] not in given]
        if missing:
            raise ValueError(f"{name} 缺必填参数 {'、'.join(missing)}")
        return types.GetPromptResult(description=run_description(x), messages=[types.PromptMessage(
            role="user", content=types.TextContent(type="text", text=run_text(x, given)))])

    def ok(self, result=None):
        return cli.response(True, result, summary=self.summary())

    def fail(self, code, message, fix=""):
        return cli.response(False, errors=[{"code": code, "message": message, "at": "", "fix": fix}],
                            summary=self.summary())

    def summary(self, errors: list | None = None) -> dict:
        """会话 loop 的摘要。设计段之后纳入本阶段的校验（E-08a）：holes 没填齐、仍含占位符、程序不过，valid 都是 false，
        与同一响应里 validate 的结论一致。errors 给了就用它（validate 刚算过），否则现算。"""
        out = cli.summary_of(self.loop, catalog=self.catalog)
        if self.phase == "design" or not out.get("valid"):
            return out
        if errors is None:
            errors = creation.validate(self.loop, self.holes, self.fills, self.program_dir, catalog=self.catalog)
        return {**out, "valid": False} if errors else out

    def stale(self, compiled) -> dict | None:
        """confirm_spec 时按当前 catalog 再编一次：编出来的令牌必须还是给人看的那张确认表的令牌。
        不一样且 catalog 变过（同目录刷新后池成员、程序参数、默认执行者变了）：退回设计段重新给人看；
        catalog 没变却不一样：编译器的错，停会话。"""
        lines, inputs = self.confirmation(compiled)
        if not compiled.errors and confirm_token(self.spec, self.notes, compiled, lines) == self.shown["token"]:
            return None
        if inputs == self.shown["catalog"]:
            if compiled.errors:
                return None   # 调用方按 COMPILER_BUG 报
            self.phase = "compiler_bug"
            return self.fail("COMPILER_BUG", "同一份设计稿与 catalog 两次编译结果不同")
        diff = [x for x in lines if x not in self.shown["lines"]]
        why = ("；".join(e["message"] for e in compiled.errors) if compiled.errors
               else "变了的行：" + "；".join(diff) if diff else "编译结果与确认表不同（骨架、执行者或 holes）")
        self.spec = None
        self.reset_checks()
        return cli.response(False, errors=[{
            "code": "SPEC_STALE", "at": "", "fix": "design_check",
            "message": f"人确认的确认表之后 catalog 刷新了（程序目录 {self.program_dir}、执行者池），这份设计稿现在编出来不一样：{why}。设计稿已退回设计段",
            "hint": "用同一份设计稿重新 design_check，把新的确认表给人看，等人确认后用新的 digest 再 confirm_spec"}],
            summary=self.summary())

    def confirmation(self, compiled) -> tuple[list[str], str]:
        """确认表与它的输入指纹：表由设计稿、notes、catalog、这次编出来的 loop 与程序文件自带时限算出（E-06），
        指纹是 catalog 加程序时限的摘要——程序改了时限导致的不同是输入变了，不是编译器的错。"""
        limits = program_limits(self.spec, self.program_dir)
        lines = [] if compiled.errors else render_design(self.spec, self.notes, self.catalog, loop=compiled.loop,
                                                          programs_limits=limits)
        return lines, digest({"catalog": self.catalog, "programs": limits})

    def reset_checks(self):
        self.validated = self.readback_digest = None

    def new_segment(self):
        """开一段：清空上一段全部状态，程序目录与 catalog 回到服务当前目录，等同全新进程。"""
        self.loop: dict = {}
        K.run(self.loop, "init loop")
        self.spec: dict | None = None
        self.notes: list[dict] = []
        self.holes: list[dict] = []
        self.fills: list[dict] = []
        self.program_dir = Path.cwd().resolve()
        self.catalog = pools.build_catalog(cli._installed(), C.scan_node_files(self.program_dir))
        self.phase = "design"
        self.shown: dict | None = None   # 最近一次 design_check 给人看的确认表、它的令牌与当时输入（catalog 加程序时限）的摘要
        # 本段 save 写出的目标：{path, disk: 写出的 loop 摘要, session: 当时会话里 loop 的摘要}；recompile 命中它时刷新会话（E-02）
        self.saved: dict | None = None
        self.reset_checks()

    async def call_tool(self, name: str, arguments: dict) -> list[types.TextContent]:
        from mcp import types

        try:
            definition = self.definitions.get(name)
            if definition is None:
                resp = self.fail("UNKNOWN_COMMAND", f"没有工具 {name}")
            else:
                if name == "run" and "var" in arguments and arguments["var"] in ([], None):
                    # 没有变量的 loop，run-<名字> prompt 写的是 var：[]；空列表、null 都当没给
                    arguments = {k: v for k, v in arguments.items() if k != "var"}
                errors = list(Draft202012Validator(definition.inputSchema).iter_errors(arguments))
                resp = (self.fail("BAD_ARGS", errors[0].message) if errors
                        else await self.execute(name, K.strict_json(json.dumps(arguments, allow_nan=False))))
        except (cli.CliError, K.CommandError) as exc:
            resp = cli.response(False, errors=[exc.error], summary=cli.summary_of(self.loop, catalog=self.catalog))
        except (OSError, ValueError) as exc:
            # T3：resume 的输入已由 CliError/AnswerError 分类；逃逸的 ValueError 是内部异常。
            resp = (self.fail("EXCEPTION", f"{type(exc).__name__}: {exc}")
                    if name == "resume" and isinstance(exc, ValueError) else self.fail("BAD_INPUT", str(exc)))
        except Exception as exc:
            resp = self.fail("EXCEPTION", f"{type(exc).__name__}: {exc}")
        resp = cli.purify(resp, set(self.definitions))
        return [types.TextContent(type="text", text=json.dumps(resp, ensure_ascii=False, allow_nan=False))]

    async def execute(self, name: str, args: dict) -> dict:
        if name in SESSION_TOOLS:
            async with self._session_lock:
                return await self._execute(name, args)
        return await self._execute(name, args)

    async def _execute(self, name: str, args: dict) -> dict:
        if self.phase == "compiler_bug" and name not in AFTER_COMPILER_BUG:
            return self.fail("COMPILER_BUG", "编译核对失败，创建已停止，请修复编译器后重启会话")
        if name == "design_schema":
            return self.ok({"schema": copy.deepcopy(T.SCHEMAS["design"]), "example": copy.deepcopy(DESIGN_EXAMPLE),
                            "notes": ["每个值都可包成 {value: X, assumed: true} 标注假设",
                                      "verify 必须有 check/judge/program 步骤去执行",
                                      "执行者写进步骤的 with，不写在步骤顶层",
                                      "步骤可写 timeout/idle（人话时长 2h、15m、90s，不写用种类默认）与 write（只给 agent，须在 boundary.write 之内）"]})
        if name in {"design_check", "revise_spec"}:
            if name == "design_check" and self.phase not in {"design", "saved"}:
                return self.fail("PHASE", "改结构请 revise_spec；save 后要新建也可以用 design_check", "revise_spec")
            if name == "design_check" and self.phase == "saved":
                self.new_segment()   # save 之后再建一个
            self.phase, self.spec = "design", None
            self.reset_checks()
            # 池定义每次检查设计稿时重读：人在会话中途改了 executors.json 也跟得上；之后 confirm_spec 编译沿用这一份
            self.catalog["executors"] = pools.context()
            self.notes = copy.deepcopy(args.get("notes", []))
            errors = creation.check_notes(self.notes)
            compiled = creation.design_check(args["draft"], self.catalog, self.program_dir)
            errors += compiled.errors
            if errors:
                return cli.response(False, errors=errors,
                                    summary=self.summary())
            self.spec = copy.deepcopy(args["draft"])
            lines, inputs = self.confirmation(compiled)
            token = confirm_token(self.spec, self.notes, compiled, lines)
            self.shown = {"lines": lines, "token": token, "catalog": inputs}
            return self.ok({"errors": [], "lines": lines, "digest": token, "phase": self.phase})
        if name == "confirm_spec":
            if self.phase != "design" or self.spec is None:
                return self.fail("PHASE", "先 design_check 补齐设计稿，再请人确认", "design_check")
            if args["digest"] != self.shown["token"]:
                legacy = args["digest"] == digest({"spec": self.spec, "notes": self.notes}).split(":")[1][:12]
                return self.fail("DIGEST", ("这是旧口径摘要（只绑设计稿与 notes，不绑执行者、默认值等编译选择），不再接受"
                                            if legacy else "设计稿摘要不符：不是最近一次 design_check 给人看的那张确认表")
                                 + "；请把最近一次 design_check 的确认表给人看，等人确认后用它返回的 digest", "design_check")
            compiled = creation.design_check(self.spec, self.catalog, self.program_dir)
            gone = [e for e in compiled.errors if e["code"] == "PROGRAM_UNAVAILABLE"]
            if gone:
                # design_check 之后 catalog 刷新、程序被删或改名：是设计反馈，不是编译器错
                self.spec = None
                self.reset_checks()
                return cli.response(False, errors=[{
                    "code": "PROGRAM_UNAVAILABLE", "at": "", "fix": "design_check",
                    "message": f"设计稿用到的程序已不在程序目录 {self.program_dir}（确认前被删除或改名）："
                               + "；".join(e["message"] for e in gone) + "。设计稿已退回设计段",
                    "hint": "改用 catalog 里还在的程序或恢复该文件，重新 design_check 并请人确认"}],
                    summary=self.summary())
            stale = self.stale(compiled)
            if stale is not None:
                return stale
            if compiled.errors:
                self.phase = "compiler_bug"
                return self.fail("COMPILER_BUG", json.dumps(compiled.errors, ensure_ascii=False))
            name_ = self.loop["name"]
            self.loop, self.holes = compiled.loop, compiled.holes
            self.loop["name"] = name_
            self.fills = creation.restore(self.loop, self.holes, self.fills, self.catalog)
            self.reset_checks()
            self.phase = "fill"
            out = await creation.explain(copy.deepcopy(self.loop), program_dir=self.program_dir)
            return self.ok({"phase": self.phase, "holes": self.holes, "fills": self.fills, "explain": out.data["lines"]})
        if name == "fill":
            if self.phase not in {"fill", "readback", "saved"}:
                return self.fail("PHASE", "先 design_check、confirm_spec 编译", "design_check")
            errors = creation.fill(self.loop, self.holes, self.fills, args["node"], args["path"], args["value"], self.catalog)
            if errors:
                return cli.response(False, errors=errors, summary=self.summary())
            self.phase = "fill"
            self.reset_checks()
            return self.ok({"fills": self.fills, "holes": self.holes, "phase": self.phase})
        if name == "readback":
            if self.phase == "design" or self.validated != digest(self.loop):
                return self.fail("PHASE", "先确认设计稿、填空，并让当前 loop 通过 validate", "validate")
            target_digest = digest(self.loop)
            target_phase = self.phase
            back = await creation.readback(self.spec, self.loop, self.fills, self.catalog.get("executors"),
                                           directory=self.program_dir, holes=self.holes, catalog=self.catalog)
            if digest(self.loop) != target_digest or self.phase != target_phase:
                return self.fail("PHASE", "readback 期间会话状态已变更，请重新 validate 和 readback", "validate")
            if back["errors"]:
                self.phase = "compiler_bug" if back["errors"][0]["code"] == "COMPILER_BUG" else "fill"
                self.reset_checks()
                return cli.response(False, errors=back["errors"], summary=self.summary())
            # 已保存且 loop 没变时回读只是回显，不撤销 saved（之后仍可 init/design_check 开新段）
            self.phase = "saved" if target_phase == "saved" else "readback"
            self.readback_digest = target_digest
            return self.ok({**back, "spec": self.spec, "requirements": READBACK, "phase": self.phase})
        if name == "save":
            if self.phase not in {"readback", "saved"} or self.readback_digest != digest(self.loop):
                return self.fail("PHASE", "先 validate、readback，把填写交给人确认后再 save", "readback")
            errors = creation.validate(self.loop, self.holes, self.fills, self.program_dir, catalog=self.catalog)
            if errors:
                self.phase = "fill"
                self.reset_checks()
                return cli.response(False, errors=errors, summary=self.summary())
            default = loops_home() / f"{self.loop.get('name') or 'loop'}.json"
            raw = args.get("path") or ""
            if raw.endswith(("/", os.sep)):
                raise cli.CliError("BAD_PATH", f"{raw} 以 / 结尾，是目录不是文件", "save",
                                   f"要存进这个目录就写完整文件名，如 {raw}{self.loop.get('name') or 'loop'}.json；不给 path 存到 ~/.pulseloop/loops/")
            path = Path(raw or default).expanduser().resolve()
            design_path = sidecar(path)
            for target in (path, design_path):   # 与 CLI 同序：先判目录，再判已存在
                if target.exists() and not target.is_file():
                    raise cli.CliError("BAD_PATH", f"{target} 是目录，不是文件", "save",
                                       f"换成文件路径，如 {target / ((self.loop.get('name') or 'loop') + '.json')}")
            force = bool(args.get("force"))
            # 保存路径多半在用户的 ~/loops：已存在的文件默认拒绝，只有显式 force=true 才覆盖。
            if not force:
                existing = next((p for p in (path, design_path) if p.exists() or p.is_symlink()), None)
                if existing is not None:
                    return self.fail("FILE_EXISTS", f"{existing} 已存在，不覆盖；确认覆盖请传 force=true", "save")
            # 与 CLI 一样把程序引用重定位到输出目录，设计源码与填写记录同步，recompile 才得到同一份 loop。
            saved_loop, saved_spec, saved_fills = creation.relocate(self.loop, self.spec, self.fills,
                                                                    self.program_dir, path.parent)
            errors = creation.compiler.verify(saved_spec, saved_loop, self.catalog.get("executors"))
            if errors:
                self.phase = "compiler_bug"
                return self.fail("COMPILER_BUG", json.dumps(errors, ensure_ascii=False))
            try:   # 锁内重查已存在：锁外检查之后另一个会话可能已经存好了
                cli._write_create_pair((path, design_path), (saved_loop, creation.record(saved_spec, self.notes, saved_fills, saved_loop)), force)
            except cli.CliError as exc:
                if exc.error["code"] != "FILE_EXISTS":
                    raise
                return self.fail("FILE_EXISTS", f"{exc.error['message']}（刚被另一个保存写出）；确认覆盖请传 force=true", "save")
            self.phase = "saved"
            self.saved = {"path": path, "disk": digest(saved_loop), "session": digest(self.loop), "loop": saved_loop}
            return self.ok({"loop_path": str(path), "design_path": str(design_path), "phase": self.phase})
        if name == "simulate":
            if self.phase == "design":
                return self.fail("PHASE", "设计段没有编译产物，没有可模拟的 loop；先 design_check、confirm_spec 编译", "design_check")
            from pulseloop.services.simulate import simulate
            if self.phase == "saved" and self.saved is not None:
                loop, directory = self.saved["loop"], self.saved["path"].parent
            else:
                loop, directory = self.loop, self.program_dir
            out = await simulate(copy.deepcopy(loop), rounds=None, program_dir=directory)
            return {**cli._outcome(out, self.loop, {"status": out.status, "reason": out.reason, **(out.data or {})}, []),
                    "summary": self.summary()}
        if name == "wait":
            return await self.wait_tool(Path(args["run_dir"]).expanduser().resolve(), args.get("since_seq", 0),
                                   float(args.get("wait", WAIT_DEFAULT)))
        if name == "recompile":
            _, kw = K.parse(command_line(self.command_specs[name], args), commands=self.command_specs)
            return self.recompile(kw)
        if name in RUNTIME:
            _, kw = K.parse(command_line(self.command_specs[name], args), commands=self.command_specs)
            return await self.runtime(name, kw)
        if name == "init" and args.get("template") in ("", None):
            args.pop("template", None)   # 空串/null 当没给（有的客户端给可选参数填空值）
        if name == "init" and self.phase in {"design", "saved"} and "template" in args:
            return self.fail("BAD_ARGS", "设计段不接受 template：设计稿决定结构，模板只供 CLI 直接搭", "init")
        if name not in READ_ONLY and not (name == "init" and self.phase in {"design", "saved"}):
            return self.fail("PHASE", "先确认设计稿后填空；改结构请 revise_spec", "revise_spec")
        line = command_line(self.command_specs[name], args)
        if name == "validate":
            if self.phase == "design":
                return self.fail("PHASE", "先 design_check、confirm_spec 编译", "design_check")
            errors = creation.validate(self.loop, self.holes, self.fills, self.program_dir, catalog=self.catalog)
            self.validated = digest(self.loop) if not errors else None
            self.readback_digest = None
            return cli.response(not errors, errors=errors, summary=self.summary(errors))
        if name == "explain" and self.phase == "design":
            return self.fail("PHASE", "设计段没有编译产物，没有可解释的 loop；先 design_check、confirm_spec 编译", "design_check")
        if name == "init":
            fresh: dict = {}
            resp = K.run(fresh, line)
            if resp["ok"]:
                if self.phase == "saved":
                    self.new_segment()   # save 之后再建一个
                self.loop = fresh
                self.phase = "design"
                self.reset_checks()
            return resp
        if name == "explain":
            from pulseloop.services.explain import explain
            out = await explain(copy.deepcopy(self.loop), node=args.get("id"), program_dir=self.program_dir,
                                verbose=bool(K._bool(K.parse(line)[1].get("verbose"), "verbose", "explain")))
            return {**cli._outcome(out, self.loop, out.data, []), "summary": self.summary()}
        if name == "catalog":
            if "dir" in args and not isinstance(args["dir"], str):
                return self.fail("BAD_ARGS", f"dir 要目录路径字符串，收到 {type(args['dir']).__name__}", "catalog")
            # 不给 dir 沿用本会话已选定的程序目录（E-05）；只有显式给了别的目录，设计段才切换
            directory = Path(args["dir"]).expanduser().resolve() if args.get("dir") else self.program_dir
            cat = pools.build_catalog(cli._installed(), C.scan_node_files(directory))
            why = None
            if self.phase == "saved" and args.get("dir"):
                # saved 后指定程序目录 = 为下一个 loop 做准备：开新一段并采用这个目录
                self.new_segment()
                why = "上一段已保存不受影响；已用这个程序目录开始新一段，接着 init 命名或直接 design_check"
            part = args.get("phase") or ("design" if self.phase in {"design", "saved"} else "fill")
            listing = {"phase": part, "text": part_text(cat, part)}
            if self.phase != "design":
                return self.ok(listing)
            self.catalog = cat
            if not same_dir(directory, self.program_dir):
                self.program_dir = directory
                if self.spec is not None:
                    # 旧设计稿基于另一份目录，清空并要求重新确认
                    self.spec = None
                    self.reset_checks()
                    why = "程序目录变了，设计稿已清空，请重新 design_check 并请人确认"
            resp = self.ok(listing)
            if why:
                resp["next"].append({"command": "design_check", "why": why})
            return resp
        return self.fail("UNKNOWN_COMMAND", f"没有工具 {name}")

    def recompile(self, kw: dict) -> dict:
        """按旁文件重编已保存的 loop（与 CLI 同一个 _recompile）。重编的正是本段 save 写出的文件、写出后没被别人改过、
        会话里的 loop 也没再改，并且产物变了：会话换成磁盘上的新产物，之后的 readback 念的就是下一次真正会用的执行者。"""
        mine = self.saved_unchanged()
        resp = cli._recompile(kw)
        if not (mine and resp["ok"] and resp["result"]["changed"] and same_file(resp["result"]["loop_path"], self.saved["path"])):
            return resp
        why = self.adopt_saved()
        resp["next"].insert(0, {"command": "readback" if why is None else "design_check",
                                "why": why or "重编的是本会话保存的文件：会话里的 loop 已换成重编后的产物，readback 给人看新的执行者与 explain"})
        return resp

    def saved_unchanged(self) -> bool:
        """本段保存过、会话 loop 没在保存后改动、磁盘上的文件仍是本段写出的那份。"""
        if self.saved is None or self.phase != "saved" or digest(self.loop) != self.saved["session"]:
            return False
        try:
            return digest(cli.read_loop(self.saved["path"])) == self.saved["disk"]
        except (cli.CliError, OSError, ValueError):
            return False

    def adopt_saved(self) -> str | None:
        """把重编后的文件对（相对保存目录）换回会话的程序目录拼写，按当前 catalog 重算 holes，套回填写后校验、核对；
        都过才替换会话里的 loop、填写与 holes（validate 已通过，readback 要重新做）。套不回来就开新一段并返回原因。"""
        path = self.saved["path"]
        disk = cli.read_loop(path)
        record = K.strict_json(sidecar(path).read_text(encoding="utf-8"))
        self.catalog["executors"] = pools.context()
        loop, _, fills = creation.relocate(disk, record["spec"], record["holes"], path.parent, self.program_dir)
        compiled = creation.design_check(self.spec, self.catalog, self.program_dir)
        errors = compiled.errors or (creation.validate(loop, compiled.holes, fills, self.program_dir, catalog=self.catalog)
                                     + creation.compiler.verify(self.spec, loop, self.catalog.get("executors")))
        if errors:
            self.new_segment()
            return ("重编后的文件以磁盘为准，但套不回本会话（" + "；".join(e["message"] for e in errors[:3])
                    + "）：会话已开新一段；要改这个 loop 就重新 design_check")
        self.loop, self.holes, self.fills = loop, compiled.holes, fills
        self.validated, self.readback_digest = digest(self.loop), None
        self.saved.update(disk=digest(disk), session=digest(self.loop), loop=disk)
        return None

    async def launch(self, run_dir: Path, request: dict, loop: dict | None, *, wait: float, since: int = 0,
                     after: int | None = None, warning: str | None = None) -> dict:
        """起独立运行器（services.detach），读日志等到停点或 wait 秒；运行器不随本服务退出。
        起跑即退出（日志一条事件都没有）时按它的结果行当场报错，并删掉为放 runner.log 新建的目录。"""
        from pulseloop.services import detach
        key = str(run_dir)
        for old_key, old in list(self.runners.items()):
            self._retire_runner(old_key, old)
        try:
            sp = detach.spawn(run_dir, request)
        except OSError as exc:
            return self.fail("SPAWN_FAILED", f"起运行器失败：{exc}")
        self.runners[key] = sp
        asyncio.get_running_loop().call_later(detach.POLL, self._poll_runner, key, sp)
        got = await detach.until_stop(run_dir, since, wait, sp, after=after, first_event=FIRST_EVENT_WAIT)
        # until_stop 可能读到别的运行器写的事件。用同一观察窗口，返回前核对本 PID 的认领和结果。
        claim = await detach.claimed(sp, timeout=0)
        out = claim.outcome or got["outcome"]
        exited = got["exited"] or sp.exited()
        owned = claim.state == "claimed"
        if exited:
            # 子进程可能刚好在检查认领之后退出。
            if out is None:
                out = detach.outcome_of(sp)
            if not owned and detach.claimed_lock(sp):
                owned = True
            self._retire_runner(key, sp)
        if not exited and (not owned or got["progress"] is None):
            why = "运行器还在启动，等它认领运行目录" if not owned else "运行器已认领，等它写出第一条事件"
            return cli.response(True, {"status": "starting", "run_dir": key, "pid": sp.pid, "lines": [], "seq": 0},
                                summary=cli.summary_of(loop), next_=[{**self.wait_next(key, 0), "why": why}])
        observed = got["progress"] if owned else None
        if exited and got["progress"] is None:
            detach.discard_if_unused(sp)
        internal = detach.exception_warning(out, observed, after, run_dir)
        if out is not None and out["status"] == "invalid" and internal is None:
            return cli.response(False, errors=out["errors"], summary=cli.summary_of(loop))
        warning = "；".join(w for w in (warning, internal) if w) or None
        if exited and (out is None or not owned):
            tail = detach.log_tail(sp)
            if observed is None:
                return self.fail("EXCEPTION", f"运行器起跑即退出（{key}/{detach.RUNNER_LOG}）：{tail}")
            warning = "；".join(w for w in (warning, f"运行器意外退出，日志停在这里（{key}/{detach.RUNNER_LOG}）：{tail[-200:]}") if w)
        warnings = [w for w in (warning, (out or {}).get("warning")) if w]
        return await self.report(run_dir, loop, since, warning="；".join(dict.fromkeys(warnings)) or None)

    async def report(self, run_dir: Path, loop: dict | None, since: int, *, warning: str | None = None,
                     full: bool = False) -> dict:
        """只读日志回答：services.inspect 一次读日志给出的状态、暂停与 since 之后的 lines/seq（full=True 再带 summary/state，
        inspect 用），next 也按这同一份状态算；还在跑时 next 给 wait，没人在跑给 resume。"""
        from pulseloop.services import detach
        from pulseloop.services.inspect import inspect
        key = str(run_dir)
        out = await inspect(run_dir, since_seq=since)   # 状态、暂停、摘要、lines、seq 出自同一次读日志
        if out.status == "invalid":
            return cli.response(False, errors=out.errors, summary=cli.summary_of(loop))
        # F-11：services 给的结构化 warning（如日志末行不完整）保留，与启动器补充的合并；
        # F-05："回答已落盘、运行器未接手"由 services.progress.status_of 一次算成 running，lines 末行同一个说法，这里不再改写
        out.warning = "；".join(dict.fromkeys(w for w in (out.warning, warning) if w)) or None
        p = out.data["progress"]
        result = {**cli._base(out), **({k: out.data[k] for k in ("summary", "state")} if full else {}),
                  "lines": p["lines"], "seq": p["seq"]}
        return cli.response(True, result, summary=cli.summary_of(loop), next_=self.next_after(key, out.status, out.pause, p["seq"]))

    def next_after(self, key: str, status: str, pause: dict | None, seq: int) -> list[dict]:
        """D-13：停点给回答选项；running 时有活进程持着运行目录（runner.lock 或前台的 Store 锁）就接着 wait，
        没人持锁又没定局（可恢复的中断）才建议 resume。"""
        from pulseloop.services import detach
        if status != "running":
            return cli._after_run(key, pause)
        if detach.dir_locked(key):
            return [self.wait_next(key, seq)]
        return [{"command": f"resume {shlex.quote(key)}",
                 "why": "日志停在运行中但没有运行器在跑它（进程被杀或机器重启）：用 resume 接着跑"}]

    @staticmethod
    def wait_next(key: str, seq: int) -> dict:
        return {"command": f"wait {shlex.quote(key)} --since-seq {seq}", "why": "还没到停点：用 wait 接着等，since_seq 填这个 seq"}

    def _poll_runner(self, key: str, handle) -> None:
        """跟随本次 Popen，直到退出。服务事件循环关闭时计时器停止，独立运行器继续。"""
        from pulseloop.services import detach
        if handle.exited():
            self._retire_runner(key, handle)
            # spawn 同时在 detach 中保留了 Popen，空闲服务也要释放那份引用。
            detach._reap()
        else:
            asyncio.get_running_loop().call_later(detach.POLL, self._poll_runner, key, handle)

    def _retire_runner(self, key: str, handle) -> None:
        if not handle.exited():
            return
        # 子进程在请求写完前退出时，写入可能先抛 BrokenPipeError，stdin 仍待关闭。
        pipe = getattr(handle.proc, "stdin", None)
        if pipe is not None and not pipe.closed:
            with suppress(BrokenPipeError):
                pipe.close()
        if self.runners.get(key) is handle:
            del self.runners[key]

    async def wait_tool(self, run_dir: Path, since: int, wait: float) -> dict:
        """只读日志等停点；运行器是谁起的都行（重连后的新服务也能等上一个服务起的运行）。
        观察窗口（F-08，裁定 10）：最多看 wait 秒，wait=0 立即返回当前快照，不等初始化与旧运行器放锁（那些只在 run/resume）。
        返回内容取等待时最后一次读到的同一个事件前缀（D-16：Follower 的进度与 Outcome 状态字段），不再全读第二遍。"""
        from pulseloop.services import detach
        from pulseloop.services.common import Outcome
        from pulseloop.services.progress import progress
        key, loop = str(run_dir), cli._dir_loop(run_dir)
        handle = self.runners.get(key)
        sp = handle if handle is not None and not handle.exited() else None
        got = await detach.until_stop(run_dir, since, wait, sp, handover=0)
        if handle is not None and (sp is None or got["exited"]):
            self._retire_runner(key, handle)
        p, view = got["progress"], got["view"]
        if p is None:
            if (sp is not None and not got["exited"]) or detach.dir_locked(run_dir):   # 运行器还在初始化（建工作树）
                # F-06：还没有事件，seq 是 0；调用方给的 since_seq 超过可见事件数时不采信
                return cli.response(True, {"status": "starting", "run_dir": key, "lines": [], "seq": 0},
                                    summary=cli.summary_of(loop), next_=[self.wait_next(key, 0)])
            p = progress(run_dir, since)   # 坏目录按 services 原码报
            return cli.response(False, errors=p["errors"], summary=cli.summary_of(loop))
        if view is None:   # 目录或日志坏了：errors 与 inspect 同出 run_dir_problem
            return cli.response(False, errors=p["errors"], summary=cli.summary_of(loop))
        out = Outcome(view["status"], run_dir, stop_reason=view["stop_reason"], reason=view["reason"], pause=view["pause"],
                      warning=view["warning"], seq=view["seq"])
        result = {**cli._base(out), "lines": p["lines"], "seq": p["seq"]}
        return cli.response(True, result, summary=cli.summary_of(loop), next_=self.next_after(key, out.status, out.pause, p["seq"]))

    async def runtime(self, name: str, kw: dict) -> dict:
        from pulseloop.services import detach
        if name == "executors":
            from pulseloop.services import executors
            # reset 是人的决定，MCP 不给；check 会追加 login 条目（后端只跑不调模型的登录子命令）
            return cli.executors_response(await executors.command(**cli.executors_args(kw), allow_reset=False))
        from pulseloop.services.progress import progress
        wait = wait_seconds(kw) if name in ("run", "resume") else None   # 纯输入先校验，再起运行器或记回答
        if name == "run":
            from pulseloop.services.run import new_run_id
            values, parallel = cli._vars(kw), cli._positive(kw, "max_parallel")
            path = cli.loop_path(K._text(kw["loop"])).expanduser().resolve()
            loop = cli.read_loop(path)
            from pulseloop.services.common import check_loop, resolve_vars
            errors = check_loop(loop) or resolve_vars(loop, values)[1]
            if errors:
                return cli.response(False, errors=errors, summary=cli.summary_of(loop))
            repo_text = K._text(kw["repo"])
            if not repo_text.strip() or not Path(repo_text).is_dir():
                raise cli.CliError("BAD_PATH", "--repo 目录不存在或为空")
            repo = Path(repo_text).resolve()
            root = Path(K._text(kw.get("run_root")) or repo / ".pulseloop").resolve()
            run_id = K._text(kw.get("run_id")) if "run_id" in kw else new_run_id()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
                raise cli.CliError("BAD_ARGS", "run_id 只许字母数字、点、下划线、连字符且以字母数字开头")
            run_dir = root / "runs" / loop["name"] / run_id
            if detach.alive(run_dir):
                return self.fail("RUN_DIR_LOCKED", f"{run_dir} 已有运行器在跑", f"wait {shlex.quote(str(run_dir))}")
            request = {"op": "run", "loop": str(path), "repo": str(repo), "run_root": str(root), "run_id": run_id,
                       "vars": values, "max_parallel": parallel or 4, "cleanup": True}
            # 目录里已有日志（同一个 run_id 再 run）：旧日志的停点不算，等运行器按 services 原码拒绝（RUN_DIR_EXISTS）
            after = progress(run_dir)["seq"] if detach.has_events(run_dir) else None
            return await self.launch(run_dir, request, loop, wait=wait, after=after,
                                     warning=design_warning(path, loop))
        run_dir = Path(kw["run_dir"]).expanduser().resolve()
        key, loop = str(run_dir), cli._dir_loop(run_dir)
        if name == "inspect":
            return await self.report(run_dir, loop, 0, full=True)
        from pulseloop.services.resume import AnswerError, record_answer
        from pulseloop.services.run import RunOptions
        pause_seq = cli._positive(kw, "pause_seq")
        action = K._text(kw.get("action")) or ("note" if "note" in kw else None)
        if not action and any(k in kw for k in ("restart_from", "select", "by")):
            raise cli.CliError("BAD_ANSWER", "回答参数需要 --action")
        answer = None
        if action:
            answer = {"action": action, "by": K._text(kw.get("by")) or os.environ.get("USER") or "mcp", "via": "mcp",
                      "note": K._text(kw.get("note")), "restart_from": K._text(kw.get("restart_from")),
                      "selection": [x for x in (K._text(kw.get("select")) or "").split(",") if x] or None}
        if pause_seq is not None:
            answer = {**(answer or {}), "pause_seq": pause_seq}
        before = progress(run_dir)   # lines 只列这次 resume 之后的事件；坏目录由 services 自己报
        since = before["seq"]
        if detach.alive(run_dir):
            if before["status"] == "paused" and detach.settled(before):
                if answer is not None:
                    answer.setdefault("pause_seq", before["pause"]["seq"])
                await detach.until_stop(run_dir, since, 0)
            if detach.alive(run_dir):
                return self.fail("RUN_DIR_LOCKED", f"{key} 正有运行器在跑；等它停下再回答", f"wait {shlex.quote(key)}")
        # 回答先在本进程校验并写进日志（坏目录、锁、过期或非法回答当场按 services 原码拒绝），再起运行器接着跑
        try:
            out, passed = await record_answer(run_dir, answer, options=RunOptions(cleanup=True))
        except AnswerError as exc:   # 只有回答校验失败才算回答写错
            raise cli.CliError("BAD_ANSWER", str(exc), f"inspect {shlex.quote(key)}") from None
        if out is not None:   # 坏输入，或已定局 / 停在没人回答的暂停 / 留言：没什么可接着跑的
            if out.status == "invalid":
                return cli.response(False, errors=out.errors, summary=cli.summary_of(loop))
            return await self.report(run_dir, loop, since, warning=out.warning)
        after = progress(run_dir)["seq"]
        request = {"op": "resume", "run_dir": key, "answer": passed, "cleanup": True}
        return await self.launch(run_dir, request, loop, wait=wait, since=since, after=after)


def confirm_token(spec: dict, notes: list, compiled, lines: list[str]) -> str:
    """设计确认令牌：设计稿、notes 加上这次实际编出来的有效选择——骨架与边（结构）、执行者池展开后的成员、
    补的默认执行者（assumed）、holes，以及给人看的确认表。人确认的就是这些；其中任何一项变了令牌就变，
    旧确认作废。没用到的池、目录里没用到的程序不进编译结果，变了令牌不变。"""
    return digest({"spec": spec, "notes": notes, "loop": compiled.loop, "holes": compiled.holes,
                   "assumed": compiled.assumed, "lines": lines}).split(":")[1][:12]


def wait_seconds(kw: dict) -> float:
    """run/resume 的 wait：不给或 true 是默认 600 秒，false 是 0（起跑就返回），否则是非负秒数。"""
    if "wait" not in kw:
        return WAIT_DEFAULT
    text = (K._text(kw["wait"]) or "").strip()
    if text in ("", "true"):
        return WAIT_DEFAULT
    if text == "false":
        return 0.0
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        raise cli.CliError("BAD_ARGS", f"wait 要非负秒数，收到 {text!r}", "", "例如 wait=600；0 表示起跑就返回")
    return value


def run_prompts() -> dict[str, dict]:
    """注册表 → {run-<名字>: 条目}；同名被遮住的不出 prompt（按名字跑到的是前面那个）。"""
    from . import registry
    from ..services.common import read_loop
    prompts = {}
    for x in registry.scan()[0]:
        if x["shadowed_by"]:
            continue
        loop, _, errors = read_loop(x["path"])
        if errors:
            continue
        # Prompt requirements are effective runtime requirements; registry/TUI retain raw declarations.
        defaults = {name for name, decl in (loop.get("vars") or {}).items() if "default" in decl}
        x["vars"] = [{**v, "required": v["required"] and v["name"] not in defaults} for v in x["vars"]]
        prompts[f"run-{x['name']}"] = x
    return prompts


def run_description(x: dict) -> str:
    return x["goal"] or f"跑 loop {x['name']}（{x['path']}）"


def var_description(v: dict) -> str:
    default = "" if v["default"] is None else f"默认 {json.dumps(v['default'], ensure_ascii=False)}"
    return "；".join(t for t in (v["help"], default) if t) or v["name"]


def run_text(x: dict, given: dict) -> str:
    """prompt 正文：用 run 工具以这些变量起跑这个 loop，暂停时转述给人。"""
    path = os.path.abspath(x["path"])
    values = [f"{k}={v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in given.items()]
    unset = [v["name"] for v in x["vars"] if v["name"] not in given]
    return (f"用 pulseloop 的 run 工具起跑 loop {x['name']}（{x['goal'] or '设计记录里没写目标'}）：\n"
            f"- loop：{json.dumps(path, ensure_ascii=False)}\n"
            f"- repo：当前项目的 git 仓库根目录（你的工作目录；不确定就先问人）\n"
            f"- var：{json.dumps(values, ensure_ascii=False)}"
            + (f"（没给的 {'、'.join(unset)} 用 loop 里的默认值）" if unset else "") + "\n"
            "run 跑到第一个暂停或结束才返回。暂停时把 lines 和暂停的问题、选项原样转述给人，等人回答，"
            "拿到人的答案再用 resume 接着跑；到点没停（status=running）用 wait 接着等。"
            "批准、驳回、放行、选支线、停止都是人的决定，不得替人回答。结束后把结果的 lines 转述给人。")


@cache
def _server_type():
    from mcp.server.fastmcp import FastMCP

    class PulseLoopMCP(_PulseLoopTools, FastMCP):
        pass

    return PulseLoopMCP


def __getattr__(name: str):
    # 保留 PulseLoopMCP 的导入入口；配置和提示词的打印路径无需加载服务 SDK。
    if name == "PulseLoopMCP":
        return _server_type()
    raise AttributeError(name)


def create_server() -> FastMCP:
    return _server_type()()


print_config = cli.print_config


def main(kw: dict) -> None:
    if "print_config" in kw and "print_prompt" in kw:
        raise K.CommandError("BAD_ARGS", "--print-config 与 --print-prompt 不能同时使用", "mcp")
    if "print_config" in kw:
        sys.stdout.write(print_config(K._text(kw["print_config"])))
    elif "print_prompt" in kw:
        if K._text(kw["print_prompt"]) != "codex":
            raise K.CommandError("BAD_ARGS", "--print-prompt 只接受 codex", "mcp")
        sys.stdout.write('---\ndescription: 设计、编译、填空、回读 PulseLoop\nargument-hint: [描述]\n---\n\n'
                         + instructions() + '\n用户想搭的 loop：\n$ARGUMENTS\n')
    else:
        create_server().run(transport="stdio")
    # stdout 是协议或可直接保存的配置/提示词，不能追加普通 CLI response。
    raise SystemExit(0)

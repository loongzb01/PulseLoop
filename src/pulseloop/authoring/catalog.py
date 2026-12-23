"""生成 catalog（catalog.schema.json）、它的紧凑文本渲染、skills/create-loop/SKILL.md。

只读文件：.agent/commands.yaml（真 YAML，yaml.safe_load 读，只取 group=authoring 的命令）、
templates/*.json、调用方给目录下的 .node.yaml（programs.load_yaml 严格读，JSON 是 YAML 子集）。
不读 entry point——installed 由调用方传入。
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from functools import cache
from itertools import accumulate, chain
from pathlib import Path

import yaml

from ..kernel import types
from . import programs
from .mutations import TEMPLATES_DIR

ROOT = Path(__file__).resolve().parents[3]
COMMANDS_FILE = Path(__file__).with_name("commands.yaml")
VERSION = "2.0.0a0"
TOKEN_LIMIT = 2000

def channel_names(catalog: dict | None = None) -> tuple[str, ...]:
    """Use the declared inventory; callers without a catalog retain the built-in default."""
    entries = (catalog or {}).get("installed", {}).get("channels", [{"name": "stdout"}])
    return tuple(entry["name"] for entry in entries)


# 所有节点都有的通用字段（catalog.schema 的 nodes 条目塞不下，渲染时单列一行）
COMMON_FIELDS = "join=all/any timeout_seconds idle_timeout_seconds infra_retries=1 retry ends；id/init：[a-z][a-z0-9_]*"

# 渲染时的固定说明行：catalog.schema 没有对应字段，只活在文本里。措辞省 token 但信息不许删。
TEMPLATE_LINE = "模板{{vars.X}}{{inputs.NODE.field}}{{workspace}}{{run_dir}}；整串保类型"
# 每个选项单列，命令 usage 从 SSOT 取，不重复列在命令段。
BOUNDARY_LINES = [
    "--write-paths 可写相对前缀[]；与禁写并存，最长前缀赢",
    "--forbid-paths 禁写相对路径[]回滚；禁X填X勿填.git/",
    "--allow argv[0]逐字相等（非路径）",
    "--forbid 命令子串",
    "--network=true/false",
    "--budget-cost 金额≥0(cost+currency)",
    "--currency ISO4217=USD",
    "--budget-minutes 挂钟分钟≥0",
    "--budget-rounds n轮",
    "--budget-tokens token≥0",
    "--human-required-before 须经human gate含自身",
    "--on-violation 越界=ask/revert",
]
ITERATION_LINES = [
    "--max-rounds n轮=1",
    "--metric 名=node.field；from=output数值；goal=max/min：set iteration.metrics.0.goal min",
    "--accept 全满足improve/no_regress/reached",
    "--exit 任一reached/rounds/budget/stall",
    "--pause 任一暂停等人stall/budget；exit优先",
    "--select best/all/ask",
    "--review-every n轮人审",
    "--prune-stall n轮无进展剪枝",
    "--restart-from best/seed",
    "--reentry-precondition 重进check",
    "规则前缀builtin:：improve --metric m [--min-delta d]；"
    "no_regress、reached --metric m --value v、rounds n、budget、stall n；"
    "规则带空格整串加引号：iterate --exit \"builtin:rounds 1\"；"
    "更多迭代选项见schema，v1创建不用",
]

# 每个 CLI backend 的可选模型与默认值：loop 的行为由 loop 定义决定，不随本机 CLI 配置漂移。
# build 用它覆盖 installed.backends 里同名条目的 models/default_model；compile 从这里补默认、核对清单。
# gpt-6.2-astra、claude-fable-5-2（2026-11-20 登记，未真跑）与 gpt-6.3-astra（2026-12-11 登记，按本机 ~/.codex/models_cache.json
# 与 devin models 核对）：写法分别按本机 ~/.codex/models_cache.json 的 slug 与
# Claude Code 2.1.328 内置型号表（latest_per_family.fable）核对；PATH 上的 claude 2.1.319 内置表里还没有 fable-5-2。
BACKEND_MODELS: dict[str, dict] = {
    "codex": {"models": ["gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna", "gpt-6.2-astra", "gpt-6.3-astra"],
              "default_model": "gpt-6.1-sol"},
    # codex-cloud（2026-12-11 登记）：codex exec --cloud 走 OpenAI Codex Cloud 远程 Linux 容器（ChatGPT 订阅登录态），
    # 拒绝本地 model_reasoning_effort 覆盖，推理强度由云端环境托管（不进 BACKEND_EFFORTS）；默认 gpt-6.3-astra。
    "codex-cloud": {"models": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"],
                    "default_model": "gpt-6.3-astra"},
    "claude": {"models": ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"],
               "default_model": "claude-sonnet-5-5"},
    # claude-cloud（2026-12-17 登记）：claude --cloud / --teleport 走 Claude Code Cloud 远程容器，支持纯云端接力与四档 effort，默认 claude-opus-5-5。
    "claude-cloud": {"models": ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5"],
                     "default_model": "claude-opus-5-5"},
    "dsh": {"models": ["deepseek-v4-flash"], "default_model": "deepseek-v4-flash"},
    # deepseek-flash 走 DEEPSEEK_API_KEY；opencode/…-free 是 Zen 免费版（隔离目录不登录即可）；
    # opencode-go/deepseek-v4.1-flash 是 Go 订阅模型，2026-10-18 共享模式（用户真实家目录）只读真跑 1 次，写模式与 effort 变体未真跑
    # （强度沿用 backend 档位，不进 MODEL_EFFORTS）。
    "opencode": {"models": ["deepseek/deepseek-flash", "opencode/deepseek-v4.1-flash-free",
                            "opencode-go/deepseek-v4.1-flash", "opencode-go/hy4-flash-free"],
                 "default_model": "deepseek/deepseek-flash"},
    "kimi": {"models": ["kimi-code/k3"], "default_model": "kimi-code/k3"},
    "commandcode": {"models": ["deepseek/deepseek-v4.1-flash"], "default_model": "deepseek/deepseek-v4.1-flash"},
    # agy 1.5.24（2026-12-04 登记）：型号按本机 `agy models` 的 id，档位写在型号名末尾；默认 high（用户指定）。
    # 真跑只用过 gemini-4-neon-low（3 次协议核验），其余三档未真跑。
    "agy": {"models": ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"],
            "default_model": "gemini-4-neon-high"},
    # agy-cloud（2026-12-17 登记）：`agy --remote-agent -i` 走 Google Antigravity Cloud 远程 Linux 容器（PTY+VT100 与一次性分支桥接）；
    # 型号与档位口径同 agy，默认 gemini-4-neon-high，不支持无工具模式且须 boundary.network=true。
    "agy-cloud": {"models": ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"],
                  "default_model": "gemini-4-neon-high"},
    # devin 3000.14.30821（2026-12-10/11 登记）：按本机 `devin models` 的家族 slug 登记八个主力家族，默认免费 swe-2.1；
    # CLI 无 --effort 开关，运行层按 <family 句点换连字符>-<effort> 拼具体档位型号并核对 export 的实报模型。
    "devin": {"models": ["swe-2.1", "claude-opus-5.5", "claude-fable-5.2", "claude-sonnet-5.5",
                         "gpt-6.2-astra", "gpt-6.3-astra", "gemini-4-carbon", "gemini-4-neon"],
              "default_model": "swe-2.1"},
}
# 推理强度：设计稿 with.effort 的四档统一名；各 backend 支持哪几档（不在表里的 backend 不支持，写了就 EFFORT_UNSUPPORTED）。
# 档位按各家 CLI 自己的说明核对过（runtime/AGENTS.md 有对应关系）：codex 的 model_reasoning_effort 与 claude 的 --effort 原名同档；
# opencode 对 deepseek/deepseek-flash 用模型变体 #low/#high/#max，没有 medium；
# kimi 经 KIMI_MODEL_THINKING_EFFORT 注入子进程环境（login 路径同样生效，真跑核验），kimi 模型只有 low/high/max，没有 medium；
# commandcode 的 --effort 会持久改 config，适配器改经隔离目录的 config.json 种入并核对 model_request_end.effort，只有 low/high/max。
EFFORT_LEVELS = ("low", "medium", "high", "max")
BACKEND_EFFORTS: dict[str, tuple[str, ...]] = {
    "codex": EFFORT_LEVELS,
    "claude": EFFORT_LEVELS,
    "claude-cloud": EFFORT_LEVELS,
    "opencode": ("low", "high", "max"),
    "kimi": ("low", "high", "max"),
    "commandcode": ("low", "high", "max"),  # v4.1-flash 的 reasoningEfforts 是 off/low/high/max（模型目录），经 config.json 种入
    "agy": ("low", "medium", "high"),  # --effort 选档位变体；agy models 的型号都没有 max
    "agy-cloud": ("low", "medium", "high"),  # 与 agy 同口径（带档位后缀只认同名一档，xhigh 不可写 effort）
    "devin": EFFORT_LEVELS,  # 家族型号拼 -low/-medium/-high/-max；gemini-4-carbon/neon 无 max（见 MODEL_EFFORTS）
}
# 按模型覆盖 BACKEND_EFFORTS（opencode 的强度是模型变体，各模型不同）：{backend: {model: 档位}}，空元组 = 该模型没有强度变体。
# 不在这里的模型沿用 backend 的档位。
MODEL_EFFORTS: dict[str, dict[str, tuple[str, ...]]] = {
    "opencode": {"deepseek/deepseek-flash": ("low", "high", "max"),
                 "opencode/deepseek-v4.1-flash-free": ("low", "high", "max"),
                 "opencode-go/hy4-flash-free": ("high",)},
    # agy / agy-cloud 型号名已带档位：只能写同档（与后缀不同 agy 启动即拒），xhigh 不在四档里。与 AgyBackend/AgyCloudBackend.efforts 一致。
    "agy": {"gemini-4-neon-high": ("high",), "gemini-4-neon-xhigh": (), "gemini-4-neon-medium": ("medium",),
            "gemini-4-neon-low": ("low",)},
    "agy-cloud": {"gemini-4-neon-high": ("high",), "gemini-4-neon-xhigh": (), "gemini-4-neon-medium": ("medium",),
                  "gemini-4-neon-low": ("low",)},
    # devin 的 gemini-4-carbon 与 gemini-4-neon 家族在 `devin models` 中只有 low/medium/high 三档，没有 max。与 DevinBackend.efforts 一致。
    "devin": {"gemini-4-carbon": ("low", "medium", "high"), "gemini-4-neon": ("low", "medium", "high")},
}


def efforts_for(backend: str, model: str | None = None) -> tuple[str, ...]:
    """backend（可带 model）支持的强度档位；模型有单独登记按模型，否则按 backend，都没有为空。"""
    per_model = MODEL_EFFORTS.get(backend, {})
    if model is not None and model in per_model:
        return per_model[model]
    return BACKEND_EFFORTS.get(backend, ())


# 没有模型开关、只跑本机自己配置的模型的 backend：组目录的一方（interfaces）在 installed 条目里给 configured_model，
# build 用它当唯一模型；读不到才退回上面的静态清单。verify 不读 catalog，这类 backend 的模型只要求写明。
CONFIGURED_BACKENDS = frozenset({"dsh"})
# 云端后端（需要与远程容器/远端 Git 通信）：要求 boundary.network=true。
NETWORK_BACKENDS = frozenset({"agy-cloud", "codex-cloud", "claude-cloud"})
DEFAULT_BACKEND = "codex"
# 设计段 step.with 缺省时编译器的取法；命令直搭不经编译，不受这行约束。
EXECUTOR_LINE = f"设计with缺backend用{DEFAULT_BACKEND}、缺model用其默认；judge可另选模型"

# 7 种节点，闭集。内容给创建模型看：这个节点回答什么问题、输出什么、参数怎么填、一条完整例子。
NODES: dict[str, dict] = {
    "agent": {
        "question": "AI改目录",
        "output": "summary/changed_files/session_id",
        "params": [
            {"name": "task", "required": True, "type": "string", "help": "任务"},
            {"name": "backend", "required": False, "type": "string", "help": "见backend"},
            {"name": "model", "required": False, "type": "string", "help": "模型"},
            {"name": "system", "required": False, "type": "string", "help": "系统"},
            {"name": "write_paths", "required": False, "type": "list", "help": "限 boundary 内"},
            {"name": "session_from", "required": False, "type": "string", "help": "续上游"},
            {"name": "effort", "required": False, "type": "string", "help": "强度", "choices": ["low", "medium", "high", "max"]},
            {"name": "env", "required": False, "type": "list", "help": "放行环境变量名"},
        ],
        "example": 'add agent a --task {{vars.task}}',
    },
    "model": {
        "question": "仅文本无视觉；看图用program+脚本",
        "output": "JSON合schema",
        "params": [
            {"name": "prompt", "required": True, "type": "string", "help": "问题"},
            {"name": "output_schema", "required": True, "type": "json_schema", "help": "形状"},
            {"name": "provider", "required": False, "type": "string", "help": "API，见models"},
            {"name": "backend", "required": False, "type": "string", "help": "无工具CLI，与provider/temperature互斥"},
            {"name": "model", "required": False, "type": "string", "help": "模型"},
            {"name": "effort", "required": False, "type": "string", "help": "backend或provider须支持档位",
             "choices": ["low", "medium", "high", "max"]},
            {"name": "web_search", "required": False, "type": "object", "help": "支持搜索的provider；max_calls限次"},
            {"name": "system", "required": False, "type": "string", "help": "系统"},
            {"name": "temperature", "required": False, "type": "number", "help": "API的0~2"},
            {"name": "env", "required": False, "type": "list", "help": "放行环境变量名"},
        ],
        "example": "add model m --prompt sum --output-schema type=object",
    },
    "program": {
        "question": "stdin={params,inputs,vars,workspace,run_dir}",
        "output": "stdout为JSON对象",
        "params": [
            {"name": "node_file", "required": False, "type": "string", "help": "见 programs"},
            {"name": "argv", "required": False, "type": "list", "help": "须timeout_seconds"},
            {"name": "args", "required": False, "type": "object", "help": "参数"},
            {"name": "output_schema", "required": False, "type": "json_schema", "help": "校验 stdout"},
            {"name": "cwd", "required": False, "type": "string", "help": "工作目录"},
            {"name": "idempotent", "required": False, "type": "bool", "help": "幂等"},
            {"name": "env", "required": False, "type": "list", "help": "仅argv，放行环境变量名"},
            {"name": "network", "required": False, "type": "bool", "help": "联网", "default": False},
        ],
        "example": "add program p --node-file p.node.yaml",
    },
    "check": {
        "question": "确定检查",
        "output": "status:pass/warn/fail findings[]",
        "params": [
            {"name": "provider", "required": True, "type": "string", "help": "见check"},
            {"name": "args", "required": False, "type": "object", "help": "如command"},
            {"name": "cwd", "required": False, "type": "string", "help": "工作目录"},
            {"name": "env", "required": False, "type": "list", "help": "放行环境变量名"},
        ],
        "example": 'add check c --provider tests --args command=pytest',
    },
    "judge": {
        "question": "AI 判决",
        "output": "verdict:pass/block/needs_human reasons[]",
        "params": [
            {"name": "prompt", "required": True, "type": "string", "help": "判什么"},
            {"name": "provider", "required": False, "type": "string", "help": "API或backend互斥"},
            {"name": "backend", "required": False, "type": "string", "help": "CLI"},
            {"name": "model", "required": False, "type": "string", "help": "模型"},
            {"name": "system", "required": False, "type": "string", "help": "系统"},
            {"name": "temperature", "required": False, "type": "number", "help": "0~2"},
            {"name": "effort", "required": False, "type": "string", "help": "仅backend", "choices": ["low", "medium", "high", "max"]},
            {"name": "env", "required": False, "type": "list", "help": "放行环境变量名"},
        ],
        "example": 'add judge j --prompt review',
    },
    "gate": {
        "question": "聚合/人审",
        "output": "verdict:pass/fail/needs_human",
        "params": [
            {"name": "mode", "required": False, "type": "string", "help": "模式", "choices": ["all_pass", "human"],
             "default": "all_pass"},
            {"name": "on_warn", "required": False, "type": "string", "help": "warn",
             "choices": ["pass", "fail", "needs_human"], "default": "pass"},
            {"name": "reason", "required": False, "type": "string", "help": "暂停",
             "choices": ["plan_review", "action_permission", "merge_review"], "default": "action_permission"},
            {"name": "prompt", "required": False, "type": "string", "help": "人话"},
        ],
        "example": "add gate g --mode human",
    },
    "notify": {
        "question": "通知",
        "output": "delivered",
        "params": [
            {"name": "message", "required": True, "type": "string", "help": ""},
            {"name": "channel", "required": False, "type": "string", "help": "见 channels",
             "default": "stdout"},
            {"name": "args", "required": False, "type": "object", "help": ""},
            {"name": "env", "required": False, "type": "list", "help": "放行环境变量名"},
        ],
        "example": 'add notify n --message done',
    },

}

# 5 种连接模式，闭集（方向文档 §6）。usage 与 .agent/commands.yaml 的写法一致
PATTERNS: dict[str, dict] = {
    "then": {"usage": "then a b", "meaning": "无条件"},
    "branch": {"usage": "branch a --pass b [--fail c]",
               "meaning": "check按status，judge/gate按verdict；其余--pass成功；"
                          "--fail重试耗尽；勿混无条件/字段边"},
    "branch_field": {"usage": "branch a --on 字段 --equals 值 b [--else c]", "meaning": "按字段"},
    "retry": {"usage": "retry a --from b --max n [--when 字段=值] [--mode redo|continue]",
              "meaning": "业务判决失败才回from（check fail、judge block、gate fail、program退出码或when命中）；"
                         "后端/输出/超时由infra_retries原地重跑，缺省1，两份配额独立"},
    "fanout": {"usage": "fanout a --to b c... --join j", "meaning": "并行汇合judge=best-of-N"},
}


def _read_commands(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["commands"]


@cache
def _default_commands(path: Path) -> list[dict]:
    return _read_commands(path)


def load_commands(path: Path | str | None = None, *, group: str | None = "authoring") -> list[dict]:
    """从 SSOT 取命令；默认文件每进程只解析一次，显式文件每次重读，返回值与缓存隔离。"""
    commands = _default_commands(COMMANDS_FILE) if path is None else _read_commands(Path(path))
    return copy.deepcopy([c for c in commands if group is None or c.get("group") == group])


class ProgramDirMissing(FileNotFoundError):
    """scan_node_files 的目标目录不存在。code=DIR_NOT_FOUND，供调用方识别。"""

    def __init__(self, directory: Path | str):
        super().__init__(f"程序目录不存在：{directory}")
        self.directory = str(directory)
        self.code = "DIR_NOT_FOUND"


def _param(name: str, required: bool, spec: dict) -> dict:
    p: dict = {"name": name, "required": required,
               "type": str(spec.get("type", "any")), "help": str(spec.get("description", ""))}
    if "default" in spec:
        p["default"] = spec["default"]
    if "enum" in spec:
        p["choices"] = [x if isinstance(x, str) else _literal(x) for x in spec["enum"]]
    return p


class ProgramScan(list):
    """Valid programs plus skipped paths; remains list-compatible for existing consumers."""
    def __init__(self):
        super().__init__()
        self.skipped: list[str] = []


def scan_node_files(directory: Path | str) -> ProgramScan:
    """扫目录下的 *.node.yaml，过 node.schema，提取 installed.programs 条目。不合法的跳过。
    隐藏目录（任一层以 . 开头，如 .git、.worktrees、.claude、.venv）不是程序目录：遍历时就不进去（自顶向下剪枝），
    不是走完再过滤。名字匹配与 rglob 同口径：区分大小写、任何类型的条目（目录、断链也算候选，下面报 skipped）、
    不跟随指向目录的符号链接；结果按 Path 排序。
    目录本身不存在抛 ProgramDirMissing（FileNotFoundError 子类，带 code=DIR_NOT_FOUND），
    调用方可区分"目录不存在"与"目录里没扫到程序"（后者仍返回空列表）。"""
    root = Path(directory)
    if not root.is_dir():
        raise ProgramDirMissing(directory)
    out = ProgramScan()
    found = []
    for here, dirnames, filenames in root.walk():
        found += [here / name for name in (*dirnames, *filenames) if name.endswith(".node.yaml")]
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
    for f in sorted(found):
        try:
            if not f.is_file():
                out.skipped.append(f"跳过 {f}：不是普通文件（目录或断链）")
                continue
            doc = programs.load_yaml(f.read_text(encoding="utf-8"))   # 与运行层同一口径：重复键、合并键不列
        except (OSError, ValueError) as exc:
            out.skipped.append(f"跳过 {f}：{type(exc).__name__}: {exc}")
            continue
        if not isinstance(doc, dict) or types.validate("node", doc):
            out.skipped.append(f"跳过 {f}：不符合 node schema")
            continue
        schema = doc.get("params_schema", {})
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        required = schema.get("required", []) if isinstance(schema, dict) else []
        params = [_param(name, name in required, spec if isinstance(spec, dict) else {})
                  for name, spec in props.items()]
        out_schema = doc.get("output_schema", {})
        out.append({
            "node_file": str(f.relative_to(directory)),
            "description": doc.get("description") or doc.get("display_name") or doc["node_id"],
            "params": params,
            "params_schema": schema,
            "output_fields": list(out_schema.get("properties", {})) if isinstance(out_schema, dict) else [],
        })
    return out


def _templates(d: Path | str) -> list[dict]:
    out = []
    for f in sorted(Path(d).glob("*.json")):
        doc = yaml.safe_load(f.read_text(encoding="utf-8"))
        out.append({"name": f.stem,
                    "summary": doc.get("description") or doc.get("title") or f.stem,
                    "nodes": list(doc.get("nodes", {}))})
    return out


def _backend_models(entry: dict) -> dict:
    name, configured = entry.get("name"), entry.get("configured_model")
    out = {k: v for k, v in entry.items() if k != "configured_model"}
    if name in CONFIGURED_BACKENDS and isinstance(configured, str) and configured:
        return {**out, "models": [configured], "default_model": configured}
    return {**out, **copy.deepcopy(BACKEND_MODELS[name])} if name in BACKEND_MODELS else out


def build(installed: dict, programs: list[dict], *, version: str = VERSION,
          commands_path: Path | str | None = None,
          templates_dir: Path | str | None = None,
          now: datetime | None = None, executors: dict | None = None) -> dict:
    """组一份 catalog。installed 给 backends/models/providers/channels 四个列表；programs 来自 scan_node_files。
    BACKEND_MODELS 里有的 backend，模型清单与默认值以它为准（插件 META 只说"配置决定"）；
    CONFIGURED_BACKENDS 的条目带 configured_model 时以本机配置为准。
    executors 是 interfaces 读好的本机执行者配置结果 {path, pools?, error?}（authoring 不读文件）：
    设计段据此列池名，compile 据此展开 with.pool；不给就是没读配置，目录里没有池这一行。"""
    backends = [_backend_models(b) for b in installed.get("backends", [])]
    catalog = {
        "schema": "pulseloop.catalog/2",
        "pulseloop_version": version,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "nodes": copy.deepcopy(NODES),
        "patterns": copy.deepcopy(PATTERNS),
        "commands": [{"name": c["name"], "usage": c["usage"], "help": c["help"]}
                     for c in load_commands(commands_path)],
        "templates": _templates(templates_dir or TEMPLATES_DIR),
        "installed": {
            "backends": backends,
            "models": installed.get("models", []),
            "providers": installed.get("providers", []),
            "channels": installed.get("channels", []),
            "programs": programs,
        },
    }
    if getattr(programs, "skipped", None):
        catalog["skipped"] = list(programs.skipped)
    if executors is not None:
        catalog["executors"] = copy.deepcopy(executors)
    errors = types.validate("catalog", catalog)
    assert not errors, "生成的 catalog 不过 catalog.schema：" + "; ".join(e.message for e in errors)
    return catalog


def token_count(text: str) -> int:
    """严口径估计：汉字一字一 token；英文字母和数字每 3 字符一 token；其余（标点、空白、符号）一字一 token。"""
    alnum, other = _token_units(text)
    return (alnum + 2) // 3 + other


def _token_units(text: str) -> tuple[int, int]:
    # 保留字母数字的余数直到整段计数，各块不能分别向上取整。
    alnum = sum(ch.isascii() and ch.isalnum() for ch in text)
    return alnum, len(text) - alnum


def _literal(value) -> str:
    if isinstance(value, str) and value and not any(c.isspace() for c in value):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _fmt_param(p: dict) -> str:
    """string 类型省写；* 标必填，枚举默认值前标 =，其他默认值跟在 = 后。"""
    kind = {"string": "", "list": "[]", "object": "{}", "json_schema": "(schema)"}.get(p["type"], f"({p['type']})")
    sep = ":" if not kind and p["help"] and p["help"][:1].isascii() else ""
    s = f"{p['name']}{'*' if p['required'] else ''}{kind}{sep}{_compact_help(p['help'])}"
    default = p.get("default")
    default_choice = default if isinstance(default, str) else _literal(default)
    if p.get("choices"):
        s += "/".join(("=" if "default" in p and c == default_choice else "") + _literal(c)
                            for c in p["choices"])
    if "default" in p and (not p.get("choices") or default_choice not in p["choices"]):
        s += "=" + _literal(p["default"])
    return s


def _compact_help(text: str) -> str:
    """只压缩已知 META 的重复措辞，不改调用方 META 或丢掉参数/能力。"""
    replacements = {
        "DeepSeek API（OpenAI 兼容 chat completions，JSON 输出）": "OpenAI兼容API",
        "OpenAI Responses API（JSON 输出；密钥 OPENAI_API_KEY 由节点 env 放行）": "Responses API(OPENAI_API_KEY)",
        "跑测试命令，退出码 0 为 pass，否则 fail": "退出0=pass，否则fail",
        "测试命令，shlex 拆分、不经 shell；与 argv 二选一": "shlex非shell；或argv",
        "任何输出 CheckerResult 的程序": "输出CheckerResult",
        "程序命令；与 node_file 二选一": "",
        "进 stdin 的 params": "stdin.params",
        "agent-impact-graph 报告，pass/warn/block 转 pass/warn/fail": "agent-impact-graph，block→fail",
        "agent_impact_graph.cli 的参数，默认 validate-map": "默认validate-map",
        "完整命令，覆盖默认": "覆盖默认命令",
        "打印到标准输出": "stderr(不占CLI/MCP)",
        "scope/layer/pre_impact 分别运行 scope-guard/layer-guard/pre-impact；省略时 validate-map":
            "scope/layer/pre_impact",
        "命令参数列表；与 command 二选一": "",
        ".node.yaml 路径；与 argv 二选一": ".node.yaml",
    }
    return replacements.get(text, text)


def _models(entry: dict) -> str:
    """默认模型前标 =（同参数取值的"=默认"约定）；只有一个模型时它就是默认，不再重复标。"""
    models = list(entry.get("models", []))
    if entry["default_model"] not in models:
        models.append(entry["default_model"])
    mark = len(models) > 1
    # provider/model 写法的模型自带斜杠，列表分隔改用顿号，免得 a/b/c/d 读不出是两个模型。
    sep = "、" if any("/" in m for m in models) else "/"
    return sep.join(("=" if mark and m == entry["default_model"] else "") + m for m in models)


_GLOSS = {"task": ("任务",), "model": ("模型",), "prompt": ("问题", "判什么", "人话"),
          "env": ("放行环境变量名",), "args": ("参数", "如command"), "path": ("路径",), "mode": ("模式",),
          "network": ("联网",), "output_schema": ("形状", "校验 stdout"),
          "channel": ("见 channels",), "backend": ("见backend", "CLI"), "system": ("系统",),
          "cwd": ("工作目录",), "idempotent": ("幂等",), "on_warn": ("warn",)}


def _node_param(p: dict) -> dict:
    """bool 取值 true/false、number 带范围说明时已自明，省略 (bool)/(number) 类型标；env 的解释集中在固定行，节点行不重复。"""
    q = p
    if p["help"] == "仅argv，放行环境变量名":
        q = {**p, "help": "仅argv"}
    elif p["help"] in _GLOSS.get(p["name"], ()):
        q = {**p, "help": ""}
    if q["type"] in ("bool", "number"):
        q = {**q, "type": "string"}
    return q


# 命令片段（usage、示例）用这对标记包住：_finish 只压缩说明文字，片段里的空格原样保留，渲染后去掉标记（E-13）。
_CMD_OPEN, _CMD_CLOSE = "\x02", "\x03"
_COMMAND = re.compile(f"({_CMD_OPEN}[^{_CMD_CLOSE}]*{_CMD_CLOSE})")


def _cmd(text: str) -> str:
    return _CMD_OPEN + text + _CMD_CLOSE


_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"')
_COMPACT_SPACE = re.compile(r"(?<=[⺀-鿿豈-﫿　-〿＀-￯]) +| +(?=[⺀-鿿豈-﫿　-〿＀-￯])")


def _squeeze(text: str) -> str:
    # 中文与英文之间的空格纯属排版；JSON 引号内的 enum/default 是参数值。
    out, start = [], 0
    for match in _QUOTED.finditer(text):
        out.extend((_COMPACT_SPACE.sub("", text[start:match.start()]), match[0]))
        start = match.end()
    out.append(_COMPACT_SPACE.sub("", text[start:]))
    return "".join(out)


def _render_lines(lines: list[str]) -> str:
    return "".join(part[1:-1] if part.startswith(_CMD_OPEN) else _squeeze(part)
                   for part in _COMMAND.split("\n".join(lines)))


class CatalogBudgetError(ValueError):
    """目录渲染后仍超过该段的 token 上限。"""


def _finish(lines: list[str], what: str) -> str:
    text = _render_lines(lines)
    n = token_count(text)
    if n > TOKEN_LIMIT:
        raise CatalogBudgetError(f"{what}渲染后约 {n} token，超过 {TOKEN_LIMIT}")
    return text


# 设计段：写设计稿（design_check/revise_spec/confirm_spec 之前）要知道的——步骤种类、谁来做、字段表、边界与失败写法、规则。
DESIGN_KINDS = [
    "agent AI改目录，出summary/changed_files/session_id",
    "model 仅文本无视觉，看图用program+脚本；出合schema的JSON",
    "program 跑本目录program列出的.node.yaml，进JSON出JSON",
    "check 确定检查，出status:pass/warn/fail",
    "judge AI判决，出verdict:pass/block/needs_human",
    "gate 人审/聚合，出verdict:pass/fail；不带on_fail",
    "notify 通知，出delivered",
]
DESIGN_FIELDS = [
    "设计稿字段（*必填；任何值可写{\"value\":值,\"assumed\":true}）",
    "顶层 schema*=pulseloop.design/1 goal* verify* steps*[] stop* boundary* approve_before_publish* publish vars[]",
    "step id* kind* does* on_fail after[] ends=success/failure program{node_file} with timeout idle write[]",
    "on_fail means* back_to* max* exhausted*=failure/ask when{field,equals或in} mode=redo/continue",
    "after[{step,when}]；不写按steps顺序；[]为并行入口",
    "with backend/provider/model/effort：agent用backend；judge用provider或backend；model用provider或标无工具的backend；check用provider",
    "CLI model用opencode时须写with.model=opencode-go/…",
    "timeout/idle人话时长2h/15m/90s；write只给agent，须在boundary.write内",
    "stop rounds* stall progress budget{cost,minutes}",
    "boundary write*[] network* human_before*[步骤id或publish] forbid_paths[] forbid_commands[] on_violation=ask/revert（越界暂停等人/只回滚越界文件继续）",
    "publish to* fast_forward_only=true；vars name* required default",
]
DESIGN_RULES = [
    "失败与收尾",
    "on_fail.back_to为自身或祖先；max=0不做业务重试；exhausted=failure整轮失败，ask生成从该步出发的人工求助",
    "自身后端/输出/超时失败默认原地1次，不占on_fail.max也不回back_to；旧agent无when设计编译时迁入该配额",
    "重跑的agent收到所有以它为重试目标的否决理由；耗尽问人只在用户明确要求时用ask",
    "mode不写即redo：撤回改动新会话重做；continue：不撤回，在agent原会话只发最近一次否决意见接着改，back_to须agent且max>0",
    "ends=failure/success：该步成功完成即本轮以它收尾；重试耗尽的失败不用它；未设须终点全成功",
    "approve_before_publish=true生成发布前人审；发布非步骤，运行时管.git/分支/发布，步骤禁git命令",
    # 设计稿没有声明 iteration.metrics 的字段：要指标的 improve/reached 只在命令段（iterate --metric）出现（裁定 11）
    "progress只认builtin:rounds N/stall N/budget/no_regress",
    "规则",
    "开搭前弄清目标、怎么验证、失败怎么办、谁来批准；缺就问人",
    "verify要有check/judge/program步骤真正执行",
    "种类、检查器、模型、通道、程序只从本目录选，不发明名字",
    "接纳一次就停写stop.rounds 1；每轮被接纳都会发布",
]
POOL_NAMES_SHOWN = 6


def pool_line(catalog: dict) -> str | None:
    """本机有执行者池时设计段多一行；没有配置、配置坏了、池为空都不出现（用到池的设计稿由 compile 报错）。"""
    pools = (catalog.get("executors") or {}).get("pools") or {}
    if not pools:
        return None
    names = sorted(pools)
    shown = "、".join(names[:POOL_NAMES_SHOWN]) + (f"等{len(names)}个" if len(names) > POOL_NAMES_SHOWN else "")
    return f"池with.pool=池名（agent/judge，与backend/model/effort互斥）：{shown}"


EFFORT_LINE = "强度with.effort=low/medium/high/max，不写由后端默认；只有标了强度的backend或models支持"
# 填空段：填 holes（fill/validate/readback）要知道的——参数、模板、检查器参数、程序契约、填写规则。
FILL_RULES = [
    "规则",
    "每次看ok与errors[].fix，修到ok；validate通过才算完",
    "(node,path)只填holes里的；有choices只从中选；prefill也须明确确认",
    "运行时变化的输入写{{vars.名}}整串模板，不向人要本次运行的值",
    "所有以agent为重试目标的否决理由自动交给它，自身基础设施重跑不注入；task不用也不能引用{{inputs.X.reasons}}",
    "程序节点进JSON出JSON、须声明超时、不许交互、一个入口一个出口",
]


def _efforts(name: str) -> str:
    levels = BACKEND_EFFORTS.get(name)
    if not levels:
        return ""
    # 模型单独登记且与 backend 档位不同的才多写一段，同档的不重复。
    diff = [f"{m}={'/'.join(v) or '无'}" for m, v in MODEL_EFFORTS.get(name, {}).items() if v != levels]
    return f"强度{'/'.join(levels)}" + (f"（{'，'.join(diff)}）" if diff else "")


def _executors_lines(inst: dict, installed_details: bool, efforts: bool, pools: str | None = None) -> list[str]:
    lines = [EXECUTOR_LINE]
    if pools:
        lines.append(pools)
    if efforts:
        lines.append(EFFORT_LINE)
    if inst["backends"]:
        lines.append("backend")  # 小标题代替每行的 backend 前缀
    for b in inst["backends"]:
        ro = "可只读" if b["read_only_capable"] else "不可只读"
        if b.get("no_tools_capable") is True:
            ro += " 无工具"
        level = f" {_efforts(b['name'])}" if efforts and _efforts(b["name"]) else ""
        if installed_details:
            help_ = _compact_help(b["help"])
            lines.append(f"{b['name']}{' ' + help_ if help_ else ''} {ro} 模型{_models(b)}{level}")
        else:  # 降级：模型清单由 compile 的 UNKNOWN_MODEL fix 按需列出
            lines.append(f"{b['name']} {ro}{level}")
    for m in inst["models"]:
        # 降级时 backend 行不列模型，不能用"同backend"指过去。
        same = next((b for b in inst["backends"] if _models(b) == _models(m)), None) if installed_details else None
        models = f"同backend {same['name']}" if same else _models(m)
        # provider 声明的能力：强度档（with.effort）与联网搜索（with.web_search，只给 model 步骤）
        extra = (f" 强度{'/'.join(m['efforts'])}" if efforts and m.get("efforts") else "") + (
            " 联网搜索with.web_search={max_calls}（仅model）" if m.get("web_search") is True else "")
        if installed_details:
            lines.append(f"models {m['name']} {_compact_help(m['help'])} 模型{models}{extra}")
        else:
            lines.append(f"models {m['name']} 模型{models}{extra}")
    return lines


def _omitted_programs(n: int) -> list[str]:
    return [f"另有 {n} 个程序未列出，用 catalog 的 dir 指向子目录"] if n else []


def _program_prefix(lines, blocks, count, what):
    return _finish(lines + [line for block in blocks[:count] for line in block]
                   + _omitted_programs(len(blocks) - count), what)


def _plain_prefix_units(chunks: list[str]):
    """每个前缀的精确计数。只恢复在该前缀内已闭合的引号所保护的空格。"""
    text = "".join(chunks)
    if text.startswith(_CMD_OPEN):
        # 与 _render_lines 对尚未闭合的命令标记保持同一口径。
        alnum = other = end = 0
        for chunk in chunks:
            a, b = _token_units(chunk)
            alnum, other, end = alnum + a, other + b, end + len(chunk)
            trimmed = text[end - 1] if end > 1 else ""
            a, b = _token_units(trimmed)
            yield alnum - a, other - bool(end) - b, trimmed if end else None
        return
    quotes = iter(_QUOTED.finditer(text))
    quote = next(quotes, None)
    end = alnum = other = 0
    for chunk in chunks:
        end += len(chunk)
        a, b = _token_units(_COMPACT_SPACE.sub("", chunk))
        alnum, other = alnum + a, other + b
        while quote is not None and quote.end() <= end:
            other += sum(len(spaces[0]) for spaces in _COMPACT_SPACE.finditer(quote[0]))
            quote = next(quotes, None)
        yield alnum, other, None


def _prefix_units(chunks: list[str]):
    """固定文本及完整程序块的各个前缀，只计算预算，不渲染候选全文。"""
    text = "".join(chunks)
    ends = iter(accumulate(map(len, chunks)))
    end = next(ends, None)
    start = fixed_a = fixed_b = 0
    # 命令标记闭合前按末尾普通文本计数，闭合后这一段成为固定外框。
    for command in chain(_COMMAND.finditer(text), (None,)):
        stop = command.end() if command else len(text) + 1
        parts, cursor = [], start
        while end is not None and end < stop:
            parts.append(text[cursor:end])
            cursor, end = end, next(ends, None)
        for a, b, trimmed in _plain_prefix_units(parts):
            yield fixed_a + a, fixed_b + b, trimmed
        if command is not None:
            a, b = _token_units(_squeeze(text[start:command.start()]) + command[0][1:-1])
            fixed_a, fixed_b, start = fixed_a + a, fixed_b + b, command.end()


def _finish_programs(lines, blocks, what):
    total = len(blocks)
    # 每条程序块至少增加一个换行，命令标记最多吃掉尚未闭合段的尾字。
    chunks = ["\n".join(lines), *("\n" + "\n".join(block) for block in blocks[:TOKEN_LIMIT + 1])]
    best = 0
    omission_units = {}
    for count, (alnum, other, trimmed) in enumerate(_prefix_units(chunks)):
        # 省略说明的 token 只受余数的十进制位数影响；保留 alnum 余数到整段统一取整。
        remaining = total - count
        digits = len(str(remaining)) if remaining else 0
        raw_suffix = remaining > 0 and trimmed is not None
        key = digits, raw_suffix
        if key not in omission_units:
            omission = _omitted_programs(remaining)
            if raw_suffix:
                omission_units[key] = _token_units("\n" + omission[0][:-1])
            else:
                omission_units[key] = _token_units("\n" + _render_lines(omission)) if omission else (0, 0)
        if raw_suffix:
            a, b = _token_units(trimmed)
            alnum, other = alnum + a, other + b
        a, b = omission_units[key]
        if other + b + (alnum + a + 2) // 3 <= TOKEN_LIMIT:
            best = count
    return _program_prefix(lines, blocks, best, what)


def render_design(catalog: dict, *, installed_details: bool = True) -> str:
    """设计段目录：种类与职责、谁来做（模型清单、默认、强度档位）、设计稿字段表、边界与失败写法、设计规则。
    不含参数细节与模板语法。≤TOKEN_LIMIT。"""
    inst = catalog["installed"]
    lines = ["设计段目录：写设计稿用；参数与模板在填空段", "步骤种类", *DESIGN_KINDS, *DESIGN_FIELDS, *DESIGN_RULES,
             "谁来做", *_executors_lines(inst, installed_details, efforts=True, pools=pool_line(catalog))]
    for p in inst["providers"]:
        lines.append(f"check {p['name']} {_compact_help(p['help'])}")
    for c in inst["channels"]:
        lines.append(f"channel {c['name']} {_compact_help(c['help'])}".rstrip())
    blocks = [[f"program {p['node_file']} {p['description']} 出{' '.join(p['output_fields'])}"]
              for p in sorted(inst["programs"], key=lambda p: p["node_file"])]
    return _finish_programs(lines, blocks, "设计段目录")


def render_fill(catalog: dict, *, installed_details: bool = True) -> str:
    """填空段目录：各种类参数行、模板写法、check provider 与 channel 参数、程序契约与参数、填写规则。
    不含设计稿字段表。installed_details=False 供 creator 超限时省略 installed 参数细节。≤TOKEN_LIMIT。"""
    lines = ["填空段目录：填holes用；结构由设计稿定，不能改",
             f"通用字段 {COMMON_FIELDS}；env[]放行变量名；API节点放密钥变量名",
             TEMPLATE_LINE, "节点参数\n参数省略string；[]列表{}对象；*必填=默认；n正整数"]
    for n in catalog["nodes"].values():
        params = " ".join(_fmt_param(_node_param(p)) for p in n["params"]) or "无参数"
        question = n['question'] if n['question'] not in ('通知', 'AI 判决', '确定检查') else ''
        lines.append(f"{_cmd(n['example'])}；{question} 出{n['output']} 参{params}")
    lines.extend(FILL_RULES)
    inst = catalog["installed"]
    for p in inst["providers"]:
        args = " ".join(_fmt_param({**a, "help": _compact_help(a["help"])}) for a in p["args"]) if installed_details else ""
        lines.append(f"check {p['name']} {_compact_help(p['help'])}" + (f" 参{args or '无'}" if installed_details else ""))
    for c in inst["channels"]:
        args = " ".join(_fmt_param({**a, "help": _compact_help(a["help"])}) for a in c.get("args", [])) if installed_details else ""
        lines.append((f"channel {c['name']} {_compact_help(c['help'])}" + (f" 参{args}" if args else "")).rstrip())
    blocks = []
    for p in sorted(inst["programs"], key=lambda p: p["node_file"]):
        block = [f"program {p['node_file']} {p['description']} 出{' '.join(p['output_fields'])}"]
        if installed_details:
            block.extend(_fmt_param(a) for a in p["params"])
        blocks.append(block)
    return _finish_programs(lines, blocks, "填空段目录")


def render_commands(catalog: dict) -> str:
    """命令段：连接模式、发布与收尾、边界与迭代选项、命令、模板。只给命令直搭的一方（CLI catalog、SKILL.md），
    设计/填空两段的创建流程不用命令。"""
    lines = ["命令段：用命令直接搭loop（CLI）时用", "模式"]
    for name, p in catalog["patterns"].items():
        if name == "retry":
            lines.extend([
                _cmd("retry fine --from crop --max 1 --when found=false"),
                "业务失败才回from：program退出码、check fail、judge block、gate fail或--when命中；"
                "后端/输出/超时由infra_retries原地重跑（缺省1，set <id>.infra_retries N改），两份配额独立；"
                "--mode continue不撤回改动、在b（须agent）原会话接着改，缺省redo撤回重做",
            ])
        else:
            lines.append(_cmd(p["usage"] + " ") + p["meaning"])
    commands = {c["name"]: c for c in catalog["commands"]}
    pub = commands["publish"]
    lines.append("发布非节点；运行时管.git/临时分支/worktree/发布；禁git命令")
    publish_usage = pub["usage"].replace(" [--no-human]", "").replace("；publish --off", "")  # 该选项及条件紧接说明，不重复列
    lines.append(_cmd(publish_usage + " ") + "接纳发布；默认快进require_human=true；免批准才--no-human；--off删除")
    lines.append(_cmd("set <id>.ends failure/success") + "：成功完成即本轮failure/success收尾；重试耗尽的失败不用它；未设须终点全成功")
    lines.append(_cmd("boundary --forbid-paths .agent/ --write-paths src/ .agent/plan.yaml"))
    lines.extend(BOUNDARY_LINES)
    lines.append(_cmd(commands["iterate"]["usage"]))
    lines.extend(ITERATION_LINES)
    lines.append("命令")
    # 模式、发布、边界、迭代的完整写法已在前面列出，不重复。
    for c in catalog["commands"]:
        if c["name"] in ("then", "branch", "retry", "fanout", "publish", "boundary", "iterate"):
            continue
        # 命令名已表达的中文动词不重复；参数、作用对象和特殊语义仍保留。
        help_ = {"init": "空/模板", "add": "", "var": "", "explain": "loop/节点", "catalog": ""}.get(c["name"], c["help"]).replace("null删除", "null删")
        lines.append(_cmd(c["usage"] + (" " if help_ else "")) + help_)
    lines.append("模板")
    for t in catalog["templates"]:
        summary = {"编码闭环 改代码→测试→审查→批准→发布 main": "编码→发布main",
                   "抓取→并行 model→汇总→检查→批准→通知": "并行分析",
                   # pipeline/blank 的名字已说明用途，摘要只剩重复
                   "纯程序串 extract→transform→load": "",
                   "空模板 从零搭起": ""}.get(t["summary"], t["summary"])
        names = t.get("nodes", [])
        # 如 pipeline 的描述已是完整节点串，无须把同一组 id 再抄一遍。
        suffix = "" if not names or "→".join(names) in summary else ":" + " ".join(names)
        lines.append(f"{t['name']}{' ' + summary if summary else ''}{suffix}")
    lines.extend(["已安装", *_executors_lines(catalog["installed"], True, efforts=False)])
    return _finish(lines, "命令段目录")


PARTS = {"design": render_design, "fill": render_fill, "commands": render_commands}


def render(catalog: dict, part: str | None = None, *, installed_details: bool = True) -> str:
    """part=design/fill/commands 取一段（各自 ≤TOKEN_LIMIT）；不给就三段拼起来（给人看、给 SKILL.md，不设总上限）。"""
    if part is not None:
        if part == "commands":
            return render_commands(catalog)
        return PARTS[part](catalog, installed_details=installed_details)
    return "\n".join([render_design(catalog, installed_details=installed_details),
                      render_fill(catalog, installed_details=installed_details), render_commands(catalog)])


# SKILL.md 头部（生成物注释 + frontmatter）。
SKILL_HEADER = """<!-- 生成物：由 authoring/catalog.py 的 export_skill() 生成，不手改。要改就改 catalog.py 或 .agent/commands.yaml 后重新生成。
     installed 为空是有意的：机器相关的 backend/model/provider/channel/program 由创建层运行时用 catalog 命令现生成并注入。
     正文由设计段、填空段、命令段三份目录拼成，给没有阶段机的 harness 看，总长可以超过单段的 2000 token 上限。 -->
---
name: create-loop
description: 把自然语言需求搭成 PulseLoop loop。当用户想把一个重复的 AI 流程变成可信、看得见的 loop 时使用。只看本文件里的目录，不看 schema、不看源码。
---
"""

# 固定提示词：七条规则 + 目录。
SKILL_BODY = """# create-loop

你有的工具就是下面目录里的命令（installed 由运行时注入）。七条规则：

1. 只能用目录里的命令创建 loop，不许写 JSON 或文件。
2. 系统校验每一步：看返回的 ok 与 errors[].fix，修到 ok 为止；summary.valid=true 前不算完成。
3. 重试与耗尽：重跑的 agent 会收到所有以它为重试目标的否决理由（含来源），作为 note，自身后端/输出/超时失败则由 infra_retries 缺省原地重跑 1 次、不回 back_to、不注入修改理由；task 文本里不用也不能引用 {{inputs.X.reasons}}；要"重试耗尽后停下来问人"（设计稿的 exhausted=ask）：add gate X --mode human --reason …，再对带 retry 的那个节点本身（check/judge，不是它回退到的 agent）branch <该节点> --fail X；失败分流只从真正失败的节点出去；没这样接的耗尽就是整轮 failure。
4. 迭代："接纳一次就停"写 iterate --max-rounds 1（默认），或 iterate --exit "builtin:rounds 1"（规则带空格整串加引号）；每轮被接纳都会发布。
5. 客制化程序节点（.node.yaml）：进 JSON 出 JSON、必须声明超时、不许交互、一个入口一个出口；只能引用目录 installed.programs 里列出的。
6. 开搭之前先弄清四件事：目标、怎么验证、失败怎么办、谁来批准。缺哪件就问人。
7. 节点种类、检查器、模型、通道只能从目录里选，不发明新名字。

## 目录

{body}
"""


def export_skill(catalog: dict) -> str:
    """生成 skills/create-loop/SKILL.md 的内容：生成物头 + 七条规则 + 三段目录（设计、填空、命令）。"""
    return SKILL_HEADER + SKILL_BODY.replace("{body}", render(catalog))

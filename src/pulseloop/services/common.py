"""各用例共用的小件：Outcome、hooks 调用、时钟、读 loop、变量解析、用量换成 schema 形状。"""
from __future__ import annotations

import inspect
import json
from shlex import quote
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from pulseloop.kernel import graph, types
from pulseloop.kernel.store import digest
from pulseloop.kernel.state import USAGE_KEYS, State, thaw


@dataclass
class Outcome:
    """用例状态与结构化结果；只读入口也可返回 running。"""
    status: str
    run_dir: Path | None = None
    stop_reason: str | None = None
    reason: str | None = None          # run_finished.reason：unrecoverable 时的具体原因
    pause: dict | None = None
    errors: list = field(default_factory=list)
    data: dict | None = None
    warning: str | None = None
    # 这份结果出自日志的哪个前缀（最后一条事件的 seq）：调用方拼进度文字时只算到这里，
    # 返回之后别的进程追加的事件不混进同一个响应。run/resume（经 final_outcome）与 inspect 填
    seq: int | None = None

@dataclass
class Hooks:
    """同步或异步回调：落盘后 on_event(event, state)，暂停返回前 on_pause(pause)。"""
    on_event: Callable | None = None
    on_pause: Callable | None = None

async def call_hook(hooks: Any, name: str, *args: Any) -> None:
    fn = getattr(hooks, name, None) if hooks is not None else None
    if fn is None:
        return
    value = fn(*args)
    if inspect.isawaitable(value):
        await value

def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

def make_clock(clock: Callable[[], str] | None) -> Callable[[], str]:
    """clock() 返回 ISO-8601 时间串。不给就用真实 UTC 时钟。"""
    return clock or utc_now

def check_loop(loop: Any) -> list[dict]:
    """先过 loop schema，再过 graph.check；返回 [{code, message, at, fix}]，空表示能跑。"""
    errors = types.validate("loop", loop)
    if errors:
        return [{"code": "SCHEMA", "message": e.message, "at": "/" + "/".join(map(str, e.absolute_path)), "fix": ""}
                for e in errors]
    return [dict(e) for e in graph.check(loop)]

class DuplicateKey(ValueError):
    """loop 文件文本里同一个对象重复声明了键（B-14）：json 默认只留后一个，原定义的一项在校验前就丢了。"""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def _unique_pairs(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKey(key)
        out[key] = value
    return out


def read_loop(source: str | Path | Mapping) -> tuple[dict | None, Path | None, list[dict]]:
    """source 是 loop 的 JSON 文件路径或已读进来的 dict。返回 (loop, 所在目录, 错误)。
    文件里任何对象重复声明同一个键都是定义错误 DUPLICATE_KEY（带键名），不静默只留后一个（B-14）。"""
    if isinstance(source, Mapping):
        loop, where = thaw(source), None
    else:
        path = Path(source).resolve()
        try:
            loop = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
        except DuplicateKey as e:
            return None, None, [{"code": "DUPLICATE_KEY", "message": f"loop 文件 {path} 里同一个对象重复声明了键 {e.key!r}，"
                                 "JSON 只会留下后一个", "at": "", "fix": f"删掉或改名重复的 {e.key!r}，每个键只声明一次"}]
        except (OSError, ValueError) as e:
            return None, None, [{"code": "UNREADABLE", "message": f"读不了 loop 文件：{e}", "at": "", "fix": ""}]
        where = path.parent
    errors = check_loop(loop)
    return (None if errors else loop), where, errors

def design_path(source: str | Path) -> Path:
    """设计回读记录的旁文件：完整文件名加 .design.json（x.json → x.json.design.json），yaml/json 同名不撞。
    creator、MCP save 和 run 的提醒都用这一个。"""
    p = Path(source)
    return p.with_name(p.name + ".design.json")


def design_warning(source: str | Path, loop: Mapping) -> str | None:
    """设计回读记录只用于提醒，不替代内核校验，也不阻止运行。
    记录走过回读但摘要对不上，说的是"保存后被改过"，不是"没走过设计"。"""
    try:
        record = json.loads(design_path(source).read_text(encoding="utf-8"))
        if isinstance(record, dict) and record.get("readback") is True and isinstance(record.get("loop_digest"), str):
            if record["loop_digest"] == digest(loop):
                return None
            return CHANGED_AFTER_SAVE
    except (OSError, ValueError):
        pass  # 缺失或损坏的回读记录都显示同一条明确提醒
    return "这个 loop 没走过设计和回读"


CHANGED_AFTER_SAVE = "这个 loop 保存后被改过（与设计记录不一致），用 recompile 重编或在 Claude Code 里 revise_spec"


NODE_FILE_IDENTITY = "node_file_definition"   # 只进 input_digest 的键：本次执行所用外置定义内容的摘要（C-09）


def definition_identity(definition: Mapping | None) -> dict:
    """外置 .node.yaml 的内容进输入身份（C-09）：同一路径改了命令，digest 随之变；没有外置定义时为空，
    其余节点的 digest 不变。只在新尝试开始时算，旧尝试的 digest 原样留在日志里，恢复不重算、不核对。"""
    return {} if definition is None else {NODE_FILE_IDENTITY: digest(definition)}


def resolve_vars(loop: Mapping, given: Mapping | None) -> tuple[dict, list[dict]]:
    """loop.vars 的声明 + 运行时给的值：先用 default，再用给的；required 而没有值报错。"""
    decl = loop.get("vars") or {}
    values: dict = {k: v["default"] for k, v in decl.items() if "default" in v}
    values.update(given or {})
    errors = [{"code": "MISSING_VAR", "message": f"变量 {k} 必填但没有值", "at": f"/vars/{k}", "fix": f"--var {k}=…"}
              for k, v in decl.items() if v.get("required") and k not in values]
    return values, errors

def usage_out(usage: Mapping, currency: str | None = None) -> dict:
    """State 用量 → result.schema；多币种取预算币种，没有则取第一项。"""
    out = {k: usage[k] for k in USAGE_KEYS if k in usage}
    costs = dict(usage.get("costs") or {})
    if costs:
        cur = currency if currency in costs else next(iter(costs))
        out["cost"], out["currency"] = costs[cur], cur
    return out

def final_outcome(state: State, run_dir: Path | None) -> Outcome:
    """已结束或暂停中的状态 → Outcome。"""
    if state.status == "finished":
        return Outcome(state.result["status"], run_dir, stop_reason=state.result["stop_reason"],
                       reason=state.run.get("reason"), seq=state.last_seq)
    if state.pause is not None:
        return Outcome("paused", run_dir, pause=thaw(state.pause), seq=state.last_seq)
    raise ValueError("运行既没结束也没暂停")

def _bad_dir(code: str, d: Path, message: str, fix: str, hint: str) -> Outcome:
    return Outcome("invalid", d, errors=[{"code": code, "message": message, "at": "", "fix": fix, "hint": hint}])

def check_definition(events, loop) -> None:
    """只读回放与 Store 共用规范 digest，先绑定定义再向 hooks 交付事件。"""
    expected = digest(loop) if loop is not None else None
    if expected is not None and any(e["type"] == "run_started" and e["payload"]["loop_digest"] != expected for e in events):
        raise ValueError("定义与日志不一致")

def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:   # is_file 只吞 ENOENT 一类；/ 下的特殊项（如 /.resolve）会抛 EINVAL：当作没有
        return False


def _is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _child_dirs(d: Path) -> list[Path]:
    """d 下的子目录，按修改时间新的在前；任何一项 stat 不了就跳过它（当作不是运行目录），不连累整次判断。"""
    found = []
    try:
        entries = list(d.iterdir())
    except OSError:
        return []
    for p in entries:
        try:
            if p.is_dir():
                found.append((p.stat().st_mtime, p))
        except OSError:
            continue
    return [p for _, p in sorted(found, key=lambda x: x[0], reverse=True)]


def _not_run_dir(d: Path, origin: bool) -> Outcome:
    """三个必需文件一个都没有：不是 v2 运行目录，不说"损坏"。常见是指错了层级（runs/<loop>、runs/、Store root）
    或指到 v1 遗留目录；能看出层级就把下面的运行 id / loop 名列出来，fix 给其中最新的一个。"""
    need = "loop.json、events.jsonl" + ("、origin.json" if origin else "")
    hint = "v2 的运行目录是 <仓库>/.pulseloop/runs/<loop>/<运行id> 这一级（或 --run-root 下的 runs/<loop>/<运行id>）"
    children = _child_dirs(d)
    runs = [p for p in children if _is_file(p / "events.jsonl")]
    if runs:
        ids = "、".join(p.name for p in runs[:10]) + ("…" if len(runs) > 10 else "")
        return _bad_dir("NOT_RUN_DIR", d, f"{d} 不是运行目录，是 runs/{d.name} 这一级；其中的运行：{ids}",
                        f"inspect {quote(str(runs[0]))}", f"{hint}；fix 指向其中最新的一个")
    loops = [p for p in children if any(_is_file(q / "events.jsonl") for q in _child_dirs(p))]
    if loops:
        names = "、".join(p.name for p in loops[:10]) + ("…" if len(loops) > 10 else "")
        return _bad_dir("NOT_RUN_DIR", d, f"{d} 不是运行目录，是 runs/ 这一级，下面按 loop 分目录：{names}", "", hint)
    if _is_dir(d / "runs"):
        return _bad_dir("NOT_RUN_DIR", d, f"{d} 不是运行目录，是 Store root（运行在它的 runs/ 下面）", "", hint)
    return _bad_dir("NOT_RUN_DIR", d, f"{d} 不是 v2 运行目录（缺 {need}）", "",
                    hint + "；v1（~/.pulseloop/runs/run-…）遗留目录与 v2 无关")


def _workspace_problem(d: Path, meta: Mapping | None) -> Outcome | None:
    """暂停/中断的运行要接着跑必须有工作树：workspace/.git 得是 git worktree 的指针文件，它指向的仓库目录也得还在
    （暂停期间仓库被删，.git 文件仍在，不查就会跑到 git 命令里炸出 RuntimeFailure）。"""
    ws = d / "workspace"
    pointer = ws / ".git"
    keep = "保留日志，恢复原工作树或在新运行目录重新 run"
    if not pointer.is_file():
        return _bad_dir("WORKSPACE_MISSING", d, f"工作树 {ws} 不存在或缺少 .git", "", keep)
    try:
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as e:
        return _bad_dir("WORKSPACE_MISSING", d, f"工作树 {ws} 的 .git 读不了：{e}", "", keep)
    if not text.startswith("gitdir:"):
        return None   # 不是 worktree 指针（测试夹具等）：不在这里判
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = (ws / gitdir).resolve()
    if gitdir.exists():
        return None
    repo = (meta or {}).get("repo") if isinstance(meta, Mapping) else None
    where = repo if isinstance(repo, str) and repo.strip() else str(gitdir)
    return _bad_dir("WORKSPACE_MISSING", d, f"工作树 {ws} 指向的仓库 {where} 已不存在", "",
                    "保留日志，在新运行目录重新 run（仓库没了，这次运行接不下去）")


def run_dir_problem(run_dir: str | Path, error: Exception | None = None, *, origin: bool = True, workspace_required: bool = False) -> Outcome | None:
    """查必需文件、loop/schema 与 origin 字段；只读用例可缺 origin，但已有的也必须合法。"""
    d = Path(run_dir).resolve()
    fresh = "run --loop loop.json --repo ."
    if d.is_file():
        return _bad_dir("RUN_DIR_NOT_DIR", d, f"{d} 是文件不是目录，运行目录是它所在的 {d.parent}",
                        f"inspect {quote(str(d.parent))}", "把运行目录换成它所在的目录再执行")
    if not d.is_dir():
        return _bad_dir("RUN_DIR_MISSING", d, f"运行目录 {d} 不存在", fresh, "核对路径，或用 run 新跑一次")
    if error is not None and "被占用" in str(error):
        return _bad_dir("RUN_DIR_LOCKED", d, f"运行目录 {d} 正被另一个进程使用", f"inspect {quote(str(d))}",
                        "等那个运行器停下再 resume")
    try:
        need = ("loop.json", "events.jsonl") + (("origin.json",) if origin else ())
        missing = [n for n in need if not (d / n).is_file()]
        if len(missing) == len(need):
            return _not_run_dir(d, origin)
        if missing:
            raise ValueError(f"缺 {'、'.join(missing)}")
        if not (d / "events.jsonl").stat().st_size:
            raise ValueError("events.jsonl 为空")
        _, _, errors = read_loop(d / "loop.json")
        if errors:
            raise ValueError(f"loop.json 损坏：{errors[0]['message']}")
        meta = None
        if (d / "origin.json").exists():
            meta = json.loads((d / "origin.json").read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or any(not isinstance(meta.get(k), str) or not meta[k].strip()
                                                 for k in ("loop_path", "repo")):
                raise ValueError("origin.json 缺有效的 loop_path/repo")
        if workspace_required:
            problem = _workspace_problem(d, meta)
            if problem is not None:
                return problem
        if error is None:
            return None
    except (OSError, ValueError) as exc:
        error = exc
    return _bad_dir("RUN_DIR_CORRUPT", d, f"运行目录 {d} 的元数据或日志损坏：{error}", fresh,
                    "保留损坏目录供检查；用原始 loop 与仓库替换命令路径，在新运行目录重新 run")

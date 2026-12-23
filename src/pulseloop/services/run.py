"""运行编排：事件先落盘再交 hooks；取消保持可恢复，业务故障记账收尾。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
from shlex import quote
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple

from pulseloop.kernel import boundary, driver, graph, scheduler, template, types
from pulseloop.kernel import events as E
from pulseloop.kernel.events import HUMAN_ACTION_LABEL, digest
from pulseloop.kernel.state import EMPTY, RESOLUTIONS, State, thaw
from pulseloop.kernel.store import Store, StoreError
from pulseloop.runtime import supervisor, workspace
from pulseloop.runtime.backends import cloud_git
from pulseloop.runtime.nodes import base as nodes
from pulseloop.runtime.nodes import program
from pulseloop.runtime.supervisor import baseline_env

from . import executor_run
from .detach import claim_run_root
from .rounds import Rounds, Unrecoverable
from .common import (Outcome, _bad_dir, call_hook, definition_identity, design_warning, final_outcome, make_clock, read_loop,
                     resolve_vars, run_dir_problem)


ORIGIN = "origin.json"          # services 自己的运行目录元数据：loop 文件位置与仓库
WS_KINDS = scheduler.WRITERS + scheduler.READERS
REVERT_INVENTORY_VERSION = 1
BOUNDARY_OPTIONS = [{"key": "a", "label": HUMAN_ACTION_LABEL["allow"], "action": "allow"},
                    {"key": "r", "label": HUMAN_ACTION_LABEL["revert_files"], "action": "revert_files"},
                    {"key": "x", "label": HUMAN_ACTION_LABEL["reject_round"], "action": "reject_round"},
                    {"key": "s", "label": "停止运行", "action": "stop"}]
BLOCKED_OPTIONS = [{"key": "c", "label": "确认后重跑", "action": "continue"}, {"key": "s", "label": "停止", "action": "stop"}]
INFRA_ERRORS = scheduler.INFRA_ERROR_KINDS
RETRY_HISTORY = 20          # 重试 note 最多列同一个重试目标的多少次否决（含最近一次）
RETRY_REASON_CHARS = 500    # 更早的一条否决与人工留言折成单行后的上限，超出截断并注明
RETRY_NOTE_CHARS = 4000     # "标题行 + 更早条目"的上限，超出从最早的否决丢起；最近一次的全文块不计入、不丢
RETRY_LATEST_CHARS = 20000  # 最近一次否决的全文块上限，超出截断并注明全文长度（2026-11-26 retry-continue）
HUMAN_PREFIX = "人工留言："
CONTINUE_FALLBACK = "{node} 第 {attempt} 次尝试没有续接会话，开新会话并带上完整否决记录：{why}"
FAILURE_ANSWERS = ("reject", "note")   # 针对失败的人工回答：只有它们的留言进重试 note（批准、放行的不进）
VERDICT_WORD = {"judge": "判 block", "check": "判 fail", "gate": "判 fail"}   # 其余种类（自定义 retry.when）写"未通过"
READER_ROLLBACK_ROUNDS = 4   # 读树节点改动的回滚最多几轮（每轮可能因 .gitignore 被撤销而冒出新文件）
INFRA_NOTE = "上一次因后端/输出问题失败"   # 这段只进 retry_scheduled.note 给人看，不交给重跑的 agent
# interrupted 的人话：本进程被取消时当场写（asyncio 分不出是哪个信号，Ctrl-C 最常见），进程没了时由 resume 补写
INTERRUPTED_CANCELLED = "该尝试被中断（运行被取消，如 Ctrl-C/SIGINT）"
INTERRUPTED_EXITED = "该尝试被中断（运行进程在它结束前退出，如 SIGKILL 或崩溃；resume 时补记）"
INTERRUPTED_REVERTED = "该尝试被中断，工作树已回滚到它开始前，越界改动随之撤回"   # 裁定 16：中断尝试名下越界的结案理由
NOTIFY_REDELIVERY = "上次投递状态未知，本次可能重复"   # 重跑上一尝试被中断的 notify 时的告警（裁定 9，通知至少一次）
STATUS_LABEL = {"A": "新增", "D": "删除", "M": "修改", "T": "修改"}
DEFAULT_CONTINUE_MAX_STREAK = 2  # 同一会话默认最多连续续接 2 次（第 4 轮起自动保留代码/远端分支并切干净新会话，防上下文滚雪球）
_CLOUD_BACKENDS = frozenset({"agy-cloud", "codex-cloud", "claude-cloud"})


def _node_backends(params: Mapping) -> list[str]:
    if "executors" in params:
        return [str(e.get("backend", "")) for e in params["executors"] if isinstance(e, Mapping)]
    if "backend" in params:
        return [str(params["backend"])]
    return []


def _has_local_iteration_program(it: Mapping) -> bool:
    if it.get("decide"):
        return True
    acc = it.get("accept")
    rules = list(acc) if isinstance(acc, list) else ([acc] if acc is not None else [])
    rules.extend(it.get("exit") or ())
    rules.extend(it.get("pause") or ())
    restart = it.get("restart") or EMPTY
    if isinstance(restart, Mapping):
        rules.extend(restart.get("when") or ())
        rfrom = restart.get("from")
        if isinstance(rfrom, Mapping) and "program" in rfrom:
            return True
    return any(isinstance(r, Mapping) and "program" in r for r in rules)


def _is_pure_cloud_loop(loop: Mapping) -> bool:
    """判定是否为纯云端 loop：所有写代码/审计节点均在云端、无本机 check/program/API-diff/publish/本地 iteration 程序/多轮迭代。"""
    if loop.get("publish"):
        return False
    it = loop.get("iteration") or EMPTY
    if isinstance(it, Mapping):
        if (it.get("max_rounds") or 1) > 1 or _has_local_iteration_program(it):
            return False
    has_cloud_agent = False
    for nd in (loop.get("nodes") or EMPTY).values():
        kind = nd.get("kind")
        params = nd.get("params") or EMPTY
        if kind in ("check", "program"):
            return False
        if kind == "agent":
            bs = _node_backends(params)
            if not bs or any(b not in _CLOUD_BACKENDS for b in bs):
                return False
            has_cloud_agent = True
        elif kind == "judge":
            bs = _node_backends(params)
            if not bs or any(b not in _CLOUD_BACKENDS for b in bs):
                return False
    return has_cloud_agent


def _safe_branch_part(raw: Any, fallback: str) -> str:
    part = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw or "")).strip("-.")
    while ".." in part:
        part = part.replace("..", "-")
    part = part.strip("-.")
    return part or fallback


def _path_ancestors(path: str) -> tuple[str, ...]:
    parts = path.split("/")
    return tuple("/".join(parts[:i]) for i in range(1, len(parts)))


def _recorded_pid(node_dir: Path) -> Any:
    record = node_dir / "process.json"
    if not record.exists():
        return "未知（没有 process.json）"
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "pid" in data:
            return data["pid"]
    except (OSError, ValueError):
        pass
    return "未知（process.json 损坏）"


def _parse_bool_flag(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on", "relay", "remote"):
        return True
    if low in ("0", "false", "no", "off", "bridge", "local"):
        return False
    return None
WRITERS_SERIAL = "当前版本写者串行：max_parallel_writers 大于 1 按 1 处理（共享一个工作树时分不清并行写者各自改了什么）"
@dataclass
class RunOptions:
    repo: str | Path | None = None        # git 仓库；默认 loop 文件所在目录
    run_root: str | Path | None = None    # Store 的 root（不预加 runs），布局 <root>/runs/<loop>/<run_id>；默认 <repo>/.pulseloop
    run_id: str | None = None
    vars: Mapping = field(default_factory=dict)
    base_commit: str | None = None        # 基线；默认 repo 的 HEAD。有 publish 时它须在 publish.to 上，基线取 to 的 tip
    max_parallel: int = 4                 # model check judge gate notify 的并发
    max_parallel_writers: int = 1         # agent program loop 共用一个 worktree：写者串行（§17 2026-10-29），>1 按 1 处理并提醒
    env: Mapping | None = None            # 节点环境变量的来源（只放行声明的名字）；默认 os.environ
    cleanup: bool = False                 # 定局（run_finished）后删工作树与本 run 的 pl/ 分支；暂停、中断不删；日志不动
    executors_config: str | Path | Mapping | None = None   # loop 用了执行者池时的本机配置（路径或已读好的配置）；缺省 PULSELOOP_EXECUTORS / ~/.pulseloop/executors.json
    ledger: str | Path | list | None = None               # 额度账本（路径或内存条目列表，后者给 simulate 与测试）；缺省 PULSELOOP_LEDGER / ~/.pulseloop/quota/ledger.jsonl

class RetryPlan(NamedTuple):
    tree: str                       # 恢复点：被作废尝试里最早开始的碰树尝试的 tree_before
    paths: set | None               # None 整树恢复；否则只把这些路径恢复到 tree
    overlap: dict                   # 同一路径恢复点之后既被作废尝试又被不作废的写者改过：路径 → 那些写者；非空即不能安全撤回
    kept: tuple = ()                # 按路径回滚时结果保留的写者（恢复点之后串行跑完、不被这次重试作废）

def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]

def _clip(text: Any) -> str:
    """重试 note 里的一条理由：换行与连续空白合成一个空格（理由里的换行不能伪造出新条目），超过 RETRY_REASON_CHARS 截断。"""
    line = " ".join(str(text or "").split())
    return line if len(line) <= RETRY_REASON_CHARS else line[:RETRY_REASON_CHARS] + "…（已截断）"


def _quote(reasons: list) -> str | None:
    """最近一次否决的全文块（2026-11-26）：各条理由按原顺序、保留原有换行，条与条之间空一行；块内每行前加 "> "，
    空行写成 ">"。按 str.splitlines 切行（CRLF、单独的 CR、U+2028 等都算换行），所以块里每一行都以 ">" 开头，理由伪造不出
    引擎写的行。超过 RETRY_LATEST_CHARS 在上限处截断并追加一行说明全文长度。理由全是空白返回 None（调用方写"未给理由"）。"""
    lines: list[str] = []
    for r in (str(x) for x in reasons if x is not None and str(x).strip()):
        if lines:
            lines.append("")
        lines.extend(r.splitlines())
    if not lines:
        return None
    block = "\n".join(f"> {x}" if x else ">" for x in lines)
    if len(block) <= RETRY_LATEST_CHARS:
        return block
    return block[:RETRY_LATEST_CHARS].rstrip("\n") + f"\n> …（已截断，全文 {len(block)} 字符）"

async def run(loop_path: str | Path, options: RunOptions | None = None, *, clock: Callable | None = None,
              hooks: Any = None) -> Outcome:
    opts = options or RunOptions()
    loop, loop_dir, errors = read_loop(loop_path)
    if errors:
        return Outcome("invalid", errors=errors)
    values, errors = resolve_vars(loop, opts.vars)
    if errors:
        return Outcome("invalid", errors=errors)
    _, errors = executor_run.preflight(loop, opts.executors_config)   # 用了执行者池就必须有可用配置：开跑前报错，不写任何目录
    if errors:
        return Outcome("invalid", errors=errors)
    run_id = opts.run_id if opts.run_id is not None else new_run_id()
    if opts.repo is not None and not str(opts.repo).strip():
        return Outcome("invalid", errors=[{"code": "BAD_ARGS", "message": "repo 不可为空", "at": "", "fix": ""}])
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        return Outcome("invalid", errors=[{"code": "BAD_ARGS", "message": "run_id 只许字母数字、点、下划线、连字符且以字母数字开头",
                                           "at": "", "fix": ""}])
    repo = Path(opts.repo or loop_dir).resolve()
    run_root = Path(opts.run_root or repo / ".pulseloop").resolve()
    d = run_root / "runs" / loop["name"] / run_id
    log = d / "events.jsonl"
    if log.exists() and log.stat().st_size:
        return _bad_dir("RUN_DIR_EXISTS", d, f"运行目录 {d} 已有日志", f"resume {quote(str(d))}",
                        "接着跑用 resume；重新跑换一个 --run-id")
    if (d / "loop.json").is_file():
        try:
            previous_loop = json.loads((d / "loop.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            return run_dir_problem(d, e, origin=False)
        if previous_loop != loop:
            return _bad_dir("RUN_DIR_EXISTS", d, f"运行目录 {d} 已存在且 loop 定义不同", "", "换一个 --run-id")
    origin = {"loop_path": str(Path(loop_path).resolve()), "repo": str(repo)}
    ws = d / "workspace"
    initial_branch = f"pl/{loop['name']}/{run_id}"
    if ws.exists() and (not ws.is_dir() or any(ws.iterdir())):
        owned = False
        if (d / ORIGIN).is_file():
            try:
                owned = json.loads((d / ORIGIN).read_text()) == origin
            except (OSError, ValueError):
                pass
        if not owned:
            owned = await workspace.worktree_for_branch(repo, initial_branch) == str(ws)
        if not owned or ws.is_symlink():
            return _bad_dir("RUN_DIR_FOREIGN", d, f"无法验证工作区 {ws} 属于本 run", "",
                            "保留目录，核对归属或换一个 --run-id")
    try:
        base = await workspace.git(repo, "rev-parse", "--verify", f"{opts.base_commit or 'HEAD'}^{{commit}}")
    except (workspace.RuntimeFailure, OSError) as e:
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": f"仓库 {repo} 不可用（不是 git 仓库或没有提交）：{e}",
                                           "at": "", "fix": "--repo 指向一个有提交的 git 仓库"}])
    if await workspace.has_submodules(repo, base):
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": "本版不支持子模块（.gitmodules / 160000 条目）",
            "at": "", "fix": "请使用不含 .gitmodules 与 gitlink 的普通仓库；本版不运行子模块"}])
    if loop.get("publish"):
        base, problem = await _publish_base(repo, loop["publish"]["to"], base, loop_path)
        if problem is not None:
            return problem
    try:
        await workspace.git(repo, "var", "GIT_AUTHOR_IDENT")
        await workspace.git(repo, "var", "GIT_COMMITTER_IDENT")
    except workspace.RuntimeFailure:
        return Outcome("invalid", errors=[{"code": "BAD_REPO", "message": "Git 作者或提交者身份不可用",
            "at": "", "fix": f"git -C {quote(str(repo))} config user.name 'Your Name' && "
                             f"git -C {quote(str(repo))} config user.email 'you@example.com'"}])
    with ExitStack() as root_claim:
        try:
            root_claim.enter_context(claim_run_root(run_root))
        except (FileExistsError, NotADirectoryError):
            return Outcome("invalid", errors=[{"code": "RUN_ROOT_NOT_DIR", "message": f"run-root {run_root} 已存在且不是目录",
                                               "at": "", "fix": "--run-root 换一个目录"}])
        except PermissionError:
            return Outcome("invalid", errors=[{"code": "RUN_ROOT_UNWRITABLE", "message": f"run-root {run_root} 不可写",
                                               "at": "", "fix": "--run-root 换一个有写权限的目录"}])
        except OSError as e:
            return Outcome("invalid", errors=[{"code": "RUN_ROOT_UNUSABLE", "message": f"run-root {run_root} 不可用：{e}",
                                               "at": "", "fix": "--run-root 换一个可用目录"}])
        ignore = run_root / ".gitignore"
        try:
            if not ignore.exists():  # 运行目录放在仓库里时别让它弄脏工作树（publish 要求目标工作树干净）
                ignore.write_text("*\n", encoding="utf-8")
            store = Store.create(run_root, loop, run_id)
        except (PermissionError, FileExistsError, NotADirectoryError) as e:
            return Outcome("invalid", errors=[{"code": "RUN_ROOT_UNWRITABLE", "message": f"run-root {run_root} 不可写：{e}",
                                               "at": "", "fix": "--run-root 换一个有写权限的目录"}])
        except OSError as e:
            return Outcome("invalid", errors=[{"code": "RUN_ROOT_UNUSABLE", "message": f"run-root {run_root} 不可用：{e}",
                                               "at": "", "fix": "--run-root 换一个可用目录"}])
        except (StoreError, ValueError) as e:
            d = run_root / "runs" / loop["name"] / run_id
            if "定义不同" in str(e):
                return _bad_dir("RUN_DIR_EXISTS", d, f"运行目录 {d} 已存在且 loop 定义不同", "", "换一个 --run-id")
            return run_dir_problem(d, e, origin=False)
    try:
        if store.state.last_seq:
            return _bad_dir("RUN_DIR_EXISTS", store.dir, f"运行目录 {store.dir} 已有日志", f"resume {quote(str(store.dir))}",
                            "接着跑用 resume；重新跑换一个 --run-id")
        (store.dir / ORIGIN).write_text(json.dumps(origin,
                                                   ensure_ascii=False, indent=2), encoding="utf-8")
        ws = store.dir / "workspace"
        # 保留同一工作树已注册的检出关系，开轮才能证明这根引用来自本次初始化。
        registered = ws.exists() and await workspace.worktree_for_branch(repo, initial_branch) == str(ws)
        if not registered:
            if ws.exists():  # 上次崩在初始化中途的同名残留：先清理再物化
                await workspace.git(repo, "worktree", "prune")
                try:
                    await workspace.git(repo, "worktree", "remove", "--force", str(ws))
                except workspace.RuntimeFailure:
                    pass
                shutil.rmtree(ws, ignore_errors=True)
            # 只为新建的 detached 工作树初始化 HEAD reflog，以便识别节点本地提交。
            # 命令级配置不改仓库设置或已存在的分支 reflog。
            await workspace.git(repo, "-c", "core.logAllRefUpdates=true", "worktree", "add", "--detach", str(ws), base)
        runner = Runner(store, opts, clock=clock, hooks=hooks)
        await runner.emit(E.run_started(run_id=runner.run_id, ts=runner.clock(), loop_name=loop["name"],
                                        loop_digest=digest(loop), vars=values, workspace=str(ws), baseline_commit=base))
        out = await runner.drive()
        out.warning = "；".join(w for w in (out.warning, design_warning(loop_path, loop)) if w) or None
        return out
    finally:
        store.close()

async def _publish_base(repo: Path, to: str, head: str, loop_path) -> tuple[str, Outcome | None]:
    """有 publish 时基线是 publish.to 的 tip：目标分支必须存在、检出它的工作树必须干净；
    当前检出带着 to 上没有的提交就拒跑，免得发布时把未接纳的提交一起快进上去。"""
    def bad(code, message, fix, hint):
        return head, Outcome("invalid", errors=[{"code": code, "message": message, "at": "", "fix": fix, "hint": hint}])
    retarget = f"publish --to 分支 --loop {quote(str(loop_path))}"
    try:
        tip = await workspace.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{to}^{{commit}}")
    except workspace.RuntimeFailure:
        return bad("BAD_BRANCH", f"发布目标分支 {to} 不存在", retarget, "把 publish.to 改成仓库里已有的分支（如 master）")
    if tip == head:
        # 同一个提交的树已经验证。磁盘上的 .gitmodules 仍要重新看，尤其是被忽略的文件。
        submodules = False
        if await workspace.git(repo, "rev-parse", "--is-bare-repository") == "false":
            manifest = Path(await workspace.git(repo, "rev-parse", "--show-toplevel")) / ".gitmodules"
            submodules = manifest.exists() or manifest.is_symlink()
    else:
        submodules = await workspace.has_submodules(repo, tip)
    if submodules:
        return bad("BAD_REPO", "本版不支持子模块（.gitmodules / 160000 条目）",
                   "请使用不含 .gitmodules 与 gitlink 的普通仓库；本版不运行子模块", "")
    if head != tip:
        try:
            await workspace.git(repo, "merge-base", "--is-ancestor", head, tip)
        except workspace.RuntimeFailure:
            current = await workspace.git(repo, "branch", "--show-current")
            return bad("BAD_BRANCH", f"当前检出 {current or head[:7]} 带有 {to} 上没有的提交；从它起跑会把这些提交一起发布到 {to}",
                       f"git -C {quote(str(repo))} switch {quote(to)}", f"或者用 {retarget} 把发布目标改成当前分支")
    checked = await workspace.worktree_for_branch(repo, to)
    if checked is not None:
        # 口径同发布时的预检（workspace.publish）：未跟踪的 Python 缓存不算脏，已跟踪文件的修改（含已提交的 .pyc）照旧算
        dirty = await workspace.dirty_paths(checked)
        if dirty:
            files = "、".join(dirty[:5])
            return bad("PUBLISH_TARGET_DIRTY", f"发布目标 {to} 检出在 {checked}，工作树有未提交改动：{files}",
                       f"git -C {quote(checked)} status", "先提交或 stash 这些改动再跑；发布时目标工作树必须干净")
    return tip, None

class Runner(Rounds):
    """一个运行目录上的编排器。run 和 resume 共用；store 的锁由调用方持有和释放。"""

    def __init__(self, store: Store, options: RunOptions | None = None, *, clock=None, hooks=None):
        opts = options or RunOptions()
        self.store, self.hooks, self.clock = store, hooks, make_clock(clock)
        self.loop = store.loop()
        origin = json.loads((store.dir / ORIGIN).read_text(encoding="utf-8"))
        self.loop_dir = Path(origin["loop_path"]).parent
        self.repo = Path(origin["repo"])
        self.ws = store.dir / "workspace"
        self.max_parallel, self.max_writers = opts.max_parallel, opts.max_parallel_writers
        self.cleanup_after = opts.cleanup
        self.env_source = dict(os.environ if opts.env is None else opts.env)
        self.executor_source = (opts.executors_config, opts.ledger)
        self._picker: executor_run.Picker | None = None
        self._picked: dict[tuple, tuple] = {}     # (分支, 轮, 节点, 尝试) → (执行者, 额度源)：本进程选过的
        self._notes: dict[tuple, list] = {}       # 同上 → 选择时的 warning，node_started 之后作为 note 发出
        self._warned: set[str] = set()            # 已经作为 note 说过的选择提醒（账本读不了、记账对某单位不适用……）
        self._asserted: set[tuple] = set()        # 已把 exhausted 写进账本的失败尝试（崩溃恢复时才需要补记）
        self._head: Mapping | None = None            # 日志第一条 run_started：消费身份 charge_id 的运行部分
        self.bnd = self.loop.get("boundary") or {}
        self.tasks: dict[asyncio.Task, tuple] = {}
        self.decision: driver.Decision | None = None

    @property
    def state(self) -> State:
        return self.store.state

    @property
    def run_id(self) -> str:
        return self.store.dir.name

    @property
    def picker(self) -> executor_run.Picker:
        """带 executors 的节点要用时才建：配置按启动前检查同一口径读，读不了按不可恢复收尾。"""
        if self._picker is None:
            config, errors = executor_run.preflight(self.loop, self.executor_source[0])
            if errors:
                raise Unrecoverable(errors[0]["message"])
            ledger = self.executor_source[1]
            self._picker = executor_run.Picker(config, ledger=executor_run.cfg.ledger_path() if ledger is None else ledger,
                                               clock=self.clock, probe_backend=executor_run.load_backend)
        return self._picker

    async def emit(self, ev: Mapping) -> int:
        last = self.state.last_seq
        seq = self.store.append(ev)
        if seq > last:  # store 按 id 去重时返回旧 seq：旧事件不再交给 hooks
            await call_hook(self.hooks, "on_event", {**ev, "seq": seq}, self.state)
        return seq

    def c(self, branch: str, round: int | None = None) -> dict:
        return {"run_id": self.run_id, "ts": self.clock(), "branch": branch,
                "round": round if round is not None else scheduler.active_round(self.state, branch)["round"]}

    def git_branch(self, branch: str) -> str:
        name = f"pl/{self.loop['name']}/{self.run_id}"
        return name if branch == "main" else f"{name}-{branch}"

    async def revert(self, paths: list[str], tree: str) -> list[str]:
        """只恢复该尝试越界的路径；自提交不改变回滚基线，复查后才允许裁决。"""
        await self._restore(tree, paths)
        if set(paths) & set(await workspace.changed_files(self.ws, tree)):
            raise Unrecoverable("越界路径回滚后仍与 node_started.tree_before 不符")
        return list(paths)

    async def _revert_reader(self, changed: list[str], tree: str) -> list[str]:
        """读树节点（check/judge）留下的改动按路径回滚到 tree_before，直到相对它没有任何残余：回滚 .gitignore
        会让原先被忽略的文件冒出来，它们也是这个读者留下的，照样回滚（只动这些路径，不 clean 被忽略文件）。
        读者串行（scheduler._admit），残余只可能是它自己的。READER_ROLLBACK_ROUNDS 轮仍不收敛 → Unrecoverable，
        调用方按越界交裁决，不把残余刷新成合法候选。返回回滚过的全部路径。"""
        done: list[str] = []
        for _ in range(READER_ROLLBACK_ROUNDS):
            await self._restore(tree, changed)
            done += [p for p in changed if p not in done]
            changed = await workspace.changed_files(self.ws, tree)
            if not changed:
                return done
        raise Unrecoverable(f"读树节点的改动回滚 {READER_ROLLBACK_ROUNDS} 轮后仍有残余：{'、'.join(changed[:5])}")

    def _scope(self, node: str, params: Mapping | None = None) -> list | None:
        """跑后越界的写范围：agent 用 write_paths；program/loop 用 boundary.write_paths；check/judge 不许写。"""
        kind = self.loop["nodes"][node]["kind"]
        if kind == "agent":
            return (params if params is not None else self.loop["nodes"][node].get("params") or {}).get("write_paths")
        return [] if kind in ("check", "judge") else None

    async def _surfaced(self, node: str, tree: str, known, params: Mapping | None = None) -> list[dict]:
        """回滚后重新核对该尝试相对 tree_before 的全部改动：回滚 .gitignore 会让原先被忽略的文件冒出来，
        它们没进过越界核对。已在越界记录里的路径（含人放行的）不重报。"""
        if node not in self.loop["nodes"]:
            return []
        fresh = [p for p in await workspace.changed_files(self.ws, tree) if p not in known]
        return boundary.check_paths(self.bnd, fresh, self._scope(node, params))

    def _known_paths(self, v) -> set:
        """同一尝试的所有越界记录里已报过的路径。"""
        return {x.get("path") for r in self.state.violations if (r["branch"], r["round"], r["node"], r["attempt"]) ==
                (v["branch"], v["round"], v["node"], v["attempt"]) for x in r["violations"]}

    async def _recheck(self, branch: str, v) -> None:
        """越界回滚之后：新冒出的越界路径另记一条 boundary_violation，主循环会再裁决或再暂停。"""
        tree = self._violation_tree(v)
        extra = await self._surfaced(v["node"], tree, self._known_paths(v))
        if extra:
            try:
                await self.revert(boundary.reverted_paths(extra), tree)
            except (Unrecoverable, workspace.RuntimeFailure, OSError):
                extra = [{**x, "action": "flagged"} for x in extra]
            await self.emit(E.boundary_violation(**self.c(branch, v["round"]), node=v["node"], attempt=v["attempt"],
                                                 diff_digest=digest([v["seq"], extra]), violations=extra))

    def _violation_tree(self, violation):
        return next(e["payload"]["tree_before"] for e in reversed(self.store.read_history())
                    if e["type"] == "node_started" and e["node"] == violation["node"]
                    and e["attempt"] == violation["attempt"] and e["branch"] == violation["branch"]
                    and e["round"] == violation["round"])

    async def drive(self) -> Outcome:
        try:
            out = await self._drive()
        except asyncio.CancelledError:
            cleanup_task = asyncio.create_task(self._cancel_and_interrupt())
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    if cleanup_task.done() and cleanup_task.cancelled():
                        break
                except Exception:
                    break
            if not cleanup_task.cancelled():
                try:
                    cleanup_task.result()
                except Exception:
                    pass
            raise
        except Unrecoverable as e:
            await self._cancel_tasks()
            await self._finish_run("unrecoverable", status="failure", reason=str(e))
            out = final_outcome(self.state, self.store.dir)
        except Exception as e:
            # 未预期的内部异常：先落 run_finished(unrecoverable)，再走与其它定局相同的出口 conclude（账本补写、开了 cleanup
            # 就清工作树与本 run 的 pl/ 分支），最后原样抛出原异常。收尾自己出错只吞掉，不盖住原异常（R40）。
            await self._cancel_tasks()
            try:
                if self.state.status != "finished" and not self.store.broken:
                    await self._finish_run("unrecoverable", status="failure", reason=f"{type(e).__name__}: {e}")
            except Exception:
                pass
            try:
                await self.conclude(final_outcome(self.state, self.store.dir))
            except Exception:
                pass
            raise
        return await self.conclude(out)

    async def conclude(self, out: Outcome) -> Outcome:
        """终态出口，run/resume 的每条定局路径共用（drive 收尾、resume 里人选 stop、恢复时漂移拒收、补清旧运行）：
        定局且开了 cleanup 就清工作树与本 run 的 pl/ 分支（rounds.cleanup，幂等；有未发布提交的分支保留并提醒）。
        暂停也补写待记账条目，但不清工作树；中断（可恢复）不清；日志、loop.json、origin.json 永不动。"""
        if self._picker is not None:   # 停下前再补写一次没写进账本的记账（瞬时写失败就此补上；仍失败留给下个运行器 reconcile）
            await self._picker.flush()
        if self.cleanup_after and self.state.status == "finished":
            out.warning = "；".join(w for w in (out.warning, await self.cleanup()) if w) or None
        if self.max_writers > 1 and WRITERS_SERIAL not in (out.warning or ""):
            out.warning = "；".join(w for w in (out.warning, WRITERS_SERIAL) if w)
        return out

    async def _cancel_and_interrupt(self) -> None:
        await self._cancel_tasks()
        await self.interrupt_orphans(INTERRUPTED_CANCELLED)

    async def _cancel_tasks(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def _drive(self) -> Outcome:
        while True:
            s = self.state
            if s.status == "finished" or (s.pause is not None and not self.tasks):
                out = final_outcome(s, self.store.dir)
                if out.status == "paused":
                    await call_hook(self.hooks, "on_pause", out.pause)
                return out
            if not s.rounds:  # 刚开始，或崩在 run_started 与第一轮之间
                await self._start_round("main", 1, s.run["baseline_commit"], None)
                continue
            branch = next((r["branch"] for r in reversed(s.rounds) if not r["finished"]), None)
            if branch is None:
                await self._between_rounds()
                continue
            if s.open_violations(branch):  # 有待裁决的越界：先停下派活，等在跑的结束再裁决或暂停
                await (self._wait_one() if self.tasks else self._settle(branch))
                continue
            if self._rejected(branch) and not self.tasks:
                await self._finish_round(branch, "failure")
                continue
            p = scheduler.plan(self.loop, s, self.max_parallel, branch=branch, max_parallel_writers=self.max_writers)
            for sk in p.skip:
                ns = s.node(sk.node, branch) or EMPTY
                await self.emit(E.node_skipped(**self.c(branch), node=sk.node, attempt=max(1, ns.get("attempts", 0))))
            if not self.tasks and (p.pause or p.round_outcome is not None or (not p.retry and all(
                    (self.state.node(n, branch) or EMPTY).get("status") in ("finished", "failed", "skipped")
                    for n, nd in self.loop["nodes"].items() if nd["kind"] in WS_KINDS))):
                await self._candidate(branch)
            if p.retry:
                if self.tasks and any(not self._is_continue(r) and self._retry_plan(branch, r.target) is not None
                                      for r in p.retry):
                    await self._wait_one()   # 重跑前要恢复工作树：先等在跑的（非后代）都停下，不在别人脚下换树
                    continue
                for r in p.retry:
                    if r.switch:   # 额度用完后换执行者原地重跑；选不出候选就轮级暂停，不发 retry_scheduled
                        if await self._switch(branch, r):
                            break
                        continue
                    attempt = self.state.node(r.target, branch)["attempts"]
                    note = (E.infra_retry_note(r.trigger, self.loop["nodes"][r.trigger].get("infra_retries", 1) - r.remaining)
                            if r.infrastructure else self._retry_note(branch, r.trigger, r.target, attempt))
                    # 接着改（retry.mode=continue）不撤回工作区：被否的改动留着，后面的 check/judge 照常重判累计后的树
                    cont = self._is_continue(r)
                    restored = {} if cont else await self._retry_restore(branch, r.target)
                    await self.emit(E.retry_scheduled(**self.c(branch), node=r.target, trigger=r.trigger,
                                                      attempt=attempt, remaining=r.remaining, note=note,
                                                      mode="continue" if cont else None, **restored))
            elif p.pause is not None:
                if self.tasks:
                    await self._wait_one()
                else:
                    await self.emit(driver.pause_event(self._annotate(p.pause, branch), run_id=self.run_id, ts=self.clock(),
                                                       round=self.c(branch)["round"], after_seq=self.state.last_seq))
            elif p.round_outcome is not None and not self.tasks:
                await self._finish_round(branch, p.round_outcome)
            elif p.ready:
                for rd in p.ready:
                    await self._dispatch(branch, rd)
                    if self.state.pause is not None or self.state.status == "finished":
                        break
            elif self.tasks:
                await self._wait_one()
            elif not p.skip:
                raise RuntimeError(f"调度卡住：支线 {branch} 没有可做的事也没有在跑的节点")

    def _annotate(self, req: scheduler.PauseRequest, branch: str) -> scheduler.PauseRequest:
        """human gate 卡片附一行：本轮哪些节点失败后是经人工 gate 放行的。gate 的 prompt 是 loop 数据，
        写着"已通过检查"也可能走的是放行路径，卡片不能替它作保。"""
        if req.node not in self.loop["nodes"] or self.loop["nodes"][req.node]["kind"] != "gate":
            return req
        outs, ns = scheduler.current_outputs(self.loop, self.state, branch), self.state.nodes.get(branch, EMPTY)
        passed = [n for n, nd in self.loop["nodes"].items() if n != req.node and nd["kind"] == "gate"
                  and (outs.get(n) or EMPTY).get("verdict") == "pass" and (outs.get(n) or EMPTY).get("by") == "human"]
        into = {g: [e for e in self.loop["edges"] if e["to"] == g] for g in passed}
        # check/judge 判 fail 时节点状态是 finished（失败在输出里）：gate 只有这一条 on_failure 入边、又跑了，来源就是失败的
        failed = list(dict.fromkeys(e["from"] for g in passed for e in into[g]
                                    if (ns.get(e["from"]) or EMPTY).get("status") == "failed"
                                    or (len(into[g]) == 1 and (e.get("when") or EMPTY).get("on_failure"))))
        return replace(req, prompt=f"{req.prompt}\n注意：{'、'.join(failed)} 是人工放行的") if failed else req

    def _rejected(self, branch: str) -> bool:
        """人对本轮的越界选了整轮不收：本轮以 failure 结束。"""
        rec = scheduler.active_round(self.state, branch)
        return any(v["branch"] == branch and v["round"] == rec["round"] and v["resolution"] == "reject_round"
                   for v in self.state.violations)

    def _retry_note(self, branch: str, trigger: str, target: str, attempt: int) -> str:
        """业务重试的 note，给人看，redo 与接着改的回退时也交给重跑的 agent（§17，2026-11-01；格式 2026-11-26 改）：
        "人工留言：…"（本轮最近一次重试之后、针对失败的最新一条留言，见 FAILURE_ANSWERS，单行）在前；再一行
        "<target> 在本运行里已被否决 N 次（更早 K 条略），理由按时间："，之后按时间列本运行里以 target 为重试目标的
        全部业务否决，不论从哪条边来（a 是被否的 target 尝试号）。更早的每条是单行"第 r 轮第 a 次尝试，<触发节点> 判 block：理由"，
        折成单行、超过 RETRY_REASON_CHARS 截断；最近一次是"第 r 轮第 a 次尝试，<触发节点> 判 block："接全文块（_quote），
        理由为空仍写单行"…：未给理由"。最多 RETRY_HISTORY 条；"标题行 + 更早条目"超过 RETRY_NOTE_CHARS 从最早的丢，
        丢掉的都计入"更早 K 条略"，最近一次不计入也不丢。凡不以 ">" 开头的行都是引擎写的。
        基础设施故障、换执行者、被中断的尝试不算。触发节点本次是基础设施故障时只给故障说明。"""
        cursor = max((ns.get("retry_seq") or 0 for ns in self.state.nodes.get(branch, EMPTY).values()), default=0)
        rnd = scheduler.active_round(self.state, branch)["round"]
        human = next((h["note"] for h in reversed(self.state.human) if h["seq"] > cursor and h["round"] == rnd
                      and h["branch"] == branch and h.get("note") and h["action"] in FAILURE_ANSWERS), "")
        head = f"{HUMAN_PREFIX}{_clip(human)}" if human else ""
        result = (self.state.node(trigger, branch) or EMPTY).get("last_result") or EMPTY
        error = result.get("error") or EMPTY
        if error.get("kind") in INFRA_ERRORS:  # 后端/输出故障不是产出的问题，不当成“请修改”的理由
            return "\n".join(x for x in [head, f"{INFRA_NOTE}（{trigger} {error['kind']}：{error.get('message', '')}）"] if x)
        earlier, last = [], {}
        for e in self.store.read_history():
            if e["type"] in ("node_finished", "node_failed"):
                last[(e["branch"], e["node"])] = e["payload"]["result"]
            elif (e["type"] == "retry_scheduled" and e["node"] == target and not e["payload"].get("switch")
                  and (prior := last.pop((e["branch"], e["payload"]["trigger"]), None)) is not None
                  and (prior.get("error") or EMPTY).get("kind") not in INFRA_ERRORS):
                earlier.append(self._rejection_entry(e["round"], e["attempt"], e["payload"]["trigger"], prior))
        latest = self._latest_entry(rnd, attempt, trigger, result)
        total = len(earlier) + 1
        kept = earlier[max(0, total - RETRY_HISTORY):]
        while True:
            dropped = total - 1 - len(kept)
            title = (f"{target} 在本运行里已被否决 {total} 次" + (f"（更早 {dropped} 条略）" if dropped else "")
                     + "，理由按时间：")
            if len("\n".join([title, *kept])) <= RETRY_NOTE_CHARS or not kept:
                return "\n".join(x for x in [head, title, *kept, latest] if x)
            kept = kept[1:]

    def _rejection_entry(self, rnd: int, attempt: int, trigger: str, result: Mapping) -> str:
        """更早的一次否决：单行。"""
        word = VERDICT_WORD.get(self.loop["nodes"][trigger]["kind"], "未通过")
        return f"第 {rnd} 轮第 {attempt} 次尝试，{trigger} {word}：{_clip(self._rejection(trigger, result)) or '未给理由'}"

    def _latest_entry(self, rnd: int, attempt: int, trigger: str, result: Mapping) -> str:
        """最近一次否决：首行 "第 r 轮第 a 次尝试，<trigger> 判 block："，下面接全文块；理由为空写单行"未给理由"。"""
        word = VERDICT_WORD.get(self.loop["nodes"][trigger]["kind"], "未通过")
        block = _quote(self._reasons(trigger, result))
        return f"第 {rnd} 轮第 {attempt} 次尝试，{trigger} {word}：" + (f"\n{block}" if block else "未给理由")

    def _continue_message(self, note: str, trigger: str, result: Mapping) -> str:
        """接着改发给续接会话的消息（不含 params.task 与更早的否决历史；"不要从头重做"那句由 runtime 的 agent 接上）：
        可选的人工留言行（取自这次 note 的首行：只有引擎会写出以"人工留言："开头、不以 ">" 开头的行）、
        "<trigger> 判 block，意见如下："、与 note 里同一个全文块（按日志里 trigger 那次的结果重算）。"""
        first = note.split("\n", 1)[0]
        head = first if first.startswith(HUMAN_PREFIX) else ""
        word = VERDICT_WORD.get(self.loop["nodes"][trigger]["kind"], "未通过")
        return "\n".join(x for x in [head, f"{trigger} {word}，意见如下：",
                                      _quote(self._reasons(trigger, result)) or "未给理由"] if x)

    def _reasons(self, trigger: str, result: Mapping) -> list:
        """一次业务否决的各条理由，按原顺序：judge 的 reasons、check 的 findings 消息、失败的 message；基础设施故障返回空。"""
        error = result.get("error") or EMPTY
        if error.get("kind") in INFRA_ERRORS:
            return []
        out, kind = result.get("output") or EMPTY, self.loop["nodes"][trigger]["kind"]
        reasons = out.get("reasons", []) if kind == "judge" else (
            [f["message"] for f in out.get("findings", [])] if kind == "check" else [])
        prefix = []
        if kind == "check" and isinstance(out.get("data"), Mapping):
            attr = out["data"].get("attribution")
            if isinstance(attr, Mapping) and attr.get("scope") == "out_of_scope":
                raw_out = attr.get("out_of_scope_files")
                raw_changed = attr.get("changed_files")
                out_list = [x for x in raw_out if isinstance(x, str) and x] if isinstance(raw_out, (list, tuple)) else []
                changed_list = [x for x in raw_changed if isinstance(x, str) and x] if isinstance(raw_changed, (list, tuple)) else []
                if out_list:
                    files = "、".join(out_list[:3])
                    changed = "、".join(changed_list[:3]) or "无"
                    prefix.append(
                        f"【跨模块失败归因】失败定位在改动范围外的文件：{files}（与本次改动 {changed} 无交集）；"
                        "请先核实是否由本模块间接引起，若属既有/其它模块失败请勿盲目反复改动本模块。"
                    )
        return [x for x in [*prefix, *reasons, error.get("message")] if x]

    def _rejection(self, trigger: str, result: Mapping) -> str:
        """一次业务否决的理由连成一条（更早条目用）。"""
        return "；".join(self._reasons(trigger, result))

    def _business_retry(self, branch: str, rnd: int, node: str) -> tuple[Mapping | None, bool]:
        """本轮管着 node 下一次尝试的业务 retry_scheduled，以及它之后 node 有没有以基础设施故障失败过。
        只有 node_finished 消费它；node_failed（被中断、基础设施故障、额度用完）不消费：原地重跑与换执行者是同一次业务尝试
        再来一遍，沿用它之前那条业务重试，之后的原地重跑或换执行者的 retry_scheduled 也不覆盖它，只有新的业务
        retry_scheduled 才替换。只读日志（resume 之后与不中断时判定相同）。"""
        found, infra, infra_since = None, False, False
        for e in self.store.read_history():
            kind = e["type"]
            if kind not in ("node_finished", "node_failed", "retry_scheduled"):
                continue
            if e["branch"] != branch or e["round"] != rnd or e.get("node") != node:
                continue
            if kind == "node_finished":
                found, infra, infra_since = None, False, False
            elif kind == "node_failed":
                infra = ((e["payload"]["result"].get("error") or EMPTY).get("kind")) in INFRA_ERRORS
                infra_since = infra_since or (infra and found is not None)
            elif not e["payload"].get("switch") and not (infra and e["payload"]["trigger"] == node):
                found, infra_since = e, False
        return found, infra_since

    def _is_continue(self, r: scheduler.Retry) -> bool:
        """这次重试是不是接着改：只有业务重试按触发节点那条重试边的 retry.mode；原地重跑与换执行者与 mode 无关。"""
        return (not r.infrastructure and not r.switch
                and (self.loop["nodes"][r.trigger].get("retry") or EMPTY).get("mode") == "continue")

    def _continue_max_streak(self) -> int | None:
        """同一会话允许连续 continue 续接的最大次数；超过后保留代码改动与远端分支、自动切干净新会话防上下文膨胀。"""
        raw = self.env_source.get("PULSELOOP_CONTINUE_MAX_STREAK")
        if raw is None or not str(raw).strip():
            return DEFAULT_CONTINUE_MAX_STREAK
        val = str(raw).strip().lower()
        if val in ("unlimited", "none", "off"):
            return None
        try:
            n = int(val)
        except ValueError:
            return DEFAULT_CONTINUE_MAX_STREAK
        return None if n < 0 else n

    def _continue_streak(self, events: list[Mapping], node: str) -> int:
        """从本轮事件日志纯函数推算 node 当前会话已连续 continue 续接的次数（崩溃 resume 后口径一致）。"""
        fell_back: set[int] = set()
        last_mode: str | None = None
        infra = False
        streak = 0
        for e in events:
            t = e["type"]
            if t == "node_progress" and e.get("node") == node:
                if "没有续接会话" in str((e.get("payload") or EMPTY).get("note", "")):
                    fell_back.add(e["attempt"])
            elif t == "node_failed" and e.get("node") == node:
                infra = ((e["payload"]["result"].get("error") or EMPTY).get("kind")) in INFRA_ERRORS
            elif t == "retry_scheduled" and e.get("node") == node and not e["payload"].get("switch"):
                trig = e["payload"].get("trigger")
                if infra and trig == node:
                    continue
                mode = e["payload"].get("mode")
                if mode is None and trig in self.loop["nodes"]:
                    mode = (self.loop["nodes"][trig].get("retry") or EMPTY).get("mode")
                last_mode = mode
            elif t == "node_finished" and e.get("node") == node:
                infra = False
                if e["attempt"] == 1 or last_mode != "continue" or e["attempt"] in fell_back:
                    streak = 0
                else:
                    streak += 1
        return streak

    def _continue_context(self, branch: str, rnd: int, node: str, attempt: int, params: Mapping) -> tuple[dict, str | None]:
        """agent 第 2 次起的重试上下文（只读日志）。返回 (交给 runtime 的字段, 没续接时的说明)。
        redo（默认）：{retry_note}，句式不变。接着改：续接目标本轮最近一次以 node_finished 结束的尝试的会话，
        只发 _continue_message；回退为新会话 + 全文的四种情形：本轮没有已结束且带 session_id 的尝试；这次的 backend
        与那次的 call.provider 不同；管着这次的接着改之后它以基础设施故障失败过；或同一会话已连续续接达到上限。"""
        found, infra_since = self._business_retry(branch, rnd, node)
        if found is None:
            return {}, None
        trigger = found["payload"]["trigger"]
        events = [e for e in self.store.read_history() if e["branch"] == branch and e["round"] == rnd]
        prior = next((e["payload"]["result"] for e in reversed(events) if e["seq"] < found["seq"]
                      and e["type"] in ("node_finished", "node_failed") and e["node"] == trigger), EMPTY)
        raw_note = found["payload"].get("note") or ""
        if ((prior.get("error") or EMPTY).get("kind") in INFRA_ERRORS
                or (not prior and raw_note.startswith(INFRA_NOTE))):
            first = raw_note.split("\n", 1)[0]
            note = first if first.startswith(HUMAN_PREFIX) else ""
        else:
            note = raw_note
        if not note:
            return {}, None
        if (self.loop["nodes"][trigger].get("retry") or EMPTY).get("mode") != "continue":
            return {"retry_note": note}, None
        done = next((e["payload"]["result"] for e in reversed(events)
                     if e["type"] == "node_finished" and e["node"] == node), None)
        session = ((done or EMPTY).get("output") or EMPTY).get("session_id")
        provider = ((done or EMPTY).get("call") or EMPTY).get("provider")
        backend = params.get("backend", "dsh")
        max_streak = self._continue_max_streak()
        streak = self._continue_streak(events, node) if max_streak is not None else 0
        if infra_since:
            why = "上一次接着改的尝试因后端/输出问题失败，原会话可能已失效"
        elif not isinstance(session, str) or not session:
            why = "本轮没有已结束且带 session_id 的尝试"
        elif provider != backend:
            why = f"这次的执行者是 {backend}，上次是 {provider}，会话不能跨后端续接"
        elif max_streak is not None and streak >= max_streak:
            why = f"同一会话已连续续接 {streak} 次，达到上限 {max_streak}，自动切干净新会话防上下文膨胀（代码改动与远端分支均保留）"
        else:
            return {"retry_note": self._continue_message(note, trigger, prior), "retry_mode": "continue",
                    "retry_session": session}, None
        return {"retry_note": note, "retry_mode": "continue"}, CONTINUE_FALLBACK.format(node=node, attempt=attempt, why=why)

    def _retry_plan(self, branch: str, node: str) -> RetryPlan | None:
        """重跑 node 前要撤回什么（§17，2026-10-20；2026-10-29 改为按被作废的尝试与实际恢复点算，不看 node 自己的种类）。
        这次重试作废 node 最近一次尝试，以及在它之后开始的所有后代尝试；恢复点是其中最早开始的碰树尝试的
        tree_before（node 自己碰树就是它自己的；node 是 gate/model/notify 时是它后面第一个碰树后代的）。
        恢复点之前结束的写入（含不被作废的支路）已经在这棵树里，整树恢复就保住它们，不能拿来挡撤回。
        只有恢复点之后结束、不被作废的写者（kept）会被整树恢复抹掉：这时按路径回滚——被作废尝试改过、kept 没碰的路径
        回到恢复点（paths）；同一路径两边都改过（交错覆盖，分不清哪个版本是认可的）记进 overlap，由调用方明确失败，
        不静默留下被否的版本。没有 kept → 整树（paths=None）。没有被作废的碰树尝试 → None（不动工作树）。
        写者串行（2026-10-29）之后 kept 只会是恢复点之后串行跑完的写者，各自的 changed_files 只含自己的改动，
        按路径撤回有精确依据；overlap 只剩"后跑的写者在被否内容上又改了同一个文件"这一种，仍按不可恢复收尾。"""
        rec = scheduler.active_round(self.state, branch)
        events = self._round_events(branch, rec["round"])
        start = next((e for e in reversed(events) if e["type"] == "node_started" and e["node"] == node), None)
        if start is None:
            return None
        def voids(n):
            return n == node or node in graph.ancestors(self.loop, n)
        first = next((e for e in events if e["seq"] >= start["seq"] and e["type"] == "node_started"
                      and e["payload"].get("tree_before") and voids(e["node"])), None)
        if first is None:
            return None
        later = [e for e in events if e["seq"] > first["seq"] and e["type"] in ("node_finished", "node_failed")
                 and self.loop["nodes"][e["node"]]["kind"] in scheduler.WRITERS]
        voided = [e for e in later if voids(e["node"])]
        kept = [e for e in later if e not in voided]
        tree = first["payload"]["tree_before"]
        if not kept:
            return RetryPlan(tree, None, {})
        def changed(e):
            return set((e["payload"]["result"].get("workspace") or EMPTY).get("changed_files") or ())
        undo = set().union(*map(changed, voided))
        keep = set().union(*map(changed, kept))
        kept_info = [(e["node"], kpaths, {a for kp in kpaths for a in _path_ancestors(kp)})
                     for e in kept for kpaths in (changed(e),)]
        overlap = {}
        for p in sorted(undo):
            p_anc = set(_path_ancestors(p))
            conflicting = sorted({n for n, kpaths, kanc in kept_info
                                  if p in kpaths or p in kanc or (p_anc & kpaths)})
            if conflicting:
                overlap[p] = conflicting
        return RetryPlan(tree, undo - keep, overlap, tuple(sorted({e["node"] for e in kept})))

    async def _retry_restore(self, branch: str, node: str) -> dict:
        """retry_scheduled 之前（业务 redo 回到祖先、基础设施原地、换执行者；接着改的业务重试不经过这里）按 _retry_plan
        恢复工作树（§17）：
        被否尝试和它后代写的文件不能留给重跑，更不能混进候选树被发布。整树恢复口径同中断回滚（不动被忽略文件，2026-10-29 B5）；
        缓存口径同候选提交（_restore 用 changed_files，未跟踪的 Python 缓存不算改动）。
        已有候选树时先刷新候选，再由调用方发 retry_scheduled；返回 retry_scheduled 的恢复字段：restored_tree 是恢复后的
        实际树（resume 认它）；按路径回滚时另带 restored_paths（撤回到恢复点的路径）与 kept_writers，because 据此不写
        "恢复到…开始前"。没有要撤回的碰树尝试时返回空。"""
        plan = self._retry_plan(branch, node)
        if plan is None:
            return {}
        if plan.overlap:   # 同一路径被否的尝试和不作废的支路在恢复点之后都改过：证明不了撤回是安全的，不发布、明确失败
            items = "、".join(f"{p}（{'、'.join(nodes)} 也改过）" for p, nodes in list(plan.overlap.items())[:5])
            raise Unrecoverable(f"重跑 {node} 前要撤回的文件在恢复点之后也被不作废的支路改过，分不清哪个版本是认可的：{items}；"
                                "不撤回也不发布，本次运行按不可恢复收尾")
        await self._restore(plan.tree, plan.paths)
        rec = scheduler.active_round(self.state, branch)
        restored = await workspace.tree_hash(self.ws)
        if rec["candidate_tree"] and restored != rec["candidate_tree"]:
            await self._candidate(branch, refresh=True)
        if plan.paths is None:
            return {"restored_tree": restored}
        # restored_paths 记计划里要撤回的路径（只由日志决定）：崩在恢复之后、resume 再走一遍时实际已无可撤，照样是这一份
        return {"restored_tree": restored, "restored_paths": plan.paths, "kept_writers": plan.kept}

    async def retry_window(self, branch: str) -> None:
        """resume 用：崩在重试恢复工作树之后、候选刷新落盘之前，工作树正是待重跑节点的恢复计划从候选树做出来的样子
        （整树：等于恢复点；按路径：相对候选只差计划里的路径，且这些路径都等于恢复点），不是外来漂移，补发候选；
        其余不动，交给候选核对 fail-closed。retry_scheduled 已落盘（带 restored_tree）的窗口由
        refresh_candidate_window 按日志认。"""
        rec = scheduler.active_round(self.state, branch)
        if rec is None or not rec["candidate_tree"]:
            return
        tree = await workspace.tree_hash(self.ws)
        if tree == rec["candidate_tree"]:
            return
        for r in scheduler.plan(self.loop, self.state, branch=branch).retry:
            if self._is_continue(r):   # 接着改不恢复工作树：这里的树变化不是它做的
                continue
            plan = self._retry_plan(branch, r.target)
            if plan is not None and not plan.overlap and await self._restored_by(plan, rec["candidate_tree"], tree):
                await self._candidate(branch, refresh=True)
                return

    def _revert_file_identity(self, name: str) -> str | None:
        """只读取工作树内的文件或链接本身；记录内容和类型的摘要。"""
        path = self._disk_path(name)
        if path is None:
            return None
        try:
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                return digest(["symlink", os.readlink(path)])
            if stat.S_ISREG(mode):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    opened = os.fstat(stream.fileno()).st_mode
                    if stat.S_ISREG(opened):
                        return digest([stat.S_IMODE(opened), hashlib.file_digest(stream, "sha256").hexdigest()])
        except OSError:
            pass
        return None

    @staticmethod
    def _revert_ignore_scope(paths: list[str] | set[str]) -> tuple[str, ...] | None:
        dirs = {os.path.dirname(p) for p in paths if os.path.basename(p) == ".gitignore"}
        if not dirs:
            return None
        return () if "" in dirs else tuple(f":(literal){p}" for p in sorted(dirs))

    async def _ignored_paths(self, scope: tuple[str, ...]) -> str:
        return await workspace.git(self.ws, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", *scope)

    async def _record_ignored_before_revert(self, ref: str, candidate: str, target: str, paths: list[str]) -> None:
        scope = self._revert_ignore_scope(paths)
        if scope is None or await self._local_ref(ref) is not None:
            return
        ignored = await self._ignored_paths(scope)
        # 候选中有、HEAD 中没有的路径可能随 .gitignore 恢复重新被忽略。
        visible = await workspace.git(self.ws, "diff", "--name-only", "--diff-filter=A", "--no-renames", "-z",
                                      "HEAD", candidate, "--", *scope)

        before: dict[str, dict[str, str]] = {}
        for kind, raw in (("ignored", ignored), ("visible", visible)):
            identities = {}
            for name in filter(None, raw.split("\0")):
                if workspace._cache_path(name):
                    continue
                identity = self._revert_file_identity(name)
                if identity is None:
                    return  # 清单无法核验，不写凭据。
                identities[digest(name)] = identity
            before[kind] = identities

        # 等两份清单均核验完才写入版本标识，包括空清单。凭据随工作树私有引用回收。
        data = json.dumps({"version": REVERT_INVENTORY_VERSION, "candidate": candidate, "target": target, **before})
        obj = await workspace.git(self.ws, "hash-object", "-w", "--stdin", stdin=data)
        await workspace.git(self.ws, "update-ref", ref, obj, "")

    async def _boundary_restored(self, v, paths: set[str], candidate: str, tree: str, pause_seq: int | None) -> bool:
        plan = RetryPlan(self._violation_tree(v), paths, {})
        scope = self._revert_ignore_scope(paths)
        if (scope is None or v.get("resolver") not in (None, "human")
                or v.get("resolution") not in (None, "revert_files")):
            return await self._restored_by(plan, candidate, tree)
        # 人工撤回 .gitignore 后，树差异无法证明原先隐藏的文件没有丢失。
        if pause_seq is None:
            return False
        ref = f"refs/worktree/pulseloop/revert/{pause_seq}"
        try:
            obj = await self._local_ref(ref)
            if obj is None:
                return False
            proof = json.loads(await workspace.git(self.ws, "cat-file", "blob", obj))
            version = proof["version"]
            if type(version) is not int or version != REVERT_INVENTORY_VERSION:
                return False
            if (proof["candidate"], proof["target"]) != (candidate, plan.tree):
                return False
            before = {"A": proof["ignored"], "D": proof["visible"]}
            if not all(isinstance(identities, dict) for identities in before.values()):
                return False
        except (ValueError, KeyError, TypeError, workspace.RuntimeFailure):
            return False
        delta = (await workspace.git(self.ws, "diff", "--name-status", "--no-renames", "-z",
                                     candidate, tree, "--")).rstrip("\0").split("\0")
        hidden = []
        unchecked = before["A"].keys() - {digest(name) for name in paths}
        for action, name in zip(delta[::2], delta[1::2]):
            if name in paths:
                continue
            key = digest(name)
            expected = before.get(action, {}).get(key)
            if expected is None or expected != self._revert_file_identity(name):
                return False
            if action == "A":
                unchecked.discard(key)
            else:
                hidden.append(name)
        if unchecked:
            # 原先忽略的文件如果本应显现却已缺失，两棵 Git 树里都没有它。
            try:
                still_ignored = await self._ignored_paths(scope)
            except workspace.RuntimeFailure:
                return False
            unchecked.difference_update(digest(name) for name in filter(None, still_ignored.split("\0")))
        if unchecked:
            # 忽略清单取自实际 index；暂存删除的文件仍可能存在于独立 index
            # 建出的候选树中。即使没有 A，也要按当前树的路径核验磁盘身份。
            visible = await workspace.git(self.ws, "ls-tree", "-r", "--name-only", "-z", tree, "--", *scope)
            for name in filter(None, visible.split("\0")):
                key = digest(name)
                if key in unchecked and before["A"][key] == self._revert_file_identity(name):
                    unchecked.remove(key)
            if unchecked:
                return False
        if hidden:
            try:
                ignored = await workspace.git(self.ws, "check-ignore", "--no-index", "-z", "--stdin",
                                              stdin="\0".join(hidden) + "\0")
            except workspace.RuntimeFailure:
                return False
            if ignored.split("\0")[:-1] != hidden:
                return False
        return not await workspace.git(self.ws, "diff", "--name-only", "--no-renames", "-z", plan.tree, tree, "--",
                                       *(f":(literal){p}" for p in sorted(paths)))

    async def revert_window(self, branch: str) -> None:
        """恢复已完成的越界撤回，覆盖裁决落盘前、落盘后至刷新候选的两个窗口。"""
        rec = scheduler.active_round(self.state, branch)
        if rec is None or not rec["candidate_tree"] or self._drift_recorded(branch, rec["round"]):
            return
        pause = self.state.pause
        if (pause and pause["branch"] == branch and pause["reason"] == "boundary_violation"
                and pause["answer"] == "revert_files" and not pause["resolved"]):
            v = next(x for x in self.state.violations if x["seq"] == pause["violation_seq"])
            paths = {x["path"] for x in v["violations"] if "path" in x}
            tree = await workspace.tree_hash(self.ws)
            if tree != rec["candidate_tree"] and await self._boundary_restored(
                    v, paths, rec["candidate_tree"], tree, pause["seq"]):
                await self.resolve_boundary(already_restored=True)
            return

        events = self._round_events(branch, rec["round"])
        resolved = next((e for e in reversed(events) if e["type"] == "boundary_resolved"), None)
        if resolved is None or not resolved["payload"].get("reverted"):
            return
        if any(e["type"] == "round_candidate" and e["seq"] > resolved["seq"] for e in events):
            return
        tree = await workspace.tree_hash(self.ws)
        if tree == rec["candidate_tree"]:
            return
        v = next((x for x in self.state.violations if x["seq"] == resolved["payload"]["violation_seq"]), None)
        if v is None or v["node"] not in self.loop["nodes"]:
            return
        same = (v["branch"], v["round"], v["node"], v["attempt"])
        paths = set(resolved["payload"]["reverted"]) | {
            x["path"] for later in self.state.violations if later["seq"] > resolved["seq"]
            and (later["branch"], later["round"], later["node"], later["attempt"]) == same
            for x in later["violations"] if x["action"] == "reverted" and "path" in x}
        if not await self._boundary_restored(v, paths, rec["candidate_tree"], tree,
                                             resolved["payload"].get("pause_seq")):
            return
        if resolved["payload"]["resolution"] != "reject_round":
            await self._recheck(branch, v)   # 幂等：已补记过的路径算已知，不重报
        await self._candidate(branch, refresh=True)

    async def _restored_by(self, plan: RetryPlan, candidate: str, tree: str) -> bool:
        if plan.paths is None:
            return tree == plan.tree
        moved = (await workspace.git(self.ws, "diff", "--name-only", "--no-renames", "-z",
                                     candidate, tree, "--")).rstrip("\0")
        if moved and not set(moved.split("\0")) <= plan.paths:
            return False
        if not plan.paths:
            return True
        return not await workspace.git(self.ws, "diff", "--name-only", "--no-renames", "-z", plan.tree, tree, "--",
                                       *(f":(literal){p}" for p in sorted(plan.paths)))

    def _resolve_files(self, params: dict, kind: str) -> dict:
        """node_file 相对 loop 文件所在目录，交给 runtime 前换成绝对路径。"""
        if kind == "program" and "node_file" in params:
            params = {**params, "node_file": str((self.loop_dir / params["node_file"]).resolve())}
        if kind == "check" and "node_file" in (params.get("args") or {}):
            args = params["args"]
            params = {**params, "args": {**args, "node_file": str((self.loop_dir / args["node_file"]).resolve())}}
        return params

    @staticmethod
    async def _program_def(kind: str, params: Mapping, *, failures: list[str] | None = None
                           ) -> tuple[Mapping | None, Mapping | None]:
        if kind == "check" and params.get("provider") == "script":
            params, kind = params.get("args") or {}, "program"
        if kind != "program":
            return None, None
        if "node_file" not in params:
            return params, None
        try:
            return params, await program.load_node(params["node_file"])
        except Exception as exc:
            # 只有节点派发选择尝试交接；重入/iteration 预检保留原来的交接行为。
            if failures is None:
                if isinstance(exc, (OSError, ValueError, TypeError)):
                    return params, None
                raise
            # L4：保留首次加载错误，不能跳过预检后重新加载变化了的文件并执行。
            failures.append(str(exc))
            return None, None

    async def _precheck(self, ctx, params, definition) -> list[dict]:
        if params is None:
            return []
        # 交给 runtime 的是已读入、已计入输入身份的同一份 node_file 定义，预检与执行不再各读一次（C-09）
        ctx.resolved_argv = await program.resolve_argv(ctx, definition)
        net = boundary.check_network(self.bnd, (definition or params).get("network", False))
        return boundary.check_argv(self.bnd, ctx.resolved_argv) + ([net] if net else [])

    def _env(self, names) -> tuple[dict, dict]:
        """(子进程环境来源, 只进 digest 的放行值)。来源 = 宿主基线 + 放行的变量。"""
        values = {k: self.env_source[k] for k in dict.fromkeys(names) if k in self.env_source}
        return {**baseline_env(self.env_source), **values}, values

    def _synth(self, node: str, kind: str, attempt: int, idg: str, params: Mapping, *, output=None, error=None,
               started_at: str | None = None, artifacts=()) -> dict:
        """没有交给 runtime 的尝试（gate、跑前越界、模板展开失败、崩溃窗口收尾）的结果。"""
        now = self.clock()
        r: dict = {"schema": "pulseloop.result/2", "node": node, "kind": kind, "attempt": attempt,
                   "started_at": started_at or now, "finished_at": now, "input_digest": idg, "artifacts": list(artifacts)}
        if error is not None:
            r.update(status="failed", error=error)
        else:
            r.update(status="ok", output=output, output_digest=digest(output))
        if kind in ("agent", "model", "judge"):
            r["call"] = {"provider": params.get("backend") or params.get("provider") or "", "model": params.get("model", ""),
                         "temperature": None, "prompt_digest": digest(params.get("task", params.get("prompt", "")))}
        return r

    async def _reclaim(self, node_dir) -> dict:
        """回收 node_dir 里的旧进程组；查询本身出错按"活着且没杀掉"处理，让人介入。"""
        try:
            return await supervisor.reclaim(node_dir)
        except (OSError, ValueError) as e:
            return {"alive": True, "killed": False, "error": str(e)}

    async def reclaim_orphans(self) -> bool:
        """恢复入口：所有孤儿尝试先 reclaim 旧进程，不论之后是否重跑。杀不掉就暂停 blocked，返回 True。"""
        for b in list(self.state.frontier):
            rec = scheduler.active_round(self.state, b)
            if rec is None:
                continue
            for node, attempt, _ in scheduler.orphans(self.state, b):
                node_dir = self.store.node_dir(node, attempt, rec["round"])
                reclaimed = await self._reclaim(node_dir)
                if reclaimed["alive"] and not reclaimed["killed"]:
                    pid = _recorded_pid(node_dir)
                    await self._blocked_pause(b, node, attempt,
                                              f"{node} 中断恢复：旧进程 PID={pid} 未回收 {reclaimed.get('error', '')}".strip())
                    return True
        # iteration 程序可能跑在已经 round_finished 的轮上，不在 scheduler.orphans 内。
        for record in sorted((self.store.dir / "programs").glob("*/process.json")):
            reclaimed = await self._reclaim(record.parent)
            if reclaimed["alive"] and not reclaimed["killed"]:
                if self.state.pause is not None:
                    return True
                await self.emit(E.paused(**self.c(self.state.branch or "main", max(1, self.state.round)),
                    after_seq=self.state.last_seq, reason="blocked", options=BLOCKED_OPTIONS,
                    prompt=f"iteration 旧进程未回收：{record.parent.name}"))
                return True
        return False

    async def _blocked_pause(self, branch: str, node: str, attempt: int, prompt: str) -> None:
        if self.state.pause is not None:
            return  # 尚未回收时保留原暂停，回答不生效，也不写第二个 paused。
        await self.emit(E.paused(**self.c(branch), after_seq=self.state.last_seq, reason="blocked",
                                 node=node, attempt=attempt, prompt=prompt, options=BLOCKED_OPTIONS))

    def _interrupt_target(self, branch: str, rec: Mapping) -> str | None:
        """中断恢复的可信起点：本支线在途（孤儿）的碰树尝试，加上已记 interrupted 而回滚可能没做完的碰树尝试
        （其后本轮还没有别的树身份落盘），取最早开始那次的起点。同时在途的碰树尝试里后开始的那个，tree_before
        含先开始者的半成品（旧日志里并行的读者、max_parallel_writers>1 的写者），不能当恢复基线；读者串行之后
        在途的碰树尝试最多一个。已记的 interrupted 用它结果里记下的恢复树（旧日志没有就用 tree_before）。没有 → None。"""
        events = self._round_events(branch, rec["round"])
        fallback = rec["candidate_tree"] or rec["base_tree"]

        def superseded(seq: int) -> bool:   # seq 之后本轮有别的树身份落盘：那次回滚做完了，状态已往前走
            return any(e["seq"] > seq and (e["type"] == "round_candidate"
                                           or (e["type"] == "retry_scheduled" and e["payload"].get("restored_tree"))
                                           or (e["type"] in ("node_finished", "node_failed")
                                               and e["payload"]["result"].get("workspace")
                                               and (e["payload"]["result"].get("error") or EMPTY).get("kind") != "interrupted"))
                       for e in events)
        starts = []
        for node, ns in self.state.nodes.get(branch, EMPTY).items():
            if self.loop["nodes"][node]["kind"] not in WS_KINDS:
                continue
            if ns["status"] == "running":
                starts.append((ns["since"], ns.get("tree_before") or fallback))
            elif ns["status"] == "interrupted" and not superseded(ns["finished_seq"]):
                recorded = ((ns["last_result"] or EMPTY).get("workspace") or EMPTY).get("tree_after")
                starts.append((ns["since"], recorded or ns.get("tree_before") or fallback))
        return min(starts)[1] if starts else None

    async def interrupt_orphans(self, message: str = INTERRUPTED_EXITED) -> list[str]:
        """孤儿尝试以 node_failed(interrupted) 收尾，不伪造结果；碰树的回滚到 _interrupt_target，并把这棵树记进
        interrupted 结果的 workspace.tree_after（候选窗口与下次恢复都认它）。先全部落盘再回滚：崩在两者之间，
        下次 resume 按已记的 interrupted 重做同一个回滚。
        started_at 取该尝试 node_started 的时间；产物目录里已落盘的（取消时 runtime 写下的 backend.jsonl 等）照列。
        usage 取该尝试流里已报的累计用量（node_progress 已记进账本与 totals 的那一份，同一尝试按最新一条覆盖，
        不重复计），没报过就不给：结果、progress 与 run_finished.totals 三处一致（2026-10-29，bughunt3-restore B8）。
        返回实际执行了回滚的支线列表。"""
        restored: list[str] = []
        for b in list(self.state.frontier):
            rec = scheduler.active_round(self.state, b)
            if rec is None:
                continue
            target = self._interrupt_target(b, rec)
            for node, attempt, tree_before in scheduler.orphans(self.state, b):
                nd = self.loop["nodes"][node]
                idg = self.state.node(node, b)["input_digest"]
                started = next((e["ts"] for e in reversed(self._round_events(b, rec["round"]))
                                if e["type"] == "node_started" and e["node"] == node and e["attempt"] == attempt), None)
                node_dir = self.store.node_dir(node, attempt, rec["round"])
                kept = sorted(f.name for f in node_dir.iterdir() if f.is_file() and f.name != "process.json") if node_dir.is_dir() else []
                result = self._synth(node, nd["kind"], attempt, idg, nd.get("params") or {}, started_at=started,
                                     artifacts=kept, error={"kind": "interrupted", "message": message})
                streamed = self.state.ledger.get(b, EMPTY).get(f"{rec['round']}/{node}/{attempt}")
                if streamed:
                    result["usage"] = thaw(streamed)
                if nd["kind"] in WS_KINDS and target is not None:
                    result["workspace"] = {"tree_before": tree_before or target, "tree_after": target}
                await self.emit(E.node_failed(**self.c(b), result=result))
            if target is not None:
                await self._restore(target)
                await self._close_interrupted_violations(b, rec)
                restored.append(b)
        return restored

    async def _close_interrupted_violations(self, branch: str, rec: Mapping) -> None:
        """裁定 16（D-09）：被中断并已回滚的尝试，它名下尚未裁决的越界由引擎以 policy/revert_files 结案，不再暂停问人——
        改动已随中断回滚撤回，重跑是新的尝试，它若再越界照常另记、另裁。只认本支线本轮、该节点最近一次尝试正是
        interrupted 的越界；挂在别的暂停上的不动。"""
        for seq in self.state.open_violations(branch):
            v = next(x for x in self.state.violations if x["seq"] == seq)
            ns = self.state.node(v["node"], branch) if v["node"] in self.loop["nodes"] else None
            if (v["round"] != rec["round"] or ns is None or ns["status"] != "interrupted" or ns["attempts"] != v["attempt"]
                    or (self.state.pause is not None and self.state.pause["violation_seq"] != seq)):
                continue
            await self.emit(E.boundary_resolved(**self.c(branch, v["round"]), violation_seq=seq, resolver="policy",
                                                resolution="revert_files",
                                                reverted=[x["path"] for x in v["violations"] if "path" in x],
                                                reasons=[INTERRUPTED_REVERTED]))

    async def _dispatch(self, branch: str, rd: scheduler.Ready) -> None:
        node, attempt = rd.node, rd.attempt
        nd = self.loop["nodes"][node]
        kind, c, raw = nd["kind"], self.c(branch), nd.get("params") or {}
        ns = self.state.node(node, branch) or EMPTY
        if not self.tasks and not await self._check_candidate(branch):
            return
        if attempt > 1:
            node_dir = self.store.node_dir(node, attempt - 1, c["round"])
            reclaimed = await self._reclaim(node_dir)
            interrupted = ns.get("status") == "interrupted"
            confirmed = any(e["type"] == "paused" and e.get("node") == node and e.get("attempt") == attempt - 1
                            and e["branch"] == branch and e["round"] == c["round"] and e["payload"]["reason"] == "blocked"
                            and any(h.get("pause_seq") == e["seq"] and h["action"] == "continue" for h in self.state.human)
                            for e in self.store.read_history())
            if reclaimed["alive"] and not reclaimed["killed"]:
                pid = _recorded_pid(node_dir)
                await self._blocked_pause(branch, node, attempt - 1,
                                          f"{node} 上次尝试的旧进程 PID={pid} 未回收 {reclaimed.get('error', '')}".strip())
                return
            if interrupted and kind == "program" and raw.get("idempotent", True) is False and not confirmed:
                await self._blocked_pause(branch, node, attempt - 1,
                                          f"{node} 的 idempotent=false，确认外部副作用后再继续")
                return
        chosen = None
        if kind in executor_run.POOL_KINDS and raw.get("executors"):
            chosen = await self._pick(branch, node, attempt, raw, kind, c)
            if chosen is None:   # 候选全不可用：已轮级暂停
                return
        values, inputs = thaw(self.state.run["vars"]), thaw(rd.inputs)
        try:
            params = template.expand(raw, {"vars": values, "inputs": inputs, "workspace": str(self.ws),
                                           "run_dir": str(self.store.dir)})
        except template.TemplateError as e:
            self._notes.pop((branch, c["round"], node, attempt), None)   # 早退路径不发选择提醒，也别让它残留或被当成"说过"
            idg = template.input_digest(nd, raw, inputs, values, None, self._env(raw.get("env", []))[1])
            await self.emit(E.node_started(**c, node=node, attempt=attempt, input_digest=idg))
            await self.emit(E.node_failed(**self.c(branch), result=self._synth(
                node, kind, attempt, idg, raw, error={"kind": "invalid_output", "message": str(e)})))
            return
        params = self._resolve_files(params, kind)
        if chosen is not None:   # runtime 节点只看到 backend/model/effort，不知道调度器；跨 backend 的上游会话改成新会话
            params = executor_run.apply_executor(params, chosen)
            params = self._foreign_session(branch, params, chosen, inputs)
        program_errors = []
        prog, definition = await self._program_def(kind, params, failures=program_errors)
        env, env_values = self._env(list(params.get("env", [])) + list((definition or {}).get("env", [])))
        tree = await workspace.tree_hash(self.ws) if kind in WS_KINDS else None
        context, fallback = {}, None
        if kind == "agent" and attempt > 1:
            # 续接的 session 与实际发出的任务文本都进这次尝试的 input_digest（context 并入下面的身份）
            context, fallback = self._continue_context(branch, c["round"], node, attempt, params)
        if kind == "judge":
            context["agent_summaries"] = {n: out["summary"] for n, out in scheduler.current_outputs(self.loop, self.state, branch).items()
                                          if self.loop["nodes"][n]["kind"] == "agent"}
            context["base_tree"] = scheduler.active_round(self.state, branch)["base_tree"]
        idg = template.input_digest(nd, {**params, **context, **definition_identity(definition)}, inputs, values, tree,
                                    env_values)
        await self.emit(E.node_started(**c, node=node, attempt=attempt, input_digest=idg, tree_before=tree))
        if fallback:   # 接着改没续上会话：说明为什么（句子带节点与尝试号，每次都发，不走"只说一次"）
            await self.emit(E.node_progress(**self.c(branch), node=node, attempt=attempt, note=fallback))
        for note in self._notes.pop((branch, c["round"], node, attempt), ()):
            if note not in self._warned:   # 同一句提醒本运行只说一次；真发出去了才算说过
                self._warned.add(note)
                await self.emit(E.node_progress(**self.c(branch), node=node, attempt=attempt, note=note))
        if kind == "notify" and ns.get("status") == "interrupted":
            # 通知至少一次（裁定 9）：上一尝试被中断，可能已经投递、只是结果没落盘；重跑照发不去重，在这次尝试里明说（D-07）
            await self.emit(E.node_progress(**self.c(branch), node=node, attempt=attempt, note=NOTIFY_REDELIVERY))
        if kind == "gate":
            out = scheduler.gate_output(self.loop, self.state, node, branch)
            if out is None:
                raise RuntimeError(f"gate {node} 就绪却算不出输出（应由 plan 暂停）")
            await self.emit(E.node_finished(**self.c(branch), result=self._synth(node, kind, attempt, idg, params, output=out)))
            if params.get("mode") == "human":
                await self._check_candidate(branch)
            return
        prior_attribution = None
        if kind == "check" and attempt > 1:
            prev_out = ((ns.get("last_result") or EMPTY).get("output") or EMPTY)
            prev_data = prev_out.get("data") if isinstance(prev_out, Mapping) else None
            if isinstance(prev_data, Mapping) and isinstance(prev_data.get("attribution"), Mapping):
                prior_attribution = thaw(prev_data["attribution"])
        cloud_relay = self._cloud_relay_enabled()
        cloud_branch = None
        prior_remote_ref = None
        if cloud_relay:
            if kind == "agent":
                cloud_branch, prior_remote_ref = self._agent_cloud_handoff(
                    branch, c["round"], node, attempt, inputs, context.get("retry_mode")
                )
            elif kind == "judge":
                prior_remote_ref = self._judge_remote_ref(branch, node, inputs)
                cloud_branch = prior_remote_ref["branch"] if prior_remote_ref else self._cloud_branch(branch, c["round"])
        ctx = nodes.NodeContext(loop=self.loop, node_id=node, node_def=nd, attempt=attempt, params=params,
                                inputs=inputs, vars=values, input_digest=idg, workspace=self.ws,
                                run_dir=self.store.dir, node_dir=self.store.node_dir(node, attempt, c["round"]), env=env,
                                program_error=program_errors[0] if program_errors else None,
                                prior_attribution=prior_attribution,
                                cloud_relay=cloud_relay, cloud_branch=cloud_branch,
                                prior_remote_ref=prior_remote_ref, **context)
        try:
            bad = await self._precheck(ctx, prog, definition)
        except (OSError, ValueError, TypeError, KeyError) as e:
            await self.emit(E.node_failed(**self.c(branch), result=self._synth(
                node, kind, attempt, idg, params, error={"kind": "invalid_output", "message": str(e)})))
            return
        if bad:
            await self.emit(E.node_failed(**self.c(branch), result=self._synth(
                node, kind, attempt, idg, params, error={"kind": "boundary_violation", "message": f"跑前被边界拒绝：{bad}"})))
            return

        async def progress(payload: dict) -> None:
            await self.emit(E.node_progress(**self.c(branch, c["round"]), node=node, attempt=attempt, **payload))

        task = asyncio.create_task(nodes.run(ctx, on_progress=progress))
        self.tasks[task] = (branch, node, attempt, kind, params, tree)

    def _cloud_relay_enabled(self) -> bool:
        flag = _parse_bool_flag(self.env_source.get("PULSELOOP_CLOUD_RELAY"))
        if flag is not None:
            return flag
        return _is_pure_cloud_loop(self.loop)

    def _cloud_branch(self, branch: str, rnd: int, *, attempt: int = 1, base: str | None = None) -> str:
        if base:
            root = base.strip().removeprefix("refs/heads/")
        else:
            explicit = self.env_source.get("PULSELOOP_CLOUD_BRANCH")
            if isinstance(explicit, str) and explicit.strip():
                root = explicit.strip().removeprefix("refs/heads/")
            else:
                safe_loop = _safe_branch_part(self.loop.get("name", ""), "loop")
                safe_run = _safe_branch_part(self.run_id, "run")
                round_seg = f"r{rnd}" if branch == "main" else f"{_safe_branch_part(branch, 'branch')}-r{rnd}"
                root = f"pl-cloud/{safe_loop}/{safe_run}/{round_seg}"
        return f"{root}-a{attempt}" if attempt > 1 else root

    def _last_remote_ref(self, branch: str, rnd: int, node: str) -> dict | None:
        for e in reversed(self.store.read_history()):
            if e["type"] == "node_finished" and e["branch"] == branch and e["round"] == rnd and e.get("node") == node:
                ref = ((e["payload"]["result"].get("output") or EMPTY).get("remote_ref"))
                norm = cloud_git.normalize_remote_ref(thaw(ref)) if isinstance(ref, Mapping) else None
                if norm is not None:
                    return norm
        return None

    def _upstream_agent_remote_ref(self, branch: str, rnd: int, node: str, inputs: Mapping) -> tuple[dict | None, int]:
        ancestors = graph.ancestors(self.loop, node)
        if not ancestors:
            return None, 0
        topo = [n for wave in graph.topological_waves(self.loop) for n in wave]
        events = self._round_events(branch, rnd)
        for cand in reversed(topo):
            if cand not in ancestors or self.loop["nodes"][cand]["kind"] != "agent":
                continue
            out = inputs.get(cand)
            if not isinstance(out, Mapping):
                continue
            raw_ref = out.get("remote_ref")
            ref = cloud_git.normalize_remote_ref(thaw(raw_ref)) if isinstance(raw_ref, Mapping) else None
            if ref is not None:
                fin_seq = next((e["seq"] for e in reversed(events)
                                if e["type"] == "node_finished" and e.get("node") == cand), 0)
                return ref, fin_seq
        return None, 0

    def _agent_cloud_handoff(self, branch: str, rnd: int, node: str, attempt: int, inputs: Mapping,
                             retry_mode: str | None) -> tuple[str, dict | None]:
        self_ref = self._last_remote_ref(branch, rnd, node) if attempt > 1 else None
        upstream_ref, upstream_seq = self._upstream_agent_remote_ref(branch, rnd, node, inputs)
        if retry_mode == "continue":
            prior_ref = self_ref or upstream_ref
            if prior_ref is not None:
                return prior_ref["branch"], prior_ref
            return self._cloud_branch(branch, rnd, attempt=attempt), None
        if attempt == 1:
            if upstream_ref is not None:
                return upstream_ref["branch"], upstream_ref
            return self._cloud_branch(branch, rnd, attempt=1), None
        events = self._round_events(branch, rnd)
        prev_start_seq = next((e["seq"] for e in reversed(events)
                               if e["type"] == "node_started" and e.get("node") == node and e["attempt"] < attempt), 0)
        if upstream_ref is not None and upstream_seq > prev_start_seq:
            return upstream_ref["branch"], upstream_ref
        return self._cloud_branch(branch, rnd, attempt=attempt,
                                  base=upstream_ref["branch"] if upstream_ref is not None else None), upstream_ref

    def _judge_remote_ref(self, branch: str, node: str, inputs: Mapping) -> dict | None:
        rnd = scheduler.active_round(self.state, branch)["round"]
        ref, _ = self._upstream_agent_remote_ref(branch, rnd, node, inputs)
        return ref

    # ---- 执行者调度（只对带 params.executors 的节点生效；老 loop 不经过这里） ----

    async def _pick(self, branch: str, node: str, attempt: int, raw: Mapping, kind: str, c: dict) -> dict | None:
        """每次尝试前选执行者并发 executor_selected（在该尝试的 node_started 之前）。
        选不出任何一个：轮级暂停 budget_exceeded，带每个候选被跳过的理由和最早恢复时间，返回 None。"""
        sel = await self.picker.choose(raw["executors"], read_only=kind == "judge", effort=raw.get("effort"))
        if sel["chosen"] is None:
            await self.emit(E.paused(**c, after_seq=self.state.last_seq, reason="budget_exceeded",
                                     options=executor_run.EXECUTOR_OPTIONS, no_executor=True,
                                     earliest_recovery=sel["earliest_recovery"],
                                     prompt=executor_run.none_prompt(node, sel)))
            return None
        await self.emit(E.executor_selected(**c, node=node, attempt=attempt, executor=sel["chosen"],
                                            subscription=sel["subscription"], skipped=sel["skipped"],
                                            pool=raw.get("pool")))
        key = (branch, c["round"], node, attempt)
        self._picked[key] = (sel["chosen"], sel["subscription"])
        self._notes[key] = list(sel["warnings"])
        return sel["chosen"]

    def _selected(self, branch: str, rnd: int, node: str, attempt: int) -> tuple[dict, str] | None:
        """某次尝试用的 (执行者, 额度源)：本进程选的，或从日志里找（resume 之后）。"""
        key = (branch, rnd, node, attempt)
        if key in self._picked:
            return self._picked[key]
        for e in reversed(self.store.read_history()):
            if (e["type"] == "executor_selected" and e["branch"] == branch and e["round"] == rnd
                    and e["node"] == node and e["attempt"] == attempt):
                return thaw(e["payload"]["executor"]), e["payload"]["subscription"]
        return None

    def _foreign_session(self, branch: str, params: dict, chosen: dict, inputs: Mapping) -> dict:
        src = params.get("session_from")
        if not src:
            return params
        call = ((self.state.node(src, branch) or EMPTY).get("last_result") or EMPTY).get("call") or EMPTY
        return executor_run.foreign_session(params, chosen, call.get("provider"), inputs.get(src))

    async def _account(self, branch: str, node: str, attempt: int, result: Mapping, ts: str) -> str | None:
        """尝试结束，成功失败都记一条 charge；quota_exhausted 另记 exhausted。账本写失败不让运行失败，
        warning 作为 node_progress 的 note 留在进度里（此时节点还在跑，事件合法）。
        返回这次消费的 charge_id（本进程没为该尝试选过执行者时 None），由调用方写进结果事件，resume 据此补记。"""
        rnd = self.c(branch)["round"]
        picked = self._picked.get((branch, rnd, node, attempt))
        if picked is None:
            return None
        executor, sub = picked
        if self._head is None:
            self._head = self.store.read_history()[0]
        cid = executor_run.charge_id(self._head, branch, rnd, node, attempt)
        ident = {"branch": branch, "round": rnd, "attempt": attempt, "charge_id": cid}
        warns = [await self.picker.record(executor_run.charge_entry(executor, sub, result, at=ts, run_id=self.run_id,
                                                                    node=node, ident=ident))]
        if (result.get("error") or EMPTY).get("kind") == "quota_exhausted":
            warns.append(await self.picker.record(executor_run.exhausted_entry(executor, sub, result, at=ts)))
            self._asserted.add((branch, rnd, node, attempt))
        for w in dict.fromkeys(w for w in warns if w):
            await self.emit(E.node_progress(**self.c(branch), node=node, attempt=attempt, note=w))
        return cid

    async def reconcile_ledger(self) -> None:
        """换了运行器先按日志补记账本：上个运行器写失败、只留在它内存里的 charge（结果事件带 charge_id）补上，
        已在账本里的不重复记。只对用了执行者池的 loop；本机配置读不了（已定局的运行不核对配置）就不补。"""
        if not executor_run.pool_nodes(self.loop):
            return
        try:
            picker = self.picker
        except Unrecoverable:
            return
        await picker.reconcile(self.store.read_history())

    async def _assert_exhausted(self, branch: str, rnd: int, node: str, attempt: int,
                                prev: tuple[dict, str] | None) -> str | None:
        """换执行者之前确保这次额度用完在账本里：本进程记过就算了；resume 之后进程不记得，按日志里的
        node_failed 补记（同一次失败的条目逐字相同，fold 去重，重复补记无害）。返回账本 warning。"""
        key = (branch, rnd, node, attempt)
        if prev is None or key in self._asserted:
            return None
        failed = next((e for e in reversed(self.store.read_history()) if e["type"] == "node_failed" and e["branch"] == branch
                       and e["round"] == rnd and e["node"] == node and e["attempt"] == attempt), None)
        if failed is None:
            return None
        self._asserted.add(key)
        return await self.picker.record(executor_run.exhausted_entry(
            prev[0], prev[1], thaw(failed["payload"]["result"]), at=failed["ts"]), once=True)

    async def _switch(self, branch: str, r: scheduler.Retry) -> bool:
        """额度用完后换执行者：先把这次额度用完记进账本，再重新 select；选得出就发 retry_scheduled(switch)
        原地重跑（不消耗 infra_retries 与 retry.max），选不出就轮级暂停 budget_exceeded（返回 True）。resume 后重新 select。"""
        node, c = r.target, self.c(branch)
        nd = self.loop["nodes"][node]
        attempt = self.state.node(node, branch)["attempts"]
        prev = self._selected(branch, c["round"], node, attempt)
        warns = [await self._assert_exhausted(branch, c["round"], node, attempt, prev)]
        sel = await self.picker.choose(nd["params"]["executors"], read_only=nd["kind"] == "judge",
                                       effort=nd["params"].get("effort"))
        if sel["chosen"] is None:   # none_prompt 已带 sel 的 warnings（"另：…"），这里只补记账那句，不重复
            extra = "".join(f"（{w}）" for w in dict.fromkeys(w for w in warns if w and w not in sel["warnings"]))
            await self.emit(E.paused(**c, after_seq=self.state.last_seq, reason="budget_exceeded",
                                     options=executor_run.EXECUTOR_OPTIONS, no_executor=True,
                                     earliest_recovery=sel["earliest_recovery"],
                                     prompt=executor_run.none_prompt(node, sel, failed=prev) + extra))
            return True
        extra = "".join(f"（{w}）" for w in dict.fromkeys(w for w in warns + list(sel["warnings"]) if w))
        restored = await self._retry_restore(branch, node)
        await self.emit(E.retry_scheduled(**self.c(branch), node=node, trigger=node, attempt=attempt, remaining=r.remaining,
                                          note=executor_run.switch_note(node, prev, (sel["chosen"], sel["subscription"])) + extra,
                                          switch=True, **restored))
        return False

    async def _wait_one(self) -> None:
        done, _ = await asyncio.wait(self.tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            info = self.tasks.pop(t)
            result, _ = t.result()
            await self._finish_node(info, result)

    async def _finish_node(self, info: tuple, result: dict) -> None:
        """越界只发 boundary_violation（forbid 命中先回滚）；裁决由主循环按日志里的待裁决越界做。"""
        branch, node, attempt, kind, params, tree = info
        errors = types.validate("result", result)
        if errors:
            raise RuntimeError(f"runtime 交回的 {node} 结果不合 result schema：{errors[0].message}")
        rec = result.get("workspace") or {}
        changed = await workspace.changed_files(self.ws, tree) if tree else []
        if tree:
            rec = {**rec, "tree_before": tree, "tree_after": await workspace.tree_hash(self.ws), "changed_files": changed}
            result = {**result, "workspace": rec}
        if changed and kind in scheduler.READERS:
            # check/judge 不是写者（§17）：留下的改动（如 unittest 的 __pycache__）一律回滚，不判越界，判决照用
            try:
                changed = await self._revert_reader(changed, tree)
                shown = "、".join(changed[:5]) + (f" 等 {len(changed)} 个" if len(changed) > 5 else "")
                await self.emit(E.node_progress(**self.c(branch), node=node, attempt=attempt,
                                                note=f"{node} 留下 {len(changed)} 个文件已回滚：{shown}"))
                changed = []
            except (Unrecoverable, workspace.RuntimeFailure, OSError):
                # 回滚不掉才按越界交裁决（标 flagged，等人处理）：用此刻相对 tree_before 的全部残余，含回滚中冒出来的
                changed = await workspace.changed_files(self.ws, tree)
        if changed and kind in WS_KINDS:
            violations = boundary.check_paths(self.bnd, changed, self._scope(node, params))
            if violations:
                try:
                    await self.revert(boundary.reverted_paths(violations), tree)
                    for _ in range(3):  # 回滚 forbid 命中的 .gitignore 之类可能露出新文件，再核对
                        extra = await self._surfaced(node, tree, {x.get("path") for x in violations}, params)
                        if not extra:
                            break
                        violations = violations + extra
                        await self.revert(boundary.reverted_paths(extra), tree)
                except (Unrecoverable, workspace.RuntimeFailure, OSError):
                    violations = [{**v, "action": "flagged"} if v["action"] == "reverted" else v for v in violations]
                await self.emit(E.boundary_violation(**self.c(branch), node=node, attempt=attempt,
                                                     diff_digest=digest(thaw(rec)), violations=violations))
        if tree:
            # 持久化的是边界处理后的树；恢复窗口只能信此身份，不能重新认领磁盘。
            result = {**result, "workspace": {**rec, "tree_after": await workspace.tree_hash(self.ws),
                       "changed_files": await workspace.changed_files(self.ws, tree)}}
        event = E.node_finished if result["status"] == "ok" else E.node_failed
        c = self.c(branch)
        # 先记账再落事件：崩在中间时账本里已有这次真实调用的 charge（尝试按 interrupted 收尾，重跑是新尝试号、新身份），
        # 不漏也不重复；记账写失败而事件落了，结果事件里的 charge_id 让下个运行器 reconcile 补上
        charge = await self._account(branch, node, attempt, result, c["ts"])
        ev = event(**c, result=result, charge_id=charge)
        if tree:
            base = scheduler.active_round(self.state, branch)["base_commit"]
            await self._record_node_tip(branch, base, ev)
        await self.emit(ev)
        active = scheduler.active_round(self.state, branch)
        if kind in WS_KINDS and active and active["candidate_tree"]:
            after = (result.get("workspace") or EMPTY).get("tree_after")
            if after and after != active["candidate_tree"]:
                files = await workspace.changed_files(self.ws, active["base_tree"], after)
                await self._emit_candidate(branch, after, files)

    async def _settle(self, branch: str) -> None:
        """裁决本支线最近一条越界：forbid/revert 回滚记账，ask 暂停。"""
        s = self.state
        seq = s.open_violations(branch)[-1]
        v = next(x for x in s.violations if x["seq"] == seq)
        hard = [x["path"] for x in v["violations"] if x["action"] == "reverted" and "path" in x]
        flagged = [x["path"] for x in v["violations"] if x["action"] == "flagged" and "path" in x]
        policy = boundary.resolve_policy(self.bnd)
        c = self.c(branch, v["round"])
        rollback_failed = any(x["rule"] == "forbid_paths" and x["action"] == "flagged" for x in v["violations"])
        if (not flagged or policy == "revert") and not rollback_failed:
            try:
                reverted = await self.revert(hard + flagged, self._violation_tree(v))
            except (Unrecoverable, workspace.RuntimeFailure, OSError):
                await self.emit(E.paused(**c, after_seq=self.state.last_seq, reason="boundary_violation",
                    node=v["node"], attempt=v["attempt"], options=BOUNDARY_OPTIONS,
                    prompt="越界路径回滚验证失败，需人工处理"))
                return
            why = "on_violation=revert：只回滚越界文件，继续" if flagged else "forbid_paths 命中，已直接回滚"
            await self.emit(E.boundary_resolved(**c, violation_seq=seq, resolver="policy", resolution="revert_files",
                                                reverted=reverted, reasons=[why]))
            await self._recheck(branch, v)
            await self._candidate(branch, refresh=True)
        else:
            await self._candidate(branch)
            try:
                status = await workspace.name_status(self.ws, self._violation_tree(v))
            except (StopIteration, KeyError, workspace.RuntimeFailure):
                status = {}  # 服务级漂移越界或旧日志没有 tree_before：只列路径
            def item(x):
                label = STATUS_LABEL.get(status.get(x.get("path"))) or ("已回滚" if x["action"] == "reverted" else "")
                return x["rule"] if "path" not in x else f"{x['path']}（{label}）" if label else x["path"]
            items = "、".join(item(x) for x in v["violations"])
            await self.emit(E.paused(**c, after_seq=s.last_seq, reason="boundary_violation",
                                     prompt=f"{v['node']} 越界：{items}", options=BOUNDARY_OPTIONS,
                                     node=v["node"], attempt=v["attempt"]))

    async def resolve_boundary(self, *, drift: bool = False, already_restored: bool = False) -> None:
        """结案当前越界回答。漂移拒收时只记裁决；已验证撤回树时从裁决及复查接着做。"""
        pause = self.state.pause
        if pause is None or pause["reason"] != "boundary_violation" or pause["answer"] not in RESOLUTIONS or pause["resolved"]:
            return
        h = next(x for x in reversed(self.state.human) if x["seq"] == pause["answer_seq"])
        v = next(x for x in self.state.violations if x["seq"] == pause["violation_seq"])
        paths = [x["path"] for x in v["violations"] if "path" in x
                 and (x["action"] == "reverted" or pause["answer"] == "revert_files")]
        reverted = []
        if paths and not drift:
            if already_restored:
                reverted = paths
            else:
                target = self._violation_tree(v)
                if pause["answer"] == "revert_files" and any(os.path.basename(p) == ".gitignore" for p in paths):
                    branch = pause["branch"]
                    if not await self._check_candidate(branch):
                        return
                    candidate = scheduler.active_round(self.state, branch)["candidate_tree"]
                    await self._record_ignored_before_revert(f"refs/worktree/pulseloop/revert/{pause['seq']}",
                                                             candidate, target, paths)
                reverted = await self.revert(paths, target)
        await self.emit(E.boundary_resolved(**self.c(pause["branch"], pause["round"]), violation_seq=v["seq"],
                                              resolver="human", resolution=pause["answer"], reverted=reverted,
                                              pause_seq=pause["seq"],
                                              reasons=[h.get("note") or E.HUMAN_ACTION_LABEL[pause["answer"]]]))
        if reverted:
            if pause["answer"] != "reject_round":
                await self._recheck(pause["branch"], v)
            await self._candidate(pause["branch"], refresh=True)

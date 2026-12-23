"""Command Code CLI 适配（command-code -p --output-format json）；Command Code 1.84.0 核验（源码 + 真跑）。

-p 的权限只有两档：不加 --yolo 时内置闸门只拦 edit_file/write_file/shell_command/monitor_command/kill_shell 五个工具
（--permission-mode accept-edits 也不行；agent、run_command、powershell、activate_skill、web_*、MCP 都不拦），
所以写 agent 只能 --yolo；真正的收窄只有一层：--mod 加载的工具白名单（beforeToolCall 对白名单外的工具 block，未知/将来新增的
工具默认拦下）。只读 judge 不加 --yolo 也是这一层加上那五个工具的内置闸门。白名单 mod 加载失败时 CLI 只在 dlog 里警告、
照常运行（fail-open），所以适配器做三件事把它改成 fail-closed：mod 工厂函数执行时写出 ready 文件（路径、白名单经环境变量
传入，工厂执行时 --mod-option 还没生效），run_start 时核对，缺了就杀进程报 backend_error；beforeToolCall 整体包 try/catch，
出错一律 block；流里出现白名单外工具的 tool_running/tool_completed 一律判失败。
启动前预检（每次 run()）：CLI 版本必须是已验证的版本；工作区不得带 .mcp.json、.commandcode/mods、.commandcode/mcp.json 和带
mods/hooks/mcp 等键的 settings——这些在 CLI 启动时就会执行代码（项目 MCP server、项目 mod），源码里没有关闭它们的开关
（includeProjectServers 只是内部参数，--safe-mode/disableAll 会连我们的 --mod 一起关掉），所以只能拒跑。
任务一律走 stdin（-p 不给位置参数就读 stdin；不进 ps、没有 argv 上限）。
与用户的 ~/.commandcode 隔离：HOME 换成 PULSELOOP_COMMANDCODE_HOME（缺省 ~/.pulseloop/commandcode），登录凭据、
config.json、会话、项目信任都在这里；用户在隔离目录里 `HOME=<目录> command-code login` 一次，或节点 env 放行 COMMAND_CODE_API_KEY。
隔离目录的 config.json 由本适配器写入 tasteLearning=false、telemetry=false（taste 学习、遥测），环境变量
DO_NOT_TRACK=1、OTEL_SDK_DISABLED=true、COMMANDCODE_SKIP_UPDATES=1 再关一层；--effort 在 CLI 里是"写入 config.json 的
reasoningEffort[模型]"（持久），所以强度同样经 config.json 种入，没写 effort 就清掉该模型的条目，免得上个节点的强度漏给下个节点。
HOME 就是用户真实家目录时（只用于核验）一律不改 config，也不支持 effort；这时 taste 学习只能靠工作区 settings.local.json 里
显式 tasteLearning=false 压住（预检要求工作区里出现的 tasteLearning 必须是显式 false）。
会话按工作目录分库（<HOME>/.commandcode/projects/<目录名>/<id>.jsonl，首行带 cwd）：续接用 --resume <id> --fork-session，
必须在同一工作目录；fork 失败时 CLI 只在 stderr 警告并继续写原会话（退出码 0），所以启动前核对源会话与 cwd、结束后核对会话 id 变了。
事件流：每行 {"type":"event","event":{...}}，末行 {"type":"result",...}；用量在 model_request_end/result 里
（inputTokens 含缓存读，换算成与其他后端同口径），没有 cost；思考作为 message_end 内容里的 thinking 块给出。
"""
import asyncio
import copy
import fcntl
import inspect
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pulseloop.kernel.events import digest
from . import base
from .base import (AUTH_TIMEOUT, BackendResult, add_usage, auth_failure, find_binary, safe_sum,
                   strip_ansi, text_of, usage_warning)
from .. import workspace
from ..supervisor import baseline_env, run_process
from ..support import check_process, RuntimeFailure
from ..usage_probe import ProbeError, PtySession

# result/run_end 的 usage：inputTokens 含缓存读（真跑：第二轮 13720 里 13568 是缓存读），这里减掉缓存后与其他后端同口径。
USAGE_KEYS = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
              "cacheReadTokens": "cache_read_tokens", "cacheWriteTokens": "cache_write_tokens"}
READ_TOOLS = ("read_file", "read_multiple_files", "read_directory", "glob", "grep", "get_diagnostics", "search_tools")
# 写 agent：读类 + 改文件 + shell。不给 agent（子 agent）、ask_user_question、cron、taste、vision（另起模型调用）、
# activate_skill 与 MCP 工具；network=True 才放 web_fetch/web_search。
WRITE_TOOLS = READ_TOOLS + ("edit_file", "write_file", "shell_command", "shell_output", "shell_tasks",
                            "monitor_command", "kill_shell")
NETWORK_TOOLS = ("web_fetch", "web_search")
MAX_TURNS = 100
# 这些事件是流式碎片（完整内容在 message_end 里），不进 backend.jsonl。
AUDITED_EVENTS = frozenset({"tool_running", "tool_completed", "tool_errored", "tool_update"})  # 真正执行了的工具；被 block 的只有 queued
SKIPPED_EVENTS = frozenset({"text_delta", "thinking_delta", "message_update"})
# 这些事件只能出现在 run_start 握手确认之后（真跑流 run_start 打头）；之前出现说明 mod 是否加载无从确认
HANDSHAKE_FIRST = frozenset({"model_request_start", "model_request_end", "tool_queued"}) | AUDITED_EVENTS
LOCK_WAIT = 30
LOCK_HOLD = 30  # 配置锁最多持有到进程报 run_start（配置已读完）；没等到也不超过这个秒数
# deepseek/deepseek-v4.1-flash 的 reasoningEfforts 是 off/low/high/max（模型目录 cache），没有 medium。
EFFORTS = ("low", "high", "max")

VERIFIED_VERSIONS = frozenset({"1.84.0"})
ALLOW_VERSION_ENV = "PULSELOOP_COMMANDCODE_ALLOW_VERSION"  # 宿主显式写一个具体版本号才放行未验证版本（不是总开关）
VERSION_TIMEOUT = 30
VERSION_TOKEN = re.compile(r"(?<![\w.+-])(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)(?![\w.+-])")
# 工作区里出现这些就会在 CLI 启动时执行代码或改变工具集：拒跑。
WORKSPACE_FILES = (".mcp.json", ".commandcode/mods", ".commandcode/mcp.json", ".commandcode/.mcp.json")
SETTINGS_FILES = (".commandcode/settings.json", ".commandcode/settings.local.json")
# 其余键一律拒（mods/hooks/mcp/skills/env…）。permissions 也拒：项目 settings 会深度合并进主配置，additionalDirectories 扩大可读目录、
# defaultMode/allow 放宽权限、disableBypass 让 --yolo 失效；不留收紧类子键的例外。
SETTINGS_KEYS = frozenset({"tasteLearning", "theme", "compactMode"})
POLICY_JS = """// PulseLoop 工具白名单（fail-closed）：白名单、ready 文件路径经环境变量传入（工厂执行时 --mod-option 还没生效）。
import {writeFileSync} from 'node:fs';
export default function (cmd) {
\tconst allowed = String(process.env.PULSELOOP_ALLOW || '').split(',').map(s => s.trim()).filter(Boolean);
\tcmd.hooks({
\t\tbeforeToolCall: async (call) => {
\t\t\ttry {
\t\t\t\tconst name = call && call.toolName;
\t\t\t\tif (typeof name === 'string' && allowed.includes(name)) return undefined;
\t\t\t\treturn {block: true, additionalContext: `PulseLoop policy: tool ${name} is not allowed in this run.`};
\t\t\t} catch (error) {
\t\t\t\treturn {block: true, additionalContext: 'PulseLoop policy: internal error, tool blocked.'};
\t\t\t}
\t\t},
\t});
\tif (process.env.PULSELOOP_READY) writeFileSync(process.env.PULSELOOP_READY, 'ready');
}
"""
# 会把 CLI 指回用户配置、别的 API、别的计费通道的变量：一律摘掉（COMMAND_CODE_API_KEY 是凭据通道，由节点 env 放行才保留）。
STRIPPED_PREFIXES = ("COMMANDCODE_", "COMMAND_CODE_", "CMD_")
SESSION_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
RESETS_IN = re.compile(r"Resets in ((?:\d+d)?\s*(?:\d+h)?\s*(?:\d+m)?)")
DURATION = re.compile(r"(\d+)([dhm])")


def _user_home(env):
    return os.path.realpath(env.get("HOME") or os.environ.get("HOME") or os.path.expanduser("~"))


def _home(env):
    """隔离 HOME：登录凭据、会话库、config.json 都在这里，跨进程续接才找得到，所以不用一次性临时目录。"""
    path = base.backend_home("commandcode", env, os.environ, os.getcwd())
    os.makedirs(path, exist_ok=True)
    return path


def _write_if_changed(path, text):
    """兄弟节点可能并发写同一份：内容相同不动，不同就先写临时文件再原子替换。"""
    path = Path(path)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _login_hint(home):
    return (f"commandcode 隔离目录还没登录：由用户执行 HOME={shlex.quote(home)} command-code login，"
            "或在节点 env 放行 COMMAND_CODE_API_KEY")


async def _lock(path, *, directory=False):
    """对配置文件锁或探测目录本身加 flock，等待期间可取消。"""
    if directory:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        label = "探测目录锁"
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        label = "配置锁"
    fd = os.open(path, flags, 0o600)
    end = time.monotonic() + LOCK_WAIT
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() > end:
                    raise RuntimeFailure("backend_error", f"等不到 commandcode {label}（{LOCK_WAIT}s）：{path}")
                await asyncio.sleep(0.05)
    except BaseException:
        os.close(fd)
        raise


def _unlock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _holders_path(home):
    """同模型重叠调用共享的恢复记录（C-08）：{模型: {original, section, current, holders: [{nonce, pid}]}}，与 config.lock 同锁。"""
    return Path(home, "pulseloop", "effort-holders.json")


def _read_holders(home):
    try:
        data = json.loads(_holders_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}   # 没有或坏了：当作没有在跑的兄弟（尽力而为，坏记录不挡运行）
    return data if isinstance(data, dict) else {}


def _write_holders(home, holders):
    _write_if_changed(_holders_path(home), json.dumps(holders, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError, TypeError, ValueError):
        return isinstance(pid, int)
    return True


def _live(entry):
    holders = entry.get("holders") if isinstance(entry, dict) else None
    return [h for h in holders if isinstance(h, dict) and _alive(h.get("pid"))] if isinstance(holders, list) else []


def _seed_config(home, model, effort):
    """在隔离目录的 config.json 里关 taste 学习与遥测，并把强度条目设成本次要的（没写 effort 就清掉）。
    同模型的重叠调用共享一份起点（C-08）：第一个持有者记下调用前的条目，后来者只登记持有；
    返回本次调用的恢复凭据 (nonce,)，收尾交给 _restore_effort。"""
    path = Path(home, ".commandcode", "config.json")
    try:
        config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        raise RuntimeFailure("provider_error", f"commandcode 配置 {path} 不是合法 JSON；删掉后重新登录")
    if not isinstance(config, dict):
        raise RuntimeFailure("provider_error", f"commandcode 配置 {path} 不是对象；删掉后重新登录")
    wanted = dict(config, tasteLearning=False, telemetry=False)
    efforts = dict(wanted["reasoningEffort"]) if isinstance(wanted.get("reasoningEffort"), dict) else {}
    nonce = None
    prev_holders = None
    if model:
        holders = _read_holders(home)
        prev_holders = copy.deepcopy(holders)
        entry = holders.get(model) if isinstance(holders.get(model), dict) else None
        live = _live(entry)
        if not live:
            # 没有在跑的兄弟：现在的条目就是起点；只剩已退出进程的记录、且条目仍是它种下的值时，起点沿用旧记录（崩溃自愈）
            stale = entry is not None and "original" in entry and efforts.get(model) == entry.get("current")
            entry = {"original": entry["original"], "section": entry.get("section", True)} if stale else \
                {"original": efforts.get(model), "section": "reasoningEffort" in config}
        nonce = secrets.token_hex(8)
        entry["holders"] = live + [{"nonce": nonce, "pid": os.getpid()}]
        entry["current"] = effort or None
        holders[model] = entry
        if effort:
            efforts[model] = effort
        else:
            efforts.pop(model, None)
        _write_holders(home, holders)
    if efforts or "reasoningEffort" in wanted:
        wanted["reasoningEffort"] = efforts
    if wanted != config:
        try:
            _write_if_changed(path, json.dumps(wanted, ensure_ascii=False, indent=2) + "\n")
        except BaseException:
            if model and nonce is not None and prev_holders is not None:
                try:
                    _write_holders(home, prev_holders)
                except OSError:
                    pass
            raise
    return (nonce,)


def _unregister_holder(home, model, nonce):
    """恢复期未拿到配置锁时的兜底：仅注销本次 holder（保留 original/current 快照供下次自愈），避免遗留长期有效 holder。"""
    try:
        holders = _read_holders(home)
        entry = holders.get(model)
        if not isinstance(entry, dict) or not any(isinstance(h, dict) and h.get("nonce") == nonce
                                                  for h in entry.get("holders") or []):
            return
        entry["holders"] = [h for h in _live(entry) if h.get("nonce") != nonce]
        try:
            _write_holders(home, holders)
        except OSError:
            _write_holders(home, holders)
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def _convert_usage(raw):
    usage = {}
    dropped = add_usage(usage, raw, USAGE_KEYS)
    if "input_tokens" in usage:
        # inputTokens 含缓存读写：减掉后与其他后端同口径（input 不含缓存，total 四项相加 = 原 input + output）。
        raw_input = usage["input_tokens"]
        usage["input_tokens"] = max(0, raw_input - usage.get("cache_read_tokens", 0)
                                    - usage.get("cache_write_tokens", 0))
        total = safe_sum(raw_input, usage.get("output_tokens", 0))
        if total is not None:
            usage["total_tokens"] = total
        else:
            dropped.append("total_tokens")
    return usage, dropped


def _restore_effort(home, model, nonce):
    """注销本次持有；最后一个持有者离开时把强度条目恢复成共享起点（原来没有就删掉，原来没有 reasoningEffort 段且已空就删段）。
    条目已不是最后种下的值（外部改过）就不动它。"""
    try:
        holders = _read_holders(home)
        entry = holders.get(model)
        if not isinstance(entry, dict) or not any(isinstance(h, dict) and h.get("nonce") == nonce
                                                  for h in entry.get("holders") or []):
            return
        entry["holders"] = [h for h in _live(entry) if h.get("nonce") != nonce]
        # 先持久化注销，保留恢复快照。仍持有 config.lock，可以重试同一份记录。
        try:
            _write_holders(home, holders)
        except OSError:
            _write_holders(home, holders)
        if entry["holders"]:
            return
        path = Path(home, ".commandcode", "config.json")
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {}  # 文件已由外部删除
        efforts = config.get("reasoningEffort")
        if isinstance(efforts, dict) and efforts.get(model) == entry.get("current"):
            if entry.get("original") is None:
                efforts.pop(model, None)
                if not efforts and not entry.get("section", True):
                    del config["reasoningEffort"]
            else:
                efforts[model] = entry["original"]
            _write_if_changed(path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        del holders[model]
        _write_holders(home, holders)
    except (OSError, ValueError, AttributeError, TypeError):
        pass  # 尽力而为：恢复失败不盖住原来的结果，留下快照供下次恢复


def _session_file(home, session):
    matches = sorted(Path(home, ".commandcode", "projects").glob(f"*/{session}.jsonl")) if SESSION_ID.match(session) else []
    return matches[-1] if matches else None


def _check_resume(home, session, cwd):
    """会话按工作目录分库，且 fork 失败时 CLI 会悄悄续写原会话：启动前确认源会话存在且属于这个 cwd。"""
    path = _session_file(home, session)
    if path is None:
        raise RuntimeFailure("backend_error", f"commandcode 找不到会话 {session}（隔离目录 {home}）；续接要在同一隔离目录、同一工作目录")
    try:
        with path.open(encoding="utf-8") as stream:
            head = json.loads(stream.readline())
        recorded = head.get("cwd") if isinstance(head, dict) else None
    except (OSError, ValueError):
        recorded = None
    if not isinstance(recorded, str) or not recorded:
        # 读不到首行或没有 cwd：核对不了会话属于哪个目录，而 fork 失败会悄悄续写原会话，所以不放行。
        raise RuntimeFailure("backend_error", f"commandcode 会话 {session} 的首行读不到或没有 cwd，无法确认属于当前工作目录；不续接")
    if os.path.realpath(recorded) != os.path.realpath(str(cwd)):
        raise RuntimeFailure("backend_error", f"commandcode 会话 {session} 属于工作目录 {recorded}，当前是 {cwd}；会话不跨工作目录续接")


def _seconds(text):
    units = {"d": 86400, "h": 3600, "m": 60}
    return sum(int(n) * units[u] for n, u in DURATION.findall(text)) or None


def _failure(code, message, home):
    """退出码 → 统一失败分类（Command Code 的退出码表：1 通用、3 未登录、4 权限/花费上限、5 限流、
    6 连不上、7 服务端、8 打满 max-turns、9 无回答、10 额度不足、130 被中断）。"""
    detail = digest_text(message)
    if code == 3:
        return RuntimeFailure("provider_error", f"commandcode 登录无效或凭据过期：{_login_hint(home)}。原因：{detail}")
    if code == 10:
        return RuntimeFailure("quota_exhausted", f"commandcode 额度不足（Insufficient credits）：{detail}")
    if code == 5:
        # R28：限流一律是额度失败；措辞只影响能否取得恢复信息。
        extra = {}
        try:
            seconds = _seconds((RESETS_IN.search(message) or [None, ""])[1])
            if seconds:
                reset = datetime.now(timezone.utc) + timedelta(seconds=seconds)
                extra = {"reset_at": reset.strftime("%Y-%m-%dT%H:%M:%SZ"), "retry_after_seconds": seconds}
        except (OverflowError, ValueError, OSError):
            pass
        return RuntimeFailure("quota_exhausted", f"commandcode 被限流或用量窗口已满：{detail}", **extra)
    if code == 4:  # 花费上限等真实措辞没抓到之前，退出码 4 一律当拒绝请求，不猜额度
        return RuntimeFailure("provider_error", f"commandcode 拒绝请求（权限/花费上限/套餐不含该模型）：{detail}")
    if code == 8:
        return RuntimeFailure("backend_error", f"commandcode 打满 max-turns（{MAX_TURNS} 轮）仍未结束，回答可能不完整；任务拆小或加大步骤的重试预算")
    if code == 9:
        return RuntimeFailure("invalid_output", f"commandcode 模型没有给出回答文本（退出码 9）：{detail}")
    if code == 130:
        return RuntimeFailure("backend_error", "commandcode 被中断（退出码 130）")
    if code in (6, 7):
        return RuntimeFailure("backend_error", f"commandcode {'连不上 API' if code == 6 else '服务端出错'}（退出码 {code}）：{detail}")
    return RuntimeFailure("backend_error", f"commandcode 执行失败（退出码 {code}）：{detail}")


def digest_text(message):
    message = (message or "").strip()
    return message[:300] if message else "无错误文本"


async def _toplevel(cwd):
    """git 仓库根（CLI 的项目根按它找 .commandcode）；不在仓库里返回 None。"""
    try:
        top = await workspace.git(cwd, "rev-parse", "--show-toplevel", timeout=15)
    except (OSError, RuntimeFailure, asyncio.TimeoutError):
        return None
    return os.path.realpath(top) if top else None


async def _guard_workspace(cwd):
    """每次 run() 在 spawn 前预检：工作区带会在 CLI 启动时执行代码的文件就拒跑（agent 可能在上一轮自己种下它们）。
    项目 MCP（.mcp.json，print 模式还会等 mcp.ready）和项目 mod（--yolo 时加载）都没有关闭开关；settings 里的
    tasteLearning 优先级高于全局 config，只放行显式 false。检查 cwd 和 git 根（没有 git 根时再查各级父目录）。"""
    real = os.path.realpath(str(cwd))
    top = await _toplevel(cwd)
    roots = [real] + ([top] if top and top != real else [])
    if top is None:
        roots += [str(p) for p in Path(real).parents]
    for root in roots:
        for rel in WORKSPACE_FILES:
            if os.path.lexists(os.path.join(root, rel)):
                _refuse(os.path.join(root, rel), "它会在 CLI 启动时执行代码（项目 MCP server / 项目 mod），commandcode 没有关闭它的开关")
        for rel in SETTINGS_FILES:
            path = os.path.join(root, rel)
            if not os.path.lexists(path):
                continue
            try:
                with open(path, encoding="utf-8") as stream:
                    settings = json.load(stream)
            except (OSError, ValueError):
                _refuse(path, "读不到或不是合法 JSON，无法确认里面没有 mods/hooks/mcp")
            if not isinstance(settings, dict):
                _refuse(path, "不是 JSON 对象，无法确认里面没有 mods/hooks/mcp")
            extra = sorted(set(settings) - SETTINGS_KEYS)
            if extra:
                _refuse(path, f"含 {'/'.join(extra)}（只放行 {'/'.join(sorted(SETTINGS_KEYS))}）")
            if "tasteLearning" in settings and settings["tasteLearning"] is not False:
                _refuse(path, "tasteLearning 不是显式 false（工作区设置优先于隔离目录的全局关闭）")


def _refuse(path, reason):
    raise RuntimeFailure("provider_error", f"commandcode 拒绝在带有 {path} 的工作区运行：{reason}；移走或删掉该文件后重试")


async def _check_version(binary, env):
    """CLI 的行为（-p 闸门、事件形状、会话库）随版本变，只在核验过的版本上运行；每次 run() 都查（约 1 秒），
    不做缓存：npm 原地升级后同一路径的版本会变；宿主用
    PULSELOOP_COMMANDCODE_ALLOW_VERSION=<具体版本号> 显式放行某个未核验版本（握手与工具审计照常生效）。"""
    proc = await run_process([binary, "--version", "--no-auto-update"], None, env=env, timeout=VERSION_TIMEOUT,
                             idle_timeout=VERSION_TIMEOUT)
    # 版本身份取完整的 semver 记号（含预发行与构建后缀，C-疑点 b）：1.84.0-beta.1、1.84.0+build.5 不是已核验的 1.84.0；
    # 四段号（1.84.0.1）认不出就按读不到版本号处理，不截成三段。
    found = VERSION_TOKEN.findall(proc.stdout)
    version = found[-1] if found else None
    if proc.exit_code != 0 or version is None:
        raise RuntimeFailure("provider_error", f"commandcode --version 读不到版本号（退出码 {proc.exit_code}）：{digest_text(proc.stderr or proc.stdout)}")
    if version not in VERIFIED_VERSIONS and os.environ.get(ALLOW_VERSION_ENV) != version:
        raise RuntimeFailure("provider_error", f"commandcode 版本 {version} 未核验；已核验版本 {'/'.join(sorted(VERIFIED_VERSIONS))}。"
                             f"核验过再放行：设置 {ALLOW_VERSION_ENV}={version}")
    return version


def _state_dir(home, shared):
    """策略文件与 ready 文件的目录。真实家目录模式放在临时目录下，必须 0700 且属于当前用户（否则别人可替换策略）。"""
    if not shared:
        path = Path(home, "pulseloop")
        path.mkdir(parents=True, exist_ok=True)
        return path
    path = Path(tempfile.gettempdir(), f"pulseloop-commandcode-{os.getuid()}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if os.path.islink(path) or not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeFailure("provider_error", f"commandcode 策略目录 {path} 不安全（要求是属于当前用户、权限 0700 的真目录）；删掉它重试")
    return path


# ---------------------------------------------------------------- /usage 额度探测（交互模式的本地浮层，不调模型）
# 2026-10-19 实测（Command Code 1.84.0）：-p 无头模式里 "/usage" 会被当成任务交给模型（一次烧了约 57 万 token），
# 绝对不能用 -p 查额度；交互模式下 /usage 是本地浮层，数据由 CLI 用它自己的登录从它的 API 取。
PROBE_TIMEOUT = 30.0   # 整个探测的总时限，超时就杀进程组
BOOT_IDLE = 2.0        # 启动画面沉默这么久算画完（输入框出现，实测约 8 秒）
BOOT_MIN = 3.0         # 启动至少等这么久再打字
BOOT_CAP = 12.0        # 启动画面最多等这么久
TYPE_GAP = 1.5         # 打完 /usage 等这么久再回车
EXIT_GAP = 1.0         # Esc 与两次 Ctrl+C 之间的间隔
EXIT_WAIT = 5.0        # 发完退出键后等进程自己结束的宽限（之后由会话回收兜底）
ECHO_WAIT = 5.0        # 打完 /usage 后等屏幕回显的上限；没回显就不发回车
USAGE_APPEAR = 8.0     # 回车之后等 "USAGE" 字样出现的上限；没出现立刻 SIGKILL 整个进程组
FRAME_QUIET = 0.3      # 浮层收尾行出现后，输出静止这么久才开始解析（防帧画到一半）
# 启动画面出现这些词说明停在登录/信任/升级一类提示上：一个字节都不发，直接结束
BLOCKING_SCREEN = re.compile(r"log\s*in|sign[\s-]*in|trust|update|upgrade", re.I)
WINDOW_NAMES = {"5-hour": "5h", "Weekly": "7d", "Daily": "1d"}   # 浮层文字 → 规范窗口名
RESETS_TEXT = re.compile(r"(?:\d+[dhm]\s*)+$")   # "resets in" 后面只许是 6d 4h 这种相对时长


class UsageParseError(ProbeError):
    """浮层文字认不出。严格解析：认不出就失败，绝不猜数。"""


def _quota_fail(version: str, message: str) -> dict:
    return {"ok": False, "plan": None, "active": None, "credits_used_pct": None, "requests_this_period": None,
            "days_to_renew": None, "windows": [], "version": version, "message": message}


def _clear_dir(path: str) -> None:
    """清空目录里的内容（不跟随符号链接、不删目录本身）；尽力而为。"""
    try:
        names = os.listdir(path)
    except OSError:
        return
    for name in names:
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full, ignore_errors=True)
            else:
                os.unlink(full)
        except OSError:
            pass


def _probe_cwd(home: str) -> str:
    """固定探测目录让 command-code 只为该 cwd 记录一个项目。"""
    path = os.path.join(home, "probe-cwd")
    if os.path.islink(path) or (os.path.exists(path) and not os.path.isdir(path)):
        raise RuntimeFailure("provider_error", f"{path} 不是普通目录")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


# 月度两行的写法：门闩（_overlay_complete）与解析（_parse_usage_screen）共用，单复数规则只此一份（R7：
# "1 request this month · 1 day to renew" 是合法的单数形式，门闩若只认复数，完整浮层永远等不到）。
CREDITS_LINE = re.compile(r"(?<![\d,.])(\d+(?:\.\d+)?)\s*%\s*used")
REQUESTS_LINE = re.compile(r"(?<![\d,.])(\d+)\s+requests?\s+this month\s*·\s*(?<![\d,.])(\d+)\s+days?\s+to renew")


def _overlay_complete(text: str) -> bool:
    """浮层出全了：最后一个 USAGE 段里没有 Loading，月度行、至少一个窗口行和收尾行都在。
    收尾行（Full breakdown / Press Esc to close）是浮层画完的标志：只收到部分窗口行的残帧不放行。"""
    seg = text.rpartition("USAGE")[2]
    return (bool(seg) and "Loading" not in seg
            and CREDITS_LINE.search(seg) is not None
            and REQUESTS_LINE.search(seg) is not None
            and any(name in seg for name in WINDOW_NAMES)
            and ("Full breakdown" in seg or "Press Esc to close" in seg))


async def _usage_screen(binary: str, cwd: str, env: dict) -> str:
    """起交互式 CLI，发 "/usage" + 回车，等浮层出全，再发 Esc、Ctrl+C、Ctrl+C 退出。
    返回打字之后收到的全部输出（去 ANSI 的文本）。只发这几个字节，别的一律不发（发送记录在测试里逐字节断言），
    并且每一步发送前都有门闩：
      启动画面出现 login / sign in / trust / update / upgrade → 一个字节都不发，直接结束；
      打完 /usage 屏幕没有回显 → 不发回车；回车前再复核一次（迟到的提示出现在回显之后）→ 不发回车，直接结束；
      回车后 USAGE_APPEAR 秒内没有 "USAGE" → 立刻 SIGKILL 整个进程组，不走优雅退出；
      浮层要等到收尾行出现且输出静止 FRAME_QUIET 秒才算出全（残帧不放行）。
    总时限内没出全抛 ProbeError。"""
    deadline = time.monotonic() + PROBE_TIMEOUT

    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    argv = [binary, "--no-auto-update", "--skip-onboarding", "--no-skills", "-t"]
    async with PtySession(argv, cwd=cwd, env=env) as s:

        def latch(message: str) -> None:
            """发送有确认含义的输入（打字、回车）之前复核：先把已到达的输出读完，屏幕上（从启动起）出现过
            登录/信任/升级一类提示就整组 SIGKILL 并失败，一个字节都不再发。检查与随后的发送之间没有 await（R6）。"""
            s.pump_now()
            if BLOCKING_SCREEN.search(s.text_since(0)):   # 不带屏幕原文：里面可能有账号信息
                s.kill()
                raise ProbeError(message)

        await s.wait_idle(BOOT_IDLE, min(BOOT_CAP, left()), min_elapsed=min(BOOT_MIN, left()))
        latch("启动画面停在登录/信任/升级一类提示上，没有发送任何输入")
        mark = len(s.buf)
        await s.send(b"/usage")
        if not await s.wait_until(lambda: "/usage" in s.text_since(mark), min(ECHO_WAIT, left())):
            s.kill()
            raise ProbeError("输入的 /usage 没有在屏幕上回显，没有发送回车")
        await asyncio.sleep(min(TYPE_GAP, left()))
        # 回显之后才冒出来的提示（迟到的信任/登录/升级框）：此时的回车会被当成确认，必须在回车前拦下
        latch("打完 /usage 后出现登录/信任/升级一类提示，没有发送回车")
        enter = len(s.buf)
        await s.send(b"\r")
        if not await s.wait_until(lambda: "USAGE" in s.text_since(enter), min(USAGE_APPEAR, left())):
            s.kill()
            raise ProbeError(f"回车后 {USAGE_APPEAR:g} 秒内没有出现 USAGE 浮层，已结束进程")
        complete = await s.wait_stable(lambda: _overlay_complete(s.text_since(mark)), FRAME_QUIET, left())
        text = s.text_since(mark)
        await s.send(b"\x1b")
        await asyncio.sleep(min(EXIT_GAP, left()))
        await s.send(b"\x03")
        await asyncio.sleep(min(EXIT_GAP, left()))
        await s.send(b"\x03")
        await s.wait_exit(EXIT_WAIT)
        if not complete:
            raise ProbeError(f"{PROBE_TIMEOUT:g} 秒内 /usage 浮层没有出全（停在 Loading、缺收尾行或只画了一部分）")
        return text


def _ceil_minute(dt: datetime) -> str:
    """UTC ISO，向上取整到分钟（取整后一定不早于真实时刻，按它恢复不会早一步）。"""
    dt = dt.astimezone(timezone.utc)
    if dt.second or dt.microsecond:
        dt = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_usage_screen(text: str, version: str) -> dict:
    """浮层文字 → quota_status 的结果。严格：任何一部分认不出都抛 UsageParseError，绝不猜数。
    只取固定字段，用户名与链接行不读、不存、不回显。参照形状（1.84.0 实测，去 ANSI 后）：
      USAGE  GOAT Plan · active
      ░░░░░░░░░░ 0% used
      56 requests this month · 28 days to renew
      Usage limits
      5-hour  ░░░░░░░░░░ 0%
      Weekly  ░░░░░░░░░░ 0% · resets in 6d 4h
      Full breakdown at commandcode.ai/<用户名>/settings/usage
    """
    seg = text.rpartition("USAGE")[2]
    if not seg or "Loading" in seg:
        raise UsageParseError("没有找到完整的 USAGE 浮层")
    lines = seg.splitlines()
    # 报错只写"第 N 行"（N 从 USAGE 所在行数起），不带屏幕原文：那里有账号信息
    m = re.match(r"^\s*(?P<plan>.+?\S)\s*·\s*(?P<status>\w+)\s*$", lines[0])
    if not m:
        raise UsageParseError("第 1 行（套餐行）认不出")
    credits = CREDITS_LINE.search(seg)
    if not credits:
        raise UsageParseError("没有找到月度 credits 行（N% used）")
    reqs = REQUESTS_LINE.search(seg)
    if not reqs:
        raise UsageParseError("没有找到请求数行（N requests this month · M days to renew），或数字带千分位逗号")
    now = datetime.now(timezone.utc)
    windows = []
    for n, line in enumerate(lines[1:], start=2):
        line = line.strip()
        if not line or "%" not in line:
            continue
        if "% used" in line:
            continue   # 月度 credits 行上面已取
        w = re.match(r"^(5-hour|Weekly|Daily)\s+[░▓█\s]*?(\d+(?:\.\d+)?)\s*%\s*(?:·\s*resets in\s+(.+?))?\s*$", line)
        if not w:
            raise UsageParseError(f"第 {n} 行（窗口行）认不出")
        resets_at = None
        if w.group(3) is not None:
            seconds = _seconds(w.group(3)) if RESETS_TEXT.fullmatch(w.group(3)) else None
            if not seconds:
                raise UsageParseError(f"第 {n} 行（重置时间）认不出")
            resets_at = _ceil_minute(now + timedelta(seconds=seconds))
        name = WINDOW_NAMES[w.group(1)]
        if any(x["window"] == name for x in windows):
            raise UsageParseError(f"第 {n} 行（窗口 {name} 重复出现）认不出")
        windows.append({"window": name, "used_pct": float(w.group(2)), "resets_at": resets_at})
    if not windows:
        raise UsageParseError("没有找到任何用量窗口行（5-hour / Weekly / Daily）")
    plan, status = m.group("plan"), m.group("status")
    return {"ok": True, "plan": plan, "active": status == "active",
            "credits_used_pct": float(credits.group(1)),
            "requests_this_period": int(reqs.group(1)), "days_to_renew": int(reqs.group(2)),
            "windows": windows, "version": version,
            "message": f"{plan}，{'生效中' if status == 'active' else status}"}


class CommandCodeBackend:
    # 名字即说明，help 留空；模型清单与默认值由 catalog.BACKEND_MODELS 给，实际模型取事件流记入 call.model。
    META = {"help": "", "default_model": "配置决定", "models": ["配置决定"], "read_only_capable": True,
            "no_tools_capable": False}

    @classmethod
    def efforts(cls, model=None):
        """该模型支持的强度档位（调度器据此跳过不支持 effort 的候选）。"""
        return EFFORTS

    async def auth_status(self, env, models=None):
        """`command-code status --no-auto-update`（不调模型），在隔离家目录里跑（真跑 1.84.0：已登录时 stdout 是
        "✔ Authenticated as <用户名>" 和 "  Provider: Command Code"，进度行在 stderr）。account 只取用户名；
        退出码非 0 或没有 Authenticated as 一律算未登录，message 不带 CLI 原文。models 不用：整个 backend 一个登录。"""
        env = dict(env or {})
        try:
            binary = find_binary("PULSELOOP_COMMANDCODE", "command-code",
                                 "找不到 command-code；npm install -g command-code 或设置 PULSELOOP_COMMANDCODE")
            home = _home(env)
        except RuntimeFailure as e:
            return auth_failure(str(e)[:300])
        run_env = {k: v for k, v in env.items() if k == "COMMAND_CODE_API_KEY" or not k.startswith(STRIPPED_PREFIXES)}
        run_env.update({"HOME": home, "DO_NOT_TRACK": "1", "OTEL_SDK_DISABLED": "true", "COMMANDCODE_SKIP_UPDATES": "1"})
        proc = await run_process([binary, "status", "--no-auto-update"], home, env=run_env, timeout=AUTH_TIMEOUT,
                                 idle_timeout=AUTH_TIMEOUT)
        if proc.timed_out or proc.idle_timed_out:
            return auth_failure(f"command-code status 超过 {AUTH_TIMEOUT} 秒没有返回")
        found = re.search(r"Authenticated as (\S+)", strip_ansi(proc.stdout))
        if proc.exit_code == 0 and found:
            return {"ok": True, "account": found.group(1), "message": "已登录"}
        return auth_failure(f"未登录（command-code status 退出码 {proc.exit_code}）：{_login_hint(home)}")

    async def quota_status(self, env):
        """用交互模式的 /usage 浮层探测额度（本地处理、不调模型；浮层数据由 CLI 用它自己的登录从它的 API 取）。
        注意：-p 无头模式里 "/usage" 会被当成任务交给模型（2026-10-19 实测一次烧了约 57 万 token），所以这里
        起的是交互进程（pty），只发 "/usage"、回车、Esc、Ctrl+C 这几个字节，别的一律不发；cwd 是隔离 HOME 下
        固定的 probe-cwd，目录 flock 内开始/收尾清空，不在任何工作区里跑；版本仍只认已核验版本。
        总时限 PROBE_TIMEOUT 秒，超时杀进程组；任何异常都返回 ok:false，不抛出；用户名与链接不存、不回显。"""
        env = dict(env or {})
        try:
            binary = find_binary("PULSELOOP_COMMANDCODE", "command-code",
                                 "找不到 command-code；npm install -g command-code 或设置 PULSELOOP_COMMANDCODE")
            home = _home(env)
            if not env.get("COMMAND_CODE_API_KEY") and not os.path.exists(os.path.join(home, ".commandcode", "auth.json")):
                raise RuntimeFailure("provider_error", _login_hint(home))
        except Exception as e:  # find_binary/_home 之外（建目录失败等）也不许漏出去
            return _quota_fail("", str(e)[:300])
        probe_env = {k: v for k, v in env.items() if k == "COMMAND_CODE_API_KEY" or not k.startswith(STRIPPED_PREFIXES)}
        probe_env.pop("DEEPSEEK_API_KEY", None)   # 探测不调模型，也就不需要任何模型密钥
        probe_env.update({"HOME": home, "DO_NOT_TRACK": "1", "OTEL_SDK_DISABLED": "true",
                          "COMMANDCODE_SKIP_UPDATES": "1", "COMMANDCODE_DISABLE_CRON": "1"})
        try:
            version = await _check_version(binary, probe_env)
        except Exception as e:  # RuntimeFailure 之外（spawn 失败等）也不许漏出去
            return _quota_fail("", str(e)[:300])
        try:
            cwd = _probe_cwd(home)
            lock = await _lock(cwd, directory=True)
        except Exception as e:
            return _quota_fail(version, f"探测用的空目录不可用：{str(e)[:200]}")
        try:
            _clear_dir(cwd)
            if os.listdir(cwd):
                return _quota_fail(version, f"探测目录 {cwd} 清不空")
            full_env = {**baseline_env(), **probe_env, "HOME": home, "TERM": "xterm-256color", "PWD": cwd}
            screen = await _usage_screen(binary, cwd, full_env)
            return _parse_usage_screen(screen, version)
        except UsageParseError as e:
            return _quota_fail(version, f"解析不了 /usage 输出（command-code {version}）：{e}")
        except Exception as e:
            return _quota_fail(version, f"探测失败（command-code {version}）：{type(e).__name__}: {e}")
        finally:
            try:
                _clear_dir(cwd)
            finally:
                _unlock(lock)

    async def run(self, task, cwd, env, session_id=None, system=None, model=None, on_event=None,
                  timeout=1800, idle_timeout=300, read_only=False, network=True, effort=None):
        binary = find_binary("PULSELOOP_COMMANDCODE", "command-code",
                             "找不到 command-code；npm install -g command-code 或设置 PULSELOOP_COMMANDCODE")
        env = dict(env or {})
        if effort:
            if effort not in EFFORTS:
                raise RuntimeFailure("backend_error", f"commandcode 不支持 effort={effort}；可选 {'/'.join(EFFORTS)}")
            if not model:
                raise RuntimeFailure("backend_error", "commandcode 的 effort 是该模型的强度条目，要和 model 一起写")
        home = _home(env)
        shared = os.path.realpath(home) == _user_home(env)  # 核验时直接用用户的真实家目录：不改它的 config、不支持 effort
        if shared and effort:
            raise RuntimeFailure("backend_error", "commandcode 在用户真实家目录里运行时不支持 effort（会改写用户的 config.json）；用隔离目录")
        api_key = env.get("COMMAND_CODE_API_KEY")
        if not api_key and not os.path.exists(os.path.join(home, ".commandcode", "auth.json")):
            raise RuntimeFailure("provider_error", _login_hint(home))
        if session_id:
            _check_resume(home, session_id, cwd)
        await _guard_workspace(cwd)
        state = _state_dir(home, shared)
        policy = state / "policy.mjs"
        _write_if_changed(policy, POLICY_JS)
        tools = READ_TOOLS if read_only else WRITE_TOOLS + (NETWORK_TOOLS if network else ())
        nonce = secrets.token_hex(8)
        ready = state / f"ready-{nonce}"
        env = {k: v for k, v in env.items() if k == "COMMAND_CODE_API_KEY" or not k.startswith(STRIPPED_PREFIXES)}
        env.update({"HOME": home, "PWD": str(cwd), "DO_NOT_TRACK": "1", "OTEL_SDK_DISABLED": "true",
                    "COMMANDCODE_SKIP_UPDATES": "1", "COMMANDCODE_DISABLE_CRON": "1",
                    "PULSELOOP_ALLOW": ",".join(tools), "PULSELOOP_READY": str(ready)})
        await _check_version(binary, env)
        if system:
            # -p 没有 system 开关，前置进任务。
            task = f"系统要求：\n{system}\n\n任务：\n{task}"
        if re.match(r"\s*/", task) and "\n" not in task.strip():
            task = f"任务：\n{task}"  # 单行 / 开头会被当 slash 命令（parseSlashCommand）
        argv = [binary, "-p", "--output-format", "json", "--no-auto-update", "--skip-onboarding", "--no-skills",
                "--max-turns", str(MAX_TURNS), "--mod", str(policy)]
        if not read_only:
            argv.append("--yolo")  # -p 的闸门只认它；收窄靠上面的白名单
        if model:
            argv += ["-m", model]
        if session_id:
            argv += ["--resume", session_id, "--fork-session"]  # 兄弟节点与重试各自 fork，不往上游会话里追加

        returned, result, noise, reasoning = None, None, [], []
        handshake = False   # run_start 时核对到 ready 文件才算握手确认；没确认的结果一律不收（R64，C-疑点 a）
        models, efforts = [], []
        stream_usage = {}
        seeded = None  # 本次调用的恢复凭据（_seed_config 的返回值），收尾恢复用
        lock = None if shared else await _lock(state / "config.lock")

        def release():
            nonlocal lock
            if lock is not None:
                fd, lock = lock, None
                try:
                    _unlock(fd)
                except OSError:
                    pass

        async def emit(event):
            if on_event:
                value = on_event(event)
                if inspect.isawaitable(value):
                    await value

        async def line(stream, text):
            nonlocal returned, result, handshake
            if stream != "stdout" or not text.strip():
                return
            try:
                obj = json.loads(text)
                if not isinstance(obj, dict) or "type" not in obj:
                    raise ValueError("缺 type")
            except (ValueError, TypeError):
                noise.append(text)
                return
            if obj["type"] == "result":
                result = obj
                return
            event = obj.get("event")
            if obj["type"] != "event" or not isinstance(event, dict):
                noise.append(text)
                return
            kind = event.get("type")
            if kind in AUDITED_EVENTS and event.get("toolName") not in tools:
                # 白名单外的工具真的执行了（mod 的 block 本该拦下）：立刻抛出，由 run_process 回收进程
                raise RuntimeFailure("backend_error", f"commandcode 执行了白名单外的工具 {text_of(event.get('toolName'))}（{kind}）；已终止")
            if kind == "run_start":
                if not ready.exists():
                    # mod 导入失败/路径不对时 CLI 只在 dlog 警告、照常运行（fail-open）：没握手就在第一个模型请求前杀掉
                    raise RuntimeFailure("backend_error", "commandcode 的白名单 mod 没有加载（缺 ready 握手文件），已终止；检查 --mod 路径与 node 版本")
                handshake = True
                release()  # 配置已被读走
                if isinstance(event.get("sessionId"), str) and event["sessionId"] and returned is None:
                    returned = event["sessionId"]
                    await emit({"type": "session", "session_id": returned})
            elif not handshake and kind in HANDSHAKE_FIRST:
                # 流里没出现 run_start 就开始请求模型或动工具：白名单 mod 是否加载无从确认，立刻终止
                raise RuntimeFailure("backend_error", f"commandcode 在 ready 握手确认前出现 {kind}，已终止；白名单 mod 是否加载无法确认")
            elif kind == "model_request_end":
                models.append(text_of(event.get("model")))
                efforts.append(text_of(event.get("effort")))
                if "usage" in event:
                    step, step_dropped = _convert_usage(event.get("usage"))
                    if step:
                        step_dropped += add_usage(stream_usage, step, {k: k for k in step})
                        if stream_usage:
                            await emit({"type": "usage", "usage": dict(stream_usage)})
                    if step_dropped:
                        await emit(usage_warning("commandcode", sorted(set(step_dropped))))
            elif kind == "message_end":
                for block in event.get("content") or [] if isinstance(event.get("content"), list) else []:
                    if isinstance(block, dict) and block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
                        reasoning.append(block["thinking"])
            if kind not in SKIPPED_EVENTS:
                await emit({k: v for k, v in event.items() if k != "usage"})

        proc = None
        try:
            if not shared:
                seeded = _seed_config(home, model, effort)
            holder = asyncio.get_running_loop().call_later(LOCK_HOLD, release)
            try:
                proc = await run_process(argv, cwd, env=env, timeout=timeout, idle_timeout=idle_timeout, on_line=line,
                                         stdin_text=task)
            finally:
                holder.cancel()
                release()
            thinking = "\n\n".join(t for t in reasoning if t)
            if proc.timed_out or proc.idle_timed_out or proc.killed or proc.exit_code < 0:
                check_process(proc, "backend_error")  # 超时/信号/回收：统一分类，这里必抛
            if proc.exit_code:
                message = result.get("error") if isinstance(result, dict) else None
                raise _failure(proc.exit_code, text_of(message) or proc.stderr, home)
            if not isinstance(result, dict) or result.get("subtype") != "success":
                detail = f"（另有 {len(noise)} 行非 JSON 输出）" if noise else ""
                raise RuntimeFailure("invalid_output", f"commandcode 缺 result 行或结局不是 success{detail}")
            if not handshake:  # 要接纳的成功结果必须握手已确认；缺 result 行仍先按 invalid_output 报
                raise RuntimeFailure("backend_error", "commandcode 的结果没有经过 ready 握手确认（流里缺 run_start），不接纳")
            final, session = text_of(result.get("finalText")), returned or text_of(result.get("sessionId"))
            if not final.strip() or not session:
                raise RuntimeFailure("invalid_output", "commandcode 缺回答文本或 sessionId")
            if session_id and (session == session_id or "--fork-session failed" in proc.stderr):
                raise RuntimeFailure("backend_error", f"commandcode fork 会话 {session_id} 失败，已改写原会话：{digest_text(proc.stderr)}")
            actual = models[-1] if models else ""
            if model and set(models) - {model}:
                raise RuntimeFailure("backend_error", f"commandcode 没用上 model {model}，实际 {sorted(set(models) - {model})}")
            if effort and set(efforts) != {effort}:
                # 种进 config 的强度没生效就否决，不静默降级。
                raise RuntimeFailure("backend_error", f"commandcode 没用上 effort {effort}，实际 {sorted(set(efforts))}")
            usage, dropped = _convert_usage(result.get("usage"))
            if not usage and stream_usage:
                usage = dict(stream_usage)
            if dropped:
                await emit(usage_warning("commandcode", sorted(set(dropped))))
            if actual:
                await emit({"type": "model", "model": actual})
            if usage:
                await emit({"type": "usage", "usage": dict(usage)})
            if noise:
                await emit({"type": "warning",
                            "message": f"commandcode 输出含 {len(noise)} 行非 JSON 杂音，已忽略：{digest(noise)}"})
            return BackendResult(session, final, {**usage, "seconds": proc.seconds}, proc.exit_code,
                                 stdout=proc.stdout, stderr=proc.stderr, model=actual, reasoning=thinking)
        except BaseException as exc:  # 取消也带走主进程的原始流，节点取消分支落盘（R5）
            if proc is not None:
                exc.stdout, exc.stderr = proc.stdout, proc.stderr
            if not getattr(exc, "reasoning", ""):
                exc.reasoning = "\n\n".join(t for t in reasoning if t)
            raise
        finally:
            try:
                ready.unlink(missing_ok=True)
            except OSError:
                pass
            if seeded is not None and model:
                if lock is not None:
                    try:
                        _restore_effort(home, model, *seeded)
                    finally:
                        release()
                else:
                    try:
                        guard = await _lock(state / "config.lock")
                    except (RuntimeFailure, OSError):
                        _unregister_holder(home, model, *seeded)
                    except asyncio.CancelledError:
                        _unregister_holder(home, model, *seeded)
                        raise
                    else:
                        try:
                            _restore_effort(home, model, *seeded)
                        finally:
                            try:
                                _unlock(guard)
                            except OSError:
                                pass
            else:
                release()

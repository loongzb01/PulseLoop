"""入口：python3 -m pulseloop.interfaces.tui [design|run|demo] ...（cli 已挂接 `pulseloop tui ...`）。

启动即失败（loop 读不了、日志半行、服务返回 invalid）时界面直接退出：stdout 落一个 response
JSON（ok=false、errors 带服务给的 code），进程非 0——错误 1、未预期异常 2，与 cli 约定一致；入口画面（不带模式）
的任何未处理异常落成 EXCEPTION，退出码 1。cli 的 tui 命令拿到的就是这个 SystemExit 退出码，stdout 仍只有这一个
response。正常按 q 退出是 0。参数写错（含值以 - 开头被误当选项）→ BAD_ARGS response 退出 1，不出 argparse usage；
-h / --help → ok=true 的 response，result.usage 列出四种用法。
Textual 从 stdin 读键、往 stderr 画屏：两者有一个不是 tty（脚本、管道、2>文件）就画不出或拿不到按键，
启动前报 NO_TTY 退出 1，不挂起；stdout 只收 response，可以接管道。
"""
from __future__ import annotations

import argparse
import json
import math
import sys

NO_SUMMARY = {"nodes": 0, "edges": 0, "valid": False}
USAGE = {
    "": "pulseloop tui    入口画面（试验）：/ 选 loop，名字=值 改变量，空行起跑",
    "design": "pulseloop tui design --loop 路径    设计态：波次、explain、simulate 预计路径",
    "run": "pulseloop tui run --loop 路径 --repo 仓库 [--var k=v]... [--run-root 目录]    运行态：跑 loop，暂停时按键回答",
    "demo": "pulseloop tui demo 来源 [--speed x]    回放 events.jsonl 或运行目录",
}
OPTIONS = {"design": ("--loop",), "run": ("--loop", "--repo", "--var", "--run-root"), "demo": ("--speed",)}
NEED = {"design": ("loop",), "run": ("loop", "repo"), "demo": ("source",)}
HELP = ("-h", "--help")


class Usage(Exception):
    """参数写错：BAD_ARGS response，退出 1。"""

    def __init__(self, message: str, mode: str = "") -> None:
        super().__init__(message)
        self.error = {"code": "BAD_ARGS", "message": message, "at": "tui", "fix": USAGE[mode].split("    ")[0]}


class Help(Exception):
    """-h / --help：用法说明。"""


def parse(argv: list[str]) -> argparse.Namespace:
    """模式 + 选项。带值选项总把下一个词当值（文件名可以以 - 开头），也认 --选项=值。"""
    if not argv or argv[0] in HELP:
        raise Help
    mode = argv[0]
    if mode not in OPTIONS:
        raise Usage(f"tui 的模式只有 design / run / demo（不带模式是入口画面），没有 {mode!r}")
    ns = argparse.Namespace(mode=mode, loop=None, repo=None, var=[], run_root=None, source=None, speed=20.0)
    rest, i = list(argv[1:]), 0
    while i < len(rest):
        tok = rest[i]
        name, eq, inline = tok.partition("=")
        if tok in HELP:
            raise Help
        if name in OPTIONS[mode]:
            if eq:
                value = inline
            elif i + 1 < len(rest):
                i += 1
                value = rest[i]
            else:
                raise Usage(f"tui {mode} 的 {name} 缺值", mode)
            key = name[2:].replace("-", "_")
            if key == "var":
                ns.var.append(value)
            elif key == "speed":
                try:
                    ns.speed = float(value)
                except ValueError:
                    ns.speed = math.nan
                if not math.isfinite(ns.speed) or ns.speed < 0:
                    raise Usage(f"--speed 要一个非负数，收到 {value!r}", mode)
            else:
                setattr(ns, key, value)
        elif tok.startswith("--"):
            raise Usage(f"tui {mode} 不认识选项 {name}", mode)
        elif mode == "demo" and ns.source is None:
            ns.source = tok          # 来源可以以 - 开头
        else:
            raise Usage(f"tui {mode} 多了参数 {tok!r}", mode)
        i += 1
    missing = [k for k in NEED[mode] if not getattr(ns, k)]
    if missing:
        raise Usage(f"tui {mode} 缺 {'、'.join(missing)}", mode)
    return ns


def build(args: argparse.Namespace):
    from .app import PulseApp   # 晚 import：--help 不必加载 Textual
    if args.mode == "design":
        return PulseApp("design", loop_path=args.loop)
    if args.mode == "run":
        from pulseloop.services.run import RunOptions   # 晚 import：只校验参数（cli tui）不加载 services
        from ..cli import CliError, _vars
        try:
            values = _vars({"var": args.var} if args.var else {})
        except CliError as e:
            fail([e.error], 1)
        opts = RunOptions(repo=args.repo, run_root=args.run_root, vars=values, cleanup=True)
        return PulseApp("run", loop_path=args.loop, options=opts)
    return PulseApp("demo", source=args.source, speed=args.speed)


def emit(payload: dict) -> None:
    # stdout 是终端时先换行，免得接在画面残留后面；管道里恰好一行 JSON
    lead = "\n" if sys.stdout.isatty() else ""
    sys.stdout.write(lead + json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
    sys.stdout.flush()


def fail(errors: list, code: int) -> None:
    """致命失败：stdout 一个 response（ok=false），SystemExit 带非 0 码；cli 透传同一退出码。"""
    emit({"ok": False, "result": None, "errors": errors, "next": [], "summary": dict(NO_SUMMARY)})
    raise SystemExit(code)


def help_response() -> None:
    emit({"ok": True, "result": {"mode": "help", "usage": list(USAGE.values())}, "errors": [], "next": [],
          "summary": dict(NO_SUMMARY)})
    raise SystemExit(0)


def has_tty() -> bool:
    """Textual 的驱动从 stdin 读键、往 sys.__stderr__ 画屏；stdout 不参与。"""
    err = sys.__stderr__
    return sys.stdin.isatty() and err is not None and err.isatty()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = None
    if argv:
        try:
            args = parse(argv)
        except Help:
            help_response()
        except Usage as e:
            fail([e.error], 1)
    return run_parsed(args)


def run_parsed(args: argparse.Namespace | None) -> int:
    entry = args is None
    if entry:
        from .entry import Entry   # 缺省子命令：入口画面
        app = Entry()
    else:
        app = build(args)
    if not has_tty():
        fail([{"code": "NO_TTY", "at": "", "fix": "",
               "message": "TUI 需要交互终端（stdin 与画屏用的 stderr 都是 tty）；"
                          "脚本或管道环境请用 pulseloop demo 回放或 CLI 命令"}], 1)
    try:
        app.run()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - 界面自身崩溃也落成 response
        fail([{"code": "EXCEPTION", "message": f"{type(e).__name__}: {e}", "at": "", "fix": ""}], 2)
    if app.fatal:   # 入口画面一律 1；直连模式的未预期异常 2
        fail(app.fatal, 1 if entry else 2 if any(e.get("code") == "EXCEPTION" for e in app.fatal) else 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

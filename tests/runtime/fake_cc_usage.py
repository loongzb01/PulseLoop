#!/usr/bin/env python3
"""离线 command-code 交互模式回放：只服务 /usage 额度探测测试（tests/runtime/test_usage_probe.py），不调模型。

探测环境只放行白名单变量，所以配置走隔离 HOME 里的文件（HOME 由后端换成隔离目录，顺带验证隔离生效）：
  --version --no-auto-update：打印 <HOME>/fake-version 的内容（缺省 1.84.0）。
  交互模式（-t，无 -p）：打印启动画面；stdin 设 raw 模式逐字节读，收到的字节随时记进 <HOME>/record.json
  （JSON：argv、home、cwd、term 等环境、stdin 的 hex，被杀掉也能留下已收到的部分）；收到 "/usage\r" 后按
  <HOME>/fake-mode（缺省 normal）输出浮层（带 ANSI 与 Loading 阶段）；Esc 忽略，收满两个 Ctrl+C 退出 0。
  回显：收到的可打印字节原样回显到屏幕（像真 TUI 的输入框），no-echo 模式不回显。
  模式：normal（带 resets）/ daily（多一个 Daily 窗口）/ loading（Loading 永不结束）/ garbled（格式变了）
  / logged-out（收到回车后没有 USAGE，只有登录提示）/ partial（只画出 5-hour 行，没有收尾行）
  / boot-login、boot-trust、boot-update（启动画面就停在登录/信任/升级提示上）/ no-echo（不回显输入）
  / no-usage（回车后什么都不画）
  / late-trust、late-login、late-update（启动画面正常，打完 /usage 回显之后才冒出信任/登录/升级提示；
    这时再收到回车会在 <HOME>/confirmed 记下"提示被确认了"）/ singular（单数：1 request · 1 day）。
"""
import json
import os
import pathlib
import select
import sys
import time

home = pathlib.Path(os.environ["HOME"])
args = sys.argv[1:]
if args[:1] == ["--version"]:
    assert "--no-auto-update" in args, args  # 查版本也不许触发 CLI 自带的后台升级
    version_file = home / "fake-version"
    print(version_file.read_text().strip() if version_file.exists() else "1.84.0")
    sys.exit(0)

assert "-p" not in args and "-t" in args, args  # 探测必须是交互模式：-p 里 /usage 会被当成任务交给模型
for flag in ("--no-auto-update", "--skip-onboarding", "--no-skills"):
    assert flag in args, args

record_path = home / "record.json"
record = {"argv": args, "home": str(home), "cwd": os.getcwd(), "term": os.environ.get("TERM"),
          "skip_updates": os.environ.get("COMMANDCODE_SKIP_UPDATES"), "track": os.environ.get("DO_NOT_TRACK"),
          "otel": os.environ.get("OTEL_SDK_DISABLED"), "deepseek_key": os.environ.get("DEEPSEEK_API_KEY"),
          "stdin_hex": ""}
got = bytearray()


def flush_record():
    record["stdin_hex"] = bytes(got).hex()
    record_path.write_text(json.dumps(record))


OVERLAY = {
    "normal": ("USAGE  GOAT Plan · active\n"
               "\x1b[36m░░░░░░░░░░\x1b[0m 0% used\n"
               "56 requests this month · 28 days to renew\n"
               "Usage limits\n"
               "5-hour  \x1b[36m░░░░░░░░░░\x1b[0m 12%\n"
               "Weekly  \x1b[36m░░░░░░░░░░\x1b[0m 40% · resets in 6d 4h\n"
               "Full breakdown at commandcode.ai/tester/settings/usage\n"),
    "daily": ("USAGE  GOAT Plan · active\n"
              "░░░░░░░░░░ 3.5% used\n"
              "12 requests this month · 9 days to renew\n"
              "Usage limits\n"
              "5-hour  ░░░░░░░░░░ 12%\n"
              "Daily  ░░░░░░░░░░ 5% · resets in 2h 10m\n"
              "Weekly  ░░░░░░░░░░ 40% · resets in 6d 4h\n"
              "Full breakdown at commandcode.ai/tester/settings/usage\n"),
    "garbled": ("USAGE  GOAT Plan · active\n"
                "░░░░░░░░░░ 0% used\n"
                "56 requests this month · 28 days to renew\n"
                "Usage limits\n"
                "5-hour  ░░░░░░░░░░ 12%\n"
                "Weekly  ░░░░░░░░░░ 40% · resets in soon\n"
                "Full breakdown at commandcode.ai/tester/settings/usage\n"),   # 重置时间措辞变了：绝不猜数
    "singular": ("USAGE  Solo Plan · active\n"
                 "░░░░░░░░░░ 2% used\n"
                 "1 request this month · 1 day to renew\n"
                 "Usage limits\n"
                 "5-hour  ░░░░░░░░░░ 1%\n"
                 "Weekly  ░░░░░░░░░░ 3% · resets in 1d 2h\n"
                 "Full breakdown at commandcode.ai/tester/settings/usage\n"),
    "partial": ("USAGE  GOAT Plan · active\n"
                "░░░░░░░░░░ 0% used\n"
                "56 requests this month · 28 days to renew\n"
                "Usage limits\n"
                "5-hour  ░░░░░░░░░░ 12%\n"),   # 帧被截断：缺 Weekly 和收尾行
}
BOOT = {"boot-login": "Please login to continue.\n", "boot-trust": "Do you trust the files in this folder?\n",
        "boot-update": "A new version is available. Update now?\n"}
LATE = {"late-trust": "\nDo you trust the files in this folder? Press Enter to continue.\n",
        "late-login": "\nSession expired. Press Enter to log in again.\n",
        "late-update": "\nUpdate available. Press Enter to upgrade now.\n"}


def write(text):
    sys.stdout.write(text)
    sys.stdout.flush()


mode_file = home / "fake-mode"
mode = mode_file.read_text().strip() if mode_file.exists() else "normal"
flush_record()
write("\x1b[2J\x1b[HCommand Code 1.84.0\n" + BOOT.get(mode, "❯ \n"))   # 启动画面（清屏 + 输入框）

import termios
import tty

tty.setraw(sys.stdin.fileno())   # 与真实 CLI 一样自己收字节：Ctrl+C 是字节 \x03 不是信号

sent = False
ctrl_c = 0
while True:
    r, _, _ = select.select([0], [], [], 0.1)
    if not r:
        continue
    chunk = os.read(0, 1024)
    if not chunk:
        break
    got += chunk
    flush_record()
    if mode != "no-echo":
        write("".join(chr(b) for b in chunk if 32 <= b < 127))   # 回显可打印字符（输入框里看到自己打的字）
    if mode in LATE and bytes(got) == b"/usage":
        write(LATE[mode])   # 回显之后才出现的提示：此时的回车就是"确认"
    if mode in LATE and b"\r" in chunk:
        (home / "confirmed").write_text(mode)
    if not sent and b"/usage\r" in bytes(got):
        sent = True
        if mode == "no-usage" or mode in LATE:
            pass
        elif mode == "logged-out":
            write("\x1b[2J\x1b[HSign in to Command Code to continue.\n")
        else:
            write("\x1b[2J\x1b[HUSAGE\n  Loading…\n")
            if mode != "loading":
                time.sleep(0.3)
                write("\x1b[2J\x1b[H" + OVERLAY[mode])
    ctrl_c += chunk.count(b"\x03")
    if ctrl_c >= 2:
        break
flush_record()

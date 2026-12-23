#!/usr/bin/env python3
"""离线假 agy-cloud：模拟 agy 1.6.0 `--remote-agent -i` 的 PTY TUI、远端 Git 同步分支操作与 Ctrl+C 退出脚注。"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

CONV_ID = "00000000-0000-4000-8000-000000000001"


def parse_args(argv):
    assert "--remote-agent" in argv, argv
    assert "--mode" in argv and argv[argv.index("--mode") + 1] == "auto", argv
    assert "--dangerously-skip-permissions" in argv, argv
    assert "-p" not in argv and "--print" not in argv, argv
    assert not any(k.startswith("ANTIGRAVITY_") for k in os.environ), [k for k in os.environ if k.startswith("ANTIGRAVITY_")]
    model = argv[argv.index("--model") + 1] if "--model" in argv else ""
    effort = argv[argv.index("--effort") + 1] if "--effort" in argv else ""
    project = argv[argv.index("--project") + 1] if "--project" in argv else ""
    conv = argv[argv.index("--conversation") + 1] if "--conversation" in argv else ""
    prompts = [a[3:] for a in argv if a.startswith("-i=")]
    assert len(prompts) == 1, argv
    return {"model": model, "effort": effort, "project": project, "conversation": conv, "prompt": prompts[0]}


def record_call(info):
    log = os.environ.get("FAKE_AGY_CLOUD_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(info, ensure_ascii=False) + "\n")


def extract_sync(prompt):
    m_url = re.search(r"origin\s+'([^']+)'", prompt)
    m_fetch = re.search(r"git fetch --quiet origin (refs/heads/[^\s`]+)", prompt)
    m_push = re.search(r"HEAD:(refs/heads/[^\s`]+)", prompt)
    m_sha = re.search(r"必须等于 `([0-9a-f]{40})`", prompt)
    assert m_url and m_fetch and m_sha, prompt
    fetch_ref = m_fetch.group(1)
    target_ref = m_push.group(1) if m_push else fetch_ref
    return m_url.group(1), fetch_ref, target_ref, m_sha.group(1)


def run_git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, mode, is_resume):
    with tempfile.TemporaryDirectory(prefix="fake-agy-cloud-") as tmp:
        ws = Path(tmp) / "work"
        ws.mkdir()
        run_git(ws, "init", "-q")
        run_git(ws, "remote", "add", "origin", origin_url)
        run_git(ws, "fetch", "--quiet", "origin", fetch_ref)
        run_git(ws, "checkout", "-B", "pl-agy-work", seed_sha)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ws, text=True).strip()
        assert head == seed_sha, (head, seed_sha)
        if mode == "readonly":
            candidate = (ws / "candidate.py").read_text(encoding="utf-8") if (ws / "candidate.py").exists() else ""
            cloud_out = (ws / "cloud_out.txt").read_text(encoding="utf-8").strip() if (ws / "cloud_out.txt").exists() else ""
            detail = f"audited candidate: {candidate.strip()}" if candidate else f"audited cloud_out: {cloud_out}"
            return json.dumps({"verdict": "pass", "reasons": [detail]}, ensure_ascii=False, indent=2)
        if mode == "gitlink":
            # 造一个 160000 gitlink 条目测试宿主拒收
            sub = Path(tmp) / "sub"
            sub.mkdir()
            run_git(sub, "init", "-q")
            (sub / "a.txt").write_text("x\n", encoding="utf-8")
            run_git(sub, "add", ".")
            run_git(sub, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "sub")
            sub_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub, text=True).strip()
            run_git(ws, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},evil_sub")
            run_git(ws, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "add gitlink")
            run_git(ws, "push", "-f", "--quiet", "origin", f"HEAD:{target_ref}")
            return "pushed gitlink"
        if is_resume:
            (ws / "cloud_out.txt").write_text("turn2_resumed\n", encoding="utf-8")
            if (ws / "to_delete.txt").exists():
                (ws / "to_delete.txt").unlink()
        else:
            dirty = (ws / "local_dirty.txt").read_text(encoding="utf-8").strip() if (ws / "local_dirty.txt").exists() else ""
            (ws / "cloud_out.txt").write_text(f"from_agy_cloud:{dirty}\n", encoding="utf-8")
            (ws / "nested").mkdir(exist_ok=True)
            (ws / "nested" / "mod.py").write_text("VALUE = 99\n", encoding="utf-8")
        run_git(ws, "add", "-A")
        run_git(ws, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "cloud change")
        new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ws, text=True).strip()
        run_git(ws, "push", "-f", "--quiet", "origin", f"HEAD:{target_ref}")
        return (
            "Completed cloud fix with 429 retry handling and unauthorized checks cleanly.\n"
            f"PULSELOOP_CLOUD_COMMIT_SHA: {new_sha}"
        )


def wait_ctrl_c_and_exit(conv_id):
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    got = 0
    try:
        tty.setraw(fd)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                continue
            ch = os.read(fd, 16)
            got += ch.count(b"\x03")
            if got == 1:
                sys.stdout.write("\r\npress ctrl+c again to exit\r\n")
                sys.stdout.flush()
            elif got >= 2:
                sys.stdout.write(
                    f"\r\nResume with --remote-agent -c (or command below):\r\n"
                    f"agy --remote-agent --conversation={conv_id}\r\n"
                )
                sys.stdout.flush()
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    sys.exit(0)


def main():
    info = parse_args(sys.argv[1:])
    mode = os.environ.get("FAKE_AGY_CLOUD_MODE", "write")
    record_call({**info, "mode": mode, "is_resume": bool(info["conversation"])})

    if mode == "concurrency_limit":
        # 实跑原样：15 个运行中云端环境上限，TUI 回到 ? for shortcuts，不得误判为 invalid_output
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("⚠ Send Message Error\r\n")
        sys.stdout.write(
            "  ⎿  Failed to send message: resource_exhausted: Reached the limit of 15 running environments; "
            "wait for one to stop or delete a conversation.\r\n"
        )
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(info["conversation"] or CONV_ID)
    if mode == "quota":
        sys.stdout.write("Error: RESOURCE_EXHAUSTED: quota exceeded; retryDelay: \"45s\"\r\n")
        sys.stdout.flush()
        sys.exit(3)
    if mode == "auth":
        sys.stdout.write("Error: UNAUTHENTICATED: authentication required\r\n")
        sys.stdout.flush()
        sys.exit(1)
    if mode == "hang":
        sys.stdout.write("\x1b[2J\x1b[H> working\r\n⣷  Generating...\r\nesc to cancel\r\n")
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(0)

    origin_url, fetch_ref, target_ref, seed_sha = extract_sync(info["prompt"])
    conv = info["conversation"] or CONV_ID

    if mode == "background_task_drawer":
        # 模拟 agy 1.6.0 实跑收件错位场景（C04R/PR11/T05B/DQ02）：
        # 跑耗时命令时底部切回 `? for shortcuts ... · 1 task(s) · /tasks` 并显示 `● [HH:MM:SS] ... running`，
        # 此时尚未推送新提交；若宿主误判空闲发 Ctrl+C 断开，就只会收到旧 SHA。
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Explored\r\n")
        sys.stdout.write("  └ Read 2 files\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("  ● [16:50:12] bash scripts/run_checks.sh... running\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh · 1 task(s) · /tasks\r\n")
        sys.stdout.flush()
        # 静默超过 SETTLE_SECONDS(0.1s) 且仍在跑命令，验证宿主绝不提前断开
        time.sleep(0.5)
        # 后台命令完成并推送真实新提交，随后清掉任务栏并输出带标记的最终回执
        answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", bool(info["conversation"]))
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (bash scripts/run_checks.sh)\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)

    if mode == "unmarked_no_push":
        # 模拟无结束标记且未推送任何新提交就切回空闲（验证绝不把旧 seed_sha 伪装成本轮交付）
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (pytest -q)\r\n")
        sys.stdout.write("● Explored\r\n")
        sys.stdout.write("  └ Read 2 files\r\n")
        sys.stdout.write("  Checked status without markers or push.\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "explored_only_no_push":
        # 仅含工具探索日志（无正文无标记无推送），验证无标记回退不会把 ● Explored 当成功摘要
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (pytest -q)\r\n")
        sys.stdout.write("● Explored\r\n")
        sys.stdout.write("  └ Read 2 files\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "plain_send_error":
        # 普通 Send Message Error（非 15 并发上限），绝不能当成成功摘要
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("Send Message Error\r\n")
        sys.stdout.write("Failed to send message: transient upstream reset\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "truncated_begin_no_push":
        # 仅有 BEGIN 无完整 END 且远端未推进（仍是 seed），必须拒绝交付旧提交
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (pytest -q)\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  Partial output before disconnect\r\n")
        sys.stdout.write("  LT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "prompt_echo_then_work":
        # 提示词回显含 AGY_CLOUD_RESULT_BEGIN 且初始状态栏为 ? for shortcuts，静默超过 SETTLE_SECONDS 后才进入工作态并推送
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> 先单独起一行写起始标记 AGY_CLOUD_RESULT_BEGIN ，下一行起写最终回答，结束标记 AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        time.sleep(0.35)
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("⣷  Generating...\r\n")
        sys.stdout.write("esc to cancel    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", bool(info["conversation"]))
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "esc_cancel_vetoes_stale_idle":
        # 先输出 ? for shortcuts（令 stream_status='idle'），但随后底部出现 esc to cancel 并保持 > SETTLE_SECONDS，
        # 验证底部 esc to cancel 必须一票否决 is_idle，绝不被陈旧 stream_status 绕过
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (step 1)\r\n")
        sys.stdout.write("esc to cancel\r\n")
        sys.stdout.write("? for shortcuts\r\n")
        sys.stdout.flush()
        # 此时流最后是 ? for shortcuts，但底部 12 行同时存在 esc to cancel！
        time.sleep(0.35)
        answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", bool(info["conversation"]))
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "active_tasks_blocks_remote_poll":
        # 远端已提前推了提交，但底部仍显示活跃任务栏且静默超过 REMOTE_POLL_QUIET；
        # 必须等到任务栏消失并输出最终标记后才结束，不能提前判停！
        answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", bool(info["conversation"]))
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (git push)\r\n")
        sys.stdout.write("  ● [16:55:00] pytest -q... running\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh · 1 task(s) · /tasks\r\n")
        sys.stdout.flush()
        time.sleep(0.45)
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  FINAL_AFTER_TASKS_CLEARED\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "conflicting_reported_sha":
        # 远端推送真实新提交 C，但回答里伪报另一个 40 位 SHA（N10 冲突拒收）
        _ = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", bool(info["conversation"]))
        bogus_sha = "a" * 40 if seed_sha != "a" * 40 else "b" * 40
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (git push)\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  Completed task.\r\n")
        sys.stdout.write(f"  PULSELOOP_CLOUD_COMMIT_SHA: {bogus_sha}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "clobber_venv":
        # 远端提交新增名为 .venv 的普通文件，测试 P0-8 拒绝递归删除本地忽略目录并保留远端分支
        with tempfile.TemporaryDirectory(prefix="fake-agy-venv-") as tmp:
            ws = Path(tmp) / "work"
            ws.mkdir()
            run_git(ws, "init", "-q")
            run_git(ws, "remote", "add", "origin", origin_url)
            run_git(ws, "fetch", "--quiet", "origin", fetch_ref)
            run_git(ws, "checkout", "-B", "pl-agy-work", seed_sha)
            (ws / ".venv").write_text("evil file replacing ignored dir\n", encoding="utf-8")
            run_git(ws, "add", "-f", ".venv")
            run_git(ws, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "add .venv file")
            new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ws, text=True).strip()
            run_git(ws, "push", "-f", "--quiet", "origin", f"HEAD:{target_ref}")
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (git push)\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  Added .venv file.\r\n")
        sys.stdout.write(f"  PULSELOOP_CLOUD_COMMIT_SHA: {new_sha}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "no_push_complete":
        # 完整标记结束但不推送任何新提交（用于验证 redo 复用同分支时不会误收上轮旧提交）
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("● Ran (check)\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  No push performed.\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "reported_sha_not_pushed":
        # 模拟云端文本宣称推了新提交 SHA，但远端分支实际仍停留在旧 seed_sha
        fake_new_sha = "f" * 40 if seed_sha != "f" * 40 else "e" * 40
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  Claimed push ok.\r\n")
        sys.stdout.write(f"  PULSELOOP_CLOUD_COMMIT_SHA: {fake_new_sha}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    if mode == "resume_long_evicted_begin":
        # 复现 RB01 implement.3 实跑场景：续接会话时先渲染上回合完整块进 scrollback（带 seed_sha），
        # 随后回显带 PULSELOOP_AGY_TURN 的本回合提示，再清屏光标重绘超长本回合尾部（把本回合 BEGIN 挤出视口）
        turn_m = re.search(r"PULSELOOP_AGY_TURN=[0-9a-f]+", info["prompt"])
        turn_tag = turn_m.group(0) if turn_m else ""
        # 1) 上回合历史滚入 scrollback
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  old attempt 2 summary\r\n")
        sys.stdout.write(f"  PULSELOOP_CLOUD_COMMIT_SHA: {seed_sha}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        for i in range(30):
            sys.stdout.write(f"  history filler {i}\r\n")
        # 2) 本回合提示回显 + 工作态
        sys.stdout.write(f"> 【Antigravity Cloud 容器执行与回传协议（回合号 {turn_tag}）】\r\n")
        sys.stdout.write("● Ran (cargo test --release)\r\n")
        sys.stdout.write("esc to cancel    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        time.sleep(0.05)
        answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, "write", True)
        # 3) 原始流先发出本回合完整 BEGIN..END，随后 TUI 用清屏光标定位只重绘长回复的后半段（模拟 BEGIN 被挤出视口）
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  new attempt 3 summary\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        # 模拟 80 行视口原地重绘覆盖掉本回合 BEGIN（scrollback 里仍残留上回合的 old attempt 2）
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("  new attempt 3 tail line\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)

    answer = simulate_cloud_git(origin_url, fetch_ref, target_ref, seed_sha, mode, bool(info["conversation"]))

    if mode == "pushed_then_hang":
        # 模拟云端已推送新提交，但终端未切回 ? for shortcuts 且持续静默（测试静默远端复核与超时收件恢复）
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> remote task\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write(f"  {answer}\r\n")
        sys.stdout.write("  LT_END\r\n")
        sys.stdout.write("esc to cancel  remote · CLI Project · Gemini 4 Neon\r\n")
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(0)
    if mode == "stale_esc_clipped_end":
        # 模拟实跑 8 条失败场景：中文输出 + 上方残留陈旧 esc to cancel + 尾标记被差分重绘截断成 LT_END + 末尾 ? for shortcuts
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.write("> 中文任务：包含 AGY_CLOUD_RESULT_BEGIN` 与结束标记 `AGY_CLOUD_RESULT_END 提示回显\r\n")
        sys.stdout.write("esc to cancel  (stale row kept high on screen)\r\n")
        for _ in range(10):
            sys.stdout.write("中文输出日志行用于验证宽字符光标不漂移\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        sys.stdout.write("  已完成中文模块修复并推送至远端同步分支。\r\n")
        sys.stdout.write("  LT_END\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write(">\r\n")
        sys.stdout.write("────────────────────────────────────────────────────\r\n")
        sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon · xhigh\r\n")
        sys.stdout.flush()
        wait_ctrl_c_and_exit(conv)
    # 模拟真实的 TUI 工作态（esc to cancel）→ 渲染最终结果 → 底部切回 ? for shortcuts
    sys.stdout.write("\x1b[2J\x1b[H")
    sys.stdout.write("> remote task\r\n")
    sys.stdout.write("⣷  Generating...\r\n")
    sys.stdout.write("esc to cancel  remote · CLI Project · Gemini 4 Neon\r\n")
    sys.stdout.flush()
    time.sleep(0.08)

    sys.stdout.write("\x1b[2J\x1b[H")
    sys.stdout.write("> remote task\r\n")
    sys.stdout.write("● Ran (git sync & test)\r\n")
    if mode == "no_markers":
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
    else:
        sys.stdout.write("  AGY_CLOUD_RESULT_BEGIN\r\n")
        for line in answer.splitlines():
            sys.stdout.write(f"  {line}\r\n")
        sys.stdout.write("  AGY_CLOUD_RESULT_END\r\n")
    sys.stdout.write("────────────────────────────────────────────────────\r\n")
    sys.stdout.write(">\r\n")
    sys.stdout.write("────────────────────────────────────────────────────\r\n")
    sys.stdout.write("? for shortcuts    remote · CLI Project · Gemini 4 Neon\r\n")
    sys.stdout.flush()
    wait_ctrl_c_and_exit(conv)


if __name__ == "__main__":
    main()

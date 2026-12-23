#!/usr/bin/env python3
"""离线假 claude-cloud：模拟 claude --cloud PTY 引导、--cloud <id> -p 续接与 --teleport 只读探查。"""
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import termios
import time
import tty

SESSION_ID = "session_01PulseLoopCloudTest123456"
SESSION_URL = f"https://claude.ai/code/{SESSION_ID}"

FETCH_REF_RE = re.compile(r"git fetch --quiet origin (refs/heads/[^\s`]+)")
PUSH_REF_RE = re.compile(r"HEAD:(refs/heads/[^\s`]+)")
SHA_RE = re.compile(r"git checkout (?:--detach --force|-B pl-claude-work) ([0-9a-f]{40})")
TURN_ID_RE = re.compile(r"\[PulseLoop Turn ID:\s*(pl-turn-[0-9a-f]+)\]")


def run_git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def record(entry):
    log = os.environ.get("FAKE_CLAUDE_CLOUD_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def state_file(cwd: Path) -> Path:
    p = os.environ.get("FAKE_CLAUDE_CLOUD_STATE")
    return Path(p) if p else (cwd / ".fake_claude_cloud_state.json")


def load_state(cwd: Path) -> dict:
    sf = state_file(cwd)
    return json.loads(sf.read_text(encoding="utf-8")) if sf.exists() else {}


def save_state(cwd: Path, data: dict) -> None:
    state_file(cwd).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def simulate_cloud_work(cwd: Path, prompt: str, mode: str, is_resume: bool) -> dict:
    origin = subprocess.check_output(["git", "-C", str(cwd), "remote", "get-url", "origin"], text=True).strip()
    m_fetch = FETCH_REF_RE.search(prompt)
    m_push = PUSH_REF_RE.search(prompt)
    m_sha = SHA_RE.search(prompt)
    m_turn = TURN_ID_RE.search(prompt)
    fetch_ref = m_fetch.group(1) if m_fetch else ""
    target_ref = m_push.group(1) if m_push else fetch_ref
    checkout_sha = m_sha.group(1) if m_sha else "FETCH_HEAD"
    turn_id = m_turn.group(1) if m_turn else ""

    with tempfile.TemporaryDirectory(prefix="fake-claude-cloud-vm-") as tmp:
        vm = Path(tmp) / "vm"
        vm.mkdir()
        run_git(vm, "init", "-q")
        run_git(vm, "remote", "add", "origin", origin)
        if fetch_ref:
            run_git(vm, "fetch", "--quiet", "origin", fetch_ref)
            run_git(vm, "checkout", "-B", "pl-claude-work", checkout_sha)

        if mode == "readonly":
            if (vm / "candidate.py").exists():
                seen = (vm / "candidate.py").read_text(encoding="utf-8").strip()
                verdict = {"verdict": "pass", "reasons": [f"claude_audited:{seen}"]}
            else:
                seen = (vm / "cloud_out.txt").read_text(encoding="utf-8").strip() if (vm / "cloud_out.txt").exists() else "missing"
                verdict = {"verdict": "pass", "reasons": [f"claude_audited_cloud:{seen}"]}
            return {
                "state": "completed",
                "turn_id": turn_id,
                "summary": json.dumps(verdict, ensure_ascii=False),
                "commit_sha": "",
                "question": "",
            }

        if mode == "needs_decision":
            return {
                "state": "needs_decision",
                "turn_id": turn_id,
                "summary": "Blocked on pre-existing timing test.",
                "commit_sha": "",
                "question": "Pre-existing test_timing exceeds 5.0s on cloud VM; push anyway?",
            }

        if mode == "gitlink":
            sub = Path(tmp) / "sub"
            sub.mkdir()
            run_git(sub, "init", "-q")
            (sub / "a.txt").write_text("x\n", encoding="utf-8")
            run_git(sub, "add", ".")
            run_git(sub, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "sub")
            sub_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub, text=True).strip()
            run_git(vm, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},evil_sub")
            run_git(vm, "-c", "user.name=c", "-c", "user.email=c@local", "commit", "-qm", "add gitlink")
            new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=vm, text=True).strip()
            run_git(vm, "push", "-f", "--quiet", "origin", f"HEAD:{target_ref}")
            return {"state": "completed", "summary": "pushed gitlink", "commit_sha": new_sha, "question": ""}

        if is_resume:
            (vm / "cloud_out.txt").write_text("turn2_resumed\n", encoding="utf-8")
        else:
            dirty = (vm / "local_dirty.txt").read_text(encoding="utf-8").strip() if (vm / "local_dirty.txt").exists() else ""
            (vm / "cloud_out.txt").write_text(f"from_claude_cloud:{dirty}\n", encoding="utf-8")
            (vm / "nested").mkdir(exist_ok=True)
            (vm / "nested" / "mod.py").write_text("VALUE = 77\n", encoding="utf-8")
        run_git(vm, "add", "-A")
        run_git(vm, "-c", "user.name=Cloud", "-c", "user.email=cloud@local", "commit", "-qm", "claude cloud turn")
        new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=vm, text=True).strip()
        run_git(vm, "push", "-f", "--quiet", "origin", f"HEAD:{target_ref}")
        return {
            "state": "completed",
            "turn_id": turn_id,
            "summary": f"Claude Cloud completed task cleanly.\nPULSELOOP_CLOUD_COMMIT_SHA: {new_sha}",
            "commit_sha": new_sha,
            "question": "",
        }


def main():
    argv = sys.argv[1:]
    cwd = Path.cwd()
    mode = os.environ.get("FAKE_CLAUDE_CLOUD_MODE", "write")
    assert "CLAUDECODE" not in os.environ, "CLAUDECODE must be stripped"
    assert not any(k.startswith("CLAUDE_CODE_") for k in os.environ), "CLAUDE_CODE_* must be stripped"
    assert "--dangerously-skip-permissions" not in argv, argv

    # 1) --teleport 只读探查
    if "--teleport" in argv:
        tid = argv[argv.index("--teleport") + 1]
        probe_model = argv[argv.index("--model") + 1] if "--model" in argv else ""
        record({"kind": "teleport", "session_id": tid, "probe_model": probe_model, "argv": argv, "mode": mode})
        st = load_state(cwd)
        probes = int(st.get("probes", 0)) + 1
        st["probes"] = probes
        save_state(cwd, st)
        if mode == "stale_then_push" and probes == 1:
            # 模拟续修时云端尚未推完，--teleport 读到了上一轮旧回复（旧 turn_id + 旧 sha + 明显旧 summary）
            inner = {
                "state": "completed",
                "turn_id": "pl-turn-old00000",
                "summary": "STALE_PREVIOUS_TURN_SUMMARY_MUST_BE_DROPPED",
                "commit_sha": "c" * 40,
                "question": "",
            }
            # 紧接着在后台把本轮真正的新提交推上去（下一次 ls-remote 就能看到）
            deferred = st.get("deferred_prompt")
            if deferred:
                res = simulate_cloud_work(cwd, deferred, "write", is_resume=True)
                st["result"] = res
                st.pop("deferred_prompt", None)
                save_state(cwd, st)
        elif mode == "stale_with_push_already" and probes == 1:
            # 模拟远端已有新提交，但 --teleport 首次仍返回旧 turn_id 的回复：
            # 宿主必须丢弃旧 summary，不得在确认新提交后沿用旧 summary！
            inner = {
                "state": "completed",
                "turn_id": "pl-turn-old00000",
                "summary": "STALE_SUMMARY_DO_NOT_USE",
                "commit_sha": "d" * 40,
                "question": "",
            }
        elif mode == "probe_flaky_reset":
            # 交替：2 次 probe_error → 1 次 still_working（重置计数）→ 2 次 probe_error → completed
            if probes in (1, 2, 4, 5):
                envelope = {
                    "type": "result",
                    "is_error": True,
                    "result": "Transient teleport failure",
                }
                print(json.dumps(envelope, ensure_ascii=False), flush=True)
                sys.exit(0)
            elif probes == 3:
                inner = {"state": "still_working", "turn_id": "", "summary": "", "commit_sha": "", "question": ""}
            else:
                inner = st.get("result") or {"state": "completed", "turn_id": "", "summary": "done", "commit_sha": "", "question": ""}
        elif mode == "always_still_working":
            inner = {"state": "still_working", "turn_id": "", "summary": "", "commit_sha": "", "question": ""}
        elif mode == "still_once" and probes == 1:
            inner = {"state": "still_working", "turn_id": "", "summary": "", "commit_sha": "", "question": ""}
        else:
            inner = st.get("result") or {"state": "completed", "turn_id": "", "summary": "done", "commit_sha": "", "question": ""}
        envelope = {
            "type": "result",
            "model": probe_model or st.get("model") or "claude-opus-5-5",
            "result": json.dumps(inner, ensure_ascii=False),
            "usage": {"input_tokens": 1200, "output_tokens": 300},
            "total_cost_usd": 0.01 if "haiku" in probe_model else 0.05,
        }
        print(json.dumps(envelope, ensure_ascii=False), flush=True)
        sys.exit(0)

    # 2) --cloud <session_id> -p <prompt> 无头续接
    if "--cloud" in argv and "-p" in argv:
        sid = argv[argv.index("--cloud") + 1]
        prompt = argv[argv.index("-p") + 1]
        record({"kind": "resume", "session_id": sid, "prompt": prompt, "argv": argv, "mode": mode})
        st = load_state(cwd)
        if mode == "stale_then_push":
            st["probes"] = 0
            st["prev_sha"] = (st.get("result") or {}).get("commit_sha", "")
            st["deferred_prompt"] = prompt
            save_state(cwd, st)
        elif mode == "stale_with_push_already":
            st["probes"] = 0
            res = simulate_cloud_work(cwd, prompt, "write", is_resume=True)
            st["result"] = res
            save_state(cwd, st)
        else:
            st["probes"] = 0
            res = simulate_cloud_work(cwd, prompt, mode, is_resume=True)
            st["result"] = res
            save_state(cwd, st)
        print(f"Sent message to {sid}", flush=True)
        sys.exit(0)

    # 3) --cloud <prompt> PTY 引导新会话
    assert "--cloud" in argv, argv
    prompt = argv[argv.index("--cloud") + 1]
    model = argv[argv.index("--model") + 1] if "--model" in argv else ""
    effort = argv[argv.index("--effort") + 1] if "--effort" in argv else ""
    record({"kind": "bootstrap", "model": model, "effort": effort, "prompt": prompt, "argv": argv, "mode": mode})

    if mode == "quota":
        sys.stdout.write("Error: rate limit exceeded; hit your limit for Claude Cloud.\r\n")
        sys.stdout.flush()
        sys.exit(1)
    if mode == "auth":
        sys.stdout.write("Error: Not logged in. Please run `claude login`.\r\n")
        sys.stdout.flush()
        sys.exit(1)

    if mode == "trust_prompt":
        sys.stdout.write("Do you trust the files in this folder?\r\n1. No\r\n2. Yes, I trust this folder\r\n")
        sys.stdout.flush()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        got = b""
        try:
            tty.setraw(fd)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    got += os.read(fd, 64)
                    if b"\r" in got or b"\n" in got:
                        break
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        if b"\r" not in got and b"\n" not in got:
            sys.exit(1)

    if mode == "split_session_id":
        full_sid = "session_01SplitChunkFullId999888"
        res = simulate_cloud_work(cwd, prompt, "write", is_resume=False)
        save_state(cwd, {"model": model or "claude-opus-5-5", "result": res, "probes": 0})
        # 先只吐出前 6 位后半截未闭合的分片，停顿后再补齐剩余 ID 与 Resume 脚注
        sys.stdout.write("Created cloud session: https://claude.ai/code/session_01Split")
        sys.stdout.flush()
        time.sleep(0.15)
        sys.stdout.write(f"ChunkFullId999888\r\nResume with: claude --cloud {full_sid}\r\n")
        sys.stdout.flush()
        time.sleep(0.1)
        sys.exit(0)

    if mode == "bootstrap_hang":
        sys.stdout.write("Starting cloud session...\r\n")
        sys.stdout.flush()
        time.sleep(30)
        sys.exit(0)

    sim_mode = (
        "write"
        if mode in ("trust_prompt", "still_once", "stale_with_push_already")
        else ("readonly" if mode == "probe_flaky_reset" else mode)
    )
    if mode == "always_still_working":
        res = {"state": "still_working", "turn_id": "", "summary": "", "commit_sha": "", "question": ""}
    else:
        res = simulate_cloud_work(cwd, prompt, sim_mode, is_resume=False)
    save_state(cwd, {"model": model or "claude-opus-5-5", "result": res, "probes": 0})
    sys.stdout.write(f"Created cloud session: {SESSION_URL}\r\nResume with: claude --cloud {SESSION_ID}\r\n")
    sys.stdout.flush()
    time.sleep(0.1)
    sys.exit(0)


if __name__ == "__main__":
    main()

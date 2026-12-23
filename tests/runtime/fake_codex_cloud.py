#!/usr/bin/env python3
"""离线模拟 codex-cli 0.177.3 的 `codex exec --cloud --json` 与 `codex exec resume --cloud --json`。"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

FETCH_REF_RE = re.compile(r"git fetch --quiet origin (refs/heads/[^\s`]+)")
PUSH_REF_RE = re.compile(r"HEAD:(refs/heads/[^\s`]+)")
SHA_RE = re.compile(r"git checkout (?:--detach --force|-B pl-codex-work) ([0-9a-f]{40})")


def fail_cli(msg: str) -> "None":
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(1)


def main() -> None:
    argv = sys.argv[1:]
    log_path = os.environ.get("FAKE_CODEX_CLOUD_LOG")
    if not argv or argv[0] != "exec":
        fail_cli("expected 'exec'")

    is_resume = len(argv) > 1 and argv[1] == "resume"
    if len(argv) > 1 and argv[1] == "fork":
        fail_cli("Cloud does not support fork")

    for bad in ("-s", "--sandbox", "--approve-for-me", "--dangerously-bypass-approvals-and-sandbox", "--worktree", "-p", "--profile"):
        if bad in argv:
            fail_cli("--cloud cannot apply local provider, profile, permission, or worktree options")
    for bad in ("--ignore-rules", "--trust", "--ephemeral", "--output-schema"):
        if bad in argv:
            fail_cli("--cloud does not support --trust, --ephemeral, --ignore-rules, --thread-source, --cyber-access-program or --output-schema")
    if "-c" in argv or "--config" in argv or "--disable" in argv:
        fail_cli("--cloud cannot enforce the local config override")
    if "--cloud" not in argv or "--json" not in argv:
        fail_cli("missing --cloud or --json")

    if is_resume and ("-m" in argv or "--model" in argv or "-C" in argv or "--env" in argv):
        fail_cli("Cloud resume uses the thread's saved environment and model")

    cwd = os.getcwd()
    model = ""
    cloud_env = ""
    session_id = "00000000-0000-4000-8000-000000000009"
    pos: list[str] = []
    i = 2 if is_resume else 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            pos.extend(argv[i + 1 :])
            break
        elif arg in ("--cloud", "--json", "--ignore-user-config"):
            i += 1
        elif arg in ("-C", "--cd") and i + 1 < len(argv):
            cwd = argv[i + 1]
            i += 2
        elif arg in ("-m", "--model") and i + 1 < len(argv):
            model = argv[i + 1]
            i += 2
        elif arg == "--env" and i + 1 < len(argv):
            cloud_env = argv[i + 1]
            i += 2
        else:
            pos.append(arg)
            i += 1

    if is_resume:
        session_id = pos[0]
        prompt_arg = pos[1] if len(pos) > 1 else "-"
    else:
        prompt_arg = pos[0] if pos else "-"

    prompt = sys.stdin.read() if prompt_arg == "-" else prompt_arg
    m_fetch = FETCH_REF_RE.search(prompt)
    m_push = PUSH_REF_RE.search(prompt)
    m_sha = SHA_RE.search(prompt)
    fetch_ref = m_fetch.group(1) if m_fetch else ""
    target_ref = m_push.group(1) if m_push else fetch_ref
    sync_branch = target_ref.removeprefix("refs/heads/") if target_ref else ""
    checkout_sha = m_sha.group(1) if m_sha else "FETCH_HEAD"

    call_no = 1
    if log_path:
        p = Path(log_path)
        prev = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
        call_no = len(prev) + 1
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "call_no": call_no,
                        "is_resume": is_resume,
                        "argv": argv,
                        "cwd": cwd,
                        "model": model,
                        "cloud_env": cloud_env,
                        "session_id": session_id,
                        "sync_branch": sync_branch,
                        "via_stdin": prompt_arg == "-",
                        "prompt_len": len(prompt),
                        "prompt": prompt,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    mode = os.environ.get("FAKE_CODEX_CLOUD_MODE", "write")
    if mode == "quota":
        print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)
        print(json.dumps({"type": "turn.started"}), flush=True)
        print(
            json.dumps({"type": "turn.failed", "error": {"message": "You hit usageLimitExceeded on ChatGPT account"}}),
            flush=True,
        )
        sys.exit(1)

    if mode == "auth":
        print("Error: ChatGPT authentication required. Run `codex login`.", file=sys.stderr)
        sys.exit(1)

    if mode == "disconnect_once" and call_no == 1:
        print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)
        print("Error: app-server stream disconnected: Cloud stream ended. Reopen the conversation to reconnect.", file=sys.stderr)
        sys.exit(1)

    if mode == "active_turn_once" and call_no == 1:
        # 明确拒绝本轮提交（ACTIVE_TURN），未发 turn.started
        print("Error: The thread already has an active turn. Wait for it to finish.", file=sys.stderr)
        sys.exit(1)

    if mode == "active_turn_many":
        # 模拟真实长耗时云端任务：第 1 次断流，随后连续多次返回 remote thread already has an active turn，直到第 8 次才完成
        if call_no == 1:
            print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)
            print(json.dumps({"type": "turn.started"}), flush=True)
            print("Error: app-server stream disconnected: Cloud stream ended.", file=sys.stderr)
            sys.exit(1)
        if call_no <= 7:
            print("Error: remote thread already has an active turn", file=sys.stderr)
            sys.exit(1)

    if mode == "active_turn_forever":
        if call_no == 1:
            print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)
            print(json.dumps({"type": "turn.started"}), flush=True)
        print("Error: remote thread already has an active turn", file=sys.stderr)
        sys.exit(1)

    origin = subprocess.check_output(["git", "-C", cwd, "remote", "get-url", "origin"], text=True).strip()

    with tempfile.TemporaryDirectory(prefix="fake-codex-cloud-vm-") as vm:
        subprocess.run(["git", "clone", "-q", origin, vm], check=True)
        if fetch_ref:
            subprocess.run(["git", "-C", vm, "fetch", "-q", "origin", fetch_ref], check=True)
            subprocess.run(["git", "-C", vm, "checkout", "-q", "-B", "pl-codex-work", checkout_sha], check=True)

        reply_text = "CODEX_CLOUD_DONE"
        if mode in ("write", "disconnect_once", "active_turn_once", "active_turn_many", "push_missing_turn_completed", "commentary_only", "empty_final_answer"):
            if is_resume and mode == "write":
                (Path(vm) / "cloud_out.txt").write_text("turn2_resumed\n", encoding="utf-8")
                stale = Path(vm) / "to_delete.txt"
                if stale.exists():
                    stale.unlink()
            else:
                prev_seed = (Path(vm) / "local_dirty.txt").read_text(encoding="utf-8") if (Path(vm) / "local_dirty.txt").exists() else ""
                (Path(vm) / "cloud_out.txt").write_text(f"from_cloud:{prev_seed.strip()}\n", encoding="utf-8")
                sub = Path(vm) / "nested" / "mod.py"
                sub.parent.mkdir(parents=True, exist_ok=True)
                sub.write_text("VALUE = 42\n", encoding="utf-8")
            subprocess.run(["git", "-C", vm, "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", vm, "-c", "user.name=Cloud", "-c", "user.email=cloud@test", "commit", "-qm", "cloud edit"],
                check=True,
            )
            new_sha = subprocess.check_output(["git", "-C", vm, "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", vm, "push", "-q", "-f", "origin", f"HEAD:{target_ref}"], check=True)
            reply_text = f"Fixed 429 rate limit and unauthorized handling cleanly.\nPULSELOOP_CLOUD_COMMIT_SHA: {new_sha}"
        elif mode == "readonly":
            if (Path(vm) / "candidate.py").exists():
                seen_dirty = (Path(vm) / "candidate.py").read_text(encoding="utf-8").strip()
                reply_text = json.dumps({"verdict": "pass", "reasons": [f"verified:{seen_dirty}"]}, ensure_ascii=False)
            else:
                seen_cloud = (Path(vm) / "cloud_out.txt").read_text(encoding="utf-8").strip() if (Path(vm) / "cloud_out.txt").exists() else "missing"
                if os.environ.get("FAKE_CODEX_AUDIT_BLOCK_FIRST") == "1" and "turn2_resumed" not in seen_cloud:
                    reply_text = json.dumps({"verdict": "block", "reasons": [f"need_turn2:{seen_cloud}"]}, ensure_ascii=False)
                else:
                    reply_text = json.dumps({"verdict": "pass", "reasons": [f"verified_cloud:{seen_cloud}"]}, ensure_ascii=False)
        elif mode == "gitlink":
            sub_repo = Path(vm) / "submod"
            sub_repo.mkdir()
            subprocess.run(["git", "-C", str(sub_repo), "init", "-q"], check=True)
            (sub_repo / "a.txt").write_text("x", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sub_repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"], check=True)
            sub_sha = subprocess.check_output(["git", "-C", str(sub_repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", vm, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},submod"], check=True)
            tree = subprocess.check_output(["git", "-C", vm, "write-tree"], text=True).strip()
            head = subprocess.check_output(["git", "-C", vm, "rev-parse", "HEAD"], text=True).strip()
            commit = subprocess.check_output(
                ["git", "-C", vm, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", head, "-m", "gitlink"],
                text=True,
            ).strip()
            subprocess.run(["git", "-C", vm, "push", "-q", "-f", "origin", f"{commit}:refs/heads/{sync_branch}"], check=True)

    print(json.dumps({"type": "thread.started", "thread_id": session_id}), flush=True)
    print(json.dumps({"type": "turn.started"}), flush=True)
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "item_0", "type": "agent_message", "text": "Working in cloud container...", "phase": "commentary"},
            }
        ),
        flush=True,
    )
    if mode == "commentary_only":
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}}), flush=True)
        return
    if mode == "empty_final_answer":
        print(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message", "text": "   \n  ", "phase": "final_answer"},
                }
            ),
            flush=True,
        )
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}}), flush=True)
        return
    print(
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "item_1", "type": "agent_message", "text": reply_text, "phase": "final_answer"},
            }
        ),
        flush=True,
    )
    if mode == "push_missing_turn_completed":
        return
    print(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 400,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 150,
                    "reasoning_output_tokens": 50,
                },
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()

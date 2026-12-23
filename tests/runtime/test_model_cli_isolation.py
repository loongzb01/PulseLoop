"""U2/U5 process-level regression tests for the model CLI isolation guarantee."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from pulseloop.kernel.template import expand
from pulseloop.runtime.backends.base import BackendResult
from pulseloop.runtime.backends.claude import ClaudeBackend
from pulseloop.runtime.backends.codex import CodexBackend
from pulseloop.runtime.backends.opencode import OpencodeBackend
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure
from pulseloop.runtime.workspace import tree_hash

pytestmark = pytest.mark.integration

BACKENDS = {"claude": ClaudeBackend, "codex": CodexBackend, "opencode": OpencodeBackend}

FAKE = """
import json
import os
from pathlib import Path
import sys
import time

backend, scenario = os.environ["CASE"].split(":")
argv = sys.argv[1:]
agent = argv[argv.index("--agent") + 1] if "--agent" in argv else None
if backend == "opencode" and argv[0] == "session":
    agent = json.loads(Path(os.environ["RECORD"]).read_text())["agent"]
    print(json.dumps({"messages": [{"type": "user"}, {"type": "assistant", "agent": agent,
           "model": {"providerID": "opencode-go", "id": "hy4-flash-free"},
           "tokens": {"input": 7, "output": 3}, "cost": 0.125}]}))
    sys.exit(0)
Path(os.environ["RECORD"]).write_text(json.dumps({"argv": argv, "agent": agent, "pid": os.getpid(),
    "cwd": os.getcwd(), "config": json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}")),
    "env": {key: os.environ.get(key) for key in (
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "HOME", "PWD",
        "OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_DISABLE_AUTOUPDATE")}}))

def emit(event):
    print(json.dumps(event), flush=True)

session = "test-session"
if backend == "claude":
    emit({"type": "system", "subtype": "init", "session_id": session, "model": "claude-haiku-5-5"})
elif backend == "codex":
    emit({"type": "thread.started", "thread_id": session})
else:
    emit({"type": "step_start", "sessionID": session, "part": {"type": "step-start"}})
if scenario == "audit":
    emit(AUDIT_EVENT)
elif scenario not in ("clean", "agent", "judge"):
    read = scenario == "read"
    if backend == "claude":
        block = {"type": "tool_use", "name": "Read" if read else "Bash"}
        event = {"type": "assistant", "message": {"content": [block]}}
    elif backend == "codex":
        item = {"type": "mcp_tool_call", "server": "files", "tool": "read"} if read else {
            "type": "command_execution", "command": "echo unused"}
        event = {"type": "item.started", "item": item}
    else:
        event = {"type": "tool_use", "sessionID": session,
                 "part": {"type": "tool", "tool": "read" if read else "bash"}}
    emit(event)
    time.sleep(30)
    sys.exit(2)

answer = '{"proposal":"ok"}'
if backend == "claude":
    emit({"type": "result", "subtype": "success", "session_id": session, "result": answer,
          "total_cost_usd": 0.125, "usage": {"input_tokens": 7, "output_tokens": 3}})
elif backend == "codex":
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": answer}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}})
else:
    emit({"type": "text", "sessionID": session, "part": {"type": "text", "text": answer}})
if scenario == "audit":
    time.sleep(0.4)
    Path(os.environ["RECORD"] + ".finished").touch()
"""


def fake_command(tmp_path, monkeypatch, backend, event=None):
    binary = tmp_path / backend
    record = tmp_path / "record.json"
    preamble = ""
    if event is not None:
        preamble = (f"import os\nos.environ['CASE'] = {backend + ':audit'!r}\n"
                    f"os.environ['RECORD'] = {str(record)!r}\nAUDIT_EVENT = {event!r}\n")
    binary.write_text(f"#!{sys.executable}\n" + preamble + FAKE)
    binary.chmod(0o700)
    monkeypatch.setenv(f"PULSELOOP_{backend.upper()}", str(binary))
    monkeypatch.setenv("PULSELOOP_OPENCODE_HOME", str(tmp_path / "oc-home"))
    return record


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("scenario", ["clean", "read", "command"])
def test_u2_u5_tool_event_rejects_attempt_and_reaps_cli(tmp_path, monkeypatch, backend, scenario):
    """Clean streams return a proposal. Any tool event fails and reaps the emitting process."""
    record = fake_command(tmp_path, monkeypatch, backend)
    call = BACKENDS[backend]().run("one proposal", tmp_path, {"CASE": f"{backend}:{scenario}", "RECORD": str(record)},
                                   no_tools=True, timeout=5)
    if scenario == "clean":
        result = asyncio.run(call)
        assert json.loads(result.summary) == {"proposal": "ok"}
        assert result.usage["total_tokens"] == 10
        assert "cost" not in result.usage
    else:
        with pytest.raises(RuntimeFailure) as exc:
            asyncio.run(call)
        name = {"claude": {"read": "Read", "command": "Bash"},
                "codex": {"read": "files/read", "command": "command_execution"},
                "opencode": {"read": "read", "command": "bash"}}[backend][scenario]
        assert exc.value.error["kind"] == "backend_error"
        assert name in exc.value.error["message"]
        assert '"proposal"' not in exc.value.stdout
    captured = json.loads(record.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(captured["pid"], 0)
    argv = captured["argv"]
    if backend == "claude":
        assert argv == ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
                        "--setting-sources", "project", "--restricted", "--tools", "", "--disallowedTools",
                        "mcp__*", "--no-session-persistence", "--include-partial-messages", "--", "one proposal"]
        assert captured["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
        assert argv[argv.index("--tools") + 1] == ""
        assert argv[argv.index("--disallowedTools") + 1] == "mcp__*"
        assert {"--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(argv)
        assert "--allowedTools" not in argv
    elif backend == "codex":
        disabled = ["plugins", "apps", "shell_tool", "multi_agent", "multi_agent_v2", "browser_use",
                    "in_app_browser", "image_generation", "view_image", "hooks", "goals", "memories",
                    "skill_search", "skill_mcp_dependency_install"]
        assert [value for flag, value in zip(argv, argv[1:]) if flag == "--disable"] == disabled
        assert [value for flag, value in zip(argv, argv[1:]) if flag == "-c"] == [
            "skills.include_instructions=false", 'approval_policy="never"', 'web_search="disabled"']
        assert {"--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--json"} <= set(argv)
        assert {"shell_tool", "multi_agent", "plugins", "apps", 'web_search="disabled"'} <= set(argv)
        assert argv[argv.index("-s") + 1] == "read-only"
    else:
        agent = captured["agent"]
        assert agent == "pulseloop-no-tools"
        assert captured["config"]["agents"][agent]["permissions"] == [
            {"action": "*", "effect": "deny", "resource": "*"}]
        assert "--auto" not in argv
        assert argv == ["run", "--standalone", "--format", "json", "--agent", "pulseloop-no-tools", "--"]
        assert captured["config"] == {"agents": {agent: {
            "mode": "primary", "permissions": [{"action": "*", "effect": "deny", "resource": "*"}]}}}
        assert captured["env"] == {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": None, "HOME": str(tmp_path / "oc-home"),
                                   "PWD": str(tmp_path), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                                   "OPENCODE_DISABLE_AUTOUPDATE": "1"}


@pytest.mark.parametrize("backend,event,signal", [
    ("claude", {"type": "tool_progress", "tool_name": "Bash", "tool_use_id": "toolu_1", "heartbeat": True}, "Bash"),
    ("claude", {"type": "tool_use_summary", "preceding_tool_use_ids": ["toolu_1"]}, "tool_use_summary"),
    ("claude", {"type": "system", "subtype": "task_started", "tool_use_id": "toolu_1", "task_type": "local_agent"},
     "local_agent"),
    ("claude", {"type": "system", "subtype": "task_started", "task_type": "local_bash"}, "local_bash"),
    ("claude", {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_type": "mcp_task"}]},
     "mcp_task"),
    ("claude", {"type": "system", "subtype": "background_tasks_changed",
                "tasks": [{"task_type": "local_bash", "ambient": True}]}, None),
    ("claude", {"type": "system", "subtype": "task_progress", "tool_use_id": "toolu_1", "last_tool_name": "Read"},
     "Read"),
    ("claude", {"type": "system", "subtype": "permission_denied", "tool_use_id": "toolu_1", "tool_name": "Read"},
     "Read"),
    ("claude", {"type": "result", "permission_denials": [{"tool_use_id": "toolu_1", "tool_name": "Read"}]}, "Read"),
    ("claude", {"type": "stream_event", "event": {"type": "content_block_start",
                                               "content_block": {"type": "mcp_tool_use", "name": "mcp__read"}}},
     "mcp__read"),
    ("claude", {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": []}},
     "parent_tool_use_id"),
    ("claude", {"type": "tool_progress", "tool_name": "SessionStart", "tool_use_id": "hook-1",
                "heartbeat": True}, None),
    ("claude", {"type": "system", "subtype": "hook_progress", "hook_id": "hook-1"}, None),
    ("codex", {"type": "item.started", "item": {"type": "collab_tool_call", "tool": "spawn_agent"}}, "spawn_agent"),
    ("codex", {"type": "item.completed", "item": {"type": "web_search"}}, "web_search"),
    ("codex", {"type": "item.updated", "item": {"type": "todo_list"}}, "todo_list"),
    ("opencode", {"type": "background_wait", "jobs": [{"kind": "codemode"}]}, "codemode"),
    ("opencode", {"type": "background_wait", "jobs": [{"kind": "shell"}]}, "shell"),
    ("opencode", {"type": "background_wait", "jobs": [{"kind": "subagent"}]}, "subagent"),
    ("opencode", {"type": "background_wait", "jobs": [{"kind": "image"}]}, "image"),
    ("opencode", {"type": "background_wait", "jobs": [{"kind": "other"}]}, None),
])
def test_ur2_tool_evidence_prevents_adoption_after_success_line(context, tmp_path, monkeypatch, backend, event, signal):
    """U2/U5 reject a later valid result after tool evidence and reap the process, while unrelated heartbeats pass."""
    record = fake_command(tmp_path, monkeypatch, backend, event)
    ctx = context("model", {"backend": backend, "prompt": "proposal", "output_schema": {"type": "object"}},
                  timeout_seconds=5)
    result, _ = asyncio.run(run(ctx))
    if signal is None:
        assert result["status"] == "ok" and result["output"] == {"proposal": "ok"}
        assert "response" in result["artifacts"]
    else:
        assert result["status"] == "failed" and result["error"]["kind"] == "backend_error"
        assert signal in result["error"]["message"]
        assert "output" not in result and "response" not in result["artifacts"]
        assert not (ctx.node_dir / "response").exists()
        assert not record.with_suffix(".json.finished").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(json.loads(record.read_text())["pid"], 0)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("mode", ["agent", "judge"])
def test_u2_existing_backend_argv(tmp_path, monkeypatch, backend, mode):
    """Agent and judge retain their exact argv when no-tools is absent."""
    record = fake_command(tmp_path, monkeypatch, backend)
    read_only = mode == "judge"
    asyncio.run(BACKENDS[backend]().run("one proposal", tmp_path,
                {"CASE": f"{backend}:{mode}", "RECORD": str(record)}, read_only=read_only))
    if backend == "claude":
        flags = ["--tools", "Read,Glob,Grep", "--disallowedTools", "Write,Edit,NotebookEdit,Bash"] if read_only else [
            "--allowedTools", "Bash"]
        expected = ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
                    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
                    "--setting-sources", "project", *flags, "--", "one proposal"]
    elif backend == "codex":
        sandbox = "read-only" if read_only else "workspace-write"
        network = [] if read_only else ["-c", "sandbox_workspace_write.network_access=true"]
        expected = ["exec", "--json", "--ignore-user-config", "--ignore-rules", "--disable", "plugins",
                    "--disable", "apps", "-c", "skills.include_instructions=false", "-C", str(tmp_path),
                    "--skip-git-repo-check", "-s", sandbox, "-c", 'approval_policy="never"', *network, "--",
                    "one proposal"]
    else:
        agent = "pulseloop-read" if read_only else "pulseloop-write"
        expected = ["run", "--standalone", "--format", "json", "--auto", "--agent", agent, "--"]
    assert json.loads(record.read_text())["argv"] == expected


@pytest.mark.parametrize("fail", [False, True])
def test_u5_fresh_workspace_external_temp_directory(context, monkeypatch, fail):
    """Every CLI attempt has an empty, unique cwd outside workspace/run_dir and removes it on exit."""
    seen = []

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, session_id=None, **kwargs):
            assert no_tools and session_id is None
            assert not list(cwd.iterdir())
            assert env["TMPDIR"] == str(cwd)
            seen.append(cwd)
            (cwd / "attempt.txt").write_text("CLI scratch file")
            if fail:
                raise RuntimeFailure("backend_error", "simulated failure")
            return BackendResult("new", "{}", {}, 0)

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: Backend())
    ctx = context("model", {"backend": "codex", "prompt": "proposal", "output_schema": {}})
    # Exercise the guard even if the configured temp root points into the worktree.
    monkeypatch.setattr("pulseloop.runtime.nodes.model.gettempdir", lambda: str(ctx.workspace), raising=False)
    before = asyncio.run(tree_hash(ctx.workspace))
    for index in (1, 2):
        ctx.attempt = index
        result, _ = asyncio.run(run(ctx))
        assert result["status"] == ("failed" if fail else "ok")
        cwd = seen[-1]
        assert not cwd.is_relative_to(ctx.workspace.resolve())
        assert not cwd.is_relative_to(ctx.run_dir.resolve())
        assert not cwd.exists()
    assert len(set(seen)) == 2
    assert asyncio.run(tree_hash(ctx.workspace)) == before


@pytest.mark.parametrize("reference", [False, True])
def test_u5_only_explicit_template_context_enters_prompt(context, monkeypatch, reference):
    """Workspace, run_dir and other node results reach the prompt only by explicit reference."""
    seen = []

    class Backend:
        META = {"no_tools_capable": True}

        async def run(self, task, cwd, env, *, no_tools, system, **kwargs):
            seen.append((task, system))
            return BackendResult("new", "{}", {}, 0)

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: Backend())
    params = {"backend": "codex", "prompt": "任务 {{vars.x}}", "system": "规则", "output_schema": {}}
    if reference:
        params["prompt"] += " {{workspace}} {{run_dir}} {{inputs.neighbor.proposal}}"
    inputs = {"neighbor": {"proposal": "other-proposal-987654"}}
    ctx = context("model", params, inputs)
    ctx.params = expand(params, {"vars": ctx.vars, "inputs": inputs,
                                 "workspace": str(ctx.workspace), "run_dir": str(ctx.run_dir)})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "ok"
    [(task, system)] = seen
    assert "任务 1" in task and system == "规则"
    for private in (str(ctx.workspace), str(ctx.run_dir), inputs["neighbor"]["proposal"]):
        assert (private in task) is reference


@pytest.mark.parametrize("declared", [False, True, None])
def test_u5_unsupported_backend_is_rejected_without_fallback(context, monkeypatch, declared):
    """A missing capability or keyword yields provider_error before starting even a read-only call."""
    class ReadOnly:
        META = {"read_only_capable": True, "no_tools_capable": declared}

        async def run(self, task, cwd, env, *, read_only=False):
            pytest.fail("unsupported backend was started")

    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *_: ReadOnly())
    ctx = context("model", {"backend": "read-only", "prompt": "proposal", "output_schema": {}})
    result, _ = asyncio.run(run(ctx))
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "provider_error"
    assert "不支持无工具模式" in result["error"]["message"]

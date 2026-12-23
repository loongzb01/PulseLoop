"""节点契约、失败分类、秘密白名单、会话与判决。"""
import asyncio
import json
import os
import sys
from dataclasses import replace

import pytest

from pulseloop.kernel import events, types
from pulseloop.runtime.nodes.base import run
from pulseloop.runtime.support import RuntimeFailure


def checked(ctx):
    result, progress = asyncio.run(run(ctx))
    assert types.validate("result", result) == []
    for payload in progress:
        event = events.make("node_progress", run_id="test", ts=result["started_at"], round=1,
                            branch="main", node=ctx.node_id, attempt=ctx.attempt, payload=payload)
        event["seq"] = 1
        assert types.validate("event", event) == []
    if result["status"] == "ok":
        assert result["output_digest"] == events.digest(result["output"])
    assert result["input_digest"] == ctx.input_digest
    return result, progress


def code_params(code, **extra):
    return {"argv": [sys.executable, "-c", code], **extra}


@pytest.mark.parametrize("code,status,kind", [
    ('import json,sys; print(json.dumps(json.load(sys.stdin)))', "ok", None),
    ('import sys; print("secret stderr",file=sys.stderr); sys.exit(9)', "failed", "exit_code"),
    ('print("[]")', "failed", "invalid_output"),
    ('print("bad json")', "failed", "invalid_output"),
    ('print("{\\\"x\\\":NaN}")', "failed", "invalid_output"),
    ('import time; time.sleep(60)', "failed", "timeout"),
])
def test_program_outcomes(context, code, status, kind):
    ctx = context("program", code_params(code), timeout_seconds=.3 if kind == "timeout" else 10)
    result, _ = checked(ctx)
    assert result["status"] == status
    if kind:
        assert result["error"]["kind"] == kind
    else:
        assert set(result["output"]) == {"params", "inputs", "vars", "workspace", "run_dir"}


def test_program_output_schema_and_secret_redaction(context, monkeypatch):
    monkeypatch.setenv("UNLISTED_SECRET", "never-in-child")
    ctx = context("program", code_params('import os,json; print(json.dumps({"value":os.getenv("TOKEN"),"absent":os.getenv("UNLISTED_SECRET")}))', env=["TOKEN"]))
    ctx.env = dict(os.environ, TOKEN="sensitive-token")
    result, progress = checked(ctx)
    assert result["output"] == {"value": events.digest("sensitive-token"), "absent": None}
    assert "sensitive-token" not in json.dumps([result, progress])
    assert "sensitive-token" not in (ctx.node_dir / "stdout").read_text()
    ctx.params["output_schema"] = {"required": ["missing"]}
    result, _ = checked(ctx)
    assert result["error"]["kind"] == "invalid_output"


def test_node_file_json_and_params_validation(context):
    ctx = context("program", {"node_file": "echo.node.yaml", "args": {"x": 2}})
    spec = {"node_id": "echo", "command": {"argv": [sys.executable, "echo.py"]},
            "input": "json_stdin", "output": "json_stdout", "timeout_seconds": 10,
            "params_schema": {"required": ["x"]}, "output_schema": {"required": ["x"]}}
    (ctx.workspace / "echo.py").write_text('import json,sys; print(json.dumps(json.load(sys.stdin)["params"]))')
    (ctx.workspace / "echo.node.yaml").write_text(json.dumps(spec))
    result, _ = checked(ctx)
    assert result["output"] == {"x": 2}
    ctx.params["args"] = {}
    result, _ = checked(ctx)
    assert result["error"]["kind"] == "invalid_output"


@pytest.mark.parametrize("kind", ["program", "check"])
@pytest.mark.parametrize("env_allow", [None, ["FROM_PARAMS", "FROM_FILE"], [], ["EXPLICIT"]])
def test_node_file_environment_allowlist(context, kind, env_allow):
    params = {"node_file": "env.node.yaml"}
    if kind == "check":
        params = {"provider": "script", "args": params}
    params["env"] = ["FROM_PARAMS"]
    ctx = replace(context(kind, params), env_allow=env_allow)
    ctx.env = {"FROM_PARAMS": "params-secret", "FROM_FILE": "short", "EXPLICIT": "explicit-secret",
               "UNLISTED": "never-in-child", "PATH": os.defpath, "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    keys = list(ctx.env)
    code = (f'import os,json; data = {{k:os.getenv(k) for k in {keys!r}}}; '
            'print(json.dumps({"status":"pass","findings":[],"data":data}))')
    spec = {"node_id": "env", "command": {"argv": [sys.executable, "-c", code]},
            "input": "json_stdin", "output": "json_stdout", "timeout_seconds": 10,
            "output_schema": {}, "env": ["FROM_FILE"]}
    (ctx.workspace / "env.node.yaml").write_text(json.dumps(spec))
    result, progress = checked(ctx)
    names = ["FROM_PARAMS", "FROM_FILE"] if env_allow is None else env_allow
    expected = {key: None for key in keys}
    expected.update({key: ctx.env[key] if len(ctx.env[key]) < 8 else events.digest(ctx.env[key]) for key in names})
    expected.update({key: ctx.env[key] for key in ("PATH", "LANG", "TMPDIR")})
    assert result["output"]["data"] == expected
    artifact = (ctx.node_dir / "stdout").read_text()
    for key in names:
        if len(ctx.env[key]) >= 8:
            assert ctx.env[key] not in artifact + json.dumps([result, progress])


@pytest.mark.parametrize("provider", ["tests", "aig"])
@pytest.mark.parametrize("env_allow", [None, [], ["EXPLICIT", "PYTHONPATH"]])
def test_check_provider_environment_allowlist(context, provider, env_allow):
    names = ["FROM_PARAMS"] if env_allow is None else env_allow
    source = {"FROM_PARAMS": "params-secret", "EXPLICIT": "explicit-secret", "PYTHONPATH": "/not/injected",
              "UNLISTED": "never-in-child"}
    expected = {key: source[key] for key in names}
    code = (f'import os,json; actual = {{k:os.environ[k] for k in {list(source)!r} if k in os.environ}}; '
            f'assert actual == {expected!r}, actual; print(json.dumps({{"status":"pass"}}))')
    ctx = replace(context("check", {"provider": provider, "env": ["FROM_PARAMS"], "args": code_params(code)}),
                  env=source, env_allow=env_allow)
    result, _ = checked(ctx)
    assert result["status"] == "ok"
    assert result["output"]["status"] == "pass"


@pytest.mark.parametrize("task,kind", [("write", None), ("exit", "backend_error"), ("invalid", "invalid_output"), ("timeout", "timeout")])
def test_agent_dsh(context, fake_dsh, task, kind):
    ctx = context("agent", {"task": task}, timeout_seconds=.3 if task == "timeout" else 10)
    result, progress = checked(ctx)
    assert result["call"]["provider"] == "dsh"
    if kind:
        assert result["error"]["kind"] == kind
    else:
        assert result["output"]["changed_files"] == ["new.txt"]
        assert result["workspace"]["changed_files"] == ["new.txt"]
        assert result["output"]["session_id"] == "fixture-session"
        assert result["usage"]["total_tokens"] == 17
        assert any(p.get("session_id") == "fixture-session" for p in progress)
        assert [p["usage"]["total_tokens"] for p in progress if "usage" in p] == [12, 17]


def test_session_resume(context, fake_dsh):
    ctx = context("agent", {"task": "resume", "session_from": "previous"}, {"previous": {"session_id": "old-session"}})
    assert checked(ctx)[0]["status"] == "ok"


@pytest.mark.parametrize("provider,code,expected", [
    ("tests", 'print("ok")', "pass"),
    ("tests", 'import sys; print("failed assertion"); sys.exit(1)', "fail"),
    ("script", 'print(\'{"status":"warn","findings":[]}\')', "warn"),
    ("script", 'print("{}")', "invalid_output"),
    ("script", 'import sys; sys.exit(2)', "exit_code"),
    ("tests", 'import time; time.sleep(60)', "timeout"),
])
def test_checks(context, provider, code, expected):
    ctx = context("check", {"provider": provider, "args": code_params(code)}, timeout_seconds=.3 if expected == "timeout" else 10)
    result, _ = checked(ctx)
    if expected in ("pass", "warn", "fail"):
        assert result["status"] == "ok"
        assert result["output"]["status"] == expected
    else:
        assert result["error"]["kind"] == expected


def test_missing_aig(context, monkeypatch):
    monkeypatch.setenv("PULSELOOP_AIG_ROOT", "/does/not/exist")
    result, _ = checked(context("check", {"provider": "aig"}))
    assert result["error"]["kind"] == "provider_error"


@pytest.mark.parametrize("kind,params", [("agent", {"task": "x", "backend": "missing"}),
                                         ("model", {"prompt": "x", "output_schema": {}, "provider": "missing"}),
                                         ("check", {"provider": "missing"}),
                                         ("judge", {"prompt": "x", "provider": "missing"}),
                                         ("notify", {"message": "x", "channel": "missing"})])
def test_missing_plugins(context, kind, params):
    result, _ = checked(context(kind, params))
    assert result["error"]["kind"] == "provider_error"
    assert ("call" in result) == (kind in ("agent", "model", "judge"))


@pytest.mark.parametrize("status,on_warn,verdict", [("pass", "pass", "pass"), ("fail", "pass", "fail"),
                                                    ("warn", "pass", "pass"), ("warn", "fail", "fail"),
                                                    ("warn", "needs_human", "needs_human")])
def test_gate(context, status, on_warn, verdict):
    ctx = context("gate", {"on_warn": on_warn}, {"check": {"status": status}, "ignored": {"x": 1}})
    ctx.loop = {"nodes": {"check": {"kind": "check"}, "ignored": {"kind": "model"}}}
    result, _ = checked(ctx)
    assert result["output"] == {"verdict": verdict, "by": "auto"}


def test_gate_human_and_missing_verdict(context):
    assert checked(context("gate", {"mode": "human"}))[0]["output"] == {"verdict": "needs_human", "by": "auto"}
    ctx = context("gate", {}, {"judge": {}})
    ctx.loop = {"nodes": {"judge": {"kind": "judge"}}}
    assert checked(ctx)[0]["error"]["kind"] == "invalid_output"


def test_i11_notify_stdout_and_removed_feishu(context, capfd):
    result, _ = checked(context("notify", {"message": "通知中文"}))
    assert result["output"] == {"delivered": True, "channel": "stdout"}
    captured = capfd.readouterr()
    assert "通知中文" in captured.err  # L5：通道名称保留，默认 sink 为 stderr
    assert captured.out == ""
    result, _ = checked(context("notify", {"message": "x", "channel": "feishu"}))
    assert result["error"]["kind"] == "provider_error"


def test_i10_loop_is_not_a_runtime_kind(context):
    with pytest.raises(ValueError, match="未知节点种类"):
        asyncio.run(run(context("loop", {"path": "child"})))


def test_judge_backend(context, fake_dsh):
    result, _ = checked(context("judge", {"prompt": "审阅", "backend": "dsh"}))
    assert result["output"]["verdict"] == "pass"


def test_judge_write_keeps_verdict_and_diff(context, monkeypatch):
    from pulseloop.runtime.backends.base import BackendResult
    class BadBackend:
        async def run(self, task, cwd, env, **kwargs):
            (cwd / "forbidden").write_text("changed")
            return BackendResult("s", '{"verdict":"pass","reasons":[]}', {}, 0)
    monkeypatch.setattr("pulseloop.runtime.nodes.judge.plugin", lambda *args: BadBackend())
    result, _ = checked(context("judge", {"prompt": "审阅", "backend": "bad"}))
    assert result["status"] == "ok" and result["output"]["verdict"] == "pass"
    assert result["workspace"]["changed_files"] == ["forbidden"]


@pytest.mark.parametrize("kind", ["model", "judge"])
@pytest.mark.parametrize("case", ["success", "invalid", "failure", "timeout"])
def test_model_and_judge_provider(context, monkeypatch, kind, case):
    from pulseloop.runtime.models.base import ModelResult
    entered = []
    class Model:
        default_model = "fixture"
        async def complete(self, prompt, **kwargs):
            entered.append(prompt)
            if kind == "judge":
                assert "上游输出" in prompt and "工作树 diff" in prompt
            if case == "timeout":
                await asyncio.sleep(60)
            if case == "failure":
                raise RuntimeFailure("provider_error", "离线失败")
            return ModelResult("bad" if case == "invalid" else '{"verdict":"block","reasons":["待修复"]}', {"total_tokens": 3})
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: Model())
    if case == "timeout" and kind == "judge":
        # 节点时限从 API judge 准备提示就开始计：workspace.diff 是 6 次 git，每次收尾还扫一遍进程表，
        # 空闲机器上 0.28s、CPU 满载 0.44–0.59s（2026-10-29 诊断），0.3s 时限常常没轮到 provider 就到点，
        # call.model 还是空的——审计里单跑也失败的原因。这里只量 provider 阶段的超时分类：diff 换成立即返回；
        # 准备阶段超时另见 test_api_judge_timeout_during_preparation。其余三种情形仍走真实 diff。
        async def instant_diff(path, tree_before="HEAD"):
            return "diff --git a/base.txt b/base.txt"
        monkeypatch.setattr("pulseloop.runtime.workspace.diff", instant_diff)
    p = {"prompt": "问题"}
    if kind == "model":
        p["output_schema"] = {"required": ["verdict"]}
    result, _ = checked(context(kind, p, timeout_seconds=.3 if case == "timeout" else 10))
    assert len(entered) == 1, "provider 必须被调到：超时要发生在 provider 阶段"
    assert result["call"]["model"] == "fixture"
    if case == "success":
        assert result["output"]["verdict"] == "block"
    else:
        assert result["error"]["kind"] == {"invalid": "invalid_output", "failure": "provider_error", "timeout": "timeout"}[case]


def test_api_judge_timeout_during_preparation(context, monkeypatch):
    # 准备提示（diff）就用完节点时限：同样归为 timeout，provider 没被调到，call.model 保持未解析的空串
    called = []
    async def slow_diff(path, tree_before="HEAD"):
        await asyncio.sleep(60)
    monkeypatch.setattr("pulseloop.runtime.workspace.diff", slow_diff)
    monkeypatch.setattr("pulseloop.runtime.nodes.model.plugin", lambda *args: called.append(args))
    result, _ = checked(context("judge", {"prompt": "问题"}, timeout_seconds=.3))
    assert result["status"] == "failed" and result["error"]["kind"] == "timeout"
    assert called == [] and result["call"]["model"] == ""


@pytest.mark.parametrize("case", ["invalid", "timeout"])
def test_notify_plugin_failure(context, monkeypatch, case):
    class Channel:
        async def send(self, *args, **kwargs):
            if case == "timeout":
                await asyncio.sleep(60)
            return {"wrong": 1}
    monkeypatch.setattr("pulseloop.runtime.nodes.notify.plugin", lambda *args: Channel())
    result, _ = checked(context("notify", {"message": "x"}, timeout_seconds=.1))
    assert result["error"]["kind"] == ("timeout" if case == "timeout" else "invalid_output")


@pytest.mark.parametrize("status,exit_code,expected", [("pass", 0, "pass"), ("warn", 0, "warn"),
                                                       ("block", 1, "fail"), ("pass", 1, "provider_error")])
def test_aig_report_adapter(context, status, exit_code, expected):
    report = {"kind": "MapValidationReport", "status": status, "errors": []}
    code = f"import sys; print({json.dumps(json.dumps(report))}); sys.exit({exit_code})"
    result, _ = checked(context("check", {"provider": "aig", "args": code_params(code)}))
    if expected == "provider_error":
        assert result["error"]["kind"] == expected
    else:
        assert result["output"]["status"] == expected
        assert result["output"]["data"] == report


def test_program_missing_and_bad_definition(context):
    result, _ = checked(context("program", {"node_file": "missing.node.yaml"}))
    assert result["status"] == "failed"
    ctx = context("program", {"node_file": "bad.node.yaml"})
    (ctx.workspace / "bad.node.yaml").write_text('{}')
    assert checked(ctx)[0]["error"]["kind"] == "invalid_output"


def test_gate_combines_judge_and_gate(context):
    ctx = context("gate", {}, {"review": {"verdict": "needs_human"}, "gate": {"verdict": "fail"}})
    ctx.loop = {"nodes": {"review": {"kind": "judge"}, "gate": {"kind": "gate"}}}
    assert checked(ctx)[0]["output"]["verdict"] == "fail"


def test_cancel_propagates(context):
    async def scenario():
        task = asyncio.create_task(run(context("program", code_params('import time;time.sleep(60)'))))
        await asyncio.sleep(.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def test_dsh_path_lookup(context, fake_dsh, monkeypatch, tmp_path):
    (tmp_path / "dsh").symlink_to(fake_dsh)
    monkeypatch.delenv("PULSELOOP_DSH")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.defpath)
    assert checked(context("agent", {"task": "hello"}))[0]["status"] == "ok"

"""cli 的 create 命令与 creator 的三段协议。回放 coding_loop 的创建对话，不出网。"""
import asyncio
import io
import json
import sys
from pathlib import Path

import pytest

from pulseloop.authoring import catalog as C
from pulseloop.interfaces import cli, creator
from pulseloop.kernel import types
from pulseloop.runtime.models import deepseek
from pulseloop.runtime.models.base import ModelResult

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals" / "fixtures" / "coding_loop"
from copy import deepcopy
from tests.authoring.test_catalog import INSTALLED as CATALOG_INSTALLED
from tests.authoring.test_catalog import with_default_backend
INSTALLED = with_default_backend(CATALOG_INSTALLED)   # E-12：缺省 backend 要在清单里
# 创建测试只需可选名称；避免根目录程序扫描与示例长帮助共同撑满 catalog。
for entries in INSTALLED.values():
    for entry in entries:
        entry['help'] = ''
        if 'models' in entry:
            entry['models'] = [entry['default_model']]
CATALOG = C.build(INSTALLED, [])
from tests.interfaces.test_creator import SPEC, GOOD


class ReplayModel:
    """按顺序回放录下的模型输出，用完再调就报错。照 evals/run_eval.py 的 ReplayModel 写的小份。"""

    default_model = "replay"

    def __init__(self, entries):
        self.queue = [e for e in entries if e.get("role") == "model"]

    async def complete(self, prompt, *, env, model=None, system=None, temperature=1, output_schema=None, timeout=120):
        if not self.queue:
            raise RuntimeError("回放记录用完了")
        e = self.queue.pop(0)
        return ModelResult(e["content"], e.get("usage", {}))


class Scripted:
    """按顺序返回预设回复；记下每次的 prompt。"""

    default_model = "scripted"

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    async def complete(self, prompt, *, env, model=None, system=None, temperature=1, output_schema=None, timeout=120):
        self.prompts.append(prompt)
        r = self.replies.pop(0)
        return ModelResult(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False), {"total_tokens": 5})


class TtyStdin(io.StringIO):
    def isatty(self):
        return True


def _design(draft=SPEC, ready=True, ask=""):
    return {"draft": draft, "say": "", "ask": ask, "ready": ready}


def _replay_entries():
    return [json.loads(x) for x in (FIXTURE / "creator_transcript.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()]


def _patch(monkeypatch, model):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(cli, "_installed", lambda: dict(INSTALLED))
    monkeypatch.setattr(deepseek, "DeepSeekModel", lambda: model)


def _run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.fast_contract
def test_create_auto_replay_lands_loop(tmp_path, monkeypatch, capsys):
    entries = _replay_entries()
    _patch(monkeypatch, ReplayModel(entries))
    out, tr = tmp_path / "loop.json", tmp_path / "t.jsonl"
    code, resp = _run(capsys, "create", "搭 coding loop", "--auto", "--loop", str(out), "--transcript", str(tr))
    assert code == 0 and resp["ok"] and types.validate("response", resp) == []
    r = resp["result"]
    turns = sum(1 for e in entries if e.get("role") == "model")
    assert r["loop_path"] == str(out) and r["turns"] == turns
    assert r["spec"]["steps"] and r["explain"]  # 定稿设计稿与回读 explain 都进 result
    assert out.exists() and types.validate("loop", json.loads(out.read_text(encoding="utf-8"))) == []
    assert json.loads(out.read_text(encoding="utf-8")) == r["loop"]
    design_path = tmp_path / "loop.json.design.json"
    assert json.loads(design_path.read_text(encoding="utf-8"))["spec"] == r["spec"]  # 旁文件落盘
    assert r["design_path"] == str(design_path)
    assert len([x for x in tr.read_text(encoding="utf-8").splitlines() if x.strip()]) >= turns
    cmds = [n["command"] for n in resp["next"]]
    assert cmds[0] == f"tui design --loop {out}" and cmds[1] == f"run --loop {out} --repo ."


@pytest.mark.fast_contract
def test_create_reads_description_from_stdin(tmp_path, monkeypatch, capsys):
    _patch(monkeypatch, ReplayModel(_replay_entries()))
    monkeypatch.setattr(sys, "stdin", io.StringIO("给仓库加 README 的小 loop\n"))
    out = tmp_path / "x.json"
    code, resp = _run(capsys, "create", "--auto", "--loop", str(out))
    assert code == 0 and resp["ok"] and out.exists()


@pytest.mark.fast_contract
def test_create_no_api_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(deepseek, "DeepSeekModel",
                        lambda: (_ for _ in ()).throw(AssertionError("没有 key 不该构造客户端")))
    out = tmp_path / "loop.json"
    code, resp = _run(capsys, "create", "x", "--auto", "--loop", str(out))
    assert code == 1 and not resp["ok"]
    assert resp["errors"][0]["code"] == "NO_API_KEY" and "source ~/.zshrc" in resp["errors"][0]["hint"]
    assert not out.exists()


@pytest.mark.fast_contract
def test_create_file_exists_needs_force(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(deepseek, "DeepSeekModel",
                        lambda: (_ for _ in ()).throw(AssertionError("文件已存在不该构造客户端")))
    out = tmp_path / "loop.json"
    out.write_text("{}", encoding="utf-8")
    code, resp = _run(capsys, "create", "x", "--auto", "--loop", str(out))
    assert code == 1 and resp["errors"][0]["code"] == "FILE_EXISTS"
    assert out.read_text(encoding="utf-8") == "{}"
    _patch(monkeypatch, ReplayModel(_replay_entries()))
    code, resp = _run(capsys, "create", "x", "--auto", "--loop", str(out), "--force")
    assert code == 0 and resp["ok"] and json.loads(out.read_text(encoding="utf-8"))["nodes"]


@pytest.mark.fast_contract
def test_answer_and_confirm_read_from_tty_stdin(tmp_path, monkeypatch, capsys):
    model = Scripted([
        _design(ready=False, ask="发布前要人批准吗？回车就行"),
        _design(),
        {"say": "", "ask": "", "fills": GOOD, "done": True},
        {"consistent": True},
    ])
    _patch(monkeypatch, model)
    monkeypatch.setattr(sys, "stdin", TtyStdin("发布前我批\n\n\n"))  # answer + 设计稿确认 + 回读确认
    out = tmp_path / "loop.json"
    code, resp = _run(capsys, "create", "搭个小 loop", "--loop", str(out))
    assert code == 0 and resp["ok"]
    assert "【用户】发布前我批" in model.prompts[1]
    assert types.validate("loop", json.loads(out.read_text(encoding="utf-8"))) == []
    assert json.loads((tmp_path / "loop.json.design.json").read_text(encoding="utf-8"))["spec"] == resp["result"]["spec"]


@pytest.mark.fast_contract
def test_missing_spec_pushed_back_then_auto_assumed_lands(tmp_path, monkeypatch, capsys):
    bad = json.loads(json.dumps(SPEC))
    del bad["boundary"]["human_before"]
    del bad["steps"][0]["on_fail"]["max"]
    assumed = json.loads(json.dumps(SPEC))
    assumed["boundary"] = {"value": assumed["boundary"], "assumed": True}
    model = Scripted([
        _design(bad),           # 缺 human_before / on_fail.max：打回
        _design(assumed),       # --auto 自填并标 assumed
        {"say": "", "ask": "", "fills": GOOD, "done": True},
        {"consistent": True},
    ])
    _patch(monkeypatch, model)
    out = tmp_path / "loop.json"
    code, resp = _run(capsys, "create", "搭个小 loop", "--auto", "--loop", str(out))
    assert code == 0 and resp["ok"]
    assert "还缺" in model.prompts[1] and "human_before" in model.prompts[1]
    spec = json.loads((tmp_path / "loop.json.design.json").read_text(encoding="utf-8"))
    assert spec["spec"]["boundary"]["assumed"] is True


@pytest.mark.fast_contract
def test_readback_is_human_only(tmp_path, monkeypatch, capsys):
    model=Scripted([_design(), {'fills':GOOD,'done':True}])
    _patch(monkeypatch,model)
    monkeypatch.setattr(sys,'stdin',TtyStdin('\n\n'))
    code,resp=_run(capsys,'create','test','--loop',str(tmp_path/'loop.json'))
    assert code==0 and len(model.prompts)==2 and resp['result']['explain']


@pytest.mark.fast_contract
def test_confirm_correction_resets_spec_and_model_resends():
    answers = iter(["重试最多 3 次，不是 2 次", "", ""])
    confirms = []

    async def confirm(payload):
        confirms.append(payload["stage"])
        return next(answers)

    executed = []
    model = Scripted([
        _design(),
        _design(),
        {"say": "", "ask": "", "fills": GOOD, "done": True},
        {"consistent": True},
    ])
    out = asyncio.run(creator.create("搭个小 loop", model_client=model, catalog=CATALOG, env={}, confirm=confirm,
                                     hooks={"fill": lambda line, errors: executed.append(line)}))
    assert out.ok and confirms == ["spec", "spec", "readback"]
    assert executed == GOOD  # 设计段不执行命令；修正后第二份设计稿确认才进搭建段
    users = [e["content"] for e in out.transcript if e["role"] == "user"]
    assert users == ["设计稿的修正：重试最多 3 次，不是 2 次"]
    assert "【用户】设计稿的修正：重试最多 3 次，不是 2 次" in model.prompts[1]

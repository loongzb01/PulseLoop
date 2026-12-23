"""gc 认识 commandcode 的会话库：<隔离 HOME>/.commandcode/projects/<目录名>/<id>.jsonl，首行带 cwd。
口径与 kimi/opencode 相同：被运行引用的保留、过期且无引用的列入删除、归属不明只列不删、凭据文件永不碰。HOME 全部隔离。"""
import json
import os
from datetime import timedelta

import pytest

from tests.services.test_gc_services import NOW, by_path, collect, make_run, snapshot

pytestmark = pytest.mark.integration


@pytest.fixture
def home(tmp_path, monkeypatch):
    p = tmp_path / "home"
    p.mkdir()
    monkeypatch.setenv("HOME", str(p))
    monkeypatch.delenv("PULSELOOP_COMMANDCODE_HOME", raising=False)
    return p


def cc_root(home):
    return home / ".pulseloop" / "commandcode"


def make_cc_session(root, sid, owner, *, project="-tmp-ws", age=90, head=None, cwd=True):
    path = root / ".commandcode" / "projects" / project / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    first = head if head is not None else json.dumps({"sessionId": sid, **({"cwd": str(owner / "workspace")} if cwd else {})})
    path.write_text(first + "\n" + json.dumps({"type": "message", "text": "后续记录"}) + "\n")
    ts = (NOW - timedelta(days=age)).timestamp()
    os.utime(path, (ts, ts))
    return path


def test_gc_commandcode_referenced_kept_orphan_deleted_dry_run_changes_nothing(repo, home, tmp_path):
    root = cc_root(home)
    run = make_run(repo, "old", session="sess-used")
    used = make_cc_session(root, "sess-used", run)
    orphan = make_cc_session(root, "sess-orphan", run, project="-tmp-other")   # 同运行、无引用、过期
    fresh = make_cc_session(root, "sess-fresh", run, age=2)
    auth, config = root / ".commandcode" / "auth.json", root / ".commandcode" / "config.json"
    auth.write_text("keep me")
    config.write_text("{}")
    before = snapshot(root)
    plan = by_path(collect(repo))
    assert snapshot(root) == before                                  # dry-run 一个字节、一个 mtime 都不动
    assert plan[str(orphan)]["action"] == "delete" and plan[str(orphan)]["kind"] == "session"
    assert plan[str(used)]["action"] == "keep" and "events.jsonl 引用了 session_id" in plan[str(used)]["reason"]
    assert plan[str(fresh)]["action"] == "keep"
    assert str(auth) not in plan and str(config) not in plan          # 凭据与配置根本不进清单
    applied = by_path(collect(repo, apply=True))
    assert applied[str(orphan)]["action"] == "deleted" and not orphan.exists()
    assert used.exists() and fresh.exists()
    assert auth.read_text() == "keep me" and config.read_text() == "{}"


def test_gc_commandcode_unknown_ownership_is_listed_never_deleted(repo, home, tmp_path):
    root = cc_root(home)
    make_run(repo, "base")
    nocwd = make_cc_session(root, "no-cwd", None, cwd=False)
    foreign = make_cc_session(root, "user-own", None, head=json.dumps({"cwd": str(tmp_path / "somewhere" / "project")}))
    broken = make_cc_session(root, "broken", None, head="这不是 JSON")
    empty = root / ".commandcode" / "projects" / "-tmp-ws" / "empty.jsonl"
    empty.write_text("")
    for p in (nocwd, foreign, broken, empty):
        os.utime(p, ((NOW - timedelta(days=90)).timestamp(),) * 2)
    out = by_path(collect(repo, apply=True))
    for p in (nocwd, foreign):
        assert p.exists() and out[str(p)]["action"] == "keep" and "归属无法确认" in out[str(p)]["reason"], out[str(p)]
    for p in (broken, empty):   # 首行不是 JSON / 空文件：读不出归属，只列不删
        assert p.exists() and out[str(p)]["action"] == "keep" and "读不了或损坏" in out[str(p)]["reason"], out[str(p)]


def test_gc_commandcode_missing_owner_run_is_deleted(repo, home, tmp_path):
    root = cc_root(home)
    make_run(repo, "base")
    gone = make_cc_session(root, "owner-gone", tmp_path / "gone" / "runs" / "x" / "id")
    out = by_path(collect(repo, apply=True))
    assert not gone.exists() and "运行已不存在" in out[str(gone)]["reason"]


def test_gc_commandcode_damaged_run_log_keeps_every_session(repo, home, tmp_path):
    root = cc_root(home)
    gone = make_cc_session(root, "owner-gone", tmp_path / "gone" / "runs" / "x" / "id")
    run = make_run(repo, "damaged")
    (run / "events.jsonl").write_text("{坏\n")                          # 原运行日志损坏：不能证明会话无引用
    maybe = make_cc_session(root, "maybe-used", run)
    out = by_path(collect(repo, apply=True))
    for p in (gone, maybe):   # 有读不了的日志就不能排除引用：与 kimi/opencode 同口径，一律保留
        assert p.exists() and out[str(p)]["action"] == "keep" and out[str(p)]["kind"] == "session"


def test_gc_commandcode_session_of_live_runner_and_credential_names_are_protected(repo, home, tmp_path):
    root = cc_root(home)
    paused = make_run(repo, "waiting", status="paused", session="sess-paused")
    kept = make_cc_session(root, "sess-paused", paused)
    unused_in_paused_run = make_cc_session(root, "sess-fork-unrecorded", paused)
    token_named = make_cc_session(root, "my-token", make_run(repo, "plain"))
    out = by_path(collect(repo, apply=True, keep=0))
    assert kept.exists() and out[str(kept)]["action"] == "keep"
    assert unused_in_paused_run.exists() and out[str(unused_in_paused_run)]["action"] == "keep"   # 暂停中运行的会话不动
    assert token_named.exists() and "永久保护文件" in out[str(token_named)]["reason"]


def test_gc_commandcode_symlinks_are_kept_and_never_followed(repo, home, tmp_path):
    root = cc_root(home)
    run = make_run(repo, "old")
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = make_cc_session(outside, "victim", run)
    projects = root / ".commandcode" / "projects"
    projects.mkdir(parents=True)
    (projects / "linked-dir").symlink_to(victim.parent)
    link_file = make_cc_session(root, "real", run).with_name("link.jsonl")
    link_file.symlink_to(victim)
    out = by_path(collect(repo, apply=True))
    assert victim.exists() and (projects / "linked-dir").is_symlink() and link_file.is_symlink()
    assert out[str(projects / "linked-dir")]["action"] == "keep" and out[str(link_file)]["action"] == "keep"
    assert "符号链接" in out[str(link_file)]["reason"]


def test_gc_commandcode_honours_pulseloop_commandcode_home(repo, home, tmp_path, monkeypatch):
    custom = tmp_path / "custom-cc"
    monkeypatch.setenv("PULSELOOP_COMMANDCODE_HOME", str(custom))
    run = make_run(repo, "old")
    moved = make_cc_session(custom, "sess-moved", run)
    default_place = make_cc_session(cc_root(home), "sess-default", run)
    out = by_path(collect(repo, apply=True))
    assert not moved.exists() and out[str(moved)]["action"] == "deleted"
    assert default_place.exists() and str(default_place) not in out   # 适配器不会写这里，gc 也不去扫


def test_gc_commandcode_missing_home_is_quiet(repo, home):
    make_run(repo, "old")
    out = by_path(collect(repo, apply=True))
    assert not [i for i in out.values() if i["kind"] == "session"]

"""N 线 ops-fix6（第六轮）H-08b：gc 会话截止时间"恰好等于"的等号。真实文件时间（纳秒），HOME 隔离。"""
import os
from datetime import timedelta

import pytest

from tests.services.test_gc_services import NOW, by_path, collect, home, make_run, make_session  # noqa: F401

pytestmark = pytest.mark.integration


def _set_mtime(path, ns):
    for p in [*path.rglob("*"), path]:
        os.utime(p, ns=(ns, ns))


def test_h08b_session_mtime_equal_to_cutoff_is_kept_one_microsecond_earlier_is_deleted(repo, home):
    """H-08b：会话最新文件时间恰好等于截止时间（now - days）算"未超过"，保留；早 1 微秒进删除候选。dry-run 清单就这样写。
    把 gc 里的 `>= cutoff` 改成 `> cutoff` 时，等号这一侧会变成 delete，本用例变红。"""
    owner = make_run(repo, "own")
    edge = make_session(home, "edge", owner)
    older = make_session(home, "older", owner)
    cutoff_ns = int((NOW - timedelta(days=30)).timestamp()) * 10**9
    _set_mtime(edge, cutoff_ns)
    _set_mtime(older, cutoff_ns - 1000)
    plan = by_path(collect(repo, days=30, keep=0))
    assert plan[str(edge)]["action"] == "keep" and "未超过 30 天" in plan[str(edge)]["reason"], plan[str(edge)]
    assert plan[str(older)]["action"] == "delete", plan[str(older)]
    assert edge.exists() and older.exists()   # dry-run 不动盘

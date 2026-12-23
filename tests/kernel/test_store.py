"""store.py：追加去重、seq 连续、写前校验、尾行截断可恢复、持锁方缓存与增量读取等于读盘。"""
import json
import os

import pytest

from tests.kernel.kernel_helpers import EXAMPLES, coding_run, example, fixture_events
from pulseloop.kernel import events as E, types
from pulseloop.kernel.events import digest
from pulseloop.kernel.state import ReduceError, fold, thaw
from pulseloop.kernel.store import Store, StoreError, read_events_strict

pytestmark = pytest.mark.fast_contract


@pytest.fixture
def loop():
    return example("loop_coding.json")


@pytest.fixture
def store(tmp_path, loop):
    s = Store.create(tmp_path, loop, "r9")
    yield s
    s.close()


def _lines(store):
    return store.events_path.read_bytes().decode("utf-8").splitlines()


def test_layout_and_loop_digest(tmp_path, store, loop):
    assert store.dir == tmp_path / "runs" / "coding_loop" / "r9"
    assert store.loop_digest() == digest(loop)
    store.append(coding_run(loop)[0])
    assert store.state.run["loop_digest"] == store.loop_digest()
    assert store.node_dir("engineer", 2) == store.dir / "nodes" / "r1" / "engineer.2"  # round 省略 → state 当前轮
    assert store.node_dir("engineer", 2).is_dir()
    other = dict(loop, title="别的")
    store.close()
    with pytest.raises(StoreError, match="定义不同"):
        Store.create(tmp_path, other, "r9")


def test_append_assigns_contiguous_seq_and_dedupes(store, loop):
    evs = coding_run(loop)
    seqs = [store.append(ev) for ev in evs]
    assert seqs == list(range(1, len(evs) + 1))
    assert [json.loads(line)["seq"] for line in _lines(store)] == seqs
    n = len(_lines(store))
    assert store.append(evs[3]) == 4
    assert store.append({**evs[3], "ts": "2031-01-01T00:00:00Z"}) == 4
    assert len(_lines(store)) == n
    assert store.state.status == "finished"


def test_append_validates_before_writing(store, loop, monkeypatch):
    evs = coding_run(loop)
    validated = []
    validate = types.validate

    def count_validation(schema, obj):
        if schema == "event":
            validated.append(obj["id"])
        return validate(schema, obj)

    monkeypatch.setattr(types, "validate", count_validation)
    for request_count in (1, 2):
        store.append(evs[0])
        assert validated == [evs[0]["id"]] * request_count
    with pytest.raises(StoreError):  # id 与内容不符
        store.append({**evs[1], "id": "sha256:" + "f" * 64})
    with pytest.raises(StoreError):  # 不合 schema
        bad = E.make("round_started", run_id="r9", ts="2026-10-09T10:00:00Z", round=1, branch="main",
                     payload={"base_commit": "zz"})
        store.append(bad)
    with pytest.raises(ReduceError):  # 与状态不相容：没开轮就跑节点
        store.append(evs[2])
    assert len(_lines(store)) == 1 and store.state.last_seq == 1


def test_run_started_digest_must_match_loop_json(store, loop):
    ev = E.run_started(run_id="r9", ts="2026-10-09T10:00:00Z", loop_name="coding_loop",
                       loop_digest="sha256:" + "9" * 64, vars={}, workspace="/w", baseline_commit="a" * 40)
    with pytest.raises(StoreError):
        store.append(ev)


def test_torn_tail_is_recovered(store, loop):
    evs = coding_run(loop)
    for ev in evs[:6]:
        store.append(ev)
    before = store.state
    torn = E.canonical_json({**evs[6], "seq": 7})[:40]
    with open(store.events_path, "ab") as f:
        f.write(torn)
    store.close()                                 # 重开前先放锁，和真实 resume 一样
    reopened = Store.open(store.dir)
    assert reopened.state == before
    assert reopened.torn_tail == torn
    assert (store.dir / "events.jsonl.torn").read_bytes() == torn + b"\n"
    assert store.events_path.read_bytes().endswith(b"\n")
    assert reopened.append(evs[6]) == 7
    assert all(json.loads(line) for line in _lines(reopened))
    reopened.close()
    with Store.open(store.dir) as again:
        assert again.state == reopened.state


def test_corrupt_middle_line_is_an_error(store, loop):
    store.append(coding_run(loop)[0])
    with open(store.events_path, "ab") as f:
        f.write(b"{not json}\n")
    store.close()
    with pytest.raises(StoreError, match="损坏"):
        Store.open(store.dir)


def test_golden_log_replays_from_disk(tmp_path):
    """生命周期完整且定义 digest 正确的内核样例可以通过 Store 完整回放。"""
    run_dir = tmp_path / "runs" / "coding_loop" / "r1"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_bytes(b"".join(E.canonical_json(ev) + b"\n" for ev in fixture_events()))
    (run_dir / "loop.json").write_text(json.dumps(example("loop_coding.json")))
    with Store.open(run_dir) as st:
        s = st.state
    assert s.status == "finished" and s.last_seq == 26


def test_same_id_different_content_is_rejected(store, loop):
    evs = coding_run(loop)
    for ev in evs[:4]:
        store.append(ev)
    forged = json.loads(json.dumps(evs[3]))
    forged["payload"]["usage"]["input_tokens"] = 1
    with pytest.raises(StoreError, match="id 与内容不符"):
        store.append(forged)
    assert len(_lines(store)) == 4


def test_replay_checks_ids_and_schema(store, loop):
    for ev in coding_run(loop)[:3]:
        store.append(ev)
    store.close()
    good = store.events_path.read_bytes()
    lines = good.splitlines()
    tampered = json.loads(lines[1])
    tampered["payload"]["base_tree"] = "e" * 40
    store.events_path.write_bytes(b"\n".join([lines[0], json.dumps(tampered).encode(), lines[2]]) + b"\n")
    with pytest.raises(StoreError, match="id 与内容不符"):
        Store.open(store.dir)
    invalid = json.loads(lines[1])
    invalid["because"] = ""
    store.events_path.write_bytes(b"\n".join([lines[0], json.dumps(invalid).encode(), lines[2]]) + b"\n")
    with pytest.raises(StoreError, match="schema"):
        Store.open(store.dir)


def test_fsync_failure_breaks_store_until_reopen(store, loop, monkeypatch):
    evs = coding_run(loop)
    store.append(evs[0])

    def boom(fd):
        raise OSError("磁盘满")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        store.append(evs[1])
    monkeypatch.undo()
    assert store.broken
    with pytest.raises(StoreError, match="重新"):
        store.append(evs[1])
    store.close()
    reopened = Store.open(store.dir)
    assert not reopened.broken
    # 行已写进文件（只是 fsync 失败），重开后按日志为准；再追加同一事件去重
    assert reopened.append(evs[1]) == 2
    assert reopened.append(evs[2]) == 3


@pytest.mark.parametrize("run_id", ["../x", "a/b", "/abs", "..", ".", "", "a\\b"])
def test_run_id_must_be_one_path_component(tmp_path, loop, run_id):
    with pytest.raises(StoreError, match="路径分量"):
        Store.create(tmp_path, loop, run_id)
    assert not (tmp_path / "runs").exists()


def test_failed_recovery_keeps_store_broken(store, loop, monkeypatch):
    """复审 1：部分写失败 → open_log 恢复时 fsync 再失败 → 仍是 broken，append 被拒，日志不坏。"""
    evs = coding_run(loop)
    store.append(evs[0])
    calls = []

    def boom(fd):
        calls.append(fd)
        raise OSError("fsync 失败")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        store.append(evs[1])                      # 第一次 fsync 失败
    with open(store.events_path, "ab") as f:      # 模拟部分写留下的半行
        f.write(b'{"schema": "pulseloop.ev')
    with pytest.raises(OSError):
        store.open_log()                          # 恢复时第二次 fsync 也失败
    assert len(calls) >= 2 and store.broken
    with pytest.raises(StoreError, match="重新"):
        store.append(evs[2])
    monkeypatch.undo()
    with pytest.raises(StoreError, match="重新"):
        store.append(evs[2])                      # fsync 恢复正常也不行，必须先恢复成功
    store.open_log()
    assert not store.broken and store.state.last_seq == 2
    assert store.append(evs[2]) == 3
    assert [json.loads(line)["seq"] for line in _lines(store)] == [1, 2, 3]


def test_loop_view_does_not_leak_the_internal_definition(store, loop):
    """复审 3：调用方改 store.loop() 的返回值，不能让 store 按改过的图接纳原本不允许的事件。"""
    from tests.kernel.kernel_helpers import D0, INFRA, result
    c = {"run_id": "r9", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}
    store.append(coding_run(loop)[0])
    store.append(E.round_started(**c, base_commit="a" * 40, base_tree="b" * 40))
    for node, kind, out in (("engineer", "agent", {"summary": "", "changed_files": [], "session_id": "s"}),
                            ("tests", "check", {"status": "pass", "findings": []}),
                            ("review", "judge", None)):
        store.append(E.node_started(**c, node=node, attempt=1, input_digest=D0))
        if out is None:   # T2 造数：review 以基础设施错误失败，才能原地重跑自身
            store.append(E.node_failed(**c, result=result(node, kind, status="failed", error=INFRA)))
        else:
            store.append(E.node_finished(**c, result=result(node, kind, output=out)))
    store.append(E.retry_scheduled(**c, node="review", attempt=1, trigger="review", remaining=0))
    leaked = store.loop()
    leaked["edges"].append({"from": "review", "to": "tests"})     # 让 review 看起来是 tests 的祖先
    assert store.loop() == loop and store.loop() is not store.loop()
    with pytest.raises(ReduceError, match="作废"):
        store.append(E.node_skipped(**c, node="tests"))
    store.close()
    with Store.open(store.dir) as again:
        assert again.state == store.state


LOCK_PROBE = """
import sys
from pulseloop.kernel.store import Store, StoreError
try:
    Store.open(sys.argv[1])
except StoreError as e:
    print("BUSY", e)
    sys.exit(3)
print("OPENED")
"""


def _probe(run_dir):
    import subprocess
    import sys
    from pathlib import Path
    src = str(Path(__file__).resolve().parents[2] / "src")
    return subprocess.run([sys.executable, "-c", LOCK_PROBE, str(run_dir)], capture_output=True, text=True,
                          env={"PYTHONPATH": src}, timeout=60)


def test_run_dir_is_locked_against_a_second_process(store, loop):
    store.append(coding_run(loop)[0])
    busy = _probe(store.dir)
    assert busy.returncode == 3 and "运行目录被占用" in busy.stdout
    with pytest.raises(StoreError, match="运行目录被占用"):     # 同进程另开一个也不行
        Store.open(store.dir)
    store.close()
    assert _probe(store.dir).stdout.strip() == "OPENED"
    with pytest.raises(StoreError, match="锁"):                 # 关了就不能再写
        store.append(coding_run(loop)[1])
    with Store.open(store.dir) as again:
        assert again.state.last_seq == 1
    assert _probe(store.dir).returncode == 0                    # with 结束即放锁


def test_every_write_and_recovery_entry_needs_the_lock(store, loop):
    """审计 2：没持锁的对象不能 open_log；已关闭的对象（state 还停在 seq=1）不能写，持锁者的 seq=2 不受影响。"""
    evs = coding_run(loop)
    store.append(evs[0])
    store.close()
    holder = Store.open(store.dir)
    holder.append(evs[1])
    with pytest.raises(StoreError, match="锁"):
        Store(store.dir).open_log()                          # 没经 create/open，不持锁
    with pytest.raises(StoreError, match="锁"):
        store.append(evs[1])                                 # 已关闭的旧对象，state 还停在 seq=1
    with pytest.raises(StoreError, match="锁"):
        store.open_log()
    with pytest.raises(StoreError, match="锁"):
        store.node_dir("engineer", 1)
    assert holder.state.last_seq == 2 and len(read_events_strict(holder.events_path)) == 2
    holder.close()


def test_original_contract_sample_is_schema_valid_but_lifecycle_invalid():
    """不改历史契约样例；逐行 schema/id 合法不等于生命周期合法。engineer 未结束就重试必须拒绝。"""
    events = read_events_strict(EXAMPLES / "events_coding.jsonl")
    assert len(events) == 15
    with pytest.raises(ReduceError, match="engineer 正在跑，不能安排重试"):
        fold(events, loop=example("loop_coding.json"))


# ---- O1：持锁方的内存事件缓存；O2：只读方的增量读取（audit5 报告 3-1、3-2、3-3）----

def _progress_log(run_dir, loop, n):
    """直接写一份 n 条事件的合法日志（run_started、round_started、node_started，其余是 node_progress）。"""
    c = {"run_id": "r9", "ts": "2026-10-09T10:00:00Z", "round": 1, "branch": "main"}
    evs = coding_run(loop)[:3] + [E.node_progress(**c, node="engineer", attempt=1, usage={"input_tokens": i})
                                 for i in range(1, n - 2)]
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "loop.json").write_text(json.dumps(loop))
    (run_dir / "events.jsonl").write_bytes(b"".join(E.canonical_json({**ev, "seq": i}) + b"\n"
                                                    for i, ev in enumerate(evs, 1)))
    return evs


def _count_checks(monkeypatch):
    from pulseloop.kernel import store as KS
    calls = []
    orig = KS._check_event
    monkeypatch.setattr(KS, "_check_event", lambda ev, where: (calls.append(where), orig(ev, where)))
    return calls


def test_o1_holder_cache_matches_disk_after_every_append(store, loop):
    """O1(a)：任意一串 append 之后，持锁方 read_events() 与 read_events_strict 逐条相等（含去重的重复 append）。"""
    evs = coding_run(loop)
    for i, ev in enumerate(evs):
        store.append(ev)
        if i % 3 == 0:
            store.append(ev)                                  # 去重：不写、缓存不动
        assert store.read_events() == read_events_strict(store.events_path)
        assert store.torn_tail is None
    store.close()
    with Store.open(store.dir) as again:                      # 重开：open_log 读盘重建缓存
        assert again.read_events() == read_events_strict(again.events_path)


def test_o1_holder_reads_do_not_revalidate(tmp_path, loop, monkeypatch):
    """O1(d)：4000 条事件的日志，open 时每条校验一次；之后持锁方 100 次 read_history() 不再过 schema、不读盘。
    耗时（< 0.2 秒）见 docs/audits/2026-11-12-audit5/logread/fix-verify.md 的探针数字；这里只断言结构。"""
    import time
    from pathlib import Path
    run_dir = tmp_path / "runs" / "coding_loop" / "big"
    _progress_log(run_dir, loop, 4000)
    calls = _count_checks(monkeypatch)
    with Store.open(run_dir) as st:
        assert len(calls) == 4000
        calls.clear()
        monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail(f"持锁方读盘：{self}"))
        t = time.perf_counter()
        for _ in range(100):
            got = st.read_history()
        took = time.perf_counter() - t
        assert len(got) == 4000 and calls == []
        assert took < 2.0                                     # 宽松上限，防止退回整份重读；精确数字在 fix-verify
        assert got[0] is st.read_history()[0]
        with pytest.raises(TypeError):
            got[0]["payload"]["vars"]["task"] = "modified"
        plain = st.read_events()
        assert calls == []
        monkeypatch.undo()
        assert [thaw(e) for e in got] == plain == read_events_strict(run_dir / "events.jsonl")


def test_o1_failed_append_keeps_cache_equal_to_disk(store, loop, monkeypatch):
    """O1(b)：reduce 拒绝（没写）与 fsync 失败（行已写进去）之后，read_events() 仍与读盘逐条相等。"""
    evs = coding_run(loop)
    store.append(evs[0])
    with pytest.raises(ReduceError):
        store.append(evs[2])                                  # 没开轮就跑节点：什么都不写
    assert store.read_events() == read_events_strict(store.events_path)
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("磁盘满")))
    with pytest.raises(OSError):
        store.append(evs[1])                                  # 行已写、fsync 失败 → broken
    monkeypatch.undo()
    assert store.broken
    on_disk = read_events_strict(store.events_path)
    assert len(on_disk) == 2 and store.read_events() == on_disk   # broken 后改回读盘，不用没前进的缓存
    with open(store.events_path, "ab") as f:                  # 模拟部分写留下的半行
        f.write(b'{"schema": "pulseloop.ev')
    assert store.read_events() == on_disk and store.torn_tail == b'{"schema": "pulseloop.ev'
    store.open_log()                                          # 原地恢复：读盘重建缓存
    assert not store.broken and store.read_events() == read_events_strict(store.events_path)
    assert store.append(evs[2]) == 3
    assert store.read_events() == read_events_strict(store.events_path)


def test_o1_caller_mutation_does_not_leak_into_next_read(store, loop):
    """O1(c)：调用方增删、重排返回的列表，不影响下一次返回；append 传入的对象之后再改也不影响缓存。
    事件对象按只读契约共享（见 Store.read_events 的说明），这里不改事件本身。"""
    evs = coding_run(loop)
    for ev in evs[:4]:
        store.append(ev)
    first = store.read_events()
    first.pop()
    first.append({"type": "伪造"})
    first.reverse()
    del first[0]
    assert store.read_events() == read_events_strict(store.events_path)
    assert store.read_events() is not store.read_events()
    mine = json.loads(json.dumps(evs[4]))
    store.append(mine)
    mine["payload"]["input_digest"] = "x"                     # 写完再改自己那份
    assert store.read_events() == read_events_strict(store.events_path)


def test_o1_unlocked_store_reads_disk_every_time(store, loop):
    """O1：没持锁的 Store（progress、inspect 用的只读对象）不缓存，照旧读盘，torn_tail 照旧。"""
    evs = coding_run(loop)
    store.append(evs[0])
    reader = Store(store.dir)
    assert len(reader.read_events()) == 1
    store.append(evs[1])
    with open(store.events_path, "ab") as f:
        f.write(b'{"half')
    assert len(reader.read_events()) == 2 and reader.torn_tail == b'{"half'


def _incremental(reader, acc):
    new, reset = reader.read()
    return new if reset else acc + new


def test_o2_incremental_reader_matches_full_read(store, loop):
    """O2(a)：逐条追加、一次追加多条、先写半行再补全，三种写法下增量结果与 read_events_strict 逐条相等。"""
    from pulseloop.kernel.store import EventReader
    evs = coding_run(loop)
    reader, acc = EventReader(store.events_path), []
    acc = _incremental(reader, acc)
    assert acc == [] and reader.torn_tail is None
    for ev in evs[:3]:                                        # 逐条
        store.append(ev)
        acc = _incremental(reader, acc)
        assert acc == read_events_strict(store.events_path)
    for ev in evs[3:8]:                                       # 一次多条
        store.append(ev)
    acc = _incremental(reader, acc)
    assert acc == read_events_strict(store.events_path) and len(acc) == 8
    store.close()
    line = E.canonical_json({**evs[8], "seq": 9}) + b"\n"
    with open(store.events_path, "ab") as f:                  # 先写半行
        f.write(line[:20])
    acc = _incremental(reader, acc)
    assert acc == read_events_strict(store.events_path) and reader.torn_tail == line[:20]
    with open(store.events_path, "ab") as f:                  # 再补全
        f.write(line[20:])
    new, reset = reader.read()
    assert not reset and [e["seq"] for e in new] == [9]
    acc += new
    assert acc == read_events_strict(store.events_path) and reader.torn_tail is None
    assert reader.events() == acc and reader.count == 9


def test_o2_incremental_reader_rereads_after_truncate_or_replace(store, loop):
    """O2(b)：截断文件、同 inode 整份改写、换 inode 替换之后，都整份重读，与全量结果相等。"""
    from pulseloop.kernel.store import EventReader
    evs = coding_run(loop)
    for ev in evs[:6]:
        store.append(ev)
    store.close()
    reader = EventReader(store.events_path)
    reader.read()
    good = store.events_path.read_bytes()
    lines = good.splitlines(keepends=True)
    store.events_path.write_bytes(b"".join(lines[:3]))        # 截断（同 inode、变短）
    new, reset = reader.read()
    assert reset and new == read_events_strict(store.events_path) and len(new) == 3
    other = lines[:2] + [E.canonical_json({**evs[2], "seq": 3, "attempt": 2,
                                           "id": E.event_id("r9", "node_started", 1, "main", "engineer", 2,
                                                            evs[2]["payload"])}) + b"\n"] + lines[3:]
    store.events_path.write_bytes(b"".join(other))           # 同 inode 改写，比已读前缀长
    new, reset = reader.read()
    assert reset and new == read_events_strict(store.events_path) and new[2]["attempt"] == 2
    tmp = store.dir / "events.jsonl.new"
    tmp.write_bytes(good)
    os.replace(tmp, store.events_path)                        # 换 inode，内容前缀相同也重读
    new, reset = reader.read()
    assert reset and new == read_events_strict(store.events_path) == reader.events()


def test_o2_incremental_reader_keeps_state_on_bad_line(store, loop):
    """O2：新行坏了照抛（行号接着已读的数），已读状态不变；修好后接着读。"""
    from pulseloop.kernel.store import EventReader
    evs = coding_run(loop)
    store.append(evs[0])
    store.close()
    reader = EventReader(store.events_path)
    reader.read()
    good = store.events_path.read_bytes()
    with open(store.events_path, "ab") as f:
        f.write(b"{not json}\n")
    with pytest.raises(StoreError, match="第 2 行损坏"):
        reader.read()
    with pytest.raises(StoreError, match="第 2 行损坏"):
        reader.read()
    assert reader.count == 1
    store.events_path.write_bytes(good + E.canonical_json({**evs[1], "seq": 2}) + b"\n")
    new, reset = reader.read()
    assert not reset and [e["seq"] for e in new] == [2]
    assert reader.events() == read_events_strict(store.events_path)
